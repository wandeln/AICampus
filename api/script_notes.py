"""
Private Skript-Notizen: jede:r kann im Skript Text markieren (gelb) und/oder
Notizen schreiben — sichtbar ausschließlich für den/die Ersteller:in (auch
nicht für Staff/Admins).

Verortung im Text wie bei den Skript-Fragen (quote + quote_ctx/quote_off).
Leerer content = reine Markierung; leere quote = Notiz ohne Markierung.

Notizen zu Folien (Präsentation) tragen deck_id + Folie; GET mit ?deck_id=
liefert nur diese, ohne nur die Skript-Notizen.

Endpoints (alle strikt owner-only):
- GET    /courses/{course_id}/script-notes
- POST   /courses/{course_id}/script-notes
- PATCH  /script-notes/{note_id}
- DELETE /script-notes/{note_id}
"""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Field, Session, SQLModel, select

from database.base import get_session
from database.models import CourseRole, ScriptNote, ScriptSection, User
from services.auth_service import get_current_user, require_course_access
from services.i18n import tr
from services.timeutil import utc_iso
from api.script_questions import _is_staff, check_deck

router = APIRouter(prefix="/api", tags=["Skript-Notizen"])

_ALL_COURSE_ROLES = (CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)


class ScriptNoteCreate(SQLModel):
    section_id: Optional[int] = None
    content: str = Field(default="", max_length=8000)
    quote: str = Field(default="", max_length=1000)
    quote_ctx: Optional[str] = Field(default=None, max_length=2000)
    quote_off: int = Field(default=0, ge=0)
    pos: int = Field(default=0, ge=0)
    # Notiz zu Folien (Präsentation) statt zum Skript
    deck_id: Optional[int] = None
    slide_uid: Optional[str] = Field(default=None, max_length=64)
    slide_h: int = Field(default=0, ge=0)
    slide_v: int = Field(default=0, ge=0)


class ScriptNoteUpdate(SQLModel):
    content: str = Field(default="", max_length=8000)


def _note_payload(n: ScriptNote, section_title: Optional[str]) -> dict:
    return {
        "id": n.id,
        "section_id": n.section_id,
        "section_title": section_title,
        "content": n.content,
        "quote": n.quote,
        "quote_ctx": n.quote_ctx,
        "quote_off": n.quote_off,
        "pos": n.pos,
        "deck_id": n.deck_id,
        "slide_uid": n.slide_uid,
        "slide_h": n.slide_h,
        "slide_v": n.slide_v,
        "created_at": utc_iso(n.created_at),
        "updated_at": utc_iso(n.updated_at),
    }


def _own_note(session: Session, note_id: int, user: User) -> ScriptNote:
    n = session.get(ScriptNote, note_id)
    if not n or n.user_id != user.id:
        raise HTTPException(404, tr("Note not found."))
    return n


@router.get("/courses/{course_id}/script-notes")
async def list_script_notes(
    course_id: int,
    deck_id: Optional[int] = None,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Eigene Notizen im Kurs (neueste zuerst; Sortierung nach Textposition macht das Frontend).

    Ohne ``deck_id``: Skript-Notizen; mit: Notizen zu diesem Slide-Deck.
    """
    viewer, _ = viewer_and_course
    if deck_id is not None:
        check_deck(session, viewer, course_id, deck_id)
    notes = session.exec(
        select(ScriptNote)
        .where(ScriptNote.course_id == course_id)
        .where(ScriptNote.user_id == viewer.id)
        .where(ScriptNote.deck_id == deck_id if deck_id is not None else ScriptNote.deck_id.is_(None))  # type: ignore[union-attr]
        .order_by(ScriptNote.created_at.desc())  # type: ignore[attr-defined]
    ).all()
    sections = {
        s.id: s for s in session.exec(
            select(ScriptSection).where(ScriptSection.course_id == course_id)
        ).all()
    }
    staff = _is_staff(session, viewer, course_id)
    out = []
    for n in notes:
        sec = sections.get(n.section_id) if n.section_id is not None else None
        # Kapitel inzwischen versteckt: für Studierende ausblenden (bleibt gespeichert)
        if sec is not None and not sec.is_visible and not staff:
            continue
        out.append(_note_payload(n, sec.title if sec else None))
    return out


@router.post("/courses/{course_id}/script-notes", status_code=201)
async def create_script_note(
    course_id: int,
    data: ScriptNoteCreate,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Neue private Notiz (Text und/oder Markierung)."""
    viewer, _ = viewer_and_course
    content = (data.content or "").strip()
    quote = (data.quote or "").strip()[:1000]
    if not content and not quote:
        raise HTTPException(400, tr("Note is empty — write some text or highlight a passage in the lecture notes."))

    # Kontext nur übernehmen, wenn die Quote exakt darin enthalten ist
    quote_ctx: Optional[str] = None
    quote_off = 0
    if data.quote_ctx and quote:
        ctx = data.quote_ctx[:2000]
        off = max(0, min(int(data.quote_off or 0), len(ctx)))
        if ctx[off:off + len(quote)] == quote:
            quote_ctx, quote_off = ctx, off

    section = None
    deck = check_deck(session, viewer, course_id, data.deck_id) if data.deck_id is not None else None
    if deck is None and data.section_id is not None:
        section = session.get(ScriptSection, data.section_id)
        if not section or section.course_id != course_id:
            raise HTTPException(404, tr("Chapter not found."))
        if not section.is_visible and not _is_staff(session, viewer, course_id):
            raise HTTPException(404, tr("Chapter not found or not released yet."))

    n = ScriptNote(
        course_id=course_id,
        section_id=section.id if section else None,
        user_id=viewer.id,  # type: ignore[arg-type]
        content=content,
        quote=quote,
        quote_ctx=quote_ctx,
        quote_off=quote_off,
        pos=data.pos if quote else 0,
        deck_id=deck.id if deck else None,
        slide_uid=data.slide_uid if deck else None,
        slide_h=data.slide_h if deck else 0,
        slide_v=data.slide_v if deck else 0,
    )
    session.add(n)
    session.commit()
    session.refresh(n)
    return _note_payload(n, section.title if section else None)


@router.patch("/script-notes/{note_id}")
async def update_script_note(
    note_id: int,
    data: ScriptNoteUpdate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Notiz-Text ändern (nur eigene). Leerer Text ist erlaubt, solange eine Markierung existiert."""
    n = _own_note(session, note_id, user)
    content = (data.content or "").strip()
    if not content and not n.quote:
        raise HTTPException(400, tr("A note without a highlight must not be empty — delete it if necessary."))
    n.content = content
    n.updated_at = datetime.now()
    session.add(n)
    session.commit()
    return {"message": tr("Note saved.")}


@router.delete("/script-notes/{note_id}")
async def delete_script_note(
    note_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Eigene Notiz löschen."""
    n = _own_note(session, note_id, user)
    session.delete(n)
    session.commit()
    return {"message": tr("Note deleted.")}
