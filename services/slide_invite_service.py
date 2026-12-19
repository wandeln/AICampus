"""
Einladungslink (QR) für Externe ohne Account — Taste I in der Präsentation.

Gäste bekommen beim Öffnen von /i/{token} das Cookie ``aicampus_invite``; bei jedem
Request wird das Token gegen ``slide_invites`` geprüft (Löschen/Regenerieren wirken
sofort). Gäste dürfen nur das eine Deck lesen (read-only) und haben dieselben Rechte
wie Studierende: Deck versteckt → kein Zugriff; Notizen nur, wenn für Studis freigegeben.

Siehe docs/LLM-plans/slide-invite-link-plan.md.
"""

import secrets
from datetime import datetime
from typing import Optional

from fastapi import HTTPException, Request
from sqlmodel import Session, select

from services import enrollment_service
from services.i18n import tr
from database.models import (
    CourseMaterial, GlobalUserRole, MaterialType, SlideInvite, User, UserCourse,
)

COOKIE = "aicampus_invite"
COOKIE_MAX_AGE = 30 * 86400


def _new_token() -> str:
    return secrets.token_urlsafe(16)


def get(session: Session, deck_id: int) -> Optional[SlideInvite]:
    return session.get(SlideInvite, deck_id)


def create_or_regenerate(session: Session, deck_id: int, user_id: int) -> SlideInvite:
    """Link anlegen bzw. neues Token (alter Link sofort ungültig)."""
    inv = session.get(SlideInvite, deck_id)
    if inv is None:
        inv = SlideInvite(deck_id=deck_id, token=_new_token(), updated_by=user_id)
    else:
        inv.token, inv.updated_at, inv.updated_by = _new_token(), datetime.now(), user_id
    session.add(inv)
    session.commit()
    session.refresh(inv)
    return inv


def delete(session: Session, deck_id: int) -> None:
    """Link löschen (ungültig)."""
    inv = session.get(SlideInvite, deck_id)
    if inv is not None:
        session.delete(inv)
        session.commit()


def by_token(session: Session, token: str) -> Optional[SlideInvite]:
    """Gültige Einladung zum Token (Deck vorhanden und für Studis sichtbar), sonst None."""
    if not token or len(token) > 64:
        return None
    inv = session.exec(select(SlideInvite).where(SlideInvite.token == token)).first()
    if inv is None:
        return None
    deck = session.get(CourseMaterial, inv.deck_id)
    if (deck is None or deck.deleted_at is not None or deck.material_type != MaterialType.SLIDES
            or not deck.is_visible):   # Gäste dürfen nie mehr als Studierende
        return None
    return inv


def is_member(session: Session, user: Optional[User], course_id: int) -> bool:
    if user is None:
        return False
    if user.role == GlobalUserRole.ADMIN:
        return True
    return session.exec(select(UserCourse).where(
        UserCourse.user_id == user.id, UserCourse.course_id == course_id)).first() is not None


def invite_from_cookie(session: Session, cookies, course_id: int, deck_id: Optional[int] = None) -> Optional[SlideInvite]:
    """Gültige Einladung aus dem Cookie — nur für diesen Kurs (und dieses Deck, falls angegeben)."""
    inv = by_token(session, cookies.get(COOKIE, ""))
    if inv is None:
        return None
    deck = session.get(CourseMaterial, inv.deck_id)
    if deck.course_id != course_id or (deck_id is not None and inv.deck_id != deck_id):
        return None
    return inv


def guest_for(request: Request, session: Session, user: Optional[User],
              course_id: int, deck_id: Optional[int] = None) -> Optional[SlideInvite]:
    """None → normaler Zugriff (eingeloggtes Kursmitglied/Admin hat Vorrang).
    Sonst die Einladung des Gasts; ohne beides 401/403."""
    if is_member(session, user, course_id) or enrollment_service.is_preview(session, user, course_id):
        return None   # Kurs-Vorschau (Kurs entdecken): Rechte prüft enrollment_service.read_access
    inv = invite_from_cookie(session, request.cookies, course_id, deck_id)
    if inv is None:
        if user is None:
            raise HTTPException(401, tr("Not authenticated. Please log in."))
        raise HTTPException(403, tr("You are not a member of this course."))
    return inv


def deck_uses_media(session: Session, inv: SlideInvite, filename: str) -> bool:
    """Gäste dürfen nur Medien laden, die im Deck-Inhalt vorkommen."""
    deck = session.get(CourseMaterial, inv.deck_id)
    return bool(deck and filename in (deck.content or ""))
