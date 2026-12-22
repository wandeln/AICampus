"""
Student endpoints: view tasks, submit solutions, run tests.

Role: student (in the course)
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

# Active grading jobs: submission_id → asyncio task. Enables aborting
# a running LLM grading (POST /submissions/{id}/cancel).
_GRADING_TASKS: dict[int, asyncio.Task] = {}

# Max. size of a text draft (characters) — protection against pathologically large
# payloads (Markdown texts are small, 1 MB is far beyond any need).
MAX_DRAFT_CHARS = 1_000_000


# Helper: checks course access (student, tutor or PROF)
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
# TASKS
# =================================================================

@router.get("/tasks/{task_id}")
async def get_task_detail(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Load a single task (student view: no sample solution!)."""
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
    """Check access for inline widgets (@task_mc:/@task_applet:) → is_tutor."""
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
    """Data for the @task_applet: widget in script/slides.

    Tutor/prof/admin: test mode (submissions are not saved).
    Student: attempts/deadline + points/feedback of the latest submission.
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


# ─── Applet state per user (AICampus.loadState / saveState) ──────────
# Host (static/js/applet-task.js) loads/saves on behalf of the
# sandboxed applet. ctx: "task:<id>" or parameter hash (see AppletState).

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
    """Data for the @task_mc: widget in script/slides.

    Student: sanitized questions (shuffled, without correct flags) + own
    latest result. Tutor/prof/admin: questions in original order with
    correct flags (indices match live-mc-stats) — submitting is then off.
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


# ─── TEXT DRAFT (autosave, NO submission) ───────────────────

def _load_text_task_checked(task_id: int, session: Session, user: User) -> Task:
    """Load text task + course access (shared for the draft endpoints)."""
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
    """Draft of a text task (autosave, no submission)."""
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
    """Save draft (upsert, last-write-wins). No deadline check —
    typing may continue after the deadline, only submit checks it."""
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
    """Archive + deadline + max-attempts checks (text/workspace/upload shared)."""
    enrollment_service.assert_not_archived(task.course)
    deadline = parse_deadline(task.deadline)
    if deadline is not None and datetime.now(timezone.utc) > deadline:
        raise HTTPException(400, tr("The deadline has passed."))
    if task.max_attempts and existing_count >= task.max_attempts:
        raise HTTPException(400, tr("At most {n} attempts allowed.", n=task.max_attempts))


# =================================================================
# SUBMISSIONS
# =================================================================

