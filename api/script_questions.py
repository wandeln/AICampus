"""
Script questions: all course members (students/tutors/PROFs) ask questions
about the script — the AI answers (asynchronously in the background), and
all course members may additionally give human answers, so that a dialog
emerges per question.

AI answers always arrive asynchronously: the POST endpoints return
immediately, the answer appears via polling in the questions dialog (first answer:
_llm_initial_answer). Every human answer is followed by a
background check whether the AI is addressed by the message
(follow-up question to its answer, correction, …) — if so, it answers in the
same thread (see _llm_followup_check).

The questions are persisted (incl. optional text selection "quote") so that
tutors/PROFs can identify difficult passages in the script and improve it.
The status can be switched to "addressed" by tutors/PROFs.

Visibility: askers and answerers are shown with real names, role and
avatar — except for anonymous questions: there name/role/avatar are
hidden from everyone except the asker themselves (even from staff;
student_id stays stored in the DB, see load_questions_payload).
Questions on hidden chapters can only be asked by tutors/PROFs; they are
not shown to students (see load_questions_payload).

Endpoints:
- GET    /courses/{course_id}/script-questions
- POST   /courses/{course_id}/script-questions   (all course members)
- POST   /script-questions/{question_id}/responses
- PATCH  /script-questions/{question_id}         (status: author or staff;
                                                   anonymity: author only)
- DELETE /script-questions/{question_id}         (author or staff)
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
from services.i18n import N_, tr
from services.timeutil import utc_iso
from api.script import _check_member
from services.llm_context import student_course_context
from services.slides_service import _split_slides, _split_vertical

router = APIRouter(prefix="/api", tags=["Skript-Fragen"])
logger = logging.getLogger(__name__)
llm_service = LLMService()

# The forum is open to all course members (student/tutor/PROF) + admins.
_ALL_COURSE_ROLES = (CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)

# Limit chapter content in the LLM prompt (token budget)
_SECTION_CONTENT_LIMIT = 16000
# Own latest questions as context for the LLM
_HISTORY_LIMIT = 5
# Follow-up context: max. previous answers + character budgets per message
_FOLLOWUP_RESPONSE_LIMIT = 8
_FOLLOWUP_RESPONSE_CHARS = 1500
_FOLLOWUP_QUESTION_CHARS = 2000


class ScriptQuestionCreate(SQLModel):
    section_id: Optional[int] = None
    question: str = Field(min_length=1, max_length=2000)
    quote: str = Field(default="", max_length=1000)
    # Context around the quote (unique location in the script) + start offset
    # of the quote within the context; discarded if inconsistent.
    quote_ctx: Optional[str] = Field(default=None, max_length=2000)
    quote_off: int = Field(default=0, ge=0)
    # Ask anonymously: name/role/avatar hidden (except for oneself)
    is_anonymous: bool = False
    # Question on slides (presentation) instead of the script
    deck_id: Optional[int] = None
    slide_uid: Optional[str] = Field(default=None, max_length=64)
    slide_h: int = Field(default=0, ge=0)
    slide_v: int = Field(default=0, ge=0)


class ScriptQuestionUpdate(SQLModel):
    # Both fields optional — the PATCH applies whatever is set.
    status: Optional[str] = Field(default=None, min_length=1, max_length=20)
    is_anonymous: Optional[bool] = None


class ScriptQuestionResponseCreate(SQLModel):
    content: str = Field(min_length=1, max_length=8000)


# ─── Helpers ───────────────────────────────────────────────────────


def _role_in_course(session: Session, user: User, course_id: int) -> Optional[str]:
    """Role of the user in the course (as a string) or None if no membership."""
    uc = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if uc:
        return uc.role_in_course.value
    return "ADMIN" if user.role == GlobalUserRole.ADMIN else None


def _is_staff(session: Session, user: User, course_id: int) -> bool:
    """Admin (global) or tutor/PROF in the course."""
    if user.role == GlobalUserRole.ADMIN:
        return True
    return _role_in_course(session, user, course_id) in (
        CourseRole.PROF.value,
        CourseRole.TUTOR.value,
    )


def check_deck(session: Session, user: User, course_id: int, deck_id: int) -> CourseMaterial:
    """Slide deck of the course; for students only if released (otherwise 404)."""
    deck = session.get(CourseMaterial, deck_id)
    if (
        not deck or deck.course_id != course_id or deck.material_type != MaterialType.SLIDES
        or (not deck.is_visible and not _is_staff(session, user, course_id))
    ):
        raise HTTPException(404, tr("Slide deck not found."))
    return deck


def _slide_context(deck: CourseMaterial, h: int, v: int) -> str:
    """LLM context for slide questions: the slide concerned + (truncated) the whole deck."""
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
        deck_text += "\n…(excerpt — the slide deck is longer)"
    return (
        f"(The question refers to the SLIDES \"{deck.title}\", not to the script. "
        f"Slides are Markdown blocks, separated by lines with ---.)\n\n"
        f"SLIDE CONCERNED (slide {h + 1}):\n{slide.strip() or '(unknown)'}\n\n"
        f"FULL SLIDE DECK:\n{deck_text}"
    )


def _avatar_url(user: Optional[User]) -> Optional[str]:
    return media_service.avatar_url(user.avatar) if user else None


# ─── AI answers (background tasks) ─────────────────────────────
# Both the first answer to a new question and the follow-up check
# run detached from the request: the POST endpoints return immediately, the
# AI answers appear via polling in the questions dialog (no UI blocking,
# no "thinking" indicator).

# Strong references to running tasks so the GC does not collect them
# while they are still running (see spawn_job in import_service).
_LLM_TASKS: set[asyncio.Task] = set()


def _llm_task_done(t: asyncio.Task) -> None:
    _LLM_TASKS.discard(t)
    if not t.cancelled():
        exc = t.exception()
        if exc is not None:
            logger.error("AI answer task ended unexpectedly with error: %s", exc)


def _spawn_llm_task(coro) -> None:
    t = asyncio.create_task(coro)
    _LLM_TASKS.add(t)
    t.add_done_callback(_llm_task_done)


def _llm_context(session: Session, q: ScriptQuestion) -> tuple[str, dict, str, str, str]:
    """LLM context for a question: (course name, config, chapter, quote, COURSE CONTEXT)."""
    course = session.get(Course, q.course_id)
    course_name = course.name if course else "Course"
    config = get_effective_llm_config(session, q.course_id)
    section = session.get(ScriptSection, q.section_id) if q.section_id else None
    deck = session.get(CourseMaterial, q.deck_id) if q.deck_id else None
    if deck:
        section_context = _slide_context(deck, q.slide_h, q.slide_v)
    elif section:
        sec_content = section.content or ""
        section_context = sec_content[:_SECTION_CONTENT_LIMIT]
        if len(sec_content) > _SECTION_CONTENT_LIMIT:
            section_context += "\n…(excerpt — the chapter is longer)"
    else:
        section_context = "(No chapter selected — the question is about the script in general.)"
    quote_context = f"\"{q.quote}\"" if q.quote else "(No text selection — the question is not linked to a specific passage.)"
    course_context = student_course_context(session, q.course_id)
    return course_name, config, section_context, quote_context, course_context


async def _llm_initial_answer(question_id: int) -> None:
    """First AI answer to a new question (background task).

    On an LLM error a warning notice is stored as the answer (the
    error case is not notified via the bell). The call ends up in the
    LLM debug log with label ANSWER_SCRIPT_QUESTION.
    """
    try:
        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            if q is None:
                return  # Question has meanwhile been deleted
            course_name, config, section_context, quote_context, course_context = _llm_context(session, q)
            question_text = q.question
            # Own recent questions as context for the LLM
            history = session.exec(
                select(ScriptQuestion)
                .where(ScriptQuestion.course_id == q.course_id)
                .where(ScriptQuestion.student_id == q.student_id)
                .where(ScriptQuestion.id != q.id)  # type: ignore[union-attr]
                .order_by(ScriptQuestion.created_at.desc())  # type: ignore[attr-defined]
            ).all()[:_HISTORY_LIMIT]
            history_text = "(This is the first question.)"
            if history:
                history_text = "\n".join(f"Q{i}: {h.question}" for i, h in enumerate(history, 1))

        result = await llm_service.answer_script_question(
            course_name=course_name,
            section_context=section_context,
            quote_context=quote_context,
            course_context=course_context,
            question_history=history_text,
            student_question=question_text,
            config=config,
        )

        if result.get("success"):
            llm_data = result.get("data")
            answer = (llm_data.get("text") or "").strip() if isinstance(llm_data, dict) else ""
            llm_answer = bool(answer)
            answer = answer or N_("(The AI could not give an answer.)")
            notify = True
        else:
            # Do not conceal LLM errors, but still answer the question
            answer = N_("⚠️ The AI could not give an answer right now. Please try again later or ask the tutors in the forum.")
            notify = False

        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            if q is None:
                return  # Question was deleted during generation
            if not result.get("success") or not llm_answer:
                # Notice text stored → in the course language
                course = session.get(Course, q.course_id)
                answer = tr(answer, lang=course.language if course else None)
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
            # Bell: notify the AI answer like a normal answer
            # (auto-read runs via the questions dialog; error case is not
            # notified)
            if notify:
                notifications.notify_script_question_answer(
                    session, q.course_id, q.student_id, q.question, "AICampus",
                    question_id=q.id, deck_id=q.deck_id,
                )
            # Live: open questions dialogs reload immediately (6 s poll stays as fallback)
            notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("AI initial answer failed (question %s).", question_id)


async def _llm_followup_check(
    question_id: int,
    response_id: int,
    author_id: int,
    message: str,
) -> None:
    """Checks in the background whether the AI is addressed by a new human message
    (follow-up question to its answer, correction, …), and
    answers in the thread if so.

    Runs detached from the request (UI does not block) and with its own
    DB sessions — the answer appears via the polling of the questions dialog.
    LLM errors have no consequences (log only; the call additionally ends up in the
    LLM debug log with label MAYBE_ANSWER_SCRIPT_FOLLOW_UP).
    """
    try:
        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            author = session.get(User, author_id)
            if q is None or author is None:
                return  # Question/author has meanwhile been deleted
            author_role = _role_in_course(session, author, q.course_id) or "STUDENT"
            author_name = author.name
            course_name, config, section_context, quote_context, course_context = _llm_context(session, q)

            # History up to just before the new message (it is excluded by ID
            # and goes into the prompt as "NEW MESSAGE")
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
            course_context=course_context,
            thread_text=thread_text,
            author_name=author_name,
            author_role=author_role,
            new_message=message,
            config=config,
        )

        llm_data = result.get("data") or {} if result.get("success") else {}
        answer = (llm_data.get("answer") or "").strip()
        if not answer:
            return  # respond=false, empty answer or LLM error

        with Session(engine) as session:
            q = session.get(ScriptQuestion, question_id)
            if q is None:
                return  # Thread was deleted during generation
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
            # Bell: inform the sender of the follow-up question about the AI answer
            notifications.notify_script_question_answer(
                session, q.course_id, author_id, q.question, "AICampus",  # type: ignore[arg-type]
                question_id=q.id, deck_id=q.deck_id,
            )
            # Live: open questions dialogs reload immediately (6 s poll stays as fallback)
            notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]
    except Exception:
        logger.exception("AI follow-up check failed (question %s).", question_id)


def _followup_thread_text(
    session: Session,
    q: ScriptQuestion,
    responses: list[ScriptQuestionResponse],
) -> str:
    """Chronological thread (question + previous answers) as text for the LLM.

    Names/roles are included so that the AI can distinguish its own ("AICampus (AI)")
    from human contributions.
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

    # Anonymous question: the asker stays nameless in the prompt,
    # so that the AI cannot de-anonymize anyone.
    questioner = "anonymous (STUDENT)" if q.is_anonymous else speaker(q.student_id)
    lines = [f"QUESTION — {questioner}: {q.question[:_FOLLOWUP_QUESTION_CHARS]}"]
    for r in responses[-_FOLLOWUP_RESPONSE_LIMIT:]:
        prefix = "AICampus (AI)" if (r.source == "llm" or r.user_id is None) else speaker(r.user_id)
        lines.append(f"{prefix}: {r.content[:_FOLLOWUP_RESPONSE_CHARS]}")
    return "\n\n".join(lines)


