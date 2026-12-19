"""
OIDC-Login (Shibboleth der Uni via OpenID Connect) — Authorization Code Flow + PKCE.

Ohne Zusatz-Library: httpx (Discovery/Token/Userinfo) + pyjwt (id_token via JWKS).
Konfiguration ausschließlich über GlobalSettings (Admin-Konsole → OIDC-Einrichtung).

Zuordnung IdP-Account → AICampus-User NUR über UserIdentity(provider, subject);
neue Nutzer werden mit freiem Username angelegt (nie Auto-Linking per Name).
"""

import base64
import hashlib
import logging
import secrets
import time
from typing import Optional

import httpx
import jwt
from sqlmodel import Session, select

from database.models import GlobalSettings, GlobalUserRole, User, UserIdentity
from services.i18n import N_, tr

logger = logging.getLogger(__name__)

DEFAULT_SCOPES = "openid profile email"
DEFAULT_LABEL = N_("Sign in with university ID")
CALLBACK_PATH = "/auth/oidc/callback"

_cache: dict[str, tuple[float, dict]] = {}   # discovery_url → (ts, metadata)
_jwks: dict[str, jwt.PyJWKClient] = {}        # jwks_uri → Client (cacht Keys selbst)


class OIDCError(Exception):
    """Fehler mit nutzerfreundlicher Meldung (wird auf /login angezeigt)."""


def get_config(session: Session) -> dict:
    gs = session.exec(select(GlobalSettings)).first()
    if not gs:
        return {"enabled": False}
    enabled = bool(gs.use_oidc and gs.oidc_discovery_url and gs.oidc_client_id)
    return {
        "enabled": enabled,
        "discovery_url": (gs.oidc_discovery_url or "").strip(),
        "client_id": (gs.oidc_client_id or "").strip(),
        "client_secret": gs.oidc_client_secret or "",
        "scopes": (gs.oidc_scopes or "").strip() or DEFAULT_SCOPES,
        "affiliations": [a.strip().lower() for a in (gs.oidc_allowed_affiliations or "").split(",") if a.strip()],
        "label": (gs.oidc_button_label or "").strip() or tr(DEFAULT_LABEL),
    }


async def discover(discovery_url: str, force: bool = False) -> dict:
    """Provider-Metadaten laden (1 h gecacht)."""
    hit = _cache.get(discovery_url)
    if hit and not force and time.time() - hit[0] < 3600:
        return hit[1]
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(discovery_url)
        r.raise_for_status()
        meta = r.json()
    for key in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not meta.get(key):
            raise OIDCError(tr("Discovery document without '{key}'.", key=key))
    _cache[discovery_url] = (time.time(), meta)
    return meta


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def new_flow() -> dict:
    """state, nonce und PKCE-Verifier für einen Login-Vorgang."""
    return {
        "state": secrets.token_urlsafe(24),
        "nonce": secrets.token_urlsafe(24),
        "verifier": secrets.token_urlsafe(48),
    }


