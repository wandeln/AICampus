"""
MCP token: generation, storage (SHA-256 hash only), verification.

One token per user, with course allowlist (McpTokenCourse). The plaintext token
(format `aic_<64 hex>`) is returned once on display and never
persisted — the DB only holds the SHA-256 hash (lookup index), analogous to
GitHub PATs. High entropy makes brute force irrelevant; an additional
salt would be counterproductive for the hash lookup.
"""

import hashlib
import secrets
from datetime import datetime
from typing import Optional, Tuple

from sqlmodel import Session, select

from services.i18n import tr

from database.models import (
    CourseRole,
    GlobalUserRole,
    McpOAuthGrantCourse,
    McpToken,
    McpTokenCourse,
    User,
    UserCourse,
)

ACCESS_LEVELS = ("none", "read", "write")


def generate_token() -> Tuple[str, str]:
    """Generates (plaintext_token, sha256_hex). Return plaintext only once!"""
    raw = "aic_" + secrets.token_hex(32)
    return raw, hashlib.sha256(raw.encode()).hexdigest()


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def parse_bearer(authorization: Optional[str]) -> Optional[str]:
    """'Bearer aic_...' → Token, sonst None."""
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    raw = parts[1].strip()
    return raw if raw.startswith("aic_") else None


def verify_token(session: Session, raw: str) -> Optional[McpToken]:
    """Token hash → valid McpToken (exists, not expired), else None.

    Side effect: update last_used_at (max. 1×/min, KISS guard).
    """
    token = session.exec(
        select(McpToken).where(McpToken.token_hash == hash_token(raw))
    ).first()
    if not token or not token.user_id:
        return None
    if token.expires_at and token.expires_at < datetime.now():
        return None
    if token.last_used_at is None or (datetime.now() - token.last_used_at).total_seconds() > 60:
        token.last_used_at = datetime.now()
        session.add(token)
        session.commit()
    return token


# ─── Zugriff pro Kurs (PAT + OAuth gemeinsam) ─────────────────────

def writable_courses(session: Session, user: User) -> dict[int, bool]:
    """Own courses → may the user grant write access there (tutor/prof/admin)?"""
    admin = user.role == GlobalUserRole.ADMIN
    return {
        m.course_id: admin or m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
        for m in session.exec(select(UserCourse).where(UserCourse.user_id == user.id)).all()
    }


def validate_access(session: Session, user: User, access: dict[int, str]) -> dict[int, str]:
    """Check {course_id: 'none'|'read'|'write'} → {course_id: 'read'|'write'}.

    ValueError for a foreign course, unknown level or 'write' without tutor/prof role.
    """
    mine = writable_courses(session, user)
    out: dict[int, str] = {}
    for cid, level in access.items():
        if level not in ACCESS_LEVELS:
            raise ValueError(tr("Unknown access level '{level}'.", level=level))
        if level == "none":
            continue
        if cid not in mine:
            raise ValueError(tr("All courses must be your own courses."))
        if level == "write" and not mine[cid]:
            raise ValueError(tr("Write access is only available in courses where you are a tutor or lecturer."))
        out[cid] = level
    return out


def sync_user_access(session: Session, user_id: int) -> None:
    """Adjust MCP access to the current roles (call after role/membership
    changes): 'write' without tutor/prof → 'read'; no longer a member →
    delete entry. Commits.
    """
    user = session.get(User, user_id)
    if not user:
        return
    mine = writable_courses(session, user)
    admin = user.role == GlobalUserRole.ADMIN
    rows = list(session.exec(
        select(McpTokenCourse).join(McpToken).where(McpToken.user_id == user_id)
    ).all()) + list(session.exec(
        select(McpOAuthGrantCourse).where(McpOAuthGrantCourse.user_id == user_id)
    ).all())
    for row in rows:
        if row.course_id not in mine and not admin:
            session.delete(row)
        elif row.access == "write" and not (admin or mine.get(row.course_id)):
            row.access = "read"
            session.add(row)
    session.commit()
