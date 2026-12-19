"""
Invite link (QR) for external guests without an account — key I in the presentation.

Guests receive the cookie ``aicampus_invite`` when opening /i/{token}; on every
request the token is checked against ``slide_invites`` (deleting/regenerating take
effect immediately). Guests may only read the one deck (read-only) and have the same rights
as students: deck hidden → no access; notes only if released for students.

See docs/LLM-plans/slide-invite-link-plan.md.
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
    """Create the link or a new token (old link immediately invalid)."""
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
    """Delete the link (invalidate)."""
    inv = session.get(SlideInvite, deck_id)
    if inv is not None:
        session.delete(inv)
        session.commit()


def by_token(session: Session, token: str) -> Optional[SlideInvite]:
    """Valid invite for the token (deck exists and is visible to students), else None."""
    if not token or len(token) > 64:
        return None
    inv = session.exec(select(SlideInvite).where(SlideInvite.token == token)).first()
    if inv is None:
        return None
    deck = session.get(CourseMaterial, inv.deck_id)
    if (deck is None or deck.deleted_at is not None or deck.material_type != MaterialType.SLIDES
            or not deck.is_visible):   # guests must never get more than students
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
    """Valid invite from the cookie — only for this course (and this deck, if given)."""
    inv = by_token(session, cookies.get(COOKIE, ""))
    if inv is None:
        return None
    deck = session.get(CourseMaterial, inv.deck_id)
    if deck.course_id != course_id or (deck_id is not None and inv.deck_id != deck_id):
        return None
    return inv


def guest_for(request: Request, session: Session, user: Optional[User],
              course_id: int, deck_id: Optional[int] = None) -> Optional[SlideInvite]:
    """None → normal access (logged-in course member/admin takes precedence).
    Otherwise the guest's invite; with neither, 401/403."""
    if is_member(session, user, course_id) or enrollment_service.is_preview(session, user, course_id):
        return None   # course preview (discover courses): permissions checked by enrollment_service.read_access
    inv = invite_from_cookie(session, request.cookies, course_id, deck_id)
    if inv is None:
        if user is None:
            raise HTTPException(401, tr("Not authenticated. Please log in."))
        raise HTTPException(403, tr("You are not a member of this course."))
    return inv


def deck_uses_media(session: Session, inv: SlideInvite, filename: str) -> bool:
    """Guests may only load media that appear in the deck content."""
    deck = session.get(CourseMaterial, inv.deck_id)
    return bool(deck and filename in (deck.content or ""))