def authorization_url(meta: dict, cfg: dict, flow: dict, redirect_uri: str) -> str:
    challenge = _b64url(hashlib.sha256(flow["verifier"].encode()).digest())
    params = {
        "response_type": "code",
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "scope": cfg["scopes"],
        "state": flow["state"],
        "nonce": flow["nonce"],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return str(httpx.URL(meta["authorization_endpoint"], params=params))


async def exchange_code(meta: dict, cfg: dict, flow: dict, code: str, redirect_uri: str) -> dict:
    """Code → Tokens, id_token prüfen, Claims (id_token + userinfo) zurückgeben."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": flow["verifier"],
    }
    # client_secret_basic ist Standard; Fallback client_secret_post
    methods = meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    auth = None
    if "client_secret_basic" in methods:
        auth = (cfg["client_id"], cfg["client_secret"])
    else:
        data.update(client_id=cfg["client_id"], client_secret=cfg["client_secret"])

    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(meta["token_endpoint"], data=data, auth=auth,
                              headers={"Accept": "application/json"})
        if r.status_code != 200:
            logger.warning("[OIDC] Token-Endpoint %s: %s", r.status_code, r.text[:500])
            raise OIDCError(tr("Sign-in with the identity provider failed."))
        tokens = r.json()

        id_token = tokens.get("id_token")
        if not id_token:
            raise OIDCError(tr("The identity provider did not return an id_token."))
        jwks = _jwks.setdefault(meta["jwks_uri"], jwt.PyJWKClient(meta["jwks_uri"]))
        key = jwks.get_signing_key_from_jwt(id_token).key
        claims = jwt.decode(
            id_token, key,
            algorithms=[a for a in meta.get("id_token_signing_alg_values_supported") or []
                        if a[:2] in ("RS", "PS", "ES")] or ["RS256"],
            audience=cfg["client_id"], issuer=meta["issuer"], leeway=60,
        )
        if claims.get("nonce") != flow["nonce"]:
            raise OIDCError(tr("Invalid sign-in (nonce)."))

        # Shibboleth liefert Attribute oft nur über den Userinfo-Endpoint
        if meta.get("userinfo_endpoint") and tokens.get("access_token"):
            u = await client.get(meta["userinfo_endpoint"],
                                 headers={"Authorization": f"Bearer {tokens['access_token']}"})
            if u.status_code == 200 and "json" in u.headers.get("content-type", ""):
                info = u.json()
                if info.get("sub") == claims["sub"]:
                    claims = {**info, **claims}
    return claims


def _affiliations(claims: dict) -> set[str]:
    """eduPerson-Affiliations ohne Scope (student@uni-bonn.de → student)."""
    out: set[str] = set()
    for key in ("eduperson_scoped_affiliation", "eduperson_affiliation",
                "eduPersonScopedAffiliation", "eduPersonAffiliation", "affiliation"):
        val = claims.get(key)
        if isinstance(val, str):
            val = [val]
        for v in val or []:
            out.add(str(v).split("@")[0].strip().lower())
    return out


def _free_username(session: Session, base: str) -> str:
    from services.username_service import sanitize_username, username_taken
    base = sanitize_username(base)
    name, i = base, 2
    while username_taken(session, name):
        name, i = f"{base}-{i}", i + 1
    return name


def get_or_create_user(session: Session, cfg: dict, claims: dict) -> User:
    sub = str(claims.get("sub") or "")
    # Provider = Issuer (geprüft im id_token) → IDs verschiedener IdPs (Google,
    # Shibboleth, später SAML) kollidieren nie, Wechsel des IdP ist sicher.
    provider = str(claims.get("iss") or "")
    if not sub or not provider:
        raise OIDCError(tr("The identity provider did not return a user ID."))

    if cfg["affiliations"]:
        affs = _affiliations(claims)
        if not affs & set(cfg["affiliations"]):
            logger.info("[OIDC] Login abgelehnt (Affiliation %s) für sub=%s", affs, sub)
            raise OIDCError(tr("Your account is not enabled for AICampus."))

    ident = session.exec(select(UserIdentity).where(
        UserIdentity.provider == provider, UserIdentity.subject == sub)).first()
    if ident:
        user = session.get(User, ident.user_id)
        if not user or user.deleted_at:
            raise OIDCError(tr("This account has been deactivated."))
        return user

    email = claims.get("email") or None
    name = (claims.get("name")
            or " ".join(p for p in (claims.get("given_name"), claims.get("family_name")) if p)
            or claims.get("preferred_username") or (email or "").split("@")[0] or tr("New user"))
    base = claims.get("preferred_username") or claims.get("uid") or (email or "").split("@")[0]
    user = User(
        username=_free_username(session, str(base or "")),
        email=email, name=str(name)[:200],
        role=GlobalUserRole.USER, password_hash=None,
    )
    session.add(user)
    session.flush()
    session.add(UserIdentity(user_id=user.id, provider=provider, subject=sub))
    session.commit()
    session.refresh(user)
    logger.info("[OIDC] Neuer User '%s' (id=%s) angelegt.", user.username, user.id)
    return user


def has_identity(session: Session, user_id: int) -> bool:
    return session.exec(select(UserIdentity.id).where(UserIdentity.user_id == user_id)).first() is not None
