"""
MCP OAuth: authorization code flow with PKCE for MCP clients (ChatGPT & co.).

Three building blocks:
1. AICampusAuthProvider — mcp SDK OAuth provider (clients via DCR, codes,
   token pairs); PAT tokens (`aic_…`) remain usable in parallel via the
   bearer header (dispatch in load_access_token/_auth).
2. consent_router — consent page in the browser (GET/POST /mcp/oauth/authorize,
   POST /mcp/oauth/deny). Must be included in main.py BEFORE app.mount("/mcp")
   (Starlette route order).
3. router — /api/mcp-oauth/… (user settings: show/edit/disconnect grants)
"""

import json
import logging
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlmodel import Session, select

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from services import ai_token, i18n
from services.i18n import tr
from config import BASE_DIR
from database.base import engine, get_session
from database.models import Course, McpOAuthClient, McpOAuthToken, User, UserCourse
from services import media_service
from services import mcp_oauth_service
from services import mcp_token_service
from services.auth_service import decode_access_token, get_current_user

logger = logging.getLogger(__name__)

# ─── Templates (own instance: main.py imports this file — no circular import) ─

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
i18n.install_jinja(templates.env)


def _asset(path: str) -> str:
    return f"/static/{path.lstrip('/')}"


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = proto if proto in ("http", "https") else request.url.scheme
    return f"{scheme}://{request.url.netloc}/"


templates.env.globals["asset"] = _asset
templates.env.globals["public_base_url"] = _base_url
templates.env.globals["push_config"] = {"enabled": False, "public_key": ""}


# ─── SDK-Provider ─────────────────────────────────────────────────

class AICampusAuthCode(AuthorizationCode):
    """SDK AuthorizationCode + the consent decision (course scope).

    The SDK passes the object from load_authorization_code unchanged to
    exchange_authorization_code — the extra fields arrive that way (explicitly
    allowed by the SDK).
    """

    course_access: dict[int, str] = {}  # {course_id: 'read'|'write'}


def _client_from_row(row: McpOAuthClient) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=row.client_id,
        client_name=row.client_name,
        redirect_uris=json.loads(row.redirect_uris) or None,
        token_endpoint_auth_method=row.token_endpoint_auth_method,
        grant_types=json.loads(row.grant_types),
        client_secret=row.client_secret,
    )


