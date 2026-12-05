"""
Skript-Fragen: alle Kurs-Mitglieder (Studierende/Tutoren/PROFs) stellen Fragen
zum Skript — die KI antwortet (asynchron im Hintergrund), zusätzlich dürfen
alle Kurs-Mitglieder menschliche Antworten geben, sodass pro Frage ein Dialog
entsteht.

Die KI-Antworten kommen immer asynchron: Die POST-Endpoints geben sofort
zurück, die Antwort erscheint per Polling im Fragen-Dialog (Erst-Antwort:
_llm_initial_answer). Auf jede menschliche Antwort folgt eine
Hintergrund-Prüfung, ob die KI von der Nachricht angesprochen wird
(Folgefrage auf ihre Antwort, Korrektur, …) — wenn ja, antwortet sie im
selben Thread (siehe _llm_followup_check).

Die Fragen werden persistiert (inkl. optionaler Text-Auswahl „quote“), damit
Tutoren/PROFs schwierige Stellen im Skript identifizieren und es verbessern
können. Der Status ist von Tutoren/PROFs auf „addressed“ umschaltbar.

Sichtbarkeit: Fragesteller und Antwortende werden mit Klarnamen, Rolle und
Avatar angezeigt — außer bei anonymen Fragen: dort wird Name/Rolle/Avatar
allen außer dem/der Fragesteller:in selbst ausgeblendet (auch vor Staff;
student_id bleibt in der DB gespeichert, siehe load_questions_payload).
Fragen zu versteckten Kapiteln können nur Tutoren/PROFs stellen; sie werden
Studierenden nicht angezeigt (siehe load_questions_payload).

Endpoints:
- GET    /courses/{course_id}/script-questions
- POST   /courses/{course_id}/script-questions   (alle Kurs-Mitglieder)
- POST   /script-questions/{question_id}/responses
- PATCH  /script-questions/{question_id}         (Status: Autor oder Staff;
                                                   Anonymität: nur Autor)
- DELETE /script-questions/{question_id}         (Autor oder Staff)
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Field, Session, SQLModel, select

from database.base import engine, get_session
from database.models import (
    Course,
    CourseMaterial,
    CourseRole,
    GlobalUserRole,
    MaterialType,
    ScriptQASeen,
    ScriptQuestion,
    ScriptQuestionResponse,
    ScriptSection,
    User,
    UserCourse,
)
from services import media_service, notifications
from services.auth_service import get_current_user, require_course_access
from services.llm_service import LLMService
from services.settings_resolver import get_effective_llm_config
from services.timeutil import utc_iso
from api.script import _check_member
from services.slides_service import _split_slides, _split_vertical

router = APIRouter(prefix="/api", tags=["Skript-Fragen"])
logger = logging.getLogger(__name__)
llm_service = LLMService()

# Forum ist für alle Kurs-Mitglieder (Student/Tutor/PROF) + Admins offen.
_ALL_COURSE_ROLES = (CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)

# Kapitel-Inhalt im LLM-Prompt begrenzen (Token-Budget)
_SECTION_CONTENT_LIMIT = 16000
# Eigene letzte Fragen als Kontext für das LLM
_HISTORY_LIMIT = 5
# Folgefrage-Kontext: max. vorherige Antworten + Zeichen-Budgets pro Nachricht
_FOLLOWUP_RESPONSE_LIMIT = 8
_FOLLOWUP_RESPONSE_CHARS = 1500
_FOLLOWUP_QUESTION_CHARS = 2000


class ScriptQuestionCreate(SQLModel):
    section_id: Optional[int] = None
    question: str = Field(min_length=1, max_length=2000)
    quote: str = Field(default="", max_length=1000)
    # Kontext um die Quote (eindeutige Ortung im Skript) + Startoffset
    # der Quote innerhalb des Kontexts; wird verworfen, wenn inkonsistent.
    quote_ctx: Optional[str] = Field(default=None, max_length=2000)
    quote_off: int = Field(default=0, ge=0)
    # Anonym stellen: Name/Rolle/Avatar ausgeblendet (außer für sich selbst)
    is_anonymous: bool = False
    # Frage zu Folien (Präsentation) statt zum Skript
    deck_id: Optional[int] = None
    slide_uid: Optional[str] = Field(default=None, max_length=64)
    slide_h: int = Field(default=0, ge=0)
    slide_v: int = Field(default=0, ge=0)


class ScriptQuestionUpdate(SQLModel):
    # Beide Felder optional — der PATCH wendet an, was gesetzt ist.
    status: Optional[str] = Field(default=None, min_length=1, max_length=20)
    is_anonymous: Optional[bool] = None


class ScriptQuestionResponseCreate(SQLModel):
    content: str = Field(min_length=1, max_length=8000)


# ─── Helpers ───────────────────────────────────────────────────────


def _role_in_course(session: Session, user: User, course_id: int) -> Optional[str]:
    """Rolle des Users im Kurs (als String) oder None bei keiner Membership."""
    uc = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if uc:
        return uc.role_in_course.value
    return "ADMIN" if user.role == GlobalUserRole.ADMIN else None


def _is_staff(session: Session, user: User, course_id: int) -> bool:
    """Admin (global) oder Tutor/PROF im Kurs."""
    if user.role == GlobalUserRole.ADMIN:
        return True
    return _role_in_course(session, user, course_id) in (
        CourseRole.PROF.value,
        CourseRole.TUTOR.value,
    )


def check_deck(session: Session, user: User, course_id: int, deck_id: int) -> CourseMaterial:
    """Slide-Deck des Kurses; für Studierende nur, wenn freigeschaltet (sonst 404)."""
    deck = session.get(CourseMaterial, deck_id)
    if (
        not deck or deck.course_id != course_id or deck.material_type != MaterialType.SLIDES
        or (not deck.is_visible and not _is_staff(session, user, course_id))
    ):
        raise HTTPException(404, "Slide-Deck nicht gefunden.")
    return deck


def _slide_context(deck: CourseMaterial, h: int, v: int) -> str:
    """LLM-Kontext für Folien-Fragen: die betroffene Folie + (gekürzt) das ganze Deck."""
    content = deck.content or ""
    slide = ""
    try:
        blocks = _split_slides(content)
        if 0 <= h < len(blocks):
            segs = _split_vertical(blocks[h])
            slide = segs[v] if 0 <= v < len(segs) else blocks[h]
    except Exception:
        slide = ""
    deck_text = content[:_SECTION_CONTENT_LIMIT]
    if len(content) > _SECTION_CONTENT_LIMIT:
        deck_text += "\n…(Ausschnitt — der Foliensatz ist länger)"
    return (
        f"(Die Frage bezieht sich auf die FOLIEN „{deck.title}“, nicht auf das Skript. "
        f"Folien sind Markdown-Blöcke, getrennt durch Zeilen mit ---.)\n\n"
        f"BETROFFENE FOLIE (Folie {h + 1}):\n{slide.strip() or '(unbekannt)'}\n\n"
        f"GESAMTER FOLIENSATZ:\n{deck_text}"
    )


def _avatar_url(user: Optional[User]) -> Optional[str]:
    return media_service.avatar_url(user.avatar) if user else None


def _chapter_index_text(session: Session, course_id: int) -> str:
    """Titel (+ Zusammenfassung) der sichtbaren Kapitel — für Querverweise."""
    sections = session.exec(
        select(ScriptSection)
        .where(ScriptSection.course_id == course_id)
        .where(ScriptSection.is_visible == True)  # noqa: E712
        .order_by(ScriptSection.display_order.asc())  # type: ignore[union-attr]
    ).all()[:20]
    if not sections:
        return "(Keine sichtbaren Kapitel.)"
    lines = [
        f"- {s.title}" + (f" — {s.summary.strip()}" if (s.summary or "").strip() else "")
        for s in sections
    ]
    return "\n".join(lines)


# ─── KI-Antworten (Hintergrund-Tasks) ─────────────────────────────
# Sowohl die Erst-Antwort auf eine neue Frage als auch die Folgefrage-Prüfung
# laufen losgelöst vom Request: Die POST-Endpoints geben sofort zurück, die
# KI-Antworten erscheinen per Polling im Fragen-Dialog (keine UI-Blockade,
# kein „Denken“-Indikator).

# Starke Referenzen auf laufende Tasks, damit der GC sie nicht abräumt,
# während sie noch laufen (s. spawn_job in import_service).
_LLM_TASKS: set[asyncio.Task] = set()


def _llm_task_done(t: asyncio.Task) -> None:
    _LLM_TASKS.discard(t)
    if not t.cancelled():
        exc = t.exception()
        if exc is not None:
            logger.error("KI-Antwort-Task unerwartet mit Fehler beendet: %s", exc)


def _spawn_llm_task(coro) -> None:
    t = asyncio.create_task(coro)
    _LLM_TASKS.add(t)
    t.add_done_callback(_llm_task_done)


def _llm_context(session: Session, q: ScriptQuestion) -> tuple[str, dict, str, str, str, str]:
    """LLM-Kontext für eine Frage: (Kursname, Config, Kapitel, Zitat, Kapitel-Index, Medien)."""
    course = session.get(Course, q.course_id)
    course_name = course.name if course else "Kurs"
    config = get_effective_llm_config(session, q.course_id)
    section = session.get(ScriptSection, q.section_id) if q.section_id else None
    deck = session.get(CourseMaterial, q.deck_id) if q.deck_id else None
    if deck:
        section_context = _slide_context(deck, q.slide_h, q.slide_v)
    elif section:
        sec_content = section.content or ""
        section_context = sec_content[:_SECTION_CONTENT_LIMIT]
        if len(sec_content) > _SECTION_CONTENT_LIMIT:
            section_context += "\n…(Ausschnitt — das Kapitel ist länger)"
    else:
        section_context = "(Kein Kapitel ausgewählt — die Frage ist allgemein zum Skript.)"
    quote_context = f"„{q.quote}“" if q.quote else "(Keine Textauswahl — die Frage ist keiner konkreten Stelle zugeordnet.)"
    chapter_index = _chapter_index_text(session, q.course_id)
    media_context = media_service.student_media_context(session, q.course_id)
    return course_name, config, section_context, quote_context, chapter_index, media_context


async def _llm_initial_answer(question_id: int) -> None:
    """Erst-Antwort der KI auf eine neue Frage (Hintergrund-Task).

    Bei LLM-Fehler wird ein Warnhinweis als Antwort gespeichert (der
    Fehlerfall wird nicht per Glocke benachrichtigt). Der Call landet im
    LLM-Debug-Log mit Label ANSWER_SCRIPT_QUESTION.
    """
    try:
        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            if q is None:
                return  # Frage wurde inzwischen gelöscht
            course_name, config, section_context, quote_context, chapter_index, media_context = _llm_context(session, q)
            question_text = q.question
            # Eigene letzte Fragen als Kontext für das LLM
            history = session.exec(
                select(ScriptQuestion)
                .where(ScriptQuestion.course_id == q.course_id)
                .where(ScriptQuestion.student_id == q.student_id)
                .where(ScriptQuestion.id != q.id)  # type: ignore[union-attr]
                .order_by(ScriptQuestion.created_at.desc())  # type: ignore[attr-defined]
            ).all()[:_HISTORY_LIMIT]
            history_text = "(Dies ist die erste Frage.)"
            if history:
                history_text = "\n".join(f"Q{i}: {h.question}" for i, h in enumerate(history, 1))

        result = await llm_service.answer_script_question(
            course_name=course_name,
            section_context=section_context,
            quote_context=quote_context,
            chapter_index=chapter_index,
            media_context=media_context,
            question_history=history_text,
            student_question=question_text,
            config=config,
        )

        if result.get("success"):
            llm_data = result.get("data")
            answer = (llm_data.get("text") or "").strip() if isinstance(llm_data, dict) else ""
            answer = answer or "(Die KI konnte keine Antwort geben.)"
            notify = True
        else:
            # LLM-Fehler nicht verschleiern, aber die Frage trotzdem beantworten
            answer = "⚠️ Die KI konnte gerade keine Antwort geben. Bitte versuche es später erneut oder wende dich im Forum an die Tutoren."
            notify = False

        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            if q is None:
                return  # Frage wurde während der Generierung gelöscht
            session.add(
                ScriptQuestionResponse(
                    question_id=q.id,  # type: ignore[arg-type]
                    user_id=None,
                    source="llm",
                    content=answer,
                )
            )
            q.updated_at = datetime.now(timezone.utc)
            session.add(q)
            session.commit()
            # Glocke: KI-Antwort wie eine normale Antwort benachrichtigen
            # (Auto-Read läuft über den Fragen-Dialog; Fehlerfall wird nicht
            # benachrichtigt)
            if notify:
                notifications.notify_script_question_answer(
                    session, q.course_id, q.student_id, q.question, "AICampus",
                    question_id=q.id, deck_id=q.deck_id,
                )
            # Live: offene Fragen-Dialoge laden sofort nach (6-s-Poll bleibt Fallback)
            notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("KI-Initialantwort fehlgeschlagen (Frage %s).", question_id)


async def _llm_followup_check(
    question_id: int,
    response_id: int,
    author_id: int,
    message: str,
) -> None:
    """Prüft im Hintergrund, ob die KI von einer neuen menschlichen Nachricht
    angesprochen wird (Folgefrage auf ihre Antwort, Korrektur, …), und
    antwortet ggf. im Thread.

    Läuft losgelöst vom Request (UI blockiert nicht) und mit eigenen
    DB-Sessions — die Antwort erscheint über das Polling des Fragen-Dialogs.
    LLM-Fehler bleiben folgenlos (nur Log; der Call landet zusätzlich im
    LLM-Debug-Log mit Label MAYBE_ANSWER_SCRIPT_FOLLOW_UP).
    """
    try:
        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            author = session.get(User, author_id)
            if q is None or author is None:
                return  # Frage/Autor:in wurde inzwischen gelöscht
            author_role = _role_in_course(session, author, q.course_id) or "STUDENT"
            author_name = author.name
            course_name, config, section_context, quote_context, chapter_index, media_context = _llm_context(session, q)

            # Verlauf bis kurz vor der neuen Nachricht (die wird per ID
            # ausgeschlossen und kommt als „NEUE NACHRICHT“ in den Prompt)
            previous = session.exec(
                select(ScriptQuestionResponse)
                .where(ScriptQuestionResponse.question_id == q.id)
                .where(ScriptQuestionResponse.id != response_id)  # type: ignore[union-attr]
                .order_by(ScriptQuestionResponse.created_at.asc())  # type: ignore[attr-defined]
            ).all()
            thread_text = _followup_thread_text(session, q, list(previous))

        result = await llm_service.maybe_answer_script_follow_up(
            course_name=course_name,
            section_context=section_context,
            quote_context=quote_context,
            chapter_index=chapter_index,
            media_context=media_context,
            thread_text=thread_text,
            author_name=author_name,
            author_role=author_role,
            new_message=message,
            config=config,
        )

        llm_data = result.get("data") or {} if result.get("success") else {}
        answer = (llm_data.get("answer") or "").strip()
        if not answer:
            return  # respond=false, leere Antwort oder LLM-Fehler

        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            if q is None:
                return  # Thread wurde während der Generierung gelöscht
            session.add(
                ScriptQuestionResponse(
                    question_id=q.id,  # type: ignore[arg-type]
                    user_id=None,
                    source="llm",
                    content=answer,
                )
            )
            q.updated_at = datetime.now(timezone.utc)
            session.add(q)
            session.commit()
            # Glocke: Absender:in der Folgefrage über die KI-Antwort informieren
            notifications.notify_script_question_answer(
                session, q.course_id, author_id, q.question, "AICampus",  # type: ignore[arg-type]
                question_id=q.id, deck_id=q.deck_id,
            )
            # Live: offene Fragen-Dialoge laden sofort nach (6-s-Poll bleibt Fallback)
            notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("KI-Folgefrage-Prüfung fehlgeschlagen (Frage %s).", question_id)


def _followup_thread_text(
    session: Session,
    q: ScriptQuestion,
    responses: list[ScriptQuestionResponse],
) -> str:
    """Chronologischer Thread (Frage + vorherige Antworten) als Text für das LLM.

    Namen/Rollen werden mitgegeben, damit die KI eigene („AICampus (KI)“) von
    menschlichen Beiträgen unterscheiden kann.
    """
    user_ids = {q.student_id}
    user_ids.update(r.user_id for r in responses if r.user_id is not None)
    users = {
        u.id: u
        for u in session.exec(select(User).where(User.id.in_(user_ids))).all()  # type: ignore[attr-defined]
    }
    roles = {
        uc.user_id: uc.role_in_course.value
        for uc in session.exec(
            select(UserCourse)
            .where(UserCourse.course_id == q.course_id)
            .where(UserCourse.user_id.in_(user_ids))  # type: ignore[attr-defined]
        ).all()
    }

    def speaker(user_id: int) -> str:
        u = users.get(user_id)
        name = u.name if u else "unknown"
        return f"{name} ({roles.get(user_id) or 'STUDENT'})"

    # Anonyme Frage: der/die Fragesteller:in bleibt im Prompt namenlos,
    # damit die KI niemanden deanonymisieren kann.
    questioner = "anonym (STUDENT)" if q.is_anonymous else speaker(q.student_id)
    lines = [f"FRAGE — {questioner}: {q.question[:_FOLLOWUP_QUESTION_CHARS]}"]
    for r in responses[-_FOLLOWUP_RESPONSE_LIMIT:]:
        prefix = "AICampus (KI)" if (r.source == "llm" or r.user_id is None) else speaker(r.user_id)
        lines.append(f"{prefix}: {r.content[:_FOLLOWUP_RESPONSE_CHARS]}")
    return "\n\n".join(lines)


def load_questions_payload(
    session: Session,
    course_id: int,
    viewer: User,
    deck_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Alle Skript-Fragen des Kurses (neueste zuerst) inkl. Antworten + Rechten.

    Fragesteller und Antwortende werden immer mit Klarnamen/Rolle/Avatar
    angezeigt. Bulk-Load gegen N+1.

    Sichtbarkeit nach Kapitel: Fragen zu (noch) versteckten Kapiteln werden
    nur Staff (Tutor/PROF/Admin) angezeigt — für Studierende unsichtbar.
    Allgemeine Fragen (section_id=None) und Fragen zu freigeschalteten
    Kapiteln bleiben für alle sichtbar. Verwaiste Kapitel-Refs (Kapitel
    gelöscht) zählen als allgemeine Fragen → sichtbar.
    """
    # Skript- und Folien-Fragen getrennt: deck_id=None → nur Skript-Fragen
    questions = session.exec(
        select(ScriptQuestion)
        .where(ScriptQuestion.course_id == course_id)
        .where(ScriptQuestion.deck_id == deck_id if deck_id is not None else ScriptQuestion.deck_id.is_(None))  # type: ignore[union-attr]
        .order_by(ScriptQuestion.created_at.desc())  # type: ignore[attr-defined]
    ).all()
    if not questions:
        return []

    staff = _is_staff(session, viewer, course_id)

    # Alle Antworten der Fragen in einem Zug laden (chronologisch)
    question_ids = [q.id for q in questions]
    responses = session.exec(
        select(ScriptQuestionResponse)
        .where(ScriptQuestionResponse.question_id.in_(question_ids))  # type: ignore[union-attr]
        .order_by(ScriptQuestionResponse.created_at.asc())  # type: ignore[union-attr]
    ).all()
    responses_by_question: dict[int, list[ScriptQuestionResponse]] = {}
    for r in responses:
        responses_by_question.setdefault(r.question_id, []).append(r)

    # Nutzer (Fragesteller + Antwortende) + Rollen + Kapitel-Titel
    user_ids = {q.student_id for q in questions}
    for r in responses:
        if r.user_id is not None:
            user_ids.add(r.user_id)
    users = {
        u.id: u
        for u in session.exec(select(User).where(User.id.in_(user_ids))).all()  # type: ignore[attr-defined]
    }
    roles = {
        uc.user_id: uc.role_in_course.value
        for uc in session.exec(
            select(UserCourse)
            .where(UserCourse.course_id == course_id)
            .where(UserCourse.user_id.in_(user_ids))  # type: ignore[attr-defined]
        ).all()
    }
    section_ids = {q.section_id for q in questions if q.section_id is not None}
    sections: dict[int, ScriptSection] = {
        s.id: s
        for s in session.exec(
            select(ScriptSection).where(ScriptSection.id.in_(section_ids))  # type: ignore[attr-defined]
        ).all()
        if s.id is not None
    }

    payload: list[dict[str, Any]] = []
    for q in questions:
        if q.id is None:
            continue
        # Fragen zu versteckten Kapiteln: nur für Staff sichtbar
        sec = sections.get(q.section_id) if q.section_id is not None else None
        if not staff and sec is not None and not sec.is_visible:
            continue
        is_mine = q.student_id == viewer.id
        student = users.get(q.student_id)
        # Anonyme Frage: Name/Rolle/Avatar nur für den/die Autor:in selbst
        # (auch nicht für Staff — deanonymisierungsfrei bleiben)
        if q.is_anonymous and not is_mine:
            student_info = {"name": "anonym", "role": "STUDENT", "avatar": None}
        else:
            student_info = {
                "name": student.name if student else "unknown",
                "role": roles.get(q.student_id) or "STUDENT",
                "avatar": _avatar_url(student),
            }
        student_info["anonymous"] = q.is_anonymous
        student_info["can_toggle_anonymous"] = is_mine

        q_responses = []
        for r in responses_by_question.get(q.id, []):
            if r.source == "llm" or r.user_id is None:
                r_name, r_role, r_avatar = "AICampus", "LLM", None
            else:
                u = users.get(r.user_id)
                r_name = u.name if u else "unknown"
                r_role = roles.get(r.user_id) or "STUDENT"
                r_avatar = _avatar_url(u)
            q_responses.append(
                {
                    "id": r.id,
                    "source": r.source,
                    "content": r.content,
                    "created_at": utc_iso(r.created_at),
                    "is_mine": r.user_id is not None and r.user_id == viewer.id,
                    "name": r_name,
                    "role": r_role,
                    "avatar": r_avatar,
                }
            )

        payload.append(
            {
                "id": q.id,
                "section_id": q.section_id,
                "section_title": sec.title if sec is not None else None,
                "quote": q.quote,
                "quote_ctx": q.quote_ctx,
                "quote_off": q.quote_off,
                "deck_id": q.deck_id,
                "slide_uid": q.slide_uid,
                "slide_h": q.slide_h,
                "slide_v": q.slide_v,
                "question": q.question,
                "status": q.status,
                "created_at": utc_iso(q.created_at),
                "updated_at": utc_iso(q.updated_at),
                "is_mine": is_mine,
                "student": student_info,
                "can_delete": is_mine or staff,
                "can_set_status": staff or is_mine,
                "responses": q_responses,
            }
        )
    return payload


