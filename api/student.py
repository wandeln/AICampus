"""
Student-Endpoints: Aufgaben ansehen, Lösungen einreichen, Tests ausführen.

Rolle: Student (im Kurs)
"""

import asyncio
import json
import logging
import shutil
import tarfile
import zlib
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

import websockets
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, WebSocket
from fastapi.responses import JSONResponse
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select
from starlette.websockets import WebSocketDisconnect

from compute_agent.auth import make_token
from config import SUBMISSION_DIR, UPLOAD_MAX_FILE_BYTES
from database.base import engine, get_session
from database.models import (
    Challenge,
    Notification,
    User, Task, Submission, Feedback, HintExchange,
    TaskDraft, TaskType, SubmissionStatus, FeedbackSource,
    Course, UserCourse, CourseRole, WorkspaceRun, GlobalUserRole,
    HandwritingConversion,
)
from services import enrollment_service, notifications
from services import upload_service
from services.auth_service import decode_access_token, get_current_user
from services.compute_client import (
    ComputeAgentError,
    ComputeClient,
)
from services.grading_service import GradingService
from services import i18n
from services.i18n import tr
from services.import_service import spawn_job
from services.timeutil import deadline_expired, deadline_iso, parse_deadline, utc_iso
from services import applet_task_service
from services.mc_service import McValidationError, grade_mc, mc_report_summary, parse_mc_data, student_view
from services.llm_service import LLMService
from services.llm_context import student_course_context
from services.settings_resolver import get_effective_llm_config
from services.task_filter import multi_keyword_matches, parse_type_filter, task_matches_challenge
from services.workspace_service import (
    MAX_FILE_BYTES,
    delete_workspace_backup,
    effective_file_access,
    effective_folder_access,
    file_disk_path,
    snapshot_list_files,
    snapshot_read_file,
    workspace_backup_tar,
    workspace_key,
    workspace_service,
)

router = APIRouter(prefix="/api/student", tags=["Student"])
grading_service = GradingService()
llm_service = LLMService()
logger = logging.getLogger(__name__)

# Aktive Grading-Jobs: submission_id → asyncio-Task. Ermöglicht den Abbruch
# eines laufenden LLM-Gradings (POST /submissions/{id}/cancel).
_GRADING_TASKS: dict[int, asyncio.Task] = {}

# Max. Größe eines Text-Drafts (Zeichen) — Schutz vor pathologisch großen
# Payloads (Markdown-Texte sind klein, 1 MB ist weit über jeden Bedarf).
MAX_DRAFT_CHARS = 1_000_000


# Helper: Ueberprueft Kurs-Zugriff (Student, Tutor oder PROF)
def _check_course_access(session: Session, user: User, course_id: int) -> bool:
    """Returns True if user is a member of the course with any valid role."""
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership:
        return False
    return membership.role_in_course in (
        CourseRole.STUDENT, CourseRole.TUTOR, CourseRole.PROF
    )


# =================================================================
# AUFGABEN
# =================================================================

@router.get("/tasks/{task_id}")
async def get_task_detail(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Einzelne Aufgabe laden (Student-View: keine Musterloesung!)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()

    if not _check_course_access(session, user, task.course_id):
        raise HTTPException(403, tr("No access to this task."))

    result = {
        "id": task.id,
        "title": task.title,
        "task_type": task.task_type.value,
        "description": task.description,
        "max_points": task.max_points,
        "max_attempts": task.max_attempts,
        "deadline": deadline_iso(task.deadline),
        "text_template": task.text_template if task.task_type.value == "text" else None,
        "hints_enabled": task.hints_enabled,
    }
    if task.task_type.value == "upload":
        result["upload_template"] = task.upload_template
        result["has_upload_template"] = (
            upload_service.task_upload_file(task.id, task.upload_template) is not None)
    return result


def _inline_access(session: Session, user: User, task: Task) -> bool:
    """Zugriff für Inline-Widgets (@task_mc:/@task_applet:) prüfen → is_tutor."""
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    is_tutor = user.role == GlobalUserRole.ADMIN or (
        membership is not None
        and membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR))
    if not is_tutor and (membership is None or not task.is_visible):
        raise HTTPException(404, tr("Task not found or not released yet."))
    return is_tutor