@router.post("/tasks/{task_id}/submit")
async def submit_solution(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Submit solution -> save immediately, grading in the background.

    Request (depending on type):
        Text: { "solution": "..." }
        MC: { "mc_answers": [...] } (synchronous grading, see below)

    Returns "pending" immediately. The frontend must poll
    GET /submissions/{id}/result for the result.
    """
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if task.task_type.value == "upload":
        # Upload tasks have their own endpoint (multipart, 1 file)
        raise HTTPException(400, tr("Upload task: please submit the file via the upload submission."))
    if task.task_type.value == "extern":
        # External task: no submission, tutor/prof grades directly.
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

    # Type narrowing: session.get() always returns an object with an ID
    assert task.id is not None
    assert user.id is not None

    # Multiple choice: SYNCHRONOUS grading (no LLM, no background job,
    # no polling) — the result comes back directly in this response.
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
            # structured selection (tutor review marks the options)
            mc_answers="mc:v1:" + json.dumps(answers),
            # Persist result → history card stays stable, even
            # if the task is edited later.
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
            # No comment text: the complete feedback is directly in
            # the result card (mc_result) — a text summary
            # would be redundant.
            comment="",
        ))
        session.commit()
        session.refresh(submission)

        response = _build_graded_result(submission, task, user, session)
        response["mc_result"] = mc_result
        return response

    # Applet: the applet graded itself (points, feedback; state from the host) →
    # save synchronously like MC (no LLM). Graded in the browser → forgeable
    # (practice character, see services/applet_task_service.py).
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

    # Create submission (status stays PENDING)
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

    # Type narrowing: after refresh() the ID is set
    assert submission.id is not None

    # Link handwriting conversions since the last submission of this task
    # to this submission (accompanying research).
    if task.task_type.value == "text":
        _link_handwriting_conversions(session, user.id, task.id, submission.id)

    # Workspace task: solution = entire /workspace volume → save snapshot
    # from the student container and attach it to the submission. On
    # failure the submission is discarded (no "lost" attempt).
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

    # Automatic grading disabled: no LLM grading, no
    # background job — the submission stays PENDING and is graded
    # manually by the tutor (review page: "Create correction").
    if not task.auto_grading_enabled:
        return {
            "submission_id": submission.id,
            "attempt_number": submission.attempt_number,
            "status": "no_grading",
            "message": tr("Solution submitted — it will be graded manually."),
            "max_points": task.max_points,
            "max_attempts": task.max_attempts,
        }

    # Start grading in the background — spawn_job holds a strong reference
    # to the task so it is not collected by the GC while the
    # answer is being generated (asyncio holds only weak references to tasks).
    grading_task = spawn_job(
        _run_grading_background(
            task_id=task.id,
            submission_id=submission.id,
            attempt_number=submission.attempt_number,
        )
    )
    # Register for cancellation (POST /submissions/{id}/cancel)
    _GRADING_TASKS[submission.id] = grading_task
    grading_task.add_done_callback(
        lambda t, sid=submission.id: _GRADING_TASKS.pop(sid, None)
    )

    # Return immediately — the frontend polls the result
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
    """Upload task: submit ONE file (code/text/HTML or zip) →
    store original, grading in the background (polling as with text/workspace)."""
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
        solution=filename,  # Label for history/hints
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

    # Automatic grading disabled: submission stays PENDING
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
# BACKGROUND: asynchronous grading (runs in the background)
# ──────────────────────────────────────────────────────────────

def _discard_submission(session: Session, submission: Submission) -> None:
    """Discard submission completely (DB + disk) → it no longer counts
    anywhere as an attempt. Used on manual cancel (cancel) and
    on failed grading (LLM error/timeout)."""
    for fb in list(submission.feedback_list):
        session.delete(fb)
    for run in session.exec(
        select(WorkspaceRun).where(WorkspaceRun.submission_id == submission.id)
    ).all():
        run.submission_id = None
    # Detach handwriting log rows (FK, otherwise deleting fails
    # and the submission stays stuck as a PENDING attempt)
    session.exec(
        update(HandwritingConversion)
        .where(HandwritingConversion.submission_id == submission.id)
        .values(submission_id=None)
    )
    if submission.workspace_snapshot:
        # Clear snapshot (data/submissions/{id}/) from disk
        shutil.rmtree(SUBMISSION_DIR / str(submission.id), ignore_errors=True)
    elif submission.upload_file:
        # Clear upload file + extraction cache from disk
        upload_service.cleanup_submission(submission.id, submission.upload_file)
    session.delete(submission)
    session.commit()


async def _run_grading_background(
    task_id: int,
    submission_id: int,
    attempt_number: int,
):
    """
    Runs the grading in its own asyncio task.
    Uses its own DB session to avoid conflicts with other
    requests.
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
            # Bell: inform the student about the finished feedback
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
        # Grading error (e.g. LLM timeout): submission is discarded
        # so it does NOT count as an attempt. The student is informed
        # via the bell. (CancelledError is NOT caught here — the
        # abort is cleaned up by cancel_grading() itself.)
        logger.exception("Grading failed (submission %s)", submission_id)
        try:
            with Session(engine) as err_session:
                sub = err_session.get(Submission, submission_id)
                if sub and sub.id is not None:
                    task = err_session.get(Task, task_id)
                    if task:
                        # Bell: inform the student about the error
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
                "Cleanup after grading error (submission %s) failed",
                submission_id,
            )


# ──────────────────────────────────────────────────────────────
# CANCEL: abort running grading (submission is discarded)
# ──────────────────────────────────────────────────────────────