class AICampusAuthProvider(OAuthAuthorizationServerProvider):
    """Maps the SDK OAuth calls to the McpOAuth* tables.

    Access limits (courses/role/write) are controlled by the consent decision and
    live course membership — the tokens themselves are pure credentials.
    """

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        with Session(engine) as session:
            row = mcp_oauth_service.get_client_row(session, client_id)
            return _client_from_row(row) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """DCR (RFC 7591): client registers itself on the first attempt."""
        with Session(engine) as session:
            mcp_oauth_service.store_client(
                session,
                client_id=client_info.client_id,
                client_name=client_info.client_name,
                redirect_uris=[str(u) for u in (client_info.redirect_uris or [])],
                auth_method=client_info.token_endpoint_auth_method or "none",
                grant_types=list(client_info.grant_types or []),
                client_secret=client_info.client_secret,
            )
            mcp_oauth_service.touch_client(session, client_info.client_id)
        logger.info("[MCP-OAuth] Client '%s' registered (%s).",
                    client_info.client_name or "?", client_info.client_id)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Creates the (not yet consented) code and sends the user
        to the consent page (relative path — browser resolves against origin)."""
        with Session(engine) as session:
            code_raw, _ = mcp_oauth_service.create_code(
                session,
                client_id=client.client_id,
                code_challenge=params.code_challenge,
                redirect_uri=str(params.redirect_uri),
                redirect_uri_explicit=params.redirect_uri_provided_explicitly,
                state=params.state,
            )
        return f"/mcp/oauth/authorize?session={code_raw}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, code_str: str):
        with Session(engine) as session:
            row = mcp_oauth_service.get_code_by_raw(session, code_str)
            replay = bool(
                row and row.used_at
                and (datetime.now() - row.used_at) <= mcp_oauth_service.CODE_REPLAY_GRACE
            )
            if (
                not row or row.user_id is None or row.expires_at < datetime.now()
                or row.client_id != client.client_id
                or (row.used_at and not replay)
            ):
                # Diagnosis (ChatGPT 400s at the token endpoint): replay too old,
                # foreign client or unknown/expired code?
                logger.info(
                    "[MCP-OAuth] Code exchange rejected: client=%s, present=%s, "
                    "client_match=%s, consumed=%s, replay_window=%s, consented=%s, expired=%s",
                    client.client_id, bool(row),
                    bool(row and row.client_id == client.client_id),
                    bool(row and row.used_at), replay,
                    bool(row and row.user_id is not None),
                    bool(row and row.expires_at < datetime.now()),
                )
                return None  # expired / consumed / not consented = does not exist
            if replay:
                # ChatGPT doubles the callback — replay within the tolerance window is
                # idempotent (otherwise the 400 breaks the connector).
                logger.info("[MCP-OAuth] Code replay accepted within tolerance window (client=%s).",
                            client.client_id)
            return AICampusAuthCode(
                code=code_str,
                scopes=[],
                expires_at=row.expires_at.timestamp(),
                client_id=row.client_id,
                code_challenge=row.code_challenge,
                redirect_uri=row.redirect_uri,
                redirect_uri_provided_explicitly=row.redirect_uri_explicit,
                resource=None,
                subject=str(row.user_id),
                course_access=mcp_oauth_service.code_access(row),
            )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, code: AICampusAuthCode) -> OAuthToken:
        with Session(engine) as session:
            row = mcp_oauth_service.get_code_by_raw(session, code.code)
            replay = bool(
                row and row.used_at
                and (datetime.now() - row.used_at) <= mcp_oauth_service.CODE_REPLAY_GRACE
            )
            if (
                not row or row.user_id is None or row.expires_at < datetime.now()
                or row.client_id != client.client_id
                or (row.used_at and not replay)
            ):
                raise TokenError(
                    error="invalid_grant",
                    error_description=tr("The authorization code is invalid or expired."),
                )
            user_id = row.user_id
            # Replay: old pair lives on (delete_existing=False), so that it does not
            # matter which of the two responses the client stores.
            _, access_raw, refresh_raw = mcp_oauth_service.issue_token_pair(
                session, row.client_id, user_id,
                delete_existing=not replay,
            )
            mcp_oauth_service.set_grant_access(session, user_id, row.client_id, code.course_access)
            mcp_oauth_service.consume_code(session, row)
        logger.info("[MCP-OAuth] Tokens issued for client %s / user %s.",
                    client.client_id, user_id)
        return OAuthToken(
            access_token=access_raw,
            refresh_token=refresh_raw,
            expires_in=int(mcp_oauth_service.ACCESS_TTL.total_seconds()),
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> Optional[RefreshToken]:
        with Session(engine) as session:
            row = mcp_oauth_service.lookup_refresh(session, refresh_token)
            if not row or row.client_id != client.client_id:
                logger.info(
                    "[MCP-OAuth] Refresh rejected: client=%s, found=%s, client_match=%s",
                    client.client_id, bool(row),
                    bool(row and row.client_id == client.client_id),
                )
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=row.client_id,
                scopes=[],
                expires_at=int(row.refresh_expires_at.timestamp()),
                resource=None,
                subject=str(row.user_id),
            )

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, rt: RefreshToken, scopes: list) -> OAuthToken:
        with Session(engine) as session:
            row = mcp_oauth_service.lookup_refresh(session, rt.token)
            if not row or row.client_id != client.client_id:
                raise TokenError(
                    error="invalid_grant",
                    error_description=tr("The refresh token is invalid or expired."),
                )
            refresh_raw, _ = mcp_oauth_service.rotate_refresh(session, row)
            access_raw = mcp_oauth_service.rotate_access(session, row)
        return OAuthToken(
            access_token=access_raw,
            refresh_token=refresh_raw,
            expires_in=int(mcp_oauth_service.ACCESS_TTL.total_seconds()),
        )

    async def load_access_token(self, token_str: str) -> Optional[AccessToken]:
        """Bearer middleware verification: `aic_…` = PAT, otherwise OAuth."""
        with Session(engine) as session:
            if token_str.startswith("aic_"):
                t = mcp_token_service.verify_token(session, token_str)
                if not t:
                    return None
                return AccessToken(
                    token=token_str,
                    client_id="pat",
                    scopes=[],
                    expires_at=int(t.expires_at.timestamp()) if t.expires_at else None,
                    resource=None,
                    subject=str(t.user_id),
                )
            if token_str.startswith(ai_token.PREFIX):  # AICampus AI chat (internal)
                ai = ai_token.verify_token(session, token_str, {})  # sender: checked per tool call (_auth)
                return ai and AccessToken(token=token_str, client_id="ai", scopes=[],
                                          subject=str(ai.user_id))
            row = mcp_oauth_service.lookup_access(session, token_str)
            if not row:
                return None
            return AccessToken(
                token=token_str,
                client_id=row.client_id,
                scopes=[],
                expires_at=int(row.access_expires_at.timestamp()),
                resource=None,
                subject=str(row.user_id),
            )

    async def revoke_token(self, token) -> None:
        """Fully disconnect the client's access (access or refresh token)."""
        with Session(engine) as session:
            row = mcp_oauth_service.lookup_any(session, token.token)
            if row:
                mcp_oauth_service.revoke_grant(session, row.user_id, row.client_id)
                logger.info("[MCP-OAuth] Token of client %s / user %s revoked.",
                            row.client_id, row.user_id)


