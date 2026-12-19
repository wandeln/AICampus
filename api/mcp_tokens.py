"""
Manage MCP tokens (user settings).

- GET    /api/mcp-tokens        → own tokens (incl. allowed courses)
- POST   /api/mcp-tokens        → create token (name + access per course)
- PUT    /api/mcp-tokens/{id}   → change name / access per course
- DELETE /api/mcp-tokens/{id}   → revoke token

Only the respective token owner can view/change their tokens.
The plaintext token is returned ONLY at creation.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from database.base import get_session
from database.models import McpToken, McpTokenCourse, User
from services.auth_service import get_current_user
from services import mcp_token_service
from services.i18n import tr
from services.timeutil import utc_iso

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp-tokens", tags=["MCP"])


# ─── Schemas ──────────────────────────────────────────────────────

class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    access: dict[int, str] = {}  # {course_id: 'none'|'read'|'write'} — empty = paused


class TokenUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    access: dict[int, str] | None = None  # replaces all course accesses


def _get_own_token(session: Session, user: User, token_id: int) -> McpToken:
    token = session.get(McpToken, token_id)
    if not token or token.user_id != user.id:
        raise HTTPException(404, tr("Token not found."))
    return token


def _validate(session: Session, user: User, access: dict[int, str]) -> dict[int, str]:
    try:
        return mcp_token_service.validate_access(session, user, access)
    except ValueError as e:
        raise HTTPException(400, str(e))


def _token_dict(token: McpToken) -> dict:
    return {
        "id": token.id,
        "name": token.name,
        "access": {tc.course_id: tc.access for tc in token.courses},
        "created_at": utc_iso(token.created_at),
        "last_used_at": utc_iso(token.last_used_at),
        "expires_at": utc_iso(token.expires_at),
    }


# ─── Endpoints ────────────────────────────────────────────────────

@router.get("/")
async def list_tokens(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Own MCP tokens (without plaintext — it can never be read again)."""
    tokens = session.exec(
        select(McpToken).where(McpToken.user_id == user.id).order_by(McpToken.created_at.desc())  # type: ignore[attr-defined]
    ).all()
    return {"tokens": [_token_dict(t) for t in tokens]}


@router.post("/")
async def create_token(
    data: TokenCreate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Create a new token. Returns the plaintext token ONCE."""
    access = _validate(session, user, data.access)

    raw, token_hash = mcp_token_service.generate_token()
    token = McpToken(
        user_id=user.id,  # type: ignore[arg-type]
        name=data.name.strip(),
        token_hash=token_hash,
    )
    session.add(token)
    session.flush()  # token.id needed
    for cid, level in access.items():
        session.add(McpTokenCourse(token_id=token.id, course_id=cid, access=level))  # type: ignore[arg-type]
    session.commit()
    session.refresh(token)

    logger.info("[MCP] User '%s' created token '%s' (access: %s).",
                user.username, token.name, access)
    return {
        "message": tr("Token '{name}' has been created.", name=token.name),
        "token": raw,
        "mcp_token": _token_dict(token),
    }


@router.put("/{token_id}")
async def update_token(
    token_id: int,
    data: TokenUpdate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Change name and/or course accesses of an own token (UI autosave)."""
    token = _get_own_token(session, user, token_id)

    if data.name is not None:
        token.name = data.name.strip()
    if data.access is not None:
        access = _validate(session, user, data.access)
        for tc in list(token.courses):
            session.delete(tc)
        # Clean up the collection: the deleted instances must not remain in it,
        # otherwise the save-update cascade crashes on session.add(token)
        # (InvalidRequestError) — see PUT /api/mcp-tokens/{id} 500 error.
        token.courses.clear()
        session.flush()
        for cid, level in access.items():
            session.add(McpTokenCourse(token_id=token.id, course_id=cid, access=level))  # type: ignore[arg-type]

    session.add(token)
    session.commit()
    session.refresh(token)
    return {"message": tr("Token has been updated."), "mcp_token": _token_dict(token)}


@router.delete("/{token_id}")
async def revoke_token(
    token_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Revoke own token (cascade the allowlist rows too)."""
    token = _get_own_token(session, user, token_id)
    name = token.name
    for tc in list(token.courses):
        session.delete(tc)
    session.delete(token)
    session.commit()
    logger.info("[MCP] User '%s' revoked token '%s'.", user.username, name)
    return {"message": tr("Token '{name}' has been revoked.", name=name)}