def load_questions_payload(
    session: Session,
    course_id: int,
    viewer: User,
    deck_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """All script questions of the course (newest first) incl. answers + permissions.

    Askers and answerers are always shown with real name/role/avatar.
    Bulk load against N+1.

    Visibility by chapter: questions on (still) hidden chapters are
    shown only to staff (tutor/PROF/admin) — invisible to students.
    General questions (section_id=None) and questions on released
    chapters remain visible to everyone. Orphaned chapter refs (chapter
    deleted) count as general questions → visible.
    """
    # Separate script and slide questions: deck_id=None → script questions only
    questions = session.exec(
        select(ScriptQuestion)
        .where(ScriptQuestion.course_id == course_id)
        .where(ScriptQuestion.deck_id == deck_id if deck_id is not None else ScriptQuestion.deck_id.is_(None))  # type: ignore[union-attr]
        .order_by(ScriptQuestion.created_at.desc())  # type: ignore[attr-defined]
    ).all()
    if not questions:
        return []

    staff = _is_staff(session, viewer, course_id)

    # Load all answers of the questions in one go (chronological)
    question_ids = [q.id for q in questions]
    responses = session.exec(
        select(ScriptQuestionResponse)
        .where(ScriptQuestionResponse.question_id.in_(question_ids))  # type: ignore[union-attr]
        .order_by(ScriptQuestionResponse.created_at.asc())  # type: ignore[union-attr]
    ).all()
    responses_by_question: dict[int, list[ScriptQuestionResponse]] = {}
    for r in responses:
        responses_by_question.setdefault(r.question_id, []).append(r)

    # Users (askers + answerers) + roles + chapter titles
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
        # Questions on hidden chapters: visible to staff only
        sec = sections.get(q.section_id) if q.section_id is not None else None
        if not staff and sec is not None and not sec.is_visible:
            continue
        is_mine = q.student_id == viewer.id
        student = users.get(q.student_id)
        # Anonymous question: name/role/avatar only for the author themselves
        # (not even for staff — stay non-deanonymizable)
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
    """All script questions of the course (newest first, incl. answers).

    With ``deck_id``: instead the questions on this slide deck.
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
    """Set read timestamp for the questions dialog (script or deck).

    ``init=true``: only create if none exists yet (first visit →
    nothing counts as new) and return the stored timestamp.
    Basis for the red number on the "?" button; counting is done in the frontend.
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
    # Live: own other tabs/devices reset the number immediately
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
    """New script question (all course members).

    The AI answer arrives asynchronously in the background (see _llm_initial_answer)
    and appears via polling in the questions dialog — the POST returns immediately.
    """
    viewer, _ = viewer_and_course

    question_text = data.question.strip()
    if not question_text:
        raise HTTPException(400, tr("The question must not be empty."))
    quote = (data.quote or "").strip()[:1000]

    # Only keep the context if the quote is contained in it exactly
    # (otherwise the highlight in the script would be unreliable)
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
            raise HTTPException(404, tr("Chapter not found."))
        # Students only ask about released chapters; tutors/PROFs
        # may also choose hidden ones (the question then stays staff-only).
        if not section.is_visible and not _is_staff(session, viewer, course_id):
            raise HTTPException(404, tr("Chapter not found or not released yet."))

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

    # AI answer in the background (see _llm_initial_answer) — appears via
    # polling in the questions dialog, the POST returns immediately.
    _spawn_llm_task(_llm_initial_answer(question_id=q.id))  # type: ignore[arg-type]
    # Live: other open pages (number on the "?" button, dialogs) reload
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
    """Human answer to a script question (all course members).

    Additionally triggers a non-blocking AI check: does the AI answer
    the message (follow-up question to it, correction, …)? The answer appears
    possibly via the polling of the questions dialog (see _llm_followup_check).
    """
    q = session.get(ScriptQuestion, question_id)
    if not q:
        raise HTTPException(404, tr("Question not found."))
    _check_member(user, session, q.course_id)
    # Question on a hidden chapter: invisible to students → do not
    # answer there either (consistent with load_questions_payload).
    if q.section_id is not None and not _is_staff(session, user, q.course_id):
        sec = session.get(ScriptSection, q.section_id)
        if sec is not None and not sec.is_visible:
            raise HTTPException(404, tr("Question not found."))
    if q.deck_id is not None:
        check_deck(session, user, q.course_id, q.deck_id)

    content = data.content.strip()
    if not content:
        raise HTTPException(400, tr("The answer must not be empty."))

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

    # Bell: inform the asker about the new answer
    notifications.notify_script_question_answer(
        session, q.course_id, q.student_id, q.question, user.name,
        question_id=q.id, responder_id=user.id, deck_id=q.deck_id,
    )
    # Live: open questions dialogs reload immediately (6 s poll stays as fallback)
    notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]

    # AI follow-up: check in the background whether the AI is addressed by the
    # message (follow-up question to its answer, correction, …) — the
    # answer appears possibly via polling; the UI does not block.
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
    """Change status (open/handled) and/or anonymity of a question.

    Status: author OR staff. Anonymity: only the author themselves.
    """
    q = session.get(ScriptQuestion, question_id)
    if not q:
        raise HTTPException(404, tr("Question not found."))
    is_author = q.student_id == user.id
    staff = _is_staff(session, user, q.course_id)
    if data.status is None and data.is_anonymous is None:
        raise HTTPException(400, tr("Nothing to change (set status and/or is_anonymous)."))

    if data.status is not None:
        if not is_author and not staff:
            raise HTTPException(403, tr("Only the person who asked (or a tutor/lecturer) can change the status."))
        if data.status not in ("open", "addressed"):
            raise HTTPException(400, tr("Status must be 'open' or 'addressed'."))
        q.status = data.status

    if data.is_anonymous is not None:
        if not is_author:
            raise HTTPException(403, tr("Only the person who asked can change the anonymity."))
        q.is_anonymous = bool(data.is_anonymous)

    q.updated_at = datetime.now(timezone.utc)
    session.add(q)
    session.commit()
    session.refresh(q)

    # Live: open questions dialogs reload (name is shown/hidden as applicable)
    notifications.push_content_updated(session, q.course_id, "script_question", q.id)  # type: ignore[arg-type]

    result: dict[str, Any] = {"message": tr("Question updated.")}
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
    """Delete script question incl. all answers (author or staff)."""
    q = session.get(ScriptQuestion, question_id)
    if not q:
        raise HTTPException(404, tr("Question not found."))
    if not _is_staff(session, user, q.course_id) and q.student_id != user.id:
        raise HTTPException(403, tr("Only the person who asked (or a tutor/lecturer) can delete this question."))

    for r in session.exec(
        select(ScriptQuestionResponse).where(ScriptQuestionResponse.question_id == q.id)
    ).all():
        session.delete(r)
    course_id, qid = q.course_id, q.id
    session.delete(q)
    session.commit()
    notifications.push_content_updated(session, course_id, "script_question", qid)  # type: ignore[arg-type]

    return {"message": tr("Question deleted.")}
