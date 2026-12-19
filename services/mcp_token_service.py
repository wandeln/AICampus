"""
MCP-Token: Erzeugung, Speicherung (nur SHA-256-Hash), Verifikation.

Ein Token pro User, mit Kurs-Allowlist (McpTokenCourse). Das Klartext-Token
(Format `aic_<64 hex>`) wird einmalig beim Anzeigen zurückgegeben und nie
persistiert — in der DB liegt nur der SHA-256-Hash (Lookup-Index), analog
GitHub-PATs. Hohe Entropie macht Brute-Force irrelevant, ein zusätzlicher
Salt wäre für den Hash-Lookup kontraproduktiv.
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
    """Erzeugt (klartext_token, sha256_hex). Klartext nur einmal zurückgeben!"""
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
    """Token-Hash → gültiges McpToken (existiert, nicht abgelaufen), sonst None.

    Nebeneffekt: last_used_at aktualisieren (max. 1×/Min, KISS-Guard).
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
    """Eigene Kurse → darf der User dort Schreibzugriff vergeben (Tutor/Prof/Admin)?"""
    admin = user.role == GlobalUserRole.ADMIN
    return {
        m.course_id: admin or m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
        for m in session.exec(select(UserCourse).where(UserCourse.user_id == user.id)).all()
    }


def validate_access(session: Session, user: User, access: dict[int, str]) -> dict[int, str]:
    """{course_id: 'none'|'read'|'write'} prüfen → {course_id: 'read'|'write'}.

    ValueError bei fremdem Kurs, unbekannter Stufe oder 'write' ohne Tutor/Prof-Rolle.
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
    """MCP-Zugriffe an die aktuellen Rollen anpassen (nach Rollen-/Mitgliedschafts-
    Änderungen aufrufen): 'write' ohne Tutor/Prof → 'read'; kein Mitglied mehr →
    Eintrag löschen. Committet.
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
