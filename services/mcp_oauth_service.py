"""
MCP OAuth: codes, token pairs and grant courses (authorization code + PKCE).

TTLs: access token 1 h, refresh token 90 days, authorization code 10 min.
Like the PAT tokens, only SHA-256 hashes are stored here —
plaintext is passed once into the token response or the redirect.
"""

import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sqlmodel import Session, select

from database.models import (
    McpOAuthClient,
    McpOAuthCode,
    McpOAuthGrantCourse,
    McpOAuthToken,
)
from services.timeutil import utc_iso

ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=90)
CODE_TTL = timedelta(minutes=10)
# Short window in which the refresh hash consumed before rotation is still
# accepted (parallel/retrying client requests, see lookup_refresh).
REFRESH_ROTATION_GRACE = timedelta(seconds=30)
# ChatGPT duplicates the code exchange shortly after success (duplicate
# callback) — without a tolerance window this 400 breaks the whole connector.
# Within the window the replay is idempotent (see provider calls).
CODE_REPLAY_GRACE = timedelta(minutes=5)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_access_token() -> Tuple[str, str]:
    """Erzeugt (klartext_token, sha256_hex)."""
    raw = "aio_" + secrets.token_hex(32)
    return raw, _hash(raw)


def generate_refresh_token() -> Tuple[str, str]:
    raw = "aioR_" + secrets.token_hex(32)
    return raw, _hash(raw)


def generate_code() -> Tuple[str, str]:
    raw = "aioC_" + secrets.token_hex(32)
    return raw, _hash(raw)


# ─── Clients (DCR) ────────────────────────────────────────────────

def store_client(
    session: Session,
    client_id: str,
    client_name: Optional[str],
    redirect_uris: List[str],
    auth_method: str,
    grant_types: List[str],
    client_secret: Optional[str],
) -> McpOAuthClient:
    row = McpOAuthClient(
        client_id=client_id,
        client_name=client_name,
        redirect_uris=json.dumps(redirect_uris),
        token_endpoint_auth_method=auth_method or "none",
        grant_types=json.dumps(grant_types),
        client_secret=client_secret,
    )
    session.add(row)
    session.commit()
    return row


def client_name(session: Session, client_id: str) -> str:
    """Anzeigename eines registrierten Clients (Fallback: client_id)."""
    row = get_client_row(session, client_id)
    return (row.client_name or client_id) if row else client_id


def get_client_row(session: Session, client_id: str) -> Optional[McpOAuthClient]:
    return session.exec(
        select(McpOAuthClient).where(McpOAuthClient.client_id == client_id)
    ).first()


def touch_client(session: Session, client_id: str):
    """Update last_used (max. once per minute, KISS guard)."""
    row = get_client_row(session, client_id)
    if not row:
        return
    if row.last_used_at is None or (datetime.now() - row.last_used_at).total_seconds() > 60:
        row.last_used_at = datetime.now()
        session.add(row)
        session.commit()


# ─── Authorization-Codes ──────────────────────────────────────────

def create_code(
    session: Session,
    client_id: str,
    code_challenge: Optional[str],
    redirect_uri: str,
    redirect_uri_explicit: bool,
    state: Optional[str],
) -> Tuple[str, str]:
    """Creates a (not yet consented) code → (raw_code, hash)."""
    raw, h = generate_code()
    row = McpOAuthCode(
        code_hash=h,
        client_id=client_id,
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
        redirect_uri_explicit=redirect_uri_explicit,
        state=state,
        expires_at=datetime.now() + CODE_TTL,
    )
    session.add(row)
    session.commit()
    return raw, h


def get_code(session: Session, code_hash: str) -> Optional[McpOAuthCode]:
    """Code row by hash; expired codes are deleted lazily."""
    row = session.exec(
        select(McpOAuthCode).where(McpOAuthCode.code_hash == code_hash)
    ).first()
    if row and row.expires_at < datetime.now():
        session.delete(row)
        session.commit()
        return None
    return row


def get_code_by_raw(session: Session, raw_code: str) -> Optional[McpOAuthCode]:
    return get_code(session, _hash(raw_code))


def confirm_code(
    session: Session,
    row: McpOAuthCode,
    user_id: int,
    access: Dict[int, str],
):
    """Write the consent decision ({course_id: 'read'|'write'}) to the code
    (only redeemable from now on)."""
    row.user_id = user_id
    row.course_ids = json.dumps({str(cid): level for cid, level in sorted(access.items())})
    session.add(row)
    session.commit()


def consume_code(session: Session, row: McpOAuthCode):
    """Mark the code as consumed; on replay the tolerance window
    (CODE_REPLAY_GRACE) keeps applying."""
    row.used_at = datetime.now()
    session.add(row)
    session.commit()


# ─── Token-Paare ──────────────────────────────────────────────────

def issue_token_pair(
    session: Session, client_id: str, user_id: int,
    delete_existing: bool = True,
) -> Tuple[McpOAuthToken, str, str]:
    """New access+refresh pair → (row, access_raw, refresh_raw).

    Default: exactly ONE valid pair exists per user+client — older
    pairs are deleted. On code replay (delete_existing=False)
    the old pair survives until natural expiry — whichever of the
    two token responses the client keeps, one stays valid."""
    if delete_existing:
        for row in session.exec(
            select(McpOAuthToken)
            .where(McpOAuthToken.user_id == user_id)
            .where(McpOAuthToken.client_id == client_id)
        ).all():
            session.delete(row)
        session.flush()
    a_raw, a_hash = generate_access_token()
    r_raw, r_hash = generate_refresh_token()
    row = McpOAuthToken(
        access_hash=a_hash,
        refresh_hash=r_hash,
        client_id=client_id,
        user_id=user_id,
        access_expires_at=datetime.now() + ACCESS_TTL,
        refresh_expires_at=datetime.now() + REFRESH_TTL,
    )
    session.add(row)
    session.commit()
    return row, a_raw, r_raw