# ─── Endpoints ─────────────────────────────────────────────────────


@router.get("/courses/{course_id}/script-questions")
async def list_script_questions(
    course_id: int,
    deck_id: Optional[int] = None,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Alle Skript-Fragen des Kurses (neueste zuerst, inkl. Antworten).

    Mit ``deck_id``: stattdessen die Fragen zu diesem Slide-Deck.
    """
    viewer, _ = viewer_and_course
    if deck_id is not None:
        check_deck(session, viewer, course_id, deck_id)
    return load_questions_payload(session, course_id, viewer, deck_id)


@router.post("/courses/{course_id}/script-questions/seen")
async def mark_script_questions_seen(
    course_id: int,
    deck_id: Optional[int] = None,
    init: bool = False,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Gelesen-Zeitpunkt für den Fragen-Dialog (Skript bzw. Deck) setzen.

    ``init=true``: nur anlegen, falls noch keiner existiert (erster Besuch →
    nichts gilt als neu) und den gespeicherten Zeitpunkt zurückgeben.
    Basis für die rote Zahl am „?“-Button; gezählt wird im Frontend.
    """
    viewer, _ = viewer_and_course
    if deck_id is not None:
        check_deck(session, viewer, course_id, deck_id)
    row = session.exec(
        select(ScriptQASeen)
        .where(ScriptQASeen.user_id == viewer.id)
        .where(ScriptQASeen.course_id == course_id)
        .where(ScriptQASeen.deck_id == deck_id if deck_id is not None else ScriptQASeen.deck_id.is_(None))  # type: ignore[union-attr]
    ).first()
    if row is None:
        row = ScriptQASeen(user_id=viewer.id, course_id=course_id, deck_id=deck_id)  # type: ignore[arg-type]
    elif not init:
        row.seen_at = datetime.now()
    else:
        return {"seen_at": utc_iso(row.seen_at)}
    session.add(row)
    session.commit()
    session.refresh(row)
    # Live: eigene andere Tabs/Geräte setzen die Zahl sofort zurück
    notifications.push_to_user(viewer.id, {  # type: ignore[arg-type]
        "event": "content_updated", "course_id": course_id,
        "entity_type": "script_question_seen", "entity_id": deck_id or 0,
    })
    return {"seen_at": utc_iso(row.seen_at)}


@router.post("/courses/{course_id}/script-questions", status_code=201)
async def create_script_question(
    course_id: int,
    data: ScriptQuestionCreate,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Neue Skript-Frage (alle Kurs-Mitglieder).

    Die KI-Antwort kommt asynchron im Hintergrund (siehe _llm_initial_answer)
    und erscheint per Polling im Fragen-Dialog — der POST gibt sofort zurück.
    """
    viewer, _ = viewer_and_course

    question_text = data.question.strip()
    if not question_text:
        raise HTTPException(400, "Die Frage darf nicht leer sein.")
    quote = (data.quote or "").strip()[:1000]

    # Kontext nur übernehmen, wenn die Quote exakt darin enthalten ist
    # (sonst wäre die Markierung im Skript unzuverlässig)
    quote_ctx: Optional[str] = None
    quote_off = 0
    if data.quote_ctx and quote:
        ctx = data.quote_ctx[:2000]
        off = max(0, min(int(data.quote_off or 0), len(ctx)))
        if off + len(quote) <= len(ctx) and ctx[off:off + len(quote)] == quote:
            quote_ctx = ctx
            quote_off = off

    section = None
    deck = None
    if data.deck_id is not None:
        deck = check_deck(session, viewer, course_id, data.deck_id)
    elif data.section_id is not None:
        section = session.get(ScriptSection, data.section_id)
        if not section or section.course_id != course_id:
            raise HTTPException(404, "Kapitel nicht gefunden.")
        # Studierende fragen nur zu freigeschalteten Kapiteln; Tutoren/PROFs
        # dürfen auch versteckte wählen (die Frage bleibt dann staff-only).
        if not section.is_visible and not _is_staff(session, viewer, course_id):
            raise HTTPException(404, "Kapitel nicht gefunden oder noch nicht freigeschaltet.")

    q = ScriptQuestion(
        course_id=course_id,
        section_id=section.id if section else None,
        student_id=viewer.id,  # type: ignore[arg-type]
        question=question_text,
        quote=quote,
        quote_ctx=quote_ctx,
        quote_off=quote_off,
        is_anonymous=bool(data.is_anonymous),
        deck_id=deck.id if deck else None,
        slide_uid=data.slide_uid if deck else None,
        slide_h=data.slide_h if deck else 0,
        slide_v=data.slide_v if deck else 0,
    )
    session.add(q)
    session.commit()
    session.refresh(q)

    # KI-Antwort im Hintergrund (s. _llm_initial_answer) — erscheint per
    # Polling im Fragen-Dialog, der POST gibt sofort zurück.
    _spawn_llm_task(_llm_initial_answer(question_id=q.id))  # type: ignore[arg-type]
    # Live: andere offene Seiten (Zahl am „?“-Button, Dialoge) laden nach
    notifications.push_content_updated(session, course_id, "script_question", q.id)  # type: ignore[arg-type]

    payload = load_questions_payload(session, course_id, viewer, q.deck_id)
    return next((item for item in payload if item["id"] == q.id), payload[0])


@router.post("/script-questions/{question_id}/responses", status_code=201)
async def add_script_question_response(
    question_id: int,
    data: ScriptQuestionResponseCreate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Menschliche Antwort auf eine Skript-Frage (alle Kurs-Mitglieder).

    Triggert zusätzlich eine nicht blockierende KI-Prüfung: antwortet die KI
    auf die Nachricht (Folgefrage an sie, Korrektur, …)? Die Antwort erscheint
    ggf. über das Polling des Fragen-Dialogs (siehe _llm_followup_check).
    """
    q = session.get(ScriptQuestion, question_id)
    if not q:
        raise HTTPException(404, "Frage nicht gefunden.")
    _check_member(user, session, q.course_id)
    # Frage zu einem versteckten Kapitel: für Studierende unsichtbar → auch
    # dort nicht antworten (konsistent mit load_questions_payload).
    if q.section_id is not None and not _is_staff(session, user, q.course_id):
        sec = session.get(ScriptSection, q.section_id)
        if sec is not None and not sec.is_visible:
            raise HTTPException(404, "Frage nicht gefunden.")
    if q.deck_id is not None:
        check_deck(session, user, q.course_id, q.deck_id)

    content = data.content.strip()
    if not content:
        raise HTTPException(400, "Die Antwort darf nicht leer sein.")

    r = ScriptQuestionResponse(
        question_id=q.id,  # type: ignore[arg-type]
        user_id=user.id,
        source="human",
        content=content,
    )
    session.add(r)
    q.updated_at = datetime.now(timezone.utc)
    session.add(q)
    session.commit()
    session.refresh(r)

    # Glocke: Fragesteller über die neue Antwort informieren
    notifications.notify_script_question_answer(
        session, q.course_id, q.student_id, q.question, user.name,
        question_id=q.id, responder_id=user.id, deck_id=q.deck_id,
    )
    # Live: offene Fragen-Dialoge laden sofort nach (6-s-Poll bleibt Fallback)
    notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]

    # KI-Folgefrage: Im Hintergrund prüfen, ob die KI von der Nachricht
    # angesprochen wird (Folgefrage auf ihre Antwort, Korrektur, …) — die
    # Antwort erscheint ggf. über das Polling; die UI blockiert nicht.
    _spawn_llm_task(
        _llm_followup_check(
            question_id=q.id,  # type: ignore[arg-type]
            response_id=r.id,  # type: ignore[arg-type]
            author_id=user.id,  # type: ignore[arg-type]
            message=content,
        )
    )

    return {
        "id": r.id,
        "source": r.source,
        "content": content,
        "created_at": utc_iso(r.created_at),
        "name": user.name,
        "role": _role_in_course(session, user, q.course_id) or "STUDENT",
        "avatar": _avatar_url(user),
    }


@router.patch("/script-questions/{question_id}")
async def update_script_question(
    question_id: int,
    data: ScriptQuestionUpdate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Status (offen/behandelt) und/oder Anonymität einer Frage ändern.

    Status: Autor ODER Staff. Anonymität: nur der/die Autor:in selbst.
    """
    q = session.get(ScriptQuestion, question_id)
    if not q:
        raise HTTPException(404, "Frage nicht gefunden.")
    is_author = q.student_id == user.id
    staff = _is_staff(session, user, q.course_id)
    if data.status is None and data.is_anonymous is None:
        raise HTTPException(400, "Nichts zu ändern (status und/oder is_anonymous setzen).")

    if data.status is not None:
        if not is_author and not staff:
            raise HTTPException(403, "Nur der Fragesteller (oder ein Tutor/ein PROF) kann den Status ändern.")
        if data.status not in ("open", "addressed"):
            raise HTTPException(400, "Status muss 'open' oder 'addressed' sein.")
        q.status = data.status

    if data.is_anonymous is not None:
        if not is_author:
            raise HTTPException(403, "Nur der/die Fragesteller:in selbst kann die Anonymität ändern.")
        q.is_anonymous = bool(data.is_anonymous)

    q.updated_at = datetime.now(timezone.utc)
    session.add(q)
    session.commit()
    session.refresh(q)

    # Live: offene Fragen-Dialoge laden nach (Name wird ggf. einge-/ausgeblendet)
    notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]

    result: dict[str, Any] = {"message": "Frage aktualisiert."}
    if data.status is not None:
        result["status"] = q.status
    if data.is_anonymous is not None:
        result["is_anonymous"] = q.is_anonymous
    return result


@router.delete("/script-questions/{question_id}")
async def delete_script_question(
    question_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Skript-Frage inkl. aller Antworten löschen (Autor oder Staff)."""
    q = session.get(ScriptQuestion, question_id)
    if not q:
        raise HTTPException(404, "Frage nicht gefunden.")
    if not _is_staff(session, user, q.course_id) and q.student_id != user.id:
        raise HTTPException(403, "Nur der Fragesteller (oder ein Tutor/ein PROF) kann diese Frage löschen.")

    for r in session.exec(
        select(ScriptQuestionResponse).where(ScriptQuestionResponse.question_id == q.id)
    ).all():
        session.delete(r)
    course_id, qid = q.course_id, q.id
    session.delete(q)
    session.commit()
    notifications.push_content_updated(session, course_id, "script_question", qid)  # type: ignore[arg-type]

    return {"message": "Frage gelöscht."}
