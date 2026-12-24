"""
Internal credentials of the AI assistant (one container per user).

The container gets ONE token for both the MCP server and the LLM proxy.
It is stateless (HMAC over user ID + expiry, no DB row) and deliberately NOT
a session JWT: it opens nothing except /mcp and /api/ai/llm.
Course access is derived live from the user's roles on every call.
Plan: docs/LLM-plans/ai-chat-opencode.md
"""

import base64
import hashlib
import hmac
import ipaddress
import time
from dataclasses import dataclass
from typing import Optional

from sqlmodel import Session, select

from config import AI_CHAT_USERS, AI_TOKEN_NETWORKS, SECRET_KEY
from database.models import Course, GlobalUserRole, User
from services import mcp_token_service

PREFIX = "aiw_"
TTL = 48 * 3600  # the server in the container gets a new token daily


@dataclass(frozen=True)
class AiToken:
    """Counterpart of McpToken/McpOAuthToken for api/mcp_server._auth."""
    user_id: int
    name: str = "AICampus AI"


def ai_allowed(user: Optional[User]) -> bool:
    """Who may use the AI chat? (config AI_CHAT_USERS)"""
    return bool(user and user.deleted_at is None
                and AI_CHAT_USERS & {"all", user.role.value.lower(), user.username.lower()})


def _from_engine(headers) -> bool:
    """Request from a container on an engine? nginx sets X-Real-IP; without it, the call is in-process/local."""
    value = headers.get("x-real-ip")
    if not value:
        return True
    ip = ipaddress.ip_address(value)
    return ip.is_private or any(ip in net for net in AI_TOKEN_NETWORKS)


def _sign(purpose: str, value: str) -> str:
    mac = hmac.new(SECRET_KEY.encode(), f"{purpose}|{value}".encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(mac.digest()).decode().rstrip("=")


def create_token(user_id: int) -> str:
    raw = f"{user_id}.{int(time.time()) + TTL}"
    return f"{PREFIX}{raw}.{_sign('ai-token', raw)}"


def server_password(user_id: int) -> str:
    """Password of the OpenCode server in the user's container (stable)."""
    return _sign("ai-server", str(user_id))


def verify_token(session: Session, token: Optional[str], headers) -> Optional[AiToken]:
    """Token → AiToken (signature, expiry, sender, user still allowed), else None."""
    if not token or not token.startswith(PREFIX) or not _from_engine(headers):
        return None
    raw, _, sig = token[len(PREFIX):].rpartition(".")
    if not hmac.compare_digest(sig.encode(), _sign("ai-token", raw).encode()):
        return None
    user_id, expires = (int(x) for x in raw.split("."))  # signed → well-formed
    if expires < time.time() or not ai_allowed(session.get(User, user_id)):
        return None
    return AiToken(user_id)


def course_access(session: Session, user_id: int) -> dict[int, str]:
    """{course_id: 'read'|'write'} from the current roles (admin: all courses)."""
    user = session.get(User, user_id)
    if user is None:
        return {}
    active = set(session.exec(select(Course.id).where(Course.deleted_at == None)).all())  # noqa: E711
    if user.role == GlobalUserRole.ADMIN:
        return {cid: "write" for cid in active}
    return {cid: "write" if w else "read"
            for cid, w in mcp_token_service.writable_courses(session, user).items()
            if cid in active}