@router.get("/tasks/{task_id}/applet-inline")
async def get_task_applet_inline(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Daten für das @task_applet:-Widget in Skript/Folien.

    Tutor/Prof/Admin: Test-Modus (Einreichungen werden nicht gespeichert).
    Student: Versuche/Deadline + Punkte/Feedback der letzten Einreichung.
    """
    task = session.get(Task, task_id)
    if not task or task.task_type != TaskType.APPLET:
        raise HTTPException(404, tr("Applet task not found."))
    is_tutor = _inline_access(session, user, task)
    result: dict = {
        "id": task.id,
        "course_id": task.course_id,
        "title": task.title,
        "description": task.description or "",
        "max_points": task.max_points,
        "applet_src": task.applet_src or "",
        "is_tutor": is_tutor,
    }
    if is_tutor:
        result["is_visible"] = task.is_visible
        return result
    subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    last = None
    if subs:
        fb = session.exec(
            select(Feedback).where(Feedback.submission_id == subs[0].id)
            .order_by(Feedback.created_at.desc())  # type: ignore[attr-defined]
        ).first()
        if fb:
            last = {"points": fb.points_earned, "feedback": fb.comment}
    result.update({
        "attempts_used": len(subs),
        "max_attempts": task.max_attempts,
        "deadline_expired": deadline_expired(task.deadline),
        "course_archived": enrollment_service.is_archived(task.course),
        "last": last,
    })
    return result


# ─── Applet-State pro User (AICampus.loadState / saveState) ──────────
# Host (static/js/applet-task.js) lädt/speichert stellvertretend fürs
# sandboxed Applet. ctx: "task:<id>" oder Parameter-Hash (s. AppletState).

def _applet_state_media(session: Session, user: User, course_id: int, fname: str):
    if user.role != GlobalUserRole.ADMIN and not _check_course_access(session, user, course_id):
        raise HTTPException(403, tr("No access to this course."))
    media = applet_task_service.find_applet(session, course_id, fname)
    if not media:
        raise HTTPException(404, tr("Applet not found."))
    return media


@router.get("/courses/{course_id}/applet-state/{fname}")
async def get_applet_state(
    course_id: int, fname: str, ctx: str = "",
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    media = _applet_state_media(session, user, course_id, fname)
    return {"state": applet_task_service.load_state(session, user.id, media.id, ctx[:300])}


@router.put("/courses/{course_id}/applet-state/{fname}")
async def put_applet_state(
    course_id: int, fname: str, body: dict, ctx: str = "",
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    media = _applet_state_media(session, user, course_id, fname)
    try:
        applet_task_service.save_state(session, user.id, media.id, ctx[:300], body.get("state"))
    except applet_task_service.AppletTaskError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@router.get("/tasks/{task_id}/mc-inline")
async def get_task_mc_inline(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Daten für das @task_mc:-Widget in Skript/Folien.

    Student: sanitisierte Fragen (geshuffelt, ohne Correct-Flags) + eigenes
    letztes Ergebnis. Tutor/Prof/Admin: Fragen in Originalreihenfolge mit
    Correct-Flags (Indizes passen zu live-mc-stats) — Einreichen ist dann aus.
    """
    task = session.get(Task, task_id)
    if not task or task.task_type != TaskType.MC:
        raise HTTPException(404, tr("Multiple-choice task not found."))
    is_tutor = _inline_access(session, user, task)
    try:
        mc = parse_mc_data(task.mc_data)
    except McValidationError:
        raise HTTPException(400, tr("This multiple-choice task is not fully configured yet."))

    result: dict = {
        "id": task.id,
        "course_id": task.course_id,
        "title": task.title,
        "description": task.description or "",
        "max_points": task.max_points,
        "is_tutor": is_tutor,
    }
    if is_tutor:
        result["is_visible"] = task.is_visible
        result["questions"] = [
            {"question": q["question"], "points": q["points"], "multi_select": q["multi_select"],
             "options": [{"text": o["text"], "correct": o["correct"]} for o in q["options"]]}
            for q in mc["questions"]
        ]
        return result

    subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    last_result = None
    if subs and subs[0].mc_result:
        try:
            last_result = json.loads(subs[0].mc_result)
        except ValueError:
            last_result = None
    result.update({
        "questions": student_view(mc, task_id=task.id, user_id=user.id)["questions"],
        "attempts_used": len(subs),
        "max_attempts": task.max_attempts,
        "deadline_expired": deadline_expired(task.deadline),
        "course_archived": enrollment_service.is_archived(task.course),
        "last_result": last_result,
    })
    return result


# ─── TEXT-DRAFT (Autosave, KEINE Einreichung) ───────────────────

def _load_text_task_checked(task_id: int, session: Session, user: User) -> Task:
    """Text-Aufgabe laden + Kurs-Zugriff (gemeinsam für die Draft-Endpoints)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if task.task_type.value != "text":
        raise HTTPException(400, tr("Drafts are only available for text tasks."))
    if not _check_course_access(session, user, task.course_id):
        raise HTTPException(403, tr("No access to this task."))
    return task


def _get_task_draft(session: Session, task_id: int, user_id: int) -> Optional[TaskDraft]:
    return session.exec(
        select(TaskDraft)
        .where(TaskDraft.task_id == task_id)
        .where(TaskDraft.user_id == user_id)
    ).first()


@router.get("/tasks/{task_id}/draft")
async def get_task_draft(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Draft einer Text-Aufgabe (Autosave, keine Einreichung)."""
    task = _load_text_task_checked(task_id, session, user)
    assert task.id is not None and user.id is not None  # Type narrowing
    draft = _get_task_draft(session, task.id, user.id)
    if not draft:
        return {"solution": None, "updated_at": None}
    return {"solution": draft.solution, "updated_at": draft.updated_at.isoformat()}


@router.put("/tasks/{task_id}/draft")
async def put_task_draft(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Draft speichern (Upsert, last-write-wins). Keine Deadline-Prüfung —
    nach der Deadline darf weitergetippt werden, nur submit prüft sie."""
    task = _load_text_task_checked(task_id, session, user)
    body = await request.json()
    solution = body.get("solution")
    if not isinstance(solution, str):
        raise HTTPException(422, tr("Field 'solution' (string) is missing."))
    if len(solution) > MAX_DRAFT_CHARS:
        raise HTTPException(413, tr("Draft too large (max. 1 MB)."))
    assert task.id is not None and user.id is not None  # Type narrowing
    draft = _get_task_draft(session, task.id, user.id)
    if draft:
        draft.solution = solution
        draft.updated_at = datetime.now()
    else:
        draft = TaskDraft(task_id=task.id, user_id=user.id, solution=solution)
        session.add(draft)
    session.commit()
    session.refresh(draft)
    return {"solution": draft.solution, "updated_at": draft.updated_at.isoformat()}


def _check_submit_allowed(task: Task, existing_count: int) -> None:
    """Archiv + Deadline + Max-Attempts-Checks (Text/Workspace/Upload gemeinsam)."""
    enrollment_service.assert_not_archived(task.course)
    deadline = parse_deadline(task.deadline)
    if deadline is not None and datetime.now(timezone.utc) > deadline:
        raise HTTPException(400, tr("The deadline has passed."))
    if task.max_attempts and existing_count >= task.max_attempts:
        raise HTTPException(400, tr("At most {n} attempts allowed.", n=task.max_attempts))


# =================================================================
# EINREICHUNGEN
# =================================================================

@router.post("/tasks/{task_id}/submit")
async def submit_solution(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Loesung einreichen -> sofort speichern, Grading im Hintergrund.

    Request (je nach Typ):
        Text: { "solution": "..." }
        MC: { "mc_answers": [...] } (synchrones Grading, s. u.)

    Gibt sofort "pending" zurueck. Frontend muss per
    GET /submissions/{id}/result das Ergebnis polling-abfragen.
    """
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if task.task_type.value == "upload":
        # Upload-Aufgaben haben ihr eigenes Endpoint (multipart, 1 Datei)
        raise HTTPException(400, tr("Upload task: please submit the file via the upload submission."))
    if task.task_type.value == "extern":
        # Externe Aufgabe: keine Einreichung, Tutor/Prof bewertet direkt.
        raise HTTPException(400, tr("External task: submission not possible."))

    # Check course access
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()

    if not _check_course_access(session, user, task.course_id):
        raise HTTPException(403, tr("No access to this task."))

    body = await request.json()

    # Deadline + Max attempts check
    existing_subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
    ).all()
    _check_submit_allowed(task, len(existing_subs))

    # Type narrowing: session.get() gibt immer ein Objekt mit ID zurueck
    assert task.id is not None
    assert user.id is not None

    # Multiple-Choice: SYNCHRONES Grading (kein LLM, kein Background-Job,
    # kein Polling) — das Ergebnis kommt direkt in dieser Antwort zurueck.
    if task.task_type.value == "mc":
        try:
            mc = parse_mc_data(task.mc_data)
        except McValidationError:
            raise HTTPException(
                400, tr("This multiple-choice task is not fully configured yet — please contact your lecturer."))
        answers = body.get("mc_answers")
        try:
            mc_result = grade_mc(mc, answers)
        except McValidationError as e:
            raise HTTPException(400, tr("Invalid answers: {error}", error=e))

        submission = Submission(
            task_id=task.id,
            student_id=user.id,
            solution=mc_result["summary"],
            # strukturierte Auswahl (Tutor-Review markiert die Optionen)
            mc_answers="mc:v1:" + json.dumps(answers),
            # Ergebnis persistieren → Historie-Karte bleibt stabil, auch
            # wenn die Aufgabe später bearbeitet wird.
            mc_result=json.dumps(mc_result),
            attempt_number=len(existing_subs) + 1,
            solve_time_seconds=body.get("solve_time_seconds", 0.0),
            status=SubmissionStatus.GRADED,
        )
        session.add(submission)
        session.commit()
        session.refresh(submission)
        assert submission.id is not None

        session.add(Feedback(
            submission_id=submission.id,
            source=FeedbackSource.LLM,
            points_earned=mc_result["total"],
            # Kein Kommentar-Text: Das komplette Feedback steht direkt in
            # der Ergebnis-Karte (mc_result) — ein Text-Zusammenfassung
            # wäre redundant.
            comment="",
        ))
        session.commit()
        session.refresh(submission)

        response = _build_graded_result(submission, task, user, session)
        response["mc_result"] = mc_result
        return response

    # Applet: das Applet hat selbst bewertet (points, feedback; state vom Host) →
    # synchron speichern wie MC (kein LLM). Im Browser bewertet → fälschbar
    # (Übungscharakter, s. services/applet_task_service.py).
    if task.task_type.value == "applet":
        try:
            points, result = applet_task_service.grade(body.get("applet_result"), task.max_points)
        except applet_task_service.AppletTaskError as e:
            raise HTTPException(400, str(e))
        submission = Submission(
            task_id=task.id,
            student_id=user.id,
            solution=f"Applet-Ergebnis: {points:g} / {task.max_points} Punkte",
            applet_result=json.dumps(result, ensure_ascii=False),
            attempt_number=len(existing_subs) + 1,
            solve_time_seconds=body.get("solve_time_seconds", 0.0),
            status=SubmissionStatus.GRADED,
        )
        session.add(submission)
        session.commit()
        session.refresh(submission)
        assert submission.id is not None
        session.add(Feedback(
            submission_id=submission.id,
            source=FeedbackSource.LLM,
            points_earned=points,
            comment=result["feedback"],
        ))
        session.commit()
        session.refresh(submission)
        return _build_graded_result(submission, task, user, session)

    # Create submission (status bleibt PENDING)
    submission = Submission(
        task_id=task.id,
        student_id=user.id,
        solution=body.get("solution", ""),
        attempt_number=len(existing_subs) + 1,
        solve_time_seconds=body.get("solve_time_seconds", 0.0),
        status=SubmissionStatus.PENDING,
    )

    session.add(submission)
    session.commit()
    session.refresh(submission)

    # Type narrowing: Nach refresh() ist die ID gesetzt
    assert submission.id is not None

    # Handschrift-Konvertierungen seit der letzten Einreichung dieser Aufgabe
    # mit dieser Einreichung verknüpfen (Begleitforschung).
    if task.task_type.value == "text":
        _link_handwriting_conversions(session, user.id, task.id, submission.id)

    # Workspace-Aufgabe: Loesung = ganzes /workspace-Volume → Snapshot aus
    # dem Student-Container sichern und an die Einreichung hängen. Bei
    # Fehlschlag wird die Einreichung verworfen (kein „verlorener“ Versuch).
    if task.task_type.value == "workspace":
        try:
            rel_path = await asyncio.to_thread(
                workspace_service.save_snapshot,
                session, task, user.id, submission.id)
            submission.workspace_snapshot = rel_path
            session.add(submission)
            session.commit()
        except ComputeAgentError as e:
            session.delete(submission)
            session.commit()
            raise HTTPException(
                503, tr("Workspace submission failed: {error}", error=e.message))

    # Automatische Korrektur deaktiviert: kein LLM-Grading, kein
    # Background-Job — die Einreichung bleibt PENDING und wird vom Tutor
    # manuell bewertet (Review-Seite: "Korrektur anlegen").
    if not task.auto_grading_enabled:
        return {
            "submission_id": submission.id,
            "attempt_number": submission.attempt_number,
            "status": "no_grading",
            "message": tr("Solution submitted — it will be graded manually."),
            "max_points": task.max_points,
            "max_attempts": task.max_attempts,
        }

    # Grading im Hintergrund starten — spawn_job haelt eine starke Referenz
    # auf den Task, damit er nicht vom GC weggeraeumt wird, waehrend die
    # Antwort generiert wird (asyncio.haelt nur Weak-References auf Tasks).
    grading_task = spawn_job(
        _run_grading_background(
            task_id=task.id,
            submission_id=submission.id,
            attempt_number=submission.attempt_number,
        )
    )
    # Fur den Abbruch registrieren (POST /submissions/{id}/cancel)
    _GRADING_TASKS[submission.id] = grading_task
    grading_task.add_done_callback(
        lambda t, sid=submission.id: _GRADING_TASKS.pop(sid, None)
    )

    # Sofort zurueckgeben — Frontend pollt das Ergebnis
    return {
        "submission_id": submission.id,
        "attempt_number": submission.attempt_number,
        "status": "pending",
        "message": tr("Grading solution... please wait."),
        "max_points": task.max_points,
        "max_attempts": task.max_attempts,
    }


@router.post("/tasks/{task_id}/upload/submit")
async def submit_upload_solution(
    task_id: int,
    file: UploadFile = File(...),
    solve_time_seconds: str = Form("0"),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Upload-Aufgabe: EINE Datei (Code/Text/HTML oder Zip) einreichen →
    original speichern, Grading im Hintergrund (Polling wie bei Text/Workspace)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if task.task_type.value != "upload":
        raise HTTPException(400, tr("This is not an upload task."))

    if not _check_course_access(session, user, task.course_id):
        raise HTTPException(403, tr("No access to this task."))

    existing_subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
    ).all()
    _check_submit_allowed(task, len(existing_subs))

    data = await file.read()
    if not data:
        raise HTTPException(400, tr("Empty file."))
    if len(data) > UPLOAD_MAX_FILE_BYTES:
        raise HTTPException(
            413, tr("File too large (max. {mb} MB).", mb=UPLOAD_MAX_FILE_BYTES // (1024*1024)))
    try:
        filename = upload_service.safe_filename(file.filename or "")
    except ValueError:
        raise HTTPException(400, tr("Invalid file name."))
    try:
        solve_time = float(solve_time_seconds or 0)
    except (TypeError, ValueError):
        solve_time = 0.0

    submission = Submission(
        task_id=task.id,
        student_id=user.id,
        solution=filename,  # Label für Historie/Hints
        upload_file=filename,
        attempt_number=len(existing_subs) + 1,
        solve_time_seconds=solve_time,
        status=SubmissionStatus.PENDING,
    )
    session.add(submission)
    session.commit()
    session.refresh(submission)
    assert submission.id is not None

    try:
        upload_service.save_submission_file(submission.id, filename, data)
    except OSError:
        session.delete(submission)
        session.commit()
        raise HTTPException(500, tr("Saving the file failed."))

    # Automatische Korrektur deaktiviert: Einreichung bleibt PENDING
    if not task.auto_grading_enabled:
        return {
            "submission_id": submission.id,
            "attempt_number": submission.attempt_number,
            "status": "no_grading",
            "message": tr("Solution submitted — it will be graded manually."),
            "max_points": task.max_points,
            "max_attempts": task.max_attempts,
        }

    grading_task = spawn_job(
        _run_grading_background(
            task_id=task.id,
            submission_id=submission.id,
            attempt_number=submission.attempt_number,
        )
    )
    _GRADING_TASKS[submission.id] = grading_task
    grading_task.add_done_callback(
        lambda t, sid=submission.id: _GRADING_TASKS.pop(sid, None)
    )

    return {
        "submission_id": submission.id,
        "attempt_number": submission.attempt_number,
        "status": "pending",
        "message": tr("Grading solution... please wait."),
        "max_points": task.max_points,
        "max_attempts": task.max_attempts,
    }


# ──────────────────────────────────────────────────────────────
# BACKGROUND: Asynchrones Grading (Laeuft im Hintergrund)
# ──────────────────────────────────────────────────────────────

def _discard_submission(session: Session, submission: Submission) -> None:
    """Einreichung vollständig verwerfen (DB + Platte) → sie zählt
    nirgendwo mehr als Versuch. Wird bei manuellem Abbruch (cancel) und
    bei fehlgeschlagenem Grading (LLM-Fehler/Timeout) verwendet."""
    for fb in list(submission.feedback_list):
        session.delete(fb)
    for run in session.exec(
        select(WorkspaceRun).where(WorkspaceRun.submission_id == submission.id)
    ).all():
        run.submission_id = None
    # Handschrift-Protokoll-Zeilen lösen (FK, sonst schlägt das Löschen
    # fehl und die Einreichung bleibt als PENDING-Versuch hängen)
    session.exec(
        update(HandwritingConversion)
        .where(HandwritingConversion.submission_id == submission.id)
        .values(submission_id=None)
    )
    if submission.workspace_snapshot:
        # Snapshot (data/submissions/{id}/) von der Platte räumen
        shutil.rmtree(SUBMISSION_DIR / str(submission.id), ignore_errors=True)
    elif submission.upload_file:
        # Upload-Datei + Extraktions-Cache von der Platte räumen
        upload_service.cleanup_submission(submission.id, submission.upload_file)
    session.delete(submission)
    session.commit()


async def _run_grading_background(
    task_id: int,
    submission_id: int,
    attempt_number: int,
):
    """
    Fuehrt das Grading in einem eigenen asyncio-Task aus.
    Verwendet eine eigene DB-Session, um Konflikte mit anderen
    Requests zu vermeiden.
    """
    from database.base import engine
    try:
        with Session(engine) as bg_session:
            task = bg_session.get(Task, task_id)
            submission = bg_session.get(Submission, submission_id)
            if not task or not submission:
                return

            result = await grading_service.grade_submission(
                task, submission, bg_session,
            )
            # Glocke: Student ueber das fertige Feedback informieren
            notifications.notify_llm_feedback(
                session=bg_session,
                course_id=task.course_id,
                student_id=submission.student_id,
                task_id=task.id,
                task_title=task.title,
                points=float(result.get("points", 0) or 0),
                max_points=float(result.get("max_points", 0) or 0),
            )
    except Exception as e:
        # Grading-Fehler (z. B. LLM-Timeout): Einreichung wird verworfen,
        # damit sie NICHT als Versuch zählt. Der Student wird per Glocke
        # informiert. (CancelledError wird hier NICHT gefangen — den
        # Abbruch räumt cancel_grading() selbst auf.)
        logger.exception("Grading fehlgeschlagen (submission %s)", submission_id)
        try:
            with Session(engine) as err_session:
                sub = err_session.get(Submission, submission_id)
                if sub and sub.id is not None:
                    task = err_session.get(Task, task_id)
                    if task:
                        # Glocke: Student ueber den Fehler informieren
                        notifications.notify_llm_feedback(
                            session=err_session,
                            course_id=task.course_id,
                            student_id=sub.student_id,
                            task_id=task.id,
                            task_title=task.title,
                            points=0.0,
                            max_points=0.0,
                            success=False,
                            error=str(e)[:300],
                        )
                    _discard_submission(err_session, sub)
        except Exception:
            logger.exception(
                "Aufräumen nach Grading-Fehler (submission %s) fehlgeschlagen",
                submission_id,
            )


# ──────────────────────────────────────────────────────────────
# CANCEL: Laufendes Grading abbrechen (Einreichung wird verworfen)
# ──────────────────────────────────────────────────────────────

@router.post("/submissions/{submission_id}/cancel")
async def cancel_grading(
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Bricht ein laufendes LLM-Grading ab und loescht die Einreichung,
    damit sie NICHT als Versuch gezaehlt wird.

    Nur moeglich, waehrend der Status PENDING ist (Grading laeuft noch).
    Danach (graded/overridden) → 409.
    """
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))
    if submission.student_id != user.id:
        raise HTTPException(403, tr("No access."))
    if submission.status != SubmissionStatus.PENDING:
        raise HTTPException(409, tr("Grading has already finished — the submission counts."))

    # 1) Grading-Task stoppen und (mit Zeitlimit) auf seine Beendigung
    #    warten, damit er kein Feedback/Status mehr parallel schreibt.
    #    shield(): Beim Timeout wird nur der Wait abgebrochen, der Task
    #    räumt sich im Hintergrund auf (z. B. laufendes Workspace-Testskript
    #    in einem Thread kann nicht sofort gestoppt werden).
    grading_task = _GRADING_TASKS.pop(submission_id, None)
    if grading_task and not grading_task.done():
        grading_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(grading_task), timeout=10.0)
        except asyncio.CancelledError:
            pass  # Task abgebrochen — genau das Ziel
        except Exception:
            pass  # z. B. Timeout

    # 2) Status frisch laden: Eventuell hat das Grading parallel fertig
    #    geschrieben, bevor die Cancellation wirkte. Hat das Grading
    #    stattdessen gerade FEHLGESCHLAGEN, wurde die Einreichung
    #    bereits verworfen → zählt nicht als Versuch.
    try:
        session.refresh(submission)
    except Exception:
        session.rollback()
        gone = session.exec(
            select(Submission).where(Submission.id == submission_id)
        ).first()
        if gone:
            raise HTTPException(409, tr("Grading has already finished — the submission counts."))
        return {
            "message": tr("Cancelled — this submission does not count as an attempt."),
        }
    if submission.status != SubmissionStatus.PENDING:
        raise HTTPException(409, tr("Grading has already finished — the submission counts."))

    # 3) Einreichung verwerfen → wird nirgendwo mehr als Versuch gezählt.
    _discard_submission(session, submission)

    return {
        "message": tr("Cancelled — this submission does not count as an attempt."),
    }


# ──────────────────────────────────────────────────────────────
# POLLING: Ergebnis abfragen
# ──────────────────────────────────────────────────────────────

def _auto_read_llm_feedback(session: Session, user: User, task: Task) -> None:
    """Glocke: Wer das Ergebnis abruft, hat es gesehen → Auto-Read + SSE.

    Link-Match: notify_llm_feedback speichert die Ergebnis-Seite als Link
    (/courses/{cid}/tasks/{tid}) — dieselbe Formatierung beidseits.
    """
    try:
        result = session.exec(
            update(Notification)
            .where(Notification.user_id == user.id)
            .where(Notification.type == "llm_feedback")
            .where(Notification.link == f"/courses/{task.course_id}/tasks/{task.id}")
            .where(Notification.read_at.is_(None))
            .values(read_at=datetime.now())
        )
        session.commit()
        if result.rowcount:
            notifications.notify_read(user.id)  # type: ignore[arg-type]
    except Exception:
        session.rollback()


@router.get("/submissions/{submission_id}/result")
async def get_submission_result(
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Polling-Endpoint: Prueft Status und gibt Ergebnis zurueck,
    sobald das Grading abgeschlossen ist.

    Rueckgabe:
        pending:  { "status": "pending", "message": "..." }
        graded:   Vollstaendiges Ergebnis mit Punkten, Feedback, etc.
    """
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))

    # Zugriffskontrolle
    if submission.student_id != user.id:
        raise HTTPException(403, tr("No access."))

    task = session.get(Task, submission.task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    if submission.status.value == "pending":
        # Grading läuft noch. (Fehlgeschlagenes Grading liefert 404:
        # die Einreichung wurde verworfen und zählt nicht als Versuch.)
        return {
            "status": "pending",
            "submission_id": submission.id,
            "attempt_number": submission.attempt_number,
            "message": tr("Grading solution... please wait."),
        }

    _auto_read_llm_feedback(session, user, task)
    return _build_graded_result(submission, task, user, session)


def _build_graded_result(submission: Submission, task: Task, user: User,
                         session: Session) -> dict:
    """Vollständiges Ergebnis-Payload für eine abgeschlossene Einreichung
    (Punkte, Versuche, Gruppen-Durchschnitt).

    Wird vom Polling-Endpoint (LLM-Grading) UND vom synchronen
    MC-Grading beim Submit verwendet.
    """
    # Find latest points (from most recent submission)
    existing = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    total_attempts = len(existing)

    # Latest points = Punktzahl der neuesten Einreichung
    latest_points = 0.0
    if existing:
        latest_sub = existing[0]  # newest
        human_points = 0.0
        llm_points = 0.0
        override_exists = False
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                human_points = max(human_points, fb.points_earned)
                override_exists = True
            else:
                llm_points = max(llm_points, fb.points_earned)
        latest_points = human_points if override_exists else llm_points

    points = 0.0
    comment = ""
    all_feedback = submission.feedback_list
    if all_feedback:
        # Take the most recent LLM feedback
        latest = max(all_feedback, key=lambda f: f.created_at)
        points = latest.points_earned
        comment = latest.comment

    response = {
        "status": submission.status.value,
        "submission_id": submission.id,
        "attempt_number": submission.attempt_number,
        "total_attempts": total_attempts,
        "submitted_at": utc_iso(submission.submitted_at) or "",
        "points": points,
        "latest_points": latest_points,
        "max_points": task.max_points,
        "max_attempts": task.max_attempts,
        "comment": comment,
    }

    # Remaining attempts
    if task.max_attempts:
        response["remaining_attempts"] = task.max_attempts - total_attempts

    # Gruppen-Durchschnitt: Alle Kursstudenten zählen (ohne Abgabe = 0 Punkte)
    course_students = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == task.course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()
    group_scores = []
    for gm in course_students:
        gm_subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id == gm.user_id)
            .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
        ).all()
        if gm_subs:
            gm_latest = gm_subs[0]
            gm_human = 0.0
            gm_llm = 0.0
            gm_override = False
            for fb in gm_latest.feedback_list:
                if fb.source == FeedbackSource.HUMAN:
                    gm_human = max(gm_human, fb.points_earned)
                    gm_override = True
                else:
                    gm_llm = max(gm_llm, fb.points_earned)
            group_scores.append(gm_human if gm_override else gm_llm)
        else:
            group_scores.append(0.0)
    task_group_avg = round(sum(group_scores) / len(group_scores), 1) if group_scores else 0.0

    response["task_group_avg"] = task_group_avg
    return response


# =================================================================
# WORKSPACE-ABGABEN (read-only Ansicht des Snapshot je Einreichung)
#
# Student (eigene Abgaben) und Tutor/PROF (Review) sehen nachträglich
# den Workspace-Stand beim Einreichen: Dateibaum + Editor, ohne
# Terminals/Ports/Aufgabenstellung.
# =================================================================

def _load_submission_workspace(
    submission_id: int, session: Session, user: User
) -> tuple[Submission, Task, str]:
    """Workspace-Einreichung mit Snapshot laden (404/403/400).

    Zugriff: der Student selbst oder PROF/Tutor/Global-Admin des Kurses
    (Tutor-Review). Liefert (Submission, Task, Snapshot-Pfad) — der Pfad
    ist dabei verifiziert (sonst HTTP-Error)."""
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))
    task = session.get(Task, submission.task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if submission.student_id != user.id:
        # Review-Zugriff: PROF/Tutor des Kurses oder Global-Admin
        allowed = user.role == GlobalUserRole.ADMIN
        if not allowed:
            membership = session.exec(
                select(UserCourse)
                .where(UserCourse.user_id == user.id)
                .where(UserCourse.course_id == task.course_id)
            ).first()
            allowed = bool(
                membership
                and membership.role_in_course
                in (CourseRole.PROF, CourseRole.TUTOR)
            )
        if not allowed:
            raise HTTPException(403, tr("Access to your own submissions only."))
    snapshot = submission.workspace_snapshot
    if task.task_type.value != "workspace" or not snapshot:
        raise HTTPException(400, tr("No workspace snapshot available."))
    return submission, task, snapshot


def _read_readonly_task_file(session: Session, task: Task,
                             path: str) -> Optional[bytes]:
    """Read-only-Mount-Datei aus dem Server-Task-Dir lesen.

    Liefert None, wenn der Pfad keine read-only Task-Datei ist (oder die
    Datei auf der Platte fehlt) — dann greift kein Fallback."""
    row = workspace_service.get_task_file(session, task, path)
    if not row:
        return None
    fm = workspace_service.folder_map(session, task)
    if effective_file_access(path, row.access, fm) != "readonly":
        return None
    p = file_disk_path(task.id, path)
    if not p.is_file():
        return None
    return p.read_bytes()


@router.get("/submissions/{submission_id}/workspace/files")
async def submission_workspace_files(
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Dateibaum des Workspace-Snapshots (read-only, Stand bei Einreichung)."""
    _submission, task, snapshot = _load_submission_workspace(submission_id, session, user)
    try:
        raw = await asyncio.to_thread(snapshot_list_files, snapshot)
    except (OSError, tarfile.TarError, EOFError, zlib.error, ValueError):
        raise HTTPException(422, tr("Snapshot not readable (file corrupted?)."))
    # Zugriffs-Klassen + Sortierung aus der Task-DB (gleiche Baum-Icons
    # wie im Live-Workspace); Dateien, die nicht mehr in der Task gepflegt
    # werden, fallen auf edit zurück.
    fm = workspace_service.folder_map(session, task)
    file_rows = {f.path: f
                 for f in workspace_service.task_files(session, task)}
    # Read-only-Mount-Dateien (Skripte, Datasets …) liegen NICHT im
    # Snapshot (im Container ist es ein separater ro-Mount) — sie werden
    # aus dem Task-Dir auf dem Server ergänzt (aktuelle Fassung, kein
    # zusätzlicher Speicher). Im Snapshot vorhandene Pfade gewinnen.
    snap_paths = {f["path"] for f in raw}
    for row in file_rows.values():
        if row.path in snap_paths:
            continue
        if effective_file_access(row.path, row.access, fm) != "readonly":
            continue
        dp = file_disk_path(task.id, row.path)
        if not dp.is_file():
            continue
        is_binary = False
        try:
            with open(dp, "rb") as fh:
                is_binary = b"\x00" in fh.read(1024)
            raw.append({"path": row.path, "size": dp.stat().st_size,
                        "is_binary": is_binary})
        except OSError:
            continue
    for f in raw:
        p = f["path"]
        row = file_rows.get(p)
        f["access"] = effective_file_access(p, row.access if row else None, fm)
        f["file_access"] = row.access if row else None
        f["sort_order"] = row.sort_order if row else None
    # Ordner: explizite Klassen-Zeilen der Task + alle Teilverzeichnisse
    # aus den Snapshot-Pfaden (leere Ordner bleiben sichtbar).
    folder_paths = set(fm)
    for f in raw:
        parts = f["path"].split("/")
        for i in range(1, len(parts)):
            folder_paths.add("/".join(parts[:i]))
    out_folders = [{
        "path": p,
        "access": effective_folder_access(p, fm),
        "own": fm.get(p),
    } for p in sorted(folder_paths)
        if effective_folder_access(p, fm) != "hidden"]
    return JSONResponse(
        content={
            "files": raw,
            "folders": out_folders,
            "folder_order": workspace_service.order_map(session, task),
            "total": sum(f["size"] for f in raw),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/submissions/{submission_id}/workspace/files/{path:path}")
async def submission_workspace_file(
    submission_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Datei-Inhalt aus dem Snapshot (für den Editor). Binarys: octet-stream."""
    _submission, task, snapshot = _load_submission_workspace(submission_id, session, user)
    p = _safe_ws_path(path)
    try:
        data = await asyncio.to_thread(snapshot_read_file, snapshot, p)
    except (OSError, tarfile.TarError, EOFError, zlib.error, ValueError):
        raise HTTPException(422, tr("Snapshot not readable (file corrupted?)."))
    if data is None:
        # Fallback: Read-only-Mount-Dateien fehlen im Snapshot → aus dem
        # Server-Task-Dir (aktuelle Fassung) laden.
        data = await asyncio.to_thread(_read_readonly_task_file, session, task, p)
    if data is None:
        raise HTTPException(404, tr("File not found."))
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large for the editor (max. 50 MB)."))
    is_binary = b"\x00" in data[:1024]
    headers = {"Cache-Control": "no-store"}
    if is_binary:
        headers["Content-Disposition"] = f'attachment; filename="{p.split("/")[-1]}"'
    return Response(
        content=data,
        media_type="application/octet-stream" if is_binary else "text/plain; charset=utf-8",
        headers=headers,
    )


# =================================================================
# FEEDBACK & PUNKTE
# =================================================================

@router.get("/courses/{course_id}/my-submissions")
async def get_my_submissions(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Alle eigenen Einreichungen im Kurs."""
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(403, tr("Not a course member."))

    tasks = session.exec(
        select(Task).where(Task.course_id == course_id)
    ).all()

    my_submissions = []
    for task in tasks:
        subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id == user.id)
            .order_by(Submission.submitted_at.desc())
        ).all()

        if not subs:
            continue

        latest_sub = subs[0]  # newest (already ordered desc)
        human_points = 0.0
        llm_points = 0.0
        override_exists = False
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                human_points = max(human_points, fb.points_earned)
                override_exists = True
            else:
                llm_points = max(llm_points, fb.points_earned)
        latest_points = human_points if override_exists else llm_points


        my_submissions.append({
            "task_id": task.id,
            "task_title": task.title,
            "max_points": task.max_points,
            "latest_points": latest_points,
            "attempt_count": len(subs),
        })

    return {
        "course_id": course_id,
        "submissions": my_submissions,
    }


def _filter_status(tasks: list[Task], session: Session, user_id: int, status_filter: str) -> list[Task]:
    """Aufgaben nach Bearbeitungsstatus filtern (komma-getrennte Werte, UND-verknüpft).

    'open': noch bearbeitbar (Restversuche vorhanden, Deadline nicht abgelaufen, Kurs nicht archiviert).
    'processed': mindestens eine eigene Einreichung vorhanden.
    'unprocessed': keine eigene Einreichung vorhanden.
    """
    statuses = {s for s in status_filter.split(",") if s}
    result = []
    for t in tasks:
        used = session.exec(
            select(Submission)
            .where(Submission.task_id == t.id)
            .where(Submission.student_id == user_id)
        ).all()
        if "processed" in statuses and not used:
            continue
        if "unprocessed" in statuses and used:
            continue
        if "open" in statuses:
            if deadline_expired(t.deadline) or enrollment_service.is_archived(t.course):
                continue
            if t.max_attempts is not None and len(used) >= t.max_attempts:
                continue
        result.append(t)
    return result


def _course_points(session: Session, course_id: int, user_id: int, all_tasks) -> tuple:
    """Batched: alle Einreichungen (Kurs-Aufgaben x alle Kurs-Studenten) in
    2 Queries. → (student_members, pair_count, pair_latest, fb_by_sub, points_for(sid, tid))."""
    student_members = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()
    student_ids = [m.user_id for m in student_members]
    if user_id not in student_ids:
        student_ids.append(user_id)
    # ALLLE sichtbaren Tasks (nicht nur die gefilterten): die Challenges
    # haben eigene Tasks-Mengen, unabhängig vom Seiten-Filter.
    task_ids = [t.id for t in all_tasks]

    pair_count: dict[tuple[int, int], int] = {}   # Anzahl Versuche je (Student, Aufgabe)
    pair_latest: dict[tuple[int, int], int] = {}   # id der neuesten Einreichung je Paar
    if task_ids and student_ids:
        rows = session.execute(
            select(
                Submission.student_id,
                Submission.task_id,
                Submission.id,
                Submission.submitted_at,
            )
            .where(Submission.task_id.in_(task_ids))  # type: ignore[attr-defined]
            .where(Submission.student_id.in_(student_ids))  # type: ignore[attr-defined]
            .order_by(Submission.submitted_at.asc(), Submission.id.asc())  # type: ignore[attr-defined]
        ).all()
        for _sid, _tid, _sub_id, _sub_at in rows:
            key = (_sid, _tid)
            pair_count[key] = pair_count.get(key, 0) + 1
            pair_latest[key] = _sub_id  # aufsteigend → letztes gewinnt

    latest_ids = list(pair_latest.values())
    fb_by_sub: dict[int, list[Feedback]] = {}
    if latest_ids:
        for fb in session.exec(
            select(Feedback).where(Feedback.submission_id.in_(latest_ids))  # type: ignore[attr-defined]
        ).all():
            fb_by_sub.setdefault(fb.submission_id, []).append(fb)

    def _points_for(sid: int, tid: int) -> float:
        latest_id = pair_latest.get((sid, tid))
        if latest_id is None:
            return 0.0
        hp = lp = 0.0
        ov = False
        for fb in fb_by_sub.get(latest_id, []):
            if fb.source == FeedbackSource.HUMAN:
                hp = max(hp, fb.points_earned)
                ov = True
            else:
                lp = max(lp, fb.points_earned)
        return hp if ov else lp

    return student_members, pair_count, pair_latest, fb_by_sub, _points_for


def _course_challenges(session: Session, course_id: int, user_id: int, all_tasks,
                       student_members, pair_count, _points_for) -> list[dict]:
    """Challenges (benannte Filter — eigene Tasks-Menge aus all_tasks,
    dieselben Statistik-Formeln wie my-points; s. docs/LLM-plans/challenges.md)."""
    challenges_out = []
    challenges = session.exec(
        select(Challenge)
        .where(Challenge.course_id == course_id)  # type: ignore[arg-type]
        .order_by(Challenge.display_order, Challenge.name.collate("NOCASE"))  # type: ignore[union-attr]
    ).all()
    for ch in challenges:
        ch_tasks = [t for t in all_tasks if task_matches_challenge(t, ch.filter_text, ch.type_filter)]
        if not ch_tasks:
            continue  # keine matchenden Tasks → für Studenten unsichtbar
        ch_max = sum(t.max_points for t in ch_tasks)
        ch_total = sum(_points_for(user_id, t.id) for t in ch_tasks)
        ch_other_scores = [
            sum(_points_for(m.user_id, t.id) for t in ch_tasks)
            for m in student_members
            if m.user_id != user_id
        ]
        ch_below = sum(1 for s in ch_other_scores if s < ch_total)
        ch_equal = sum(1 for s in ch_other_scores if s == ch_total)
        ch_percentile = round((ch_below + 0.5 * ch_equal) / len(ch_other_scores) * 100) if ch_other_scores else 100
        ch_all = ch_other_scores + [ch_total]
        ch_avg = round(sum(ch_all) / len(ch_all), 1)
        # Abgeschlossen: jede Aufgabe hat Deadline verstrichen, alle Versuche
        # verbraucht oder volle Punktzahl (→ Client: eingeklappte Sektion)
        ch_completed = all(
            deadline_expired(t.deadline)
            or (t.max_attempts is not None and pair_count.get((user_id, t.id), 0) >= t.max_attempts)
            or _points_for(user_id, t.id) >= t.max_points
            for t in ch_tasks
        )
        challenges_out.append({
            "id": ch.id,
            "name": ch.name,
            "total_points": round(ch_total, 1),
            "max_points": ch_max,
            "percentage": round(ch_total / ch_max * 100, 1) if ch_max else 0,
            "course_percentile": ch_percentile,
            "group_avg": ch_avg,
            "completed": ch_completed,
            # Client: Klick auf die Challenge setzt diesen Filter (Suche + Typ)
            "filter_text": ch.filter_text or "",
            "type_filter": ch.type_filter or "",
        })

    return challenges_out


@router.get("/courses/{course_id}/my-points")
async def get_my_points(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Punkteübersicht und Aufgabenliste für alle (gefilterten) Aufgaben im Kurs."""
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(403, tr("No access."))

    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    # Filter aus Query-Parametern
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()
    status_filter = request.query_params.get("status", "").strip()

    all_tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all()
    tasks = all_tasks

    if filter_text:
        tasks = [t for t in tasks if multi_keyword_matches(t.title, filter_text)]
    type_values = parse_type_filter(type_filter)
    if type_values:
        tasks = [t for t in tasks if t.task_type.value in type_values]
    if status_filter:
        tasks = _filter_status(tasks, session, user.id, status_filter)

    student_members, pair_count, pair_latest, fb_by_sub, _points_for = _course_points(
        session, course_id, user.id, all_tasks)

    task_list = []
    total_points = 0.0
    max_points = 0
    for task in tasks:
        max_points += task.max_points
        my_points = _points_for(user.id, task.id)
        total_points += my_points
        latest_id = pair_latest.get((user.id, task.id))
        task_list.append({
            "id": task.id,
            "title": task.title,
            "task_type": task.task_type.value,
            "max_points": task.max_points,
            "max_attempts": task.max_attempts,
            "attempts_used": pair_count.get((user.id, task.id), 0),
            "deadline": deadline_iso(task.deadline),
            "my_points": my_points,
            "has_feedback": bool(fb_by_sub.get(latest_id, [])) if latest_id is not None else False,
        })

    # Perzentil: Gesamtpunkte der anderen Studenten über die gefilterten Aufgaben
    other_total_scores = [
        sum(_points_for(m.user_id, t.id) for t in tasks)
        for m in student_members
        if m.user_id != user.id
    ]

    below = sum(1 for s in other_total_scores if s < total_points)
    equal = sum(1 for s in other_total_scores if s == total_points)
    if other_total_scores:
        course_percentile = round((below + 0.5 * equal) / len(other_total_scores) * 100)
    else:
        course_percentile = 100

    # Gruppen-Durchschnitt
    all_scores = other_total_scores + [total_points]
    group_avg = round(sum(all_scores) / len(all_scores), 1)

    challenges_out = _course_challenges(
        session, course_id, user.id, all_tasks, student_members, pair_count, _points_for)

    return {
        "total_points": round(total_points, 1),
        "max_points": max_points,
        "percentage": round(total_points / max_points * 100, 1) if max_points else 0,
        "course_percentile": course_percentile,
        "group_avg": group_avg,
        "tasks": task_list,
        "challenges": challenges_out,
    }


@router.get("/my-challenges")
def get_my_challenges(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Challenges aller Kurse, in denen der User Student ist (Dashboard)."""
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
        .order_by(UserCourse.id.desc())  # type: ignore[union-attr]  # wie Dashboard-Kurskarten
    ).all()
    out = []
    for m in memberships:
        course = session.get(Course, m.course_id)
        if not course or not session.exec(
            select(Challenge.id).where(Challenge.course_id == m.course_id)  # type: ignore[arg-type]
        ).first():
            continue  # ohne Challenges keine Punkte-Queries
        all_tasks = session.exec(
            select(Task)
            .where(Task.course_id == m.course_id)
            .where(Task.is_visible == True)  # noqa: E712
        ).all()
        members, pair_count, _pl, _fb, points_for = _course_points(session, m.course_id, user.id, all_tasks)
        for ch in _course_challenges(session, m.course_id, user.id, all_tasks, members, pair_count, points_for):
            out.append({**ch, "course_id": course.id, "course_name": course.name})
    return {"challenges": out}


# =================================================================
# FOTO -> LATEX KONVERTIERUNG
# =================================================================

def _resolve_handwriting_task(
    session: Session, user: User, raw_task_id
) -> tuple[Optional[int], Optional[int]]:
    """task_id aus dem Request validieren → (task_id, course_id) oder (None, None).

    Nur Aufgaben eines Kurses, in dem der User Mitglied ist, werden übernommen.
    """
    try:
        task_id = int(raw_task_id) if raw_task_id is not None else None
    except (TypeError, ValueError):
        return None, None
    if task_id is None:
        return None, None
    task = session.get(Task, task_id)
    if not task or not _check_course_access(session, user, task.course_id):
        return None, None
    return task.id, task.course_id


def _record_handwriting_conversion(
    user_id: Optional[int],
    course_id: Optional[int],
    task_id: Optional[int],
    source: str,
    success: bool,
    latency_ms: int,
    image_kb: int,
) -> None:
    """Hängt einen Eintrag an das Handschrift-Nutzungsprotokoll an.

    Eigene Session (die Request-Session wurde vor dem LLM-Call zurückgesetzt).
    Fehler beim Protokollieren dürfen die Konvertierung nie scheitern lassen.
    """
    if user_id is None:
        return
    try:
        with Session(engine) as log_session:
            log_session.add(HandwritingConversion(
                user_id=user_id,
                course_id=course_id,
                task_id=task_id,
                source=source,
                success=success,
                latency_ms=latency_ms,
                image_kb=image_kb,
            ))
            log_session.commit()
    except Exception as e:
        logger.warning(f"Handschrift-Protokoll: Eintrag konnte nicht gespeichert werden: {e}")


def _link_handwriting_conversions(session: Session, user_id: int, task_id: int, submission_id: int) -> None:
    """Ordnet alle noch offenen Konvertierungen (submission_id IS NULL) dieses
    Users für diese Aufgabe der gerade erzeugten Einreichung zu."""
    try:
        session.exec(
            update(HandwritingConversion)
            .where(HandwritingConversion.user_id == user_id)
            .where(HandwritingConversion.task_id == task_id)
            .where(HandwritingConversion.submission_id.is_(None))  # type: ignore[union-attr]
            .values(submission_id=submission_id)
        )
        session.commit()
    except Exception as e:
        session.rollback()
        logger.warning(f"Handschrift-Protokoll: Verknüpfung mit Einreichung {submission_id} fehlgeschlagen: {e}")


@router.post("/latex-from-image")
async def latex_from_image(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Konvertiert ein Foto (Base64) einer handgeschriebenen Notiz mit Formeln
    in Markdown mit LaTeX-Code via LLM.
    """
    body = await request.json()
    image_base64 = body.get("image_base64", "")
    mime_type = body.get("mime_type", "image/png")

    if not image_base64:
        raise HTTPException(400, tr("No image provided."))

    # Kontext fürs Nutzungs-Protokoll (optional, ältere Clients senden ihn nicht).
    # Ein ungültiger/fremder task_id-Wert führt NICHT zum Fehler — die
    # Konvertierung läuft weiter, protokolliert wird dann ohne Aufgabenbezug.
    log_task_id, log_course_id = _resolve_handwriting_task(session, user, body.get("task_id"))
    log_source = body.get("source") if body.get("source") in ("photo", "draw") else "unknown"

    # Resolve effektive LLM-Config (wird vom LLM-Service genutzt)
    llm_cfg = get_effective_llm_config(session)

    # DB-Connection vor dem langen LLM-Call freigeben (sonst hält die
    # Session sie die gesamte Generierung; s. database/base.py). Der
    # Rollback beendet nur das Read-Transaction — ORM-Objekte bleiben nutzbar.
    session.rollback()

    result = await llm_service.convert_image_to_latex(
        image_base64=image_base64,
        mime_type=mime_type,
        config=llm_cfg,
    )

    _record_handwriting_conversion(
        user_id=user.id,
        course_id=log_course_id,
        task_id=log_task_id,
        source=log_source,
        success=bool(result.get("success")),
        latency_ms=int(result.get("latency_ms", 0) or 0),
        image_kb=len(image_base64) * 3 // 4 // 1024,
    )

    if not result.get("success"):
        raise HTTPException(500, tr("LLM error: {error}", error=result.get('error') or tr("Unknown error")))

    return {
        "latex": result.get("data", {}).get("latex", ""),
        "latency_ms": result.get("latency_ms", 0),
    }


# =================================================================
# SOKRATISCHE HINWEISE (Hints)
# =================================================================

class HintRequest(SQLModel):
    question: str
    current_solution: str = ""


@router.post("/tasks/{task_id}/hints")
async def request_hint(
    task_id: int,
    hint_request: HintRequest,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Student fragt einen sokratischen Hinweis bei.

    Das LLM bekommt Kontext (Aufgabenstellung, Musterloesung, aktuelle Loesung,
    vorherige Submissions mit Feedback, Hinweisverlauf) und antwortet in
    sokratischer Weise, ohne die Loesung zu verraten.
    """
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    if not task.hints_enabled:
        raise HTTPException(403, tr("Hints are disabled for this task."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()

    if not membership:
        raise HTTPException(403, tr("No access to this task."))
    _assert_open_for_students(session, user, task)

    # Sammle Hinweise-Verlauf (letzte 5) fuer Kontext
    hint_history = session.exec(
        select(HintExchange)
        .where(HintExchange.task_id == task.id)
        .where(HintExchange.student_id == user.id)
        .order_by(HintExchange.created_at.desc())  # type: ignore[attr-defined]
    ).all()

    hint_history_text = ""
    if hint_history:
        lines = []
        for i, he in enumerate(hint_history[:5]):
            lines.append(f"Frage {i+1}: {he.question}")
            lines.append(f"Antwort {i+1}: {he.llm_response}")
            lines.append("")
        hint_history_text = "\n".join(lines)

    # Sammle vorherige Submissions mit Feedback
    prev_submissions = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()

    prev_submissions_text = ""
    if prev_submissions:
        lines = []
        for sub in prev_submissions[:5]:
            solution_text = sub.solution
            lines.append(f"Abgabe #{sub.attempt_number}: {solution_text[:500]}")
            for fb in sub.feedback_list:
                lines.append(f"  Feedback: {fb.comment}")
                lines.append(f"  Punkte: {fb.points_earned}/{task.max_points}")
            lines.append("")
        prev_submissions_text = "\n".join(lines)

    # Erstelle HintExchange-Eintrag
    hint_exchange = HintExchange(
        task_id=task.id,
        student_id=user.id,
        question=hint_request.question,
        current_solution=hint_request.current_solution,
    )
    session.add(hint_exchange)
    session.commit()
    session.refresh(hint_exchange)

    # Resolve effektive LLM-Config
    llm_cfg = get_effective_llm_config(session)

    # Kursweit identischer KURS-KONTEXT (sichtbare Kapitel inkl. Label-Index +
    # sichtbare Medien) GANZ VORNE im Prompt → KV-Cache-Wiederverwendung
    # über Aufgaben/Studierende/Skript-Fragen (s. services/llm_context.py).
    course_context = student_course_context(session, task.course_id)

    # Multiple-Choice: Die Auswahlfragen stehen NICHT in der
    # Aufgabenstellung (sondern in mc_data) — ohne Kontext wuerde das LLM
    # gar nicht wissen, worum es geht. Fragen (ohne Correct-Flag) und die
    # korrekten Antworten als Musterloesung — alles NUR LLM-seitig, dem
    # Studenten wird nichts davon angezeigt.
    mc_context = ""
    mc_model_solution = ""
    if task.task_type == TaskType.MC and task.mc_data:
        try:
            mc = parse_mc_data(task.mc_data)
            q_lines = []
            sol_lines = []
            for qi, q in enumerate(mc["questions"]):
                opts = " | ".join(
                    f"{chr(ord('A') + oi)}: {o['text']}"
                    for oi, o in enumerate(q["options"])
                )
                sel = "mehrere richtig" if q["multi_select"] else "genau eine richtig"
                q_lines.append(
                    f"Frage {qi + 1} ({q['points']} P, {sel}): {q['question']}\n"
                    f"Optionen: {opts}"
                )
                correct = ", ".join(
                    f"{chr(ord('A') + oi)} (\u201e{o['text']}\u201c)"
                    for oi, o in enumerate(q["options"]) if o["correct"]
                )
                sol_lines.append(f"Frage {qi + 1}: {correct}")
            mc_context = (
                "AUFGABENTYP MULTIPLE CHOICE: Die Aufgabe besteht aus den "
                "folgenden Auswahlfragen. Der Student sieht die Optionen in "
                "zufaellig gemischter Reihenfolge und OHNE Buchstaben-Labels.\n"
                "WICHTIG: Verweise im Hinweis auf Optionen NIEMALS mit "
                "Buchstaben (A/B/C), sondern per Textausschnitt.\n\n"
                "MC-FRAGEN:\n" + "\n\n".join(q_lines)
            )
            mc_model_solution = "Korrekte Antworten:\n" + "\n".join(sol_lines)
        except McValidationError:
            pass

    # Workspace: aktueller Code für den Hinweis. DB-Teile VOR dem Rollback
    # sammeln (Agent-Auswahl + Access-Filter) — die langsamen Agent-Reads
    # bzw. Sleep-Backup-Tar-Extraktion laufen danach ohne offene Session.
    ws_agent = None
    ws_folder_map: dict[str, str] = {}
    ws_file_access: dict[str, str] = {}
    if task.task_type.value == "workspace":
        ws_agent = workspace_service.pick_task_agent(session, task)
        ws_folder_map = workspace_service.folder_map(session, task)
        ws_file_access = {
            f.path: f.access for f in workspace_service.task_files(session, task)
        }

    # DB-Connection vor dem langen LLM-Call freigeben (sonst hält die
    # Session sie die gesamte Generierung; s. database/base.py). Der
    # Rollback beendet nur das Read-Transaction — ORM-Objekte bleiben nutzbar.
    session.rollback()

    # Workspace: Code-Kontext bauen (live Container → Sleep-Backup).
    # Nichts lesbar (z. B. Workspace gestoppt) → explizite Nachricht,
    # damit das LLM den Studenten auf den Workspace-Start hinweist,
    # statt blind ohne Code zu antworten.
    ws_files_context = ""
    if task.task_type.value == "workspace":
        ws_files, ws_code_readable = await asyncio.to_thread(
            workspace_service.hint_file_context, task, user.id,
            ws_agent, ws_folder_map, ws_file_access)
        if ws_files:
            ws_files_context = (
                "AKTUELLE CODE-DATEIEN DES STUDENTEN (Workspace, aktueller "
                "Stand — nur studentensichtbare Dateien):\n" + ws_files
            )
        elif not ws_code_readable:
            ws_files_context = (
                "CODE DES STUDENTEN NICHT VERFÜGBAR: Der aktuelle Code "
                "konnte nicht geladen werden, weil der Workspace nicht "
                "läuft (oder nicht lesbar ist). Falls du den Code "
                "benötigst, um die Frage zu beantworten, fordere den "
                "Studenten auf, den Workspace zu starten (▶ Starten) "
                "und danach erneut zu fragen."
            )

    # Rufe LLM fuer sokratischen Hinweis auf
    result = await llm_service.generate_socratic_hint(
        task_description=task.description,
        model_solution=mc_model_solution
        or task.model_solution
        or "(Keine Musterloesung hintergelegt)",
        # Vorlagen-Kontext: Text-Vorlage (falls vorhanden)
        text_template=task.text_template or "",
        current_solution=hint_request.current_solution,
        previous_submissions=prev_submissions_text,
        hint_history=hint_history_text,
        student_question=hint_request.question,
        course_context=course_context,
        mc_context=mc_context,
        workspace_files=ws_files_context,
        config=llm_cfg,
    )

    if not result.get("success"):
        error_msg = result.get("error") or tr("Unknown error")
        hint_exchange.llm_response = tr("Error generating the hint: {error}", error=error_msg)
        session.commit()
        raise HTTPException(500, tr("LLM error: {error}", error=error_msg))

    # Speichere LLM-Antwort
    llm_data = result.get("data", {})
    hint_text = llm_data.get("hint", tr("Could not generate a hint."))
    hint_exchange.llm_response = hint_text
    hint_exchange.response_at = datetime.now()
    session.commit()
    session.refresh(hint_exchange)

    return {
        "id": hint_exchange.id,
        "question": hint_exchange.question,
        "llm_response": hint_text,
        "suggestion_type": llm_data.get("suggestion_type", "hint"),
        "created_at": utc_iso(hint_exchange.created_at),
        "response_at": utc_iso(hint_exchange.response_at),
        "latency_ms": result.get("latency_ms", 0),
    }


@router.get("/tasks/{task_id}/hints")
async def get_hints(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Lädt den Hinweis-Verlauf fuer eine Aufgabe."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()

    if not membership:
        raise HTTPException(403, tr("No access to this task."))

    hints = session.exec(
        select(HintExchange)
        .where(HintExchange.task_id == task.id)
        .where(HintExchange.student_id == user.id)
        .order_by(HintExchange.created_at.asc())  # type: ignore[attr-defined]
    ).all()

    return [
        {
            "id": h.id,
            "question": h.question,
            "llm_response": h.llm_response,
            "current_solution": h.current_solution,
            "created_at": utc_iso(h.created_at),
            "response_at": utc_iso(h.response_at),
        }
        for h in hints
    ]


@router.post("/courses/{course_id}/generate-report")
async def generate_student_report(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Generiert einen persönlichen Performance-Report für den Studenten via LLM.

    Sammelt alle Daten der gefilterten Aufgaben (Aufgaben, eigene Submissions,
    Feedback, Hinweise, Bearbeitungsdauer) und lässt das LLM einen strukturierten
    Markdown-Report erstellen, der dem Studenten hilft, seine Schwächen zu erkennen
    und Tipps zur Verbesserung liefert.
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(403, tr("You are not a member of this course."))

    # Filter aus Query-Parametern (identisch zu Tutor-Overview)
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()
    status_filter = request.query_params.get("status", "").strip()

    # Alle sichtbaren Aufgaben des Kurses
    tasks = list(session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all())

    if filter_text:
        tasks = [t for t in tasks if multi_keyword_matches(t.title, filter_text)]
    type_values = parse_type_filter(type_filter)
    if type_values:
        tasks = [t for t in tasks if t.task_type.value in type_values]
    if status_filter:
        tasks = _filter_status(tasks, session, user.id, status_filter)

    if not tasks:
        raise HTTPException(400, tr("No tasks found. Adjust the filter."))

    # ── Daten für das LLM sammeln ──────────────────────────────

    # Aufgaben-Informationen formatieren
    tasks_lines = []
    for t in tasks:
        tasks_lines.append(f"- **{t.title}** ({t.task_type.value}) — {t.max_points} Punkte, Max. Versuche: {t.max_attempts or 'unlimitiert'}")
        tasks_lines.append(f"  Aufgabenstellung: {t.description[:500]}")
        if t.model_solution:
            tasks_lines.append(f"  Musterlösung: {t.model_solution[:500]}")
        tasks_lines.append("")
    tasks_data = "\n".join(tasks_lines)

    # Persönliche Studentendaten formatieren (Submissions + Feedback + Hinweise)
    student_lines = []
    student_lines.append(f"Student: {user.name} ({user.username})")
    student_lines.append("")

    has_submissions = False
    for task in tasks:
        # Alle Submissions des Studenten für diese Aufgabe
        subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id == user.id)
            .order_by(Submission.submitted_at.asc())  # type: ignore[attr-defined]
        ).all()

        if not subs:
            student_lines.append(f"- **{task.title}**: Keine Einreichung")
            student_lines.append("")
            continue

        has_submissions = True
        best_points = 0.0
        total_attempts = len(subs)
        latest_sub = subs[-1]

        # Punkte aus Feedback sammeln
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                best_points = max(best_points, fb.points_earned)
            else:
                best_points = max(best_points, fb.points_earned)

        # Solve-Zeiten
        solve_times = [s.solve_time_seconds for s in subs if s.solve_time_seconds > 0]
        avg_time = sum(solve_times) / len(solve_times) if solve_times else 0
        max_time = max(solve_times) if solve_times else 0

        student_lines.append(f"- **{task.title}**:")
        student_lines.append(f"  Punkte: {best_points}/{task.max_points}, Versuche: {total_attempts}")
        if solve_times:
            student_lines.append(f"  Bearbeitungsdauer: Ø {avg_time/60:.1f}min, Max {max_time/60:.1f}min")

        # Feedback-Kommentare der letzten Submission (leere Kommentare
        # überspringen — bei MC ist der Kommentar per Design leer)
        for fb in latest_sub.feedback_list:
            if not fb.comment:
                continue
            source_label = "LLM" if fb.source == FeedbackSource.LLM else "Tutor"
            student_lines.append(f"  [{source_label}]: {fb.comment[:300]}")

        # MC: Feedback-Texte liegen in mc_result → kompakte Zusammenfassung
        # für das LLM (wird NICHT in der Feedback-UI angezeigt)
        if task.task_type.value == "mc" and latest_sub.mc_result:
            try:
                mc_lines = mc_report_summary(json.loads(latest_sub.mc_result))
                student_lines.extend("  " + ln for ln in mc_lines)
            except (json.JSONDecodeError, TypeError):
                pass

        # Hinweis-Anfragen für diese Aufgabe
        hints = session.exec(
            select(HintExchange)
            .where(HintExchange.task_id == task.id)
            .where(HintExchange.student_id == user.id)
        ).all()
        if hints:
            student_lines.append(f"  Hinweise angefragt: {len(hints)} mal")
            for h in hints[:3]:
                student_lines.append(f"    Frage: {h.question[:200]}")
                student_lines.append(f"    Antwort: {h.llm_response[:200]}")

        student_lines.append("")

    if not has_submissions:
        student_lines.append("Keine Einreichungen bei den gefilterten Aufgaben.")

    student_data = "\n".join(student_lines)

    # LLM-Config ermitteln
    llm_config = get_effective_llm_config(session, course_id)

    # DB-Connection vor dem langen LLM-Call freigeben (sonst hält die
    # Session sie die gesamte Generierung; s. database/base.py). Der
    # Rollback beendet nur das Read-Transaction — ORM-Objekte bleiben nutzbar.
    session.rollback()

    # Report generieren
    logger.info(f"Generate student report for {course.name}: {len(tasks)} tasks")
    result = await llm_service.generate_student_report(
        course_name=course.name,
        tasks_data=tasks_data,
        student_data=student_data,
        config=llm_config,
    )

    if not result["success"]:
        raise HTTPException(
            500,
            tr("Report generation failed: {error}", error=result.get('error') or tr("Unknown error")),
        )

    return {
        "success": True,
        "report": result["data"]["report"],
        "latency_ms": result["latency_ms"],
    }


# =================================================================
# WORKSPACE (Student-IDE: Dateien + Ausführung im eigenen Container)
#
# Alle Endpunkte greifen auf den EIGENEN Container des Nutzers zu
# (Key = ws-{course}-{task}-{user.id}; Tutoren-Preview via as_student
# läuft damit auf dem Container des Tutoren-Accounts).
# Im Container sichtbar: /workspace (editierbares Volumen) + je 🔒-
# Top-Level-Pfad ein ro-Bind-Mount (geteilte Datasets/Pakete). 👤-Pfade
# sind nicht gemountet und fließen nie in die Datei-API.
# =================================================================

def _safe_ws_path(path: str) -> str:
    """Pfad validieren (relativ, kein ..)."""
    p = str(path).replace("\\", "/").lstrip("/")
    if not p or any(x == ".." for x in p.split("/")):
        raise HTTPException(400, tr("Invalid file path"))
    return p


async def _load_ws_task(task_id: int, session: Session, user: User) -> Task:
    """Task laden + Kurs-Zugriff + Workspace-Typ prüfen."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if not _check_course_access(session, user, task.course_id):
        raise HTTPException(403, tr("No access to this task."))
    if task.task_type.value != "workspace":
        raise HTTPException(400, tr("Not a workspace task."))
    _assert_open_for_students(session, user, task)
    return task


def _assert_open_for_students(session: Session, user: User, task: Task) -> None:
    """Archivierter Kurs: Studis keine Workspaces/Hinweise mehr (Tutoren/Profs schon)."""
    if not enrollment_service.is_archived(task.course):
        return
    m = enrollment_service.membership(session, user.id, task.course_id)
    if m is None or m.role_in_course == CourseRole.STUDENT:
        enrollment_service.assert_not_archived(task.course)


def _ws_client_or_error(session: Session, task: Task) -> ComputeClient:
    """Gesunden Agent wählen oder 503 (degradierter Modus).
    Routing über den Engine-Pool der Aufgabe.
    Zusätzlich: Aufgabe muss lauffähig sein (Image + Engines hinterlegt),
    sonst graceful 503 — deckt alle Workspace-Endpoints ab."""
    if not workspace_service.is_enabled(session, task.course_id):
        raise HTTPException(503, tr("Workspace tasks are currently disabled."))
    not_ready = workspace_service.validate_task_ready(session, task)
    if not_ready:
        raise HTTPException(503, not_ready)
    agent = workspace_service.pick_task_agent(session, task)
    if agent is None:
        raise HTTPException(
            503, workspace_service.pick_agent_error(
                session, task.course_id, workspace_service.task_engine_names(task)))
    return workspace_service.client_for(agent)


def _agent_http(e: ComputeAgentError) -> HTTPException:
    """Agent-Fehler → HTTP-Fehler (Agent-5xx → 502)."""
    status = e.status if e.status < 500 else 502
    return HTTPException(status, e.message)


def _ws_key(task: Task, user: User) -> str:
    return workspace_key(task.course_id, task.id, user.id)


async def _ws_error_close(ws: WebSocket, message: str) -> None:
    """WS-Fehlermeldung (JSON) + Close — für die Terminal-Route."""
    try:
        await ws.send_text(json.dumps({"type": "error", "message": message}))
    except Exception:
        pass
    try:
        await ws.close(code=1011)
    except Exception:
        pass


def _ws_effective_access(session: Session, task: Task, path: str) -> str:
    """Effektive Zugriffs-Klasse eines Pfads (eigene + Ordner-Vorfahren)."""
    fm = workspace_service.folder_map(session, task)
    file_acc = {f.path: f.access
                for f in workspace_service.task_files(session, task)}
    return effective_file_access(path, file_acc.get(path), fm)


def _ws_backup_rel(task: Task, user: User) -> Optional[str]:
    """Sleep-Backup-Tar als snapshot_rel (None = nicht vorhanden).

    Read-only-Fallback für gestoppte/slepte Workspaces: die Files-
    Endpoints servieren dann aus dem Backup (Dateibaum + Inhalte),
    statt 409 zu werfen — der Student sieht seinen Stand bis zum
    ▶ Starten."""
    key = _ws_key(task, user)
    return (f"workspace_backups/{key}.tar.gz"
            if workspace_backup_tar(key).is_file() else None)


def _ws_require_writable(session: Session, task: Task, path: str) -> None:
    """Studenten schreiben nur Dateien der effektiven Klasse ✏️ edit:
    👤-Dateien existieren für sie nicht (404), 🔒-Dateien sind read-only (403)."""
    p = str(path).replace("\\", "/").lstrip("/")
    acc = _ws_effective_access(session, task, p)
    if acc == "hidden":
        raise HTTPException(404, tr("File not found."))
    if acc == "readonly":
        raise HTTPException(403, tr("This file is read-only (managed by the tutor)."))


@router.get("/tasks/{task_id}/workspace/status")
async def workspace_status(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Workspace-Status für die Lösungs-UI (Container, Preset, degraded).

    Nebeneffekt: Container wird idempotent gesichert (gestartet/erstellt).
    """
    task = await _load_ws_task(task_id, session, user)
    out = {
        "enabled": workspace_service.is_enabled(session, task.course_id),
        "degraded": False,
        "agent": None,
        "container": None,
        "error": None,
        "main_file": task.workspace_main_file,
        "timeout": task.workspace_timeout,
        "memory": task.workspace_memory,
        "assets": [],
        "disk": None,
        "ports": [],
    }
    if not out["enabled"]:
        out["degraded"] = True
        out["error"] = tr("Workspace tasks are currently disabled.")
        return out

    not_ready = workspace_service.validate_task_ready(session, task)
    if not_ready:
        out["degraded"] = True
        out["error"] = not_ready
        return out

    try:
        client = _ws_client_or_error(session, task)
    except HTTPException as e:
        out["degraded"] = True
        out["error"] = e.detail
        return out

    try:
        ws = await asyncio.to_thread(
            workspace_service.ensure_workspace, session, task, user.id)
        out["agent"] = ws.get("agent")
        out["container"] = {"state": ws.get("state"),
                            "fresh": bool(ws.get("fresh")),
                            "held": ws.get("held")}
        # Gestoppt/slept: Dateibaum/Inhalte kommen read-only aus dem
        # Sleep-Backup (falls vorhanden) — Files-Endpoints fallen
        # darauf zurück; die UI zeigt die Dateien statt "geladen …".
        if str(ws.get("state")) != "running":
            out["container"]["files_from_backup"] = (
                workspace_backup_tar(_ws_key(task, user)).is_file())
        assets = await asyncio.to_thread(client.list_assets, task.course_id, task.id)
        out["assets"] = [{"path": a.get("path"), "size": a.get("size")} for a in assets]
        # Disk-Quota-Status (Usage/Quota/over) — isoliert, damit ein
        # gemessenes Fehlverhalten den Rest des Status nicht down macht.
        try:
            out["disk"] = await asyncio.to_thread(client.disk, _ws_key(task, user))
        except ComputeAgentError:
            out["disk"] = None
        # Lauschende Ports (Preview-UI) — isoliert wie disk.
        try:
            out["ports"] = await asyncio.to_thread(
                client.ports, _ws_key(task, user))
        except ComputeAgentError:
            out["ports"] = []
    except ComputeAgentError as e:
        out["degraded"] = True
        out["error"] = e.message
    return out


@router.post("/tasks/{task_id}/workspace/ports/{port}/kill")
async def workspace_port_kill(
    task_id: int,
    port: int,
    force: bool = False,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Prozess eines lauschenden Ports beenden (Preview-UI: × beim Port).

    Ohne force: SIGTERM + 5 s Wartezeit; danach noch belegt → 409
    (UI bietet erzwungene Beendigung als zweiten Schritt an).
    force=true: SIGKILL über den ganzen Prozessbaum.
    """
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    try:
        await asyncio.to_thread(
            client.kill_port, _ws_key(task, user), port, force)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True}


@router.websocket("/tasks/{task_id}/workspace/terminal")
async def workspace_terminal(ws: WebSocket, task_id: int) -> None:
    """Terminal (PTY) im eigenen Workspace-Container.

    1:1-WS-Weiterleitung zum Agenten (Token per Query-Param). Optional
    ?cmd=<relativer Pfad>: PTY startet das Skript direkt (Play-Button
    im Dateibaum); 👤-Dateien werden abgewiesen. Protokoll:
    Binary = rohes Terminal-Input/Output · Text = Kontrolle
    ({"cols","rows"} init/resize · {"type":"exit","code"} · {"type":"error"}).
    """
    # Cookie-Auth manuell (FastAPI-WS unterstützt keine Depends)
    token = ws.cookies.get("access_token", "")
    payload = decode_access_token(token) if token else None
    user_id = payload.get("sub") if payload else None
    if not user_id:
        await ws.close(code=4401)
        return
    # WebSockets laufen nicht durch die HTTP-Sprach-Middleware
    i18n.set_lang(i18n.lang_of_user(user_id))
    await ws.accept()

    agent_url = agent_key = key = cmd_path = None
    student_id = None
    try:
        with Session(engine) as session:
            user = session.get(User, user_id)
            if user is None:
                await _ws_error_close(ws, tr("Not authenticated."))
                return
            task = await _load_ws_task(task_id, session, user)
            try:
                if not workspace_service.is_enabled(session, task.course_id):
                    raise HTTPException(
                        503, tr("Workspace tasks are currently disabled."))
                not_ready = workspace_service.validate_task_ready(session, task)
                if not_ready:
                    raise HTTPException(503, not_ready)
                agent = workspace_service.pick_task_agent(session, task)
                if agent is None:
                    raise HTTPException(
                        503, workspace_service.pick_agent_error(
                            session, task.course_id,
                            workspace_service.task_engine_names(task)))
                agent_url = agent["url"]
                agent_key = agent.get("key") or ""
            except HTTPException as e:
                await _ws_error_close(ws, str(e.detail))
                return
            key = _ws_key(task, user)
            student_id = user.id
            raw_cmd = ws.query_params.get("cmd")
            if raw_cmd:
                cmd_path = _safe_ws_path(raw_cmd)
                # 👤-Dateien existieren für den Studenten nicht;
                # readonly/edit dürfen ausgeführt werden
                # (ausführen ≠ schreiben).
                if _ws_effective_access(session, task, cmd_path) == "hidden":
                    raise HTTPException(404, tr("File not found."))
    except Exception:
        logger.warning("Workspace-Terminal: Setup fehlgeschlagen", exc_info=True)
        await _ws_error_close(ws, tr("Terminal currently unavailable."))
        return

    agent_token = make_token(agent_key, f"ws:{key}",
                             task_id=task_id, student_id=student_id)
    uri = (agent_url.replace("https://", "wss://")
                  .replace("http://", "ws://").rstrip("/")
           + f"/workspaces/{key}/terminal"
           + f"?token={quote(agent_token, safe='')}"
           + (f"&cmd={quote(cmd_path, safe='')}" if cmd_path else ""))
    try:
        async with websockets.connect(uri, max_size=None, open_timeout=10) as up:
            async def _browser_to_agent() -> None:
                try:
                    while True:
                        msg = await ws.receive()
                        mtype = msg.get("type")
                        if mtype == "websocket.disconnect":
                            return
                        if mtype != "websocket.receive":
                            continue
                        if msg.get("bytes") is not None:
                            await up.send(msg["bytes"])
                        elif msg.get("text") is not None:
                            await up.send(msg["text"])
                except WebSocketDisconnect:
                    pass
                except Exception:
                    pass

            async def _agent_to_browser() -> None:
                try:
                    async for msg in up:
                        if isinstance(msg, (bytes, bytearray)):
                            await ws.send_bytes(bytes(msg))
                        else:
                            await ws.send_text(msg)
                except Exception:
                    pass

            t1 = asyncio.create_task(_browser_to_agent())
            t2 = asyncio.create_task(_agent_to_browser())
            try:
                await asyncio.wait(
                    {t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (t1, t2):
                    t.cancel()
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass
    except Exception:
        logger.warning("Workspace-Terminal: Agent-WS fehlgeschlagen",
                       exc_info=True)
        await _ws_error_close(ws, "Terminal-Verbindung fehlgeschlagen.")
        return
    try:
        await ws.close()
    except Exception:
        pass


@router.get("/tasks/{task_id}/workspace/files")
async def workspace_list_files(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Dateiliste des eigenen Containers (/workspace).

    Gestoppt/slept: Read-only-Fallback aus dem Sleep-Backup-Tar
    (statt 409) — der Dateibaum zeigt den Stand bis zum ▶ Starten."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    from_backup = False
    try:
        files = await asyncio.to_thread(client.list_files, key)
    except ComputeAgentError as e:
        backup = _ws_backup_rel(task, user)
        if backup is None:
            raise _agent_http(e)
        files = await asyncio.to_thread(snapshot_list_files, backup)
        from_backup = True
    # Effektive Zugriffs-Klasse je Datei (effektiv inkl. Ordner-Erbung;
    # 👤-Dateien fehlen im Container automatisch) + gepflegte
    # (Tutor-)Reihenfolge sort_order aus der DB.
    fm = workspace_service.folder_map(session, task)
    file_rows = {f.path: f
                 for f in workspace_service.task_files(session, task)}
    for f in files:
        p = str(f.get("path") or "")
        row = file_rows.get(p)
        f["access"] = effective_file_access(p, row.access if row else None, fm)
        f["sort_order"] = row.sort_order if row else None
    # Ordner: explizite Klassen-Zeilen + reale Verzeichnisse im Volume
    # (leere Ordner — z. B. per Terminal/mkdir — wären sonst unsichtbar;
    # own: None markiert implizite Einträge ohne eigene Zeile).
    try:
        vol_dirs = await asyncio.to_thread(client.list_dirs, key)
    except ComputeAgentError:
        vol_dirs = []
    if not vol_dirs:
        # Backup-Fallback (oder leeres Volume): Ordner aus den Pfaden,
        # damit implizite Verzeichnisse im Baum sichtbar bleiben.
        vol_dirs = sorted({
            "/".join(str(f.get("path") or "").split("/")[:-1])
            for f in files
            if "/" in str(f.get("path") or "")
        })
    folder_paths = set(fm)
    for d in vol_dirs:
        if d and d not in folder_paths:
            folder_paths.add(d)
    out_folders = [{
        "path": p,
        "access": effective_folder_access(p, fm),
        "own": fm.get(p),
    } for p in sorted(folder_paths)
        if effective_folder_access(p, fm) != "hidden"]
    # no-store: nach Moves/Deletes gecachte (alte) Liste vermeiden.
    return JSONResponse(
        content={
            "files": files,
            "folders": out_folders,
            "folder_order": workspace_service.order_map(session, task),
            "total": sum(f.get("size", 0) for f in files),
            "from_backup": from_backup,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/tasks/{task_id}/workspace/files/{path:path}")
async def workspace_read_file(
    task_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Datei-Inhalt laden (für den Editor). Binarys: als octet-stream.

    Gestoppt/slept: Read-only-Fallback aus dem Sleep-Backup-Tar."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    p = _safe_ws_path(path)
    try:
        data = await asyncio.to_thread(client.read_file, key, p)
    except ComputeAgentError as e:
        backup = _ws_backup_rel(task, user)
        if backup is None:
            raise _agent_http(e)
        data = await asyncio.to_thread(snapshot_read_file, backup, p)
        if data is None:
            raise HTTPException(404, tr("File not found."))
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large for the editor (max. 50 MB)."))
    is_binary = b"\x00" in data[:1024]
    headers = {"Cache-Control": "no-store"}
    if is_binary:
        headers["Content-Disposition"] = f'attachment; filename="{p.split("/")[-1]}"'
    return Response(
        content=data,
        media_type="application/octet-stream" if is_binary else "text/plain; charset=utf-8",
        headers=headers,
    )


@router.put("/tasks/{task_id}/workspace/files/{path:path}")
async def workspace_write_file(
    task_id: int,
    path: str,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Textdatei speichern (Editor-Save)."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    p = _safe_ws_path(path)
    _ws_require_writable(session, task, p)
    body = await request.json()
    content = body.get("content")
    if not isinstance(content, str):
        raise HTTPException(422, tr("Field 'content' (string) is missing."))
    data = content.encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large (max. 50 MB)."))
    try:
        result = await asyncio.to_thread(client.write_file, key, p, data)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True, "path": p, "size": result.get("size")}


@router.post("/tasks/{task_id}/workspace/files")
async def workspace_create_file(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Neue Textdatei anlegen ({path, content})."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    body = await request.json()
    if not body.get("path"):
        raise HTTPException(422, tr("Field 'path' is missing."))
    p = _safe_ws_path(str(body["path"]))
    _ws_require_writable(session, task, p)
    content = body.get("content")
    if content is None:
        content = ""
    if not isinstance(content, str):
        raise HTTPException(422, tr("Field 'content' must be a string."))
    data = content.encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large (max. 50 MB)."))
    try:
        result = await asyncio.to_thread(client.write_file, key, p, data)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True, "path": p, "size": result.get("size")}


@router.post("/tasks/{task_id}/workspace/upload")
async def workspace_upload_file(
    task_id: int,
    file: UploadFile = File(...),
    path: str = Form(...),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Binary-Upload (Datasete etc.) in den eigenen Container.

    Mehrfach-Upload (Dateien/Ordner) läuft client-seitig als mehrere
    Einzel-Requests; der Zielpfad trägt die Ordner-Struktur und wird
    anlegen inkl. Eltern-Verzeichnissen (docker-exec mkdir -p).
    """
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    p = _safe_ws_path(path)
    _ws_require_writable(session, task, p)
    data = await file.read()
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large (max. 50 MB)."))
    try:
        result = await asyncio.to_thread(client.write_file, key, p, data)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True, "path": p, "size": result.get("size")}


@router.post("/tasks/{task_id}/workspace/files/move")
async def workspace_move_file(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Datei verschieben/umbenennen ({src, dst}) — nur zwischen Dateien
    der effektiven Klasse ✏️ edit (🔒/👤-Bereiche bleiben außen vor)."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    body = await request.json()
    src = _safe_ws_path(str(body.get("src") or ""))
    dst = _safe_ws_path(str(body.get("dst") or ""))
    if _ws_effective_access(session, task, src) == "hidden":
        raise HTTPException(404, tr("File not found."))
    if _ws_effective_access(session, task, src) != "edit" \
            or _ws_effective_access(session, task, dst) != "edit":
        raise HTTPException(403, tr("Moving is only possible within the editable areas."))
    try:
        await asyncio.to_thread(client.move_file, key, src, dst)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True, "path": dst}


@router.delete("/tasks/{task_id}/workspace/files/{path:path}")
async def workspace_delete_file(
    task_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Datei aus dem eigenen Container löschen."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    p = _safe_ws_path(path)
    _ws_require_writable(session, task, p)
    try:
        await asyncio.to_thread(client.delete_file, key, p)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/folders")
async def workspace_create_folder(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """(Möglicherweise leeren) Verzeichnis anlegen ({path}) — persistiert
    im Volume, auch wenn der Ordner bleibt (z. B. für Terminal-Arbeit)."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    body = await request.json()
    p = _safe_ws_path(str(body.get("path") or ""))
    _ws_require_writable(session, task, p)
    try:
        await asyncio.to_thread(client.create_dir, key, p)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True, "path": p}


@router.post("/tasks/{task_id}/workspace/folders/move")
async def workspace_move_folder(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Verzeichnis verschieben/umbenennen ({src, dst}) — auch leere
    Ordner, nur innerhalb der editierbaren Bereiche."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    body = await request.json()
    src = _safe_ws_path(str(body.get("src") or ""))
    dst = _safe_ws_path(str(body.get("dst") or ""))
    if src == dst:
        raise HTTPException(400, tr("Source and destination are identical."))
    if dst.startswith(src + "/"):
        raise HTTPException(400, tr("A folder cannot be moved into itself."))
    fm = workspace_service.folder_map(session, task)
    if effective_folder_access(src, fm) == "hidden":
        raise HTTPException(404, tr("Folder not found."))
    if effective_folder_access(src, fm) != "edit" \
            or effective_folder_access(dst, fm) != "edit":
        raise HTTPException(403, tr("Moving is only possible within the editable areas."))
    try:
        await asyncio.to_thread(client.move_file, key, src, dst)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True, "path": dst}


@router.delete("/tasks/{task_id}/workspace/folders/{path:path}")
async def workspace_delete_folder(
    task_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Verzeichnis inkl. Inhalt aus dem eigenen Container löschen."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    p = _safe_ws_path(path)
    fm = workspace_service.folder_map(session, task)
    acc = effective_folder_access(p, fm)
    if acc == "hidden":
        raise HTTPException(404, tr("Folder not found."))
    if acc != "edit":
        raise HTTPException(403, tr("This folder is read-only (managed by the tutor)."))
    try:
        await asyncio.to_thread(client.delete_file, key, p)
    except ComputeAgentError as e:
        raise _agent_http(e)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/reset")
async def workspace_reset(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Workspace auf die Vorlage zurücksetzen.

    Löscht Container + Volume; beim nächsten Status-Aufruf wird der
    Workspace frisch angelegt und die Starter-Dateien neu geschrieben.
    """
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    try:
        await asyncio.to_thread(client.delete_workspace, key)
    except ComputeAgentError as e:
        raise _agent_http(e)
    # Sleep-Backup mit entfernen — sonst würde es beim nächsten
    # frischen Workspace den bewusst zurückgesetzten Stand wiederbeleben.
    delete_workspace_backup(key)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/stop")
async def workspace_stop(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Container manuell stoppen (Dateien/Volume bleiben erhalten).

    Erzeugt SOFORT das Sleep-Backup (wie der Idle-Sweep, nur ohne
    Wartezeit): gestoppt = Stand liegt auf dem Server = für den
    Studenten (Dateibaum, read-only) und den LLM-Hinweis sichtbar.
    Ohne Backup (z. B. Volume über der Cap) bleibt es beim alten
    Verhalten — der Stopp selbst ist immer erfolgreich."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    try:
        await asyncio.to_thread(client.stop_workspace, key)
    except ComputeAgentError as e:
        raise _agent_http(e)
    try:
        data = await asyncio.to_thread(client.volume_backup_tar, key)
        if data:
            tar = workspace_backup_tar(key)
            tar.parent.mkdir(parents=True, exist_ok=True)
            tar.write_bytes(data)
    except Exception:
        logger.warning(
            "workspace %s: Stopp-Backup fehlgeschlagen — ohne Backup "
            "weiter (Stand erst nach dem Idle-Sweep sichtbar)", key)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/start")
async def workspace_start(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Container explizit starten (hebt die manuelle Stop-Sperre).

    Nach einem Idle-Sleep ist das Volume auf dem Server (Backup) — der
    Agent legt dann ein frisches Volume an, und das Backup wird wie im
    Auto-Start-Flow (ensure_workspace) vom Server zurückgespielt."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    try:
        result = await asyncio.to_thread(client.start_workspace, key)
    except ComputeAgentError as e:
        raise _agent_http(e)
    if result.get("fresh"):
        await asyncio.to_thread(
            workspace_service._restore_backup_if_any, client, key)
    return {"ok": True}


@router.get("/tasks/{task_id}/package")
async def workspace_download_package(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Student-Download-Paket (Aufgaben-Vorlage): Workspace-Dateien + data/
    + docker-compose + images/ (öffentliches Basis-Image + dünne Schicht)
    + README. Enthält bewusst KEINE Musterlösung/private Tests/verify."""
    from fastapi.responses import Response
    from services.compose_gen import build_package
    task = await _load_ws_task(task_id, session, user)
    try:
        fname, data = await asyncio.to_thread(build_package, task, "student", None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/tasks/{task_id}/workspace/package")
async def workspace_download_solution_package(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Student-Download-Paket der EIGENEN Lösung: gleiche Struktur wie die
    Aufgaben-Vorlage (Dockerfile + .init.sh + compose, gleiches Setup), aber
    workspace/ enthält die eigenen + vom Code generierten Dateien des
    aktuellen Workspaces statt der Starter-Dateien."""
    from fastapi.responses import Response
    from services.compose_gen import build_package
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    try:
        # Container (re-)anlegen, falls Idle-Kill — Volume/Dateien bleiben.
        await asyncio.to_thread(
            workspace_service.ensure_workspace, session, task, user.id)
        snap = await asyncio.to_thread(client.snapshot, key)
        fname, data = await asyncio.to_thread(
            build_package, task, "student", None, snap)
    except ComputeAgentError as e:
        raise _agent_http(e)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