@router.post("/submissions/{submission_id}/cancel")
async def cancel_grading(
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Aborts a running LLM grading and deletes the submission
    so it does NOT count as an attempt.

    Only possible while the status is PENDING (grading still running).
    Afterwards (graded/overridden) → 409.
    """
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))
    if submission.student_id != user.id:
        raise HTTPException(403, tr("No access."))
    if submission.status != SubmissionStatus.PENDING:
        raise HTTPException(409, tr("Grading has already finished — the submission counts."))

    # 1) Stop grading task and wait (with a time limit) for its termination
    #    so that it no longer writes feedback/status in parallel.
    #    shield(): on timeout only the wait is aborted, the task
    #    cleans up in the background (e.g. a running workspace test script
    #    in a thread cannot be stopped immediately).
    grading_task = _GRADING_TASKS.pop(submission_id, None)
    if grading_task and not grading_task.done():
        grading_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(grading_task), timeout=10.0)
        except asyncio.CancelledError:
            pass  # Task cancelled — exactly the goal
        except Exception:
            pass  # e.g. timeout

    # 2) Reload status fresh: the grading may have finished writing in
    #    parallel before the cancellation took effect. If the grading
    #    instead just FAILED, the submission was
    #    already discarded → does not count as an attempt.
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

    # 3) Discard submission → no longer counted as an attempt anywhere.
    _discard_submission(session, submission)

    return {
        "message": tr("Cancelled — this submission does not count as an attempt."),
    }


# ──────────────────────────────────────────────────────────────
# POLLING: query result
# ──────────────────────────────────────────────────────────────

def _auto_read_llm_feedback(session: Session, user: User, task: Task) -> None:
    """Bell: whoever fetches the result has seen it → auto-read + SSE.

    Link match: notify_llm_feedback stores the result page as the link
    (/courses/{cid}/tasks/{tid}) — same formatting on both sides.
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
    Polling endpoint: checks status and returns the result
    as soon as grading is complete.

    Returns:
        pending:  { "status": "pending", "message": "..." }
        graded:   complete result with points, feedback, etc.
    """
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))

    # Access control
    if submission.student_id != user.id:
        raise HTTPException(403, tr("No access."))

    task = session.get(Task, submission.task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    if submission.status.value == "pending":
        # Grading still running. (Failed grading returns 404:
        # the submission was discarded and does not count as an attempt.)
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
    """Complete result payload for a finished submission
    (points, attempts, group average).

    Used by the polling endpoint (LLM grading) AND by the synchronous
    MC grading on submit.
    """
    # Find latest points (from most recent submission)
    existing = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    total_attempts = len(existing)

    # Latest points = points of the newest submission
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

    # Group average: all course students count (without submission = 0 points)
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
# WORKSPACE SUBMISSIONS (read-only view of the snapshot per submission)
#
# Student (own submissions) and tutor/PROF (review) can afterwards see
# the workspace state at submission time: file tree + editor, without
# terminals/ports/task description.
# =================================================================

def _load_submission_workspace(
    submission_id: int, session: Session, user: User
) -> tuple[Submission, Task, str]:
    """Load workspace submission with snapshot (404/403/400).

    Access: the student themselves or PROF/tutor/global admin of the course
    (tutor review). Returns (submission, task, snapshot path) — the path
    is verified (otherwise HTTP error)."""
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))
    task = session.get(Task, submission.task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    if submission.student_id != user.id:
        # Review access: PROF/tutor of the course or global admin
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
    """Read a read-only mount file from the server task dir.

    Returns None if the path is not a read-only task file (or the
    file is missing on disk) — then no fallback applies."""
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
    """File tree of the workspace snapshot (read-only, state at submission)."""
    _submission, task, snapshot = _load_submission_workspace(submission_id, session, user)
    try:
        raw = await asyncio.to_thread(snapshot_list_files, snapshot)
    except (OSError, tarfile.TarError, EOFError, zlib.error, ValueError):
        raise HTTPException(422, tr("Snapshot not readable (file corrupted?)."))
    # Access classes + sorting from the task DB (same tree icons
    # as in the live workspace); files that are no longer maintained
    # in the task fall back to edit.
    fm = workspace_service.folder_map(session, task)
    file_rows = {f.path: f
                 for f in workspace_service.task_files(session, task)}
    # Read-only mount files (scripts, datasets …) are NOT in the
    # snapshot (in the container it is a separate ro mount) — they are added
    # from the task dir on the server (current version, no
    # additional storage). Paths present in the snapshot win.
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
    # Folders: explicit class rows of the task + all subdirectories
    # from the snapshot paths (empty folders stay visible).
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
    """File content from the snapshot (for the editor). Binaries: octet-stream."""
    _submission, task, snapshot = _load_submission_workspace(submission_id, session, user)
    p = _safe_ws_path(path)
    try:
        data = await asyncio.to_thread(snapshot_read_file, snapshot, p)
    except (OSError, tarfile.TarError, EOFError, zlib.error, ValueError):
        raise HTTPException(422, tr("Snapshot not readable (file corrupted?)."))
    if data is None:
        # Fallback: read-only mount files are missing in the snapshot → load from the
        # server task dir (current version).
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
# FEEDBACK & POINTS
# =================================================================

@router.get("/courses/{course_id}/my-submissions")
async def get_my_submissions(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """All own submissions in the course."""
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
    """Filter tasks by processing status (comma-separated values, AND-combined).

    'open': still workable (attempts remaining, deadline not passed, course not archived).
    'processed': at least one own submission exists.
    'unprocessed': no own submission exists.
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
    """Batched: all submissions (course tasks x all course students) in
    2 queries. → (student_members, pair_count, pair_latest, fb_by_sub, points_for(sid, tid))."""
    student_members = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()
    student_ids = [m.user_id for m in student_members]
    if user_id not in student_ids:
        student_ids.append(user_id)
    # ALL visible tasks (not only the filtered ones): the challenges
    # have their own task sets, independent of the page filter.
    task_ids = [t.id for t in all_tasks]

    pair_count: dict[tuple[int, int], int] = {}   # Number of attempts per (student, task)
    pair_latest: dict[tuple[int, int], int] = {}   # id of the newest submission per pair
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
            pair_latest[key] = _sub_id  # ascending → last wins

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
    """Challenges (named filters — own task set from all_tasks,
    same statistics formulas as my-points; see docs/LLM-plans/challenges.md)."""
    challenges_out = []
    challenges = session.exec(
        select(Challenge)
        .where(Challenge.course_id == course_id)  # type: ignore[arg-type]
        .order_by(Challenge.display_order, Challenge.name.collate("NOCASE"))  # type: ignore[union-attr]
    ).all()
    for ch in challenges:
        ch_tasks = [t for t in all_tasks if task_matches_challenge(t, ch.filter_text, ch.type_filter)]
        if not ch_tasks:
            continue  # no matching tasks → invisible to students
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
        # Completed: every task has its deadline passed, all attempts
        # used up or full points (→ client: collapsed section)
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
            # Client: clicking the challenge sets this filter (search + type)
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
    """Points overview and task list for all (filtered) tasks in the course."""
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

    # Filters from query parameters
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

    # Percentile: total points of the other students over the filtered tasks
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

    # Group average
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
    """Challenges of all courses in which the user is a student (dashboard)."""
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
        .order_by(UserCourse.id.desc())  # type: ignore[union-attr]  # like dashboard course cards
    ).all()
    out = []
    for m in memberships:
        course = session.get(Course, m.course_id)
        if not course or not session.exec(
            select(Challenge.id).where(Challenge.course_id == m.course_id)  # type: ignore[arg-type]
        ).first():
            continue  # without challenges no points queries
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
# PHOTO -> LATEX CONVERSION
# =================================================================