# ─── Consent-Routen (Browser) ─────────────────────────────────────

consent_router = APIRouter()


def _user_from_cookie(request: Request, session: Session) -> Optional[User]:
    payload = decode_access_token(request.cookies.get("access_token") or "")
    if not payload or not isinstance(payload.get("sub"), int):
        return None
    return session.get(User, payload["sub"])


def _login_redirect(code_raw: str) -> RedirectResponse:
    return RedirectResponse(
        f"/login?next={quote('/mcp/oauth/authorize?session=' + code_raw, safe='')}",
        status_code=302,
    )


def _consent_context(
    request: Request,
    user: Optional[User],
    session: Session,
    client_name: Optional[str],
    code_raw: str,
    error: Optional[str],
) -> dict:
    """Template context (format like the pages in main.py)."""
    is_admin = user is not None and user.role.value == "ADMIN"
    courses = []
    if user is not None:
        for m in session.exec(
            select(UserCourse)
            .where(UserCourse.user_id == user.id)  # type: ignore[arg-type]
            .order_by(UserCourse.course_id)  # type: ignore[arg-type]
        ).all():
            course = session.get(Course, m.course_id)
            if not course:
                continue
            role = "PROF" if is_admin else m.role_in_course.value
            courses.append({
                "id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "role_in_course": role,
            })
    return {
        "request": request,
        "page_title": tr("Confirm MCP access"),
        "current_user": (
            {
                "id": user.id,
                "username": user.username,
                "name": user.name,
                "role": "Admin" if is_admin else "User",
                "avatar": media_service.avatar_url(user.avatar),
            }
            if user
            else None
        ),
        "courses": courses,
        "selected_course_id": None,
        "is_admin": is_admin,
        "client_name": client_name,
        "code": code_raw,
        "error": error,
    }


@consent_router.get("/mcp/oauth/authorize")
async def consent_page(request: Request, session: str = ""):
    """Consent page: which client, which courses, write yes/no."""
    with Session(engine) as db:
        row = mcp_oauth_service.get_code_by_raw(db, session)
        if not row:
            return templates.TemplateResponse(
                "mcp_oauth_consent.html",
                _consent_context(request, None, db, None, session,
                                 tr("The link is invalid or expired. Please connect with the tool again.")),
            )
        user = _user_from_cookie(request, db)
        if not user:
            return _login_redirect(session)
        client_row = mcp_oauth_service.get_client_row(db, row.client_id)
        client_name = client_row.client_name if client_row else None
        if row.user_id is not None and row.user_id != user.id:
            return templates.TemplateResponse(
                "mcp_oauth_consent.html",
                _consent_context(request, user, db, client_name, session,
                                 tr("This link has been confirmed by another user.")),
            )
        return templates.TemplateResponse(
            "mcp_oauth_consent.html",
            _consent_context(request, user, db, client_name, session, None),
        )