def rotate_refresh(session: Session, row: McpOAuthToken) -> Tuple[str, str]:
    """Rotate the refresh token (new hash on the same row). The old hash
    stays valid in the short tolerance window (see lookup_refresh): client requests
    may arrive twice (parallel/retry) — without a window the second
    request would break the whole grant with a 400. → (refresh_raw, refresh_hash)."""
    raw, h = generate_refresh_token()
    row.prev_refresh_hash = row.refresh_hash
    row.prev_refresh_valid_until = datetime.now() + REFRESH_ROTATION_GRACE
    row.refresh_hash = h
    row.refresh_expires_at = datetime.now() + REFRESH_TTL
    session.add(row)
    session.commit()
    return raw, h


def rotate_access(session: Session, row: McpOAuthToken) -> str:
    """Fresh access token on the existing pair → access_raw."""
    raw, h = generate_access_token()
    row.access_hash = h
    row.access_expires_at = datetime.now() + ACCESS_TTL
    session.add(row)
    session.commit()
    return raw


def lookup_access(session: Session, raw: str) -> Optional[McpOAuthToken]:
    """Access token hash → valid pair (side effect: last_used)."""
    row = session.exec(
        select(McpOAuthToken).where(McpOAuthToken.access_hash == _hash(raw))
    ).first()
    if not row or row.access_expires_at < datetime.now():
        return None
    if row.last_used_at is None or (datetime.now() - row.last_used_at).total_seconds() > 60:
        row.last_used_at = datetime.now()
        session.add(row)
        session.commit()
    return row


def lookup_refresh(session: Session, raw: str) -> Optional[McpOAuthToken]:
    row = session.exec(
        select(McpOAuthToken).where(McpOAuthToken.refresh_hash == _hash(raw))
    ).first()
    if not row:
        # Replay of an already rotated refresh token within the tolerance window →
        # idempotent on the same pair (otherwise 400 → grant broken).
        row = session.exec(
            select(McpOAuthToken).where(
                McpOAuthToken.prev_refresh_hash == _hash(raw),
                McpOAuthToken.prev_refresh_valid_until > datetime.now(),
            )
        ).first()
    if not row or row.refresh_expires_at < datetime.now():
        return None
    return row


def lookup_any(session: Session, raw: str) -> Optional[McpOAuthToken]:
    """Pair by access OR refresh hash (for revocation)."""
    h = _hash(raw)
    row = session.exec(select(McpOAuthToken).where(McpOAuthToken.access_hash == h)).first()
    if row:
        return row
    return session.exec(select(McpOAuthToken).where(McpOAuthToken.refresh_hash == h)).first()


# ─── Grants (per-client access per course) ─────────────────────────

def code_access(row: McpOAuthCode) -> Dict[int, str]:
    """Consent decision of the code → {course_id: access}.
    Legacy codes (JSON list from before per-course access) → 'read'."""
    data = json.loads(row.course_ids or "{}")
    if isinstance(data, list):
        return {int(cid): "read" for cid in data}
    return {int(cid): level for cid, level in data.items()}


def set_grant_access(session: Session, user_id: int, client_id: str, access: Dict[int, str]):
    """Kurs-Zugriffe ersetzen (replace-all; leer = pausiert)."""
    for row in session.exec(
        select(McpOAuthGrantCourse)
        .where(McpOAuthGrantCourse.user_id == user_id)
        .where(McpOAuthGrantCourse.client_id == client_id)
    ).all():
        session.delete(row)
    session.flush()
    for cid, level in sorted(access.items()):
        session.add(McpOAuthGrantCourse(user_id=user_id, client_id=client_id, course_id=cid, access=level))
    session.commit()


def grant_access(session: Session, user_id: int, client_id: str) -> Dict[int, str]:
    return {
        g.course_id: g.access
        for g in session.exec(
            select(McpOAuthGrantCourse)
            .where(McpOAuthGrantCourse.user_id == user_id)
            .where(McpOAuthGrantCourse.client_id == client_id)
        ).all()
    }


def revoke_grant(session: Session, user_id: int, client_id: str):
    """Fully cut off client access: token pairs + allowlist."""
    for row in session.exec(
        select(McpOAuthToken)
        .where(McpOAuthToken.user_id == user_id)
        .where(McpOAuthToken.client_id == client_id)
    ).all():
        session.delete(row)
    for row in session.exec(
        select(McpOAuthGrantCourse)
        .where(McpOAuthGrantCourse.user_id == user_id)
        .where(McpOAuthGrantCourse.client_id == client_id)
    ).all():
        session.delete(row)
    session.commit()


def grants_for_user(session: Session, user_id: int) -> List[dict]:
    """All connected clients of the user (for the settings UI). Only clients with
    a token pair — paused clients (no courses) thus stay visible."""
    clients: dict[str, Optional[datetime]] = {}
    for t in session.exec(
        select(McpOAuthToken).where(McpOAuthToken.user_id == user_id)
    ).all():
        last = clients.get(t.client_id)
        if t.last_used_at and (last is None or t.last_used_at > last):
            last = t.last_used_at
        clients[t.client_id] = last

    out = []
    for client_id, last in sorted(clients.items()):
        crow = get_client_row(session, client_id)
        out.append({
            "client_id": client_id,
            "name": (crow.client_name if crow and crow.client_name else client_id),
            "access": grant_access(session, user_id, client_id),
            "last_used_at": utc_iso(last),
        })
    return out