def _resolve_handwriting_task(
    session: Session, user: User, raw_task_id
) -> tuple[Optional[int], Optional[int]]:
    """Validate task_id from the request → (task_id, course_id) or (None, None).

    Only tasks of a course in which the user is a member are accepted.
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
    """Appends an entry to the handwriting usage log.

    Own session (the request session was reset before the LLM call).
    Errors while logging must never make the conversion fail.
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
        logger.warning(f"Handwriting log: entry could not be saved: {e}")


def _link_handwriting_conversions(session: Session, user_id: int, task_id: int, submission_id: int) -> None:
    """Assigns all still open conversions (submission_id IS NULL) of this
    user for this task to the submission just created."""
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
        logger.warning(f"Handwriting log: linking to submission {submission_id} failed: {e}")


@router.post("/latex-from-image")
async def latex_from_image(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Converts a photo (base64) of a handwritten note with formulas
    into Markdown with LaTeX code via LLM.
    """
    body = await request.json()
    image_base64 = body.get("image_base64", "")
    mime_type = body.get("mime_type", "image/png")

    if not image_base64:
        raise HTTPException(400, tr("No image provided."))

    # Context for the usage log (optional, older clients do not send it).
    # An invalid/foreign task_id value does NOT cause an error — the
    # conversion continues, it is then logged without task reference.
    log_task_id, log_course_id = _resolve_handwriting_task(session, user, body.get("task_id"))
    log_source = body.get("source") if body.get("source") in ("photo", "draw") else "unknown"

    # Resolve effective LLM config (used by the LLM service)
    llm_cfg = get_effective_llm_config(session)

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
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
# SOCRATIC HINTS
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
    """Student asks for a Socratic hint.

    The LLM gets context (task description, sample solution, current solution,
    previous submissions with feedback, hint history) and answers in a
    Socratic manner without revealing the solution.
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

    # Collect hint history (last 5) for context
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
            lines.append(f"Question {i+1}: {he.question}")
            lines.append(f"Answer {i+1}: {he.llm_response}")
            lines.append("")
        hint_history_text = "\n".join(lines)

    # Collect previous submissions with feedback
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
            lines.append(f"Submission #{sub.attempt_number}: {solution_text[:500]}")
            for fb in sub.feedback_list:
                lines.append(f"  Feedback: {fb.comment}")
                lines.append(f"  Points: {fb.points_earned}/{task.max_points}")
            lines.append("")
        prev_submissions_text = "\n".join(lines)

    # Create HintExchange entry
    hint_exchange = HintExchange(
        task_id=task.id,
        student_id=user.id,
        question=hint_request.question,
        current_solution=hint_request.current_solution,
    )
    session.add(hint_exchange)
    session.commit()
    session.refresh(hint_exchange)

    # Resolve effective LLM config
    llm_cfg = get_effective_llm_config(session)

    # Course-wide identical COURSE CONTEXT (visible chapters incl. label index +
    # visible media) at the VERY FRONT of the prompt → KV cache reuse
    # across tasks/students/script questions (see services/llm_context.py).
    course_context = student_course_context(session, task.course_id)

    # Multiple choice: the choice questions are NOT in the task description
    # (but in mc_data) — without context the LLM would not even know
    # what it is about. Questions (without correct flag) and the
    # correct answers as model solution — all ONLY on the LLM side, nothing
    # of it is shown to the student.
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
                sel = "multiple correct" if q["multi_select"] else "exactly one correct"
                q_lines.append(
                    f"Question {qi + 1} ({q['points']} pts, {sel}): {q['question']}\n"
                    f"Options: {opts}"
                )
                correct = ", ".join(
                    f"{chr(ord('A') + oi)} (\"{o['text']}\")"
                    for oi, o in enumerate(q["options"]) if o["correct"]
                )
                sol_lines.append(f"Question {qi + 1}: {correct}")
            mc_context = (
                "TASK TYPE MULTIPLE CHOICE: The task consists of the "
                "following choice questions. The student sees the options in "
                "randomly shuffled order and WITHOUT letter labels.\n"
                "IMPORTANT: In the hint, NEVER refer to options by "
                "letters (A/B/C), but by a text excerpt.\n\n"
                "MC QUESTIONS:\n" + "\n\n".join(q_lines)
            )
            mc_model_solution = "Correct answers:\n" + "\n".join(sol_lines)
        except McValidationError:
            pass

    # Workspace: current code for the hint. Collect DB parts BEFORE the rollback
    # (agent selection + access filter) — the slow agent reads
    # or sleep-backup tar extraction then run without an open session.
    ws_agent = None
    ws_folder_map: dict[str, str] = {}
    ws_file_access: dict[str, str] = {}
    if task.task_type.value == "workspace":
        ws_agent = workspace_service.pick_task_agent(session, task)
        ws_folder_map = workspace_service.folder_map(session, task)
        ws_file_access = {
            f.path: f.access for f in workspace_service.task_files(session, task)
        }

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
    session.rollback()

    # Workspace: build code context (live container → sleep backup).
    # Nothing readable (e.g. workspace stopped) → explicit message,
    # so that the LLM points the student to starting the workspace
    # instead of answering blindly without code.
    ws_files_context = ""
    if task.task_type.value == "workspace":
        ws_files, ws_code_readable = await asyncio.to_thread(
            workspace_service.hint_file_context, task, user.id,
            ws_agent, ws_folder_map, ws_file_access)
        if ws_files:
            ws_files_context = (
                "STUDENT'S CURRENT CODE FILES (workspace, current "
                "state — only files visible to the student):\n" + ws_files
            )
        elif not ws_code_readable:
            ws_files_context = (
                "STUDENT'S CODE NOT AVAILABLE: The current code "
                "could not be loaded because the workspace is not "
                "running (or not readable). If you need the code "
                "to answer the question, ask the student "
                "to start the workspace (▶ Start) "
                "and then ask again."
            )

    # Call LLM for the Socratic hint
    result = await llm_service.generate_socratic_hint(
        task_description=task.description,
        model_solution=mc_model_solution
        or task.model_solution
        or "(No model solution provided)",
        # Template context: text template (if present)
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

    # Save LLM response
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
    """Loads the hint history for a task."""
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
    """Generates a personal performance report for the student via LLM.

    Collects all data of the filtered tasks (tasks, own submissions,
    feedback, hints, time spent) and has the LLM create a structured
    Markdown report that helps the student recognize their weaknesses
    and provides tips for improvement.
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

    # Filters from query parameters (identical to tutor overview)
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()
    status_filter = request.query_params.get("status", "").strip()

    # All visible tasks of the course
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

    # ── Collect data for the LLM ──────────────────────────────

    # Format task information
    tasks_lines = []
    for t in tasks:
        tasks_lines.append(f"- **{t.title}** ({t.task_type.value}) — {t.max_points} points, max. attempts: {t.max_attempts or 'unlimited'}")
        tasks_lines.append(f"  Task description: {t.description[:500]}")
        if t.model_solution:
            tasks_lines.append(f"  Model solution: {t.model_solution[:500]}")
        tasks_lines.append("")
    tasks_data = "\n".join(tasks_lines)

    # Format personal student data (submissions + feedback + hints)
    student_lines = []
    student_lines.append(f"Student: {user.name} ({user.username})")
    student_lines.append("")

    has_submissions = False
    for task in tasks:
        # All submissions of the student for this task
        subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id == user.id)
            .order_by(Submission.submitted_at.asc())  # type: ignore[attr-defined]
        ).all()

        if not subs:
            student_lines.append(f"- **{task.title}**: No submission")
            student_lines.append("")
            continue

        has_submissions = True
        best_points = 0.0
        total_attempts = len(subs)
        latest_sub = subs[-1]

        # Collect points from feedback
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                best_points = max(best_points, fb.points_earned)
            else:
                best_points = max(best_points, fb.points_earned)

        # Solve times
        solve_times = [s.solve_time_seconds for s in subs if s.solve_time_seconds > 0]
        avg_time = sum(solve_times) / len(solve_times) if solve_times else 0
        max_time = max(solve_times) if solve_times else 0

        student_lines.append(f"- **{task.title}**:")
        student_lines.append(f"  Points: {best_points}/{task.max_points}, attempts: {total_attempts}")
        if solve_times:
            student_lines.append(f"  Working time: avg {avg_time/60:.1f}min, max {max_time/60:.1f}min")

        # Feedback comments of the latest submission (skip empty
        # comments — for MC the comment is empty by design)
        for fb in latest_sub.feedback_list:
            if not fb.comment:
                continue
            source_label = "LLM" if fb.source == FeedbackSource.LLM else "Tutor"
            student_lines.append(f"  [{source_label}]: {fb.comment[:300]}")

        # MC: feedback texts live in mc_result → compact summary
        # for the LLM (NOT shown in the feedback UI)
        if task.task_type.value == "mc" and latest_sub.mc_result:
            try:
                mc_lines = mc_report_summary(json.loads(latest_sub.mc_result))
                student_lines.extend("  " + ln for ln in mc_lines)
            except (json.JSONDecodeError, TypeError):
                pass

        # Hint requests for this task
        hints = session.exec(
            select(HintExchange)
            .where(HintExchange.task_id == task.id)
            .where(HintExchange.student_id == user.id)
        ).all()
        if hints:
            student_lines.append(f"  Hints requested: {len(hints)} times")
            for h in hints[:3]:
                student_lines.append(f"    Question: {h.question[:200]}")
                student_lines.append(f"    Answer: {h.llm_response[:200]}")

        student_lines.append("")

    if not has_submissions:
        student_lines.append("No submissions for the filtered tasks.")

    student_data = "\n".join(student_lines)

    # Determine LLM config
    llm_config = get_effective_llm_config(session, course_id)

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
    session.rollback()

    # Generate report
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
# WORKSPACE (student IDE: files + execution in the own container)
#
# All endpoints access the user's OWN container
# (key = ws-{course}-{task}-{user.id}; tutor preview via as_student
# thus runs on the tutor account's container).
# Visible in the container: /workspace (editable volume) + one ro bind mount
# per 🔒 top-level path (shared datasets/packages). 👤 paths
# are not mounted and never flow into the file API.
# =================================================================

def _safe_ws_path(path: str) -> str:
    """Validate path (relative, no ..)."""
    p = str(path).replace("\\", "/").lstrip("/")
    if not p or any(x == ".." for x in p.split("/")):
        raise HTTPException(400, tr("Invalid file path"))
    return p


async def _load_ws_task(task_id: int, session: Session, user: User) -> Task:
    """Load task + course access + check workspace type."""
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
    """Archived course: no more workspaces/hints for students (still for tutors/profs)."""
    if not enrollment_service.is_archived(task.course):
        return
    m = enrollment_service.membership(session, user.id, task.course_id)
    if m is None or m.role_in_course == CourseRole.STUDENT:
        enrollment_service.assert_not_archived(task.course)


def _ws_client_or_error(session: Session, task: Task) -> ComputeClient:
    """Choose a healthy agent or 503 (degraded mode).
    Routing via the task's engine pool.
    Additionally: the task must be runnable (image + engines configured),
    otherwise graceful 503 — covers all workspace endpoints."""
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
    """Agent error → HTTP error (agent 5xx → 502)."""
    status = e.status if e.status < 500 else 502
    return HTTPException(status, e.message)


def _ws_key(task: Task, user: User) -> str:
    return workspace_key(task.course_id, task.id, user.id)


async def _ws_error_close(ws: WebSocket, message: str) -> None:
    """WS error message (JSON) + close — for the terminal route."""
    try:
        await ws.send_text(json.dumps({"type": "error", "message": message}))
    except Exception:
        pass
    try:
        await ws.close(code=1011)
    except Exception:
        pass


def _ws_effective_access(session: Session, task: Task, path: str) -> str:
    """Effective access class of a path (own + folder ancestors)."""
    fm = workspace_service.folder_map(session, task)
    file_acc = {f.path: f.access
                for f in workspace_service.task_files(session, task)}
    return effective_file_access(path, file_acc.get(path), fm)


def _ws_backup_rel(task: Task, user: User) -> Optional[str]:
    """Sleep backup tar as snapshot_rel (None = not present).

    Read-only fallback for stopped/slept workspaces: the files
    endpoints then serve from the backup (file tree + contents)
    instead of throwing 409 — the student sees their state until
    ▶ Start."""
    key = _ws_key(task, user)
    return (f"workspace_backups/{key}.tar.gz"
            if workspace_backup_tar(key).is_file() else None)


def _ws_require_writable(session: Session, task: Task, path: str) -> None:
    """Students only write files of the effective class ✏️ edit:
    👤 files do not exist for them (404), 🔒 files are read-only (403)."""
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
    """Workspace status for the solution UI (container, preset, degraded).

    Side effect: container is ensured idempotently (started/created).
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
        # Stopped/slept: file tree/contents come read-only from the
        # sleep backup (if present) — the files endpoints fall back
        # to it; the UI shows the files instead of "loading …".
        if str(ws.get("state")) != "running":
            out["container"]["files_from_backup"] = (
                workspace_backup_tar(_ws_key(task, user)).is_file())
        assets = await asyncio.to_thread(client.list_assets, task.course_id, task.id)
        out["assets"] = [{"path": a.get("path"), "size": a.get("size")} for a in assets]
        # Disk quota status (usage/quota/over) — isolated so that a
        # measured misbehavior does not take down the rest of the status.
        try:
            out["disk"] = await asyncio.to_thread(client.disk, _ws_key(task, user))
        except ComputeAgentError:
            out["disk"] = None
        # Listening ports (preview UI) — isolated like disk.
        try:
            out["ports"] = await asyncio.to_thread(
                client.ports, _ws_key(task, user))
        except ComputeAgentError:
            out["ports"] = []
    except ComputeAgentError as e:
        out["degraded"] = True
        out["error"] = e.message
    return out


@router.get("/tasks/{task_id}/workspace/ports")
async def workspace_ports(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Only the listening ports (light fast poll of the IDE after terminal
    input / Run — the full status would ensure/list assets/disk too)."""
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    try:
        return {"ports": await asyncio.to_thread(client.ports, _ws_key(task, user))}
    except ComputeAgentError as e:
        raise _agent_http(e)


@router.post("/tasks/{task_id}/workspace/ports/{port}/kill")
async def workspace_port_kill(
    task_id: int,
    port: int,
    force: bool = False,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kill the process of a listening port (preview UI: × at the port).

    Without force: SIGTERM + 5 s wait; if still occupied afterwards → 409
    (the UI offers forced termination as a second step).
    force=true: SIGKILL across the entire process tree.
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
    """Terminal (PTY) in the own workspace container.

    1:1 WS forwarding to the agent (token via query param). Optional
    ?cmd=<relative path>: the PTY starts the script directly (play button
    in the file tree); 👤 files are rejected. Protocol:
    Binary = raw terminal input/output · text = control
    ({"cols","rows"} init/resize · {"type":"exit","code"} · {"type":"error"}).
    """
    # Cookie auth manually (FastAPI WS does not support Depends)
    token = ws.cookies.get("access_token", "")
    payload = decode_access_token(token) if token else None
    user_id = payload.get("sub") if payload else None
    if not user_id:
        await ws.close(code=4401)
        return
    # WebSockets do not go through the HTTP language middleware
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
                # 👤 files do not exist for the student;
                # readonly/edit may be executed
                # (execute ≠ write).
                if _ws_effective_access(session, task, cmd_path) == "hidden":
                    raise HTTPException(404, tr("File not found."))
    except Exception:
        logger.warning("Workspace terminal: setup failed", exc_info=True)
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
        logger.warning("Workspace terminal: agent WS failed",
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
    """File list of the own container (/workspace).

    Stopped/slept: read-only fallback from the sleep backup tar
    (instead of 409) — the file tree shows the state until ▶ Start."""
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
    # Effective access class per file (effective incl. folder inheritance;
    # 👤 files are automatically missing in the container) + maintained
    # (tutor) order sort_order from the DB.
    fm = workspace_service.folder_map(session, task)
    file_rows = {f.path: f
                 for f in workspace_service.task_files(session, task)}
    for f in files:
        p = str(f.get("path") or "")
        row = file_rows.get(p)
        f["access"] = effective_file_access(p, row.access if row else None, fm)
        f["sort_order"] = row.sort_order if row else None
    # Folders: explicit class rows + real directories in the volume
    # (empty folders — e.g. via terminal/mkdir — would otherwise be invisible;
    # own: None marks implicit entries without their own row).
    try:
        vol_dirs = await asyncio.to_thread(client.list_dirs, key)
    except ComputeAgentError:
        vol_dirs = []
    if not vol_dirs:
        # Backup fallback (or empty volume): folders from the paths,
        # so that implicit directories stay visible in the tree.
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
    # no-store: avoid a cached (old) list after moves/deletes.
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
    """Load file content (for the editor). Binaries: as octet-stream.

    Stopped/slept: read-only fallback from the sleep backup tar."""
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
    """Save text file (editor save)."""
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
    """Create a new text file ({path, content})."""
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
    """Binary upload (datasets etc.) into the own container.

    Multi-upload (files/folders) runs client-side as multiple
    single requests; the target path carries the folder structure and is
    created incl. parent directories (docker-exec mkdir -p).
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
    """Move/rename file ({src, dst}) — only between files
    of the effective class ✏️ edit (🔒/👤 areas stay out)."""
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
    """Delete file from the own container."""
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
    """Create a (possibly empty) directory ({path}) — persisted
    in the volume, even if the folder stays (e.g. for terminal work)."""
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
    """Move/rename directory ({src, dst}) — also empty
    folders, only within the editable areas."""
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
    """Delete directory incl. contents from the own container."""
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
    """Reset workspace to the template.

    Deletes container + volume; on the next status call the
    workspace is created fresh and the starter files are rewritten.
    """
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    try:
        await asyncio.to_thread(client.delete_workspace, key)
    except ComputeAgentError as e:
        raise _agent_http(e)
    # Also remove the sleep backup — otherwise it would revive the deliberately
    # reset state on the next fresh workspace.
    delete_workspace_backup(key)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/stop")
async def workspace_stop(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Stop container manually (files/volume are retained).

    Creates the sleep backup IMMEDIATELY (like the idle sweep, just without
    waiting time): stopped = state is on the server = visible to the
    student (file tree, read-only) and to the LLM hint.
    Without a backup (e.g. volume over the cap) the old
    behavior remains — the stop itself always succeeds."""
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
            "workspace %s: stop backup failed — continuing without backup "
            "(state only visible after the idle sweep)", key)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/start")
async def workspace_start(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Explicitly start container (lifts the manual stop lock).

    After an idle sleep the volume is on the server (backup) — the
    agent then creates a fresh volume, and the backup is restored from the server
    as in the auto-start flow (ensure_workspace)."""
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
    """Student download package (task template): workspace files + data/
    + docker-compose + images/ (public base image + thin layer)
    + README. Deliberately contains NO sample solution/private tests/verify."""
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
    """Student download package of the OWN solution: same structure as the
    task template (Dockerfile + .init.sh + compose, same setup), but
    workspace/ contains the own + code-generated files of the
    current workspace instead of the starter files."""
    from fastapi.responses import Response
    from services.compose_gen import build_package
    task = await _load_ws_task(task_id, session, user)
    client = _ws_client_or_error(session, task)
    key = _ws_key(task, user)
    try:
        # (Re-)create container after an idle kill — volume/files stay.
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