@consent_router.post("/mcp/oauth/authorize")
async def consent_submit(
    request: Request,
    session: str = Form(...),
):
    """Confirm consent → code back to the client (302 with code+state)."""
    with Session(engine) as db:
        row = mcp_oauth_service.get_code_by_raw(db, session)
        user = _user_from_cookie(request, db)
        if not row or not user or (row.user_id is not None and row.user_id != user.id):
            return _login_redirect(session) if not user else _consent_error(request, session, tr("Invalid or expired link."))

        form = await request.form()
        requested = {
            int(k[len("access_"):]): str(v)
            for k, v in form.items()
            if k.startswith("access_") and k[len("access_"):].isdigit()
        }
        try:
            access = mcp_token_service.validate_access(db, user, requested)
        except ValueError as e:
            return _consent_error(request, session, str(e))
        if not access:
            return _consent_error(request, session, tr("Please share at least one course."))

        mcp_oauth_service.confirm_code(db, row, user.id, access)  # type: ignore[arg-type]
        logger.info("[MCP-OAuth] User '%s' approved %s (access: %s).",
                    user.username, row.client_id, access)
        # Build URL before the session ends (ORM object is detached afterwards).
        redirect_url = construct_redirect_uri(row.redirect_uri, code=session, state=row.state)
    return RedirectResponse(redirect_url, status_code=302)


@consent_router.post("/mcp/oauth/deny")
async def consent_deny(request: Request, session: str = Form(...)):
    """Deny consent → 302 with error=access_denied (state is passed along)."""
    with Session(engine) as db:
        row = mcp_oauth_service.get_code_by_raw(db, session)
        if not row:
            return _consent_error(request, session, tr("Invalid or expired link."))
        user = _user_from_cookie(request, db)
        if user and row.user_id is None:
            mcp_oauth_service.consume_code(db, row)  # Make the code unusable
        redirect_url = construct_redirect_uri(row.redirect_uri, error="access_denied", state=row.state)
    return RedirectResponse(redirect_url, status_code=302)


def _consent_error(request: Request, code_raw: str, message: str):
    """Error page (e.g. for confirmation POSTs without a valid code)."""
    with Session(engine) as db:
        user = _user_from_cookie(request, db)
        if not user:
            return _login_redirect(code_raw)
        row = mcp_oauth_service.get_code_by_raw(db, code_raw)
        client_row = mcp_oauth_service.get_client_row(db, row.client_id) if row else None
        ctx = _consent_context(
            request, user, db,
            client_row.client_name if client_row else None,
            code_raw, message,
        )
    return templates.TemplateResponse("mcp_oauth_consent.html", ctx)


# ─── Settings-API (Grants verwalten) ──────────────────────────────

router = APIRouter(prefix="/api/mcp-oauth", tags=["MCP"])


class GrantUpdate(BaseModel):
    access: dict[int, str]  # {course_id: 'none'|'read'|'write'} — replaces all; empty = paused


@router.get("/")
async def list_grants(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """All MCP OAuth clients of the user (per client: access per course)."""
    return {"grants": mcp_oauth_service.grants_for_user(session, user.id)}  # type: ignore[arg-type]


@router.put("/{client_id}")
async def update_grant(
    client_id: str,
    data: GrantUpdate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Change a client's access per course (UI autosave, replaces all)."""
    if not session.exec(
        select(McpOAuthToken)
        .where(McpOAuthToken.user_id == user.id)
        .where(McpOAuthToken.client_id == client_id)
    ).first():
        raise HTTPException(404, tr("No connection to this client exists."))
    try:
        access = mcp_token_service.validate_access(session, user, data.access)
    except ValueError as e:
        raise HTTPException(400, str(e))
    mcp_oauth_service.set_grant_access(session, user.id, client_id, access)  # type: ignore[arg-type]
    logger.info("[MCP-OAuth] User '%s' updated grant %s (access: %s).",
                user.username, client_id, access)
    return {"message": tr("Access has been updated.")}


@router.delete("/{client_id}")
async def revoke_grant(
    client_id: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Fully disconnect client (tokens + allowlist)."""
    token = session.exec(
        select(McpOAuthToken)
        .where(McpOAuthToken.user_id == user.id)
        .where(McpOAuthToken.client_id == client_id)
    ).first()
    if not token:
        raise HTTPException(404, tr("No connection to this client exists."))
    mcp_oauth_service.revoke_grant(session, user.id, client_id)  # type: ignore[arg-type]
    logger.info("[MCP-OAuth] User '%s' disconnected client %s.", user.username, client_id)
    return {"message": tr("The client has been disconnected.")}
