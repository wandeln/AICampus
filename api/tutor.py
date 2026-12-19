"""
Tutor endpoints: task management + grading + overview.

Roles: tutor and PROF (in the course), admin (global)
"""

import asyncio
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import statistics
import tempfile
import zipfile
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from sqlmodel import Session, SQLModel, delete, select

from database.base import engine, get_session
from database.models import (
    Challenge,
    ChallengeRead,
    ContentVersion,
    Course,
    CourseMedia,
    CourseRole,
    CourseSettings,
    Feedback,
    FeedbackSource,
    GlobalUserRole,
    HintExchange,
    MediaUsage,
    Submission,
    SubmissionStatus,
    Task,
    TaskType,
    TaskWorkspaceFile,
    TaskWorkspaceFolder,
    TaskWorkspaceOrder,
    User,
    UserCourse,
    WorkspaceRun,
    WorkspaceRunStatus,
)
from services.auth_service import get_current_user, require_course_access
from services.i18n import tr
from services import file_edits
from services import notifications
from services import trash_service
from services import version_service
from services.export_service import ExportService
from services.grading_service import GradingService
from services.llm_service import LLMService
from services.mc_service import (
    McValidationError,
    mc_report_summary,
    mc_total_points,
    parse_mc_data,
    parse_student_answers,
    student_view as _mc_student_view,
    tutor_view as _mc_tutor_view,
    validate_mc_data as _mc_validate,
)
from services import media_service
from services.media_service import sync_media_usages
from services.llm_context import tutor_course_context
from services import upload_service
from services import applet_task_service
from services.task_clone import clone_task
from api.media import llm_applet_code
from config import MEDIA_DIR, UPLOAD_MAX_FILE_BYTES
from services.settings_resolver import get_effective_compute_config, get_effective_llm_config
from services.task_release import solution_release_value
from services.task_filter import multi_keyword_matches, parse_type_filter, task_matches_challenge
from services.timeutil import deadline_expired, deadline_from_local, deadline_iso, utc_iso
from services.workspace_presets import (
    IMAGE_SELECTION_FIELDS,
    validate_workspace_generation,
)
from services.workspace_service import (
    MAX_FILE_BYTES,
    MAX_WORKSPACE_TOTAL_BYTES,
    TEST_SOLUTION_SCRIPT,
    apply_workspace_env_fields as _apply_workspace_env_fields,
    check_image_spec as _check_image_spec,
    effective_file_access,
    effective_folder_access,
    ensure_fresh_workspace,
    file_disk_path,
    parse_engine_list as _parse_engine_list,
    schedule_task_sync as _schedule_workspace_sync,
    task_has_init,
    task_init_hash,
    task_workspace_dir,
    test_run_key,
    validate_workspace_provided as _validate_workspace_provided,
    workspace_service,
)

router = APIRouter(prefix="/api", tags=["Tutor"])
grading_service = GradingService()
llm_service = LLMService()


def _normalize_deadline(raw: Optional[str], tz_name: Optional[str] = None) -> Optional[str]:
    """Deadline input → ISO-UTC (Z) for the DB.

    raw is a local wall-clock value (datetime-local, e.g. "2025-02-15T23:59");
    tz_name is the IANA zone of the creator's browser (body.deadline_tz).
    Without a zone the campus zone applies. Empty value → None (remove deadline).
    """
    if raw in (None, ""):
        return None
    try:
        return deadline_from_local(raw, tz_name)
    except (ValueError, KeyError):
        raise HTTPException(400, tr("Invalid deadline or time zone."))
export_service = ExportService()
logger = logging.getLogger(__name__)


def _check_course_role(user: User, course_id: int, session: Session):
    """
    Checks whether the user is PROF or TUTOR in the course.
    Global admin always has access.
    Raises HTTPException 403 if there is no permission.
    """
    if user.role == GlobalUserRole.ADMIN:
        return
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("Only lecturers/tutors may access this data."))


# ═══════════════════════════════════════════════════════════════════
# WORKSPACE TASKS (helpers)
# ═══════════════════════════════════════════════════════════════════
# Environment fields/engine list/image spec/validation + sync scheduling
# live in services/workspace_service.py (alias-imported above), so that
# version_service.py (version restore) can use them too.


def _task_pool_agents(session: Session, task: Task) -> list[dict]:
    """Agents of the task's engine pool (None → all registered)."""
    agents = workspace_service.get_agents(session, task.course_id)
    engine_names = workspace_service.task_engine_names(task)
    if engine_names:
        by_name = {a["name"]: a for a in agents}
        agents = [by_name[n] for n in engine_names if n in by_name]
    return agents


async def _load_workspace_task(
    task_id: int,
    session: Session,
    user: User,
) -> Task:
    """Load task + check PROF/tutor access (course_id not in the path)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    _check_course_role(user, task.course_id, session)
    return task


# ═══════════════════════════════════════════════════════════════════
# TASKS
# ═══════════════════════════════════════════════════════════════════

@router.get("/courses/{course_id}/tasks")
async def list_tasks(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """List all tasks of a course."""
    tasks = list(session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all())
    
    return [
        {
            "id": t.id,
            "title": t.title,
            "task_type": t.task_type.value,
            "max_points": t.max_points,
            "max_attempts": t.max_attempts,
            "deadline": deadline_iso(t.deadline),
            "submission_count": len(t.submissions),
            "is_visible": t.is_visible,
            "hints_enabled": t.hints_enabled,
            "display_order": t.display_order,
            "created_at": utc_iso(t.created_at),
        }
        for t in tasks
    ]


@router.post("/courses/{course_id}/tasks")
async def create_task(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Create a new task."""
    user, _ = user_and_course
    body = await request.json()

    # Position: default at the end of the list. after_task_id (tutor list with
    # active filter): directly after this task; 0 = at the very beginning.
    existing_tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .order_by(Task.display_order.desc())  # type: ignore[attr-defined]
    ).all()
    next_order = existing_tasks[0].display_order + 1 if existing_tasks else 0
    # Unknown/foreign ID (e.g. meanwhile deleted) → default (end).
    after_id = str(body.get("after_task_id") or "")
    after = next((t for t in existing_tasks if str(t.id) == after_id), None)
    if after or (after_id == "0" and existing_tasks):
        next_order = after.display_order + 1 if after else existing_tasks[-1].display_order
        for other in existing_tasks:
            if other.display_order >= next_order:
                other.display_order += 1
                session.add(other)

    model_solution = body.get("model_solution")
    # model_solution may be None (optional)
    if model_solution == "":
        model_solution = None

    text_template = body.get("text_template")
    # text_template is optional (answer skeleton for text tasks)
    if text_template == "":
        text_template = None

    try:
        task_type = TaskType(body.get("task_type", "text"))
    except ValueError:
        raise HTTPException(400, tr("Invalid task type: {type}", type=repr(body.get('task_type'))))

    max_points = body.get("max_points", 10)
    try:
        max_points = int(max_points)
    except (TypeError, ValueError):
        raise HTTPException(400, tr("Max. points must be a number."))
    if max_points < 0:
        raise HTTPException(400, tr("Max. points must be at least 0."))

    # Multiple choice: validate mc_data; with questions max_points is computed from
    # the sum of points (tutor only enters question points).
    # Empty mc_data allowed (task not yet configured — is hidden
    # by default, submit rejects).
    mc_data_value: Optional[str] = None
    if task_type == TaskType.MC:
        raw_mc = body.get("mc_data")
        if isinstance(raw_mc, str) and raw_mc.strip():
            try:
                mc_parsed = parse_mc_data(raw_mc)
            except McValidationError as e:
                raise HTTPException(400, tr("Multiple-choice error: {error}", error=e))
            mc_data_value = json.dumps(mc_parsed, ensure_ascii=False)
            max_points = mc_total_points(mc_parsed)
        elif raw_mc not in (None, ""):
            raise HTTPException(400, tr("mc_data must be a JSON string."))

    applet_src: Optional[str] = None
    if task_type == TaskType.APPLET:
        try:
            applet_src = applet_task_service.normalize_applet_src(
                session, course_id, body.get("applet_src"))
        except applet_task_service.AppletTaskError as e:
            raise HTTPException(400, str(e))

    task = Task(
        course_id=course_id,
        created_by=user.id,  # type: ignore[arg-type]
        title=body.get("title", ""),
        task_type=task_type,
        description=body.get("description", ""),
        model_solution=model_solution,
        max_points=max_points,
        max_attempts=body.get("max_attempts"),
        deadline=_normalize_deadline(body.get("deadline"), body.get("deadline_tz")),
        text_template=text_template,
        mc_data=mc_data_value,
        applet_src=applet_src,
        is_visible=body.get("is_visible", False),  # Default: hidden for students
        hints_enabled=body.get("hints_enabled", True),
        auto_grading_enabled=body.get("auto_grading_enabled", True),
        solution_release=solution_release_value(body.get("solution_release")),
        display_order=next_order,
    )
    if task_type == TaskType.WORKSPACE:
        _apply_workspace_env_fields(task, body)
        task.workspace_engines = _parse_engine_list(body.get("workspace_engines"))
        task.workspace_image = _check_image_spec(session, course_id,
                                                 body.get("workspace_image"))
        _validate_workspace_provided(session, task)

    session.add(task)
    session.commit()
    session.refresh(task)
    sync_media_usages(session, course_id)
    if task_type == TaskType.UPLOAD:
        # Stale-dir protection: if old upload files still lie under the new task ID
        # (ID reuse), the task must start empty.
        upload_service.cleanup_task(task.id)
    if task_type == TaskType.WORKSPACE:
        # Stale-dir protection: if an old workspace folder still lies under the new
        # task ID (ID reuse), the task must start empty.
        old_dir = task_workspace_dir(task.id)
        if old_dir.is_dir():
            shutil.rmtree(old_dir, ignore_errors=True)
        # Stub scripts immediately (empty file tree) — without waiting for the
        # runnable state (image/engine); on_task_saved heals afterwards.
        try:
            workspace_service.ensure_system_stubs(session, task)
        except Exception as e:  # noqa: BLE001 — stubs must not block creation
            logger.warning("System-Stubs (task %s): %s", task.id, e)
        _schedule_workspace_sync(task.id)

    v = version_service.mark_created(session, user, "task", task.id)
    return {
        "message": tr("Task '{title}' created.", title=task.title),
        "task": {
            "id": task.id,
            "title": task.title,
            "task_type": task.task_type.value,
            **({"version_id": v["id"]} if v else {}),
        },
    }


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Load a single task."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    
    # Check course access
    statement = (
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    )
    if not session.exec(statement).first():
        raise HTTPException(403, tr("No access to this task."))
    
    is_tutor = (
        user.role == GlobalUserRole.ADMIN
        or (
            session.exec(
                select(UserCourse.role_in_course)
                .where(UserCourse.user_id == user.id)
                .where(UserCourse.course_id == task.course_id)
            ).first()
            in (CourseRole.PROF, CourseRole.TUTOR)
        )
    )
    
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
        "auto_grading_enabled": task.auto_grading_enabled,
    }

    # Multiple choice: students see ONLY option texts (no correct flag,
    # no feedback) — otherwise the solution would be recognizable in DevTools.
    if task.task_type.value == "mc" and task.mc_data:
        try:
            mc_parsed = parse_mc_data(task.mc_data)
        except McValidationError:
            mc_parsed = None
        if mc_parsed is not None:
            result["mc_data"] = (
                _mc_tutor_view(mc_parsed) if is_tutor
                else _mc_student_view(
                    mc_parsed, task_id=task.id, user_id=user.id))

    # Workspace task: preset/GPU for everyone (UI badges, editor mode),
    # spec/files only for tutors
    if task.task_type.value == "workspace":
        result["workspace_main_file"] = task.workspace_main_file
        try:
            result["workspace_engines"] = (
                json.loads(task.workspace_engines)
                if task.workspace_engines else None)
        except (json.JSONDecodeError, TypeError):
            result["workspace_engines"] = None
        result["workspace_image"] = task.workspace_image
        if is_tutor:
            result["workspace_timeout"] = task.workspace_timeout
            result["workspace_cpu"] = task.workspace_cpu
            result["workspace_memory"] = task.workspace_memory
            result["workspace_disk_quota"] = task.workspace_disk_quota
            result["workspace_internet"] = task.workspace_internet
            result["workspace_assets_status"] = task.workspace_assets_status
    
    if task.task_type.value == "upload":
        result["upload_template"] = task.upload_template
        result["has_upload_template"] = (
            upload_service.task_upload_file(task.id, task.upload_template) is not None)
        if is_tutor:
            result["upload_solution_file"] = task.upload_solution_file
            result["has_upload_solution_file"] = (
                upload_service.task_upload_file(task.id, task.upload_solution_file) is not None)

    if task.task_type.value == "applet":
        result["applet_src"] = task.applet_src

    if is_tutor:
        result["model_solution"] = task.model_solution
        result["solution_release"] = task.solution_release
        result["is_visible"] = task.is_visible

    return result


@router.put("/tasks/{task_id}")
async def update_task(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Edit task."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    
    # Manual course access check (course_id not in the path)
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to edit this task."))
    
    body = await request.json()
    
    # Update allowed fields
    old_task_type = task.task_type
    if "title" in body: task.title = body["title"]
    if "task_type" in body: task.task_type = TaskType(body["task_type"])
    if "description" in body: task.description = body["description"]
    
    # model_solution: leerer String → None (optional)
    if "model_solution" in body:
        val = body["model_solution"]
        task.model_solution = None if val == "" else val
    
    if "max_points" in body:
        mp = body["max_points"]
        try:
            mp = int(mp)
        except (TypeError, ValueError):
            raise HTTPException(400, tr("Max. points must be a number."))
        if mp < 0:
            raise HTTPException(400, tr("Max. points must be at least 0."))
        task.max_points = mp
    if "max_attempts" in body:
        task.max_attempts = None if body["max_attempts"] in (None, "") else int(body["max_attempts"])
    if "deadline" in body:
        task.deadline = _normalize_deadline(body["deadline"], body.get("deadline_tz"))
    if "text_template" in body:
        val = body["text_template"]
        task.text_template = None if val in (None, "") else val
    if "is_visible" in body: task.is_visible = body["is_visible"]
    if "hints_enabled" in body: task.hints_enabled = body["hints_enabled"]
    if "auto_grading_enabled" in body: task.auto_grading_enabled = body["auto_grading_enabled"]
    if "solution_release" in body: task.solution_release = solution_release_value(body["solution_release"])

    # Multiple choice: validate mc_data; with questions max_points is computed from
    # the sum of the questions' points (overrides entered points).
    if "mc_data" in body:
        val = body["mc_data"]
        if val is None or (isinstance(val, str) and not val.strip()):
            task.mc_data = None
        else:
            try:
                mc_parsed = parse_mc_data(val)
            except McValidationError as e:
                raise HTTPException(400, tr("Multiple-choice error: {error}", error=e))
            task.mc_data = json.dumps(mc_parsed, ensure_ascii=False)
            if task.task_type == TaskType.MC:
                task.max_points = mc_total_points(mc_parsed)
    # Applet: check medium (+ #parameters); clear for other types
    if "applet_src" in body and task.task_type == TaskType.APPLET:
        try:
            task.applet_src = applet_task_service.normalize_applet_src(
                session, task.course_id, body["applet_src"])
        except applet_task_service.AppletTaskError as e:
            raise HTTPException(400, str(e))
    if task.task_type != TaskType.APPLET:
        task.applet_src = None
    # Type change away from MC: dispose of old mc_data
    if "task_type" in body and task.task_type != TaskType.MC and task.mc_data:
        task.mc_data = None
    # Type change away from text: dispose of old text_template
    if "task_type" in body and task.task_type != TaskType.TEXT and task.text_template:
        task.text_template = None
    # Type change away from workspace: dispose of workspace rows/files so that
    # session.delete(task) later leaves no orphaned NOT NULL FK rows.
    # Version snapshots are retained (old workspace versions restorable).
    if "task_type" in body and old_task_type == TaskType.WORKSPACE \
            and task.task_type != TaskType.WORKSPACE:
        workspace_service.discard_workspace_content(session, task)
    # Type change away from upload: dispose of files + fields
    if "task_type" in body and old_task_type == TaskType.UPLOAD \
            and task.task_type != TaskType.UPLOAD:
        upload_service.remove_task_file(task.id, task.upload_template)
        upload_service.remove_task_file(task.id, task.upload_solution_file)
        task.upload_template = None
        task.upload_solution_file = None
    # Type change to upload: stale-dir protection (old files of other tasks)
    if "task_type" in body and old_task_type != TaskType.UPLOAD \
            and task.task_type == TaskType.UPLOAD:
        upload_service.cleanup_task(task.id)

    # Workspace fields (environment + files; only explicitly passed keys)
    if task.task_type == TaskType.WORKSPACE:
        _apply_workspace_env_fields(task, body)
    if "workspace_engines" in body:
        task.workspace_engines = _parse_engine_list(body["workspace_engines"])
    if "workspace_image" in body:
        task.workspace_image = _check_image_spec(session, task.course_id,
                                                 body["workspace_image"])

    task.updated_at = datetime.now(timezone.utc)
    if task.task_type == TaskType.WORKSPACE:
        _validate_workspace_provided(session, task)
    session.add(task)
    session.commit()
    session.refresh(task)
    # Live update: open script/slides previews update the refmap
    # so that @task: boxes (title/points) are re-rendered without a reload.
    notifications.push_content_updated(session, task.course_id, "task", int(task.id))
    sync_media_usages(session, task.course_id)
    if task.task_type.value == "workspace":
        # Self-healing: create stub scripts directly if the file tree
        # is empty (e.g. just became a workspace via type change).
        try:
            workspace_service.ensure_system_stubs(session, task)
        except Exception as e:  # noqa: BLE001 — stubs must not block the save
            logger.warning("System-Stubs (task %s): %s", task.id, e)
        _schedule_workspace_sync(task.id)

    return {"message": tr("Task updated."), "task": {"id": task.id, "title": task.title}}


@router.delete("/tasks/{task_id}")
async def delete_task(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Move task to the trash (tutor/admin of the course only).

    Reversible: only `deleted_at` is set; files, workspace and
    submissions are retained. Restore: course settings →
    trash. Permanent deletion only via CLI purge.
    """
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    
    # Check whether the user may edit the task's course
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to delete this task."))

    task_course_id = task.course_id
    task_title = task.title
    trash_service.soft_delete(session, task)
    # Live update: @task: references in open previews now show ❓.
    # (task_id from the path — `task.id` would be expired after the commit)
    notifications.push_content_updated(session, task_course_id, "task", task_id)
    sync_media_usages(session, task_course_id)
    return {"message": tr("Task '{title}' moved to the trash.", title=task_title)}


# ═══════════════════════════════════════════════════════════════════
# CHALLENGES (named task filters, see Challenge model)
# ═══════════════════════════════════════════════════════════════════

def _validate_challenge_payload(
    body: dict, session: Session, course_id: int, exclude_id: Optional[int] = None
) -> dict:
    """Validate name/filter_text/type_filter → sanitized fields."""
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, tr("Challenge name must not be empty."))
    if len(name) > 100:
        raise HTTPException(400, tr("Challenge name too long (max. 100 characters)."))
    dupes = session.exec(
        select(Challenge)
        .where(Challenge.course_id == course_id)  # type: ignore[arg-type]
        .where(Challenge.name.collate("NOCASE") == name)  # type: ignore[union-attr]
    ).all()
    if any(c.id != exclude_id for c in dupes):
        raise HTTPException(409, tr("Challenge '{name}' already exists in this course.", name=name))
    type_values = parse_type_filter(str(body.get("type_filter") or ""))
    known = {tt.value for tt in TaskType}
    unknown = [t for t in type_values if t not in known]
    if unknown:
        raise HTTPException(400, tr("Unknown task type: {types}", types=', '.join(unknown)))
    return {
        "name": name,
        "filter_text": str(body.get("filter_text") or "").strip(),
        "type_filter": ",".join(type_values),
    }


def _visible_course_tasks(session: Session, course_id: int) -> list[Task]:
    return list(session.exec(
        select(Task)
        .where(Task.course_id == course_id)  # type: ignore[arg-type]
        .where(Task.is_visible == True)  # type: ignore[cmp-eql]
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all())


def _challenge_payload(ch: Challenge, all_tasks: list[Task]) -> dict:
    matched = [t for t in all_tasks if task_matches_challenge(t, ch.filter_text, ch.type_filter)]
    return {
        **ChallengeRead.model_validate(ch).model_dump(mode="json"),
        "matched_count": len(matched),
        # Completed: deadline of all matching tasks has passed
        "completed": bool(matched) and all(deadline_expired(t.deadline) for t in matched),
    }


@router.get("/courses/{course_id}/challenges")
def list_challenges(
    course_id: int,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Challenges of the course (with preview of the matching tasks)."""
    _, _ = user_and_course
    if not session.get(Course, course_id):
        raise HTTPException(404, tr("Course not found."))
    challenges = session.exec(
        select(Challenge)
        .where(Challenge.course_id == course_id)  # type: ignore[arg-type]
        .order_by(Challenge.display_order, Challenge.name.collate("NOCASE"))  # type: ignore[union-attr]
    ).all()
    all_tasks = _visible_course_tasks(session, course_id)
    return {"challenges": [_challenge_payload(c, all_tasks) for c in challenges]}


@router.post("/courses/{course_id}/challenges")
async def create_challenge(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Create challenge (named task filter)."""
    _, _ = user_and_course
    if not session.get(Course, course_id):
        raise HTTPException(404, tr("Course not found."))
    data = _validate_challenge_payload(await request.json(), session, course_id)
    last = session.exec(
        select(Challenge.display_order)
        .where(Challenge.course_id == course_id)  # type: ignore[arg-type]
        .order_by(Challenge.display_order.desc())  # type: ignore[attr-defined]
    ).first()
    ch = Challenge(course_id=course_id, display_order=(last + 1) if last is not None else 0, **data)
    session.add(ch)
    session.commit()
    session.refresh(ch)
    notifications.push_content_updated(session, course_id, "challenge", ch.id)
    return {"message": tr("Challenge created."), "challenge": _challenge_payload(ch, _visible_course_tasks(session, course_id))}


@router.patch("/courses/{course_id}/challenges/reorder")
async def reorder_challenges(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Set order of the challenges (body: {challenge_ids: [...]})."""
    _, _ = user_and_course
    ids = (await request.json()).get("challenge_ids") or []
    for idx, cid in enumerate(ids):
        ch = session.get(Challenge, cid)
        if not ch or ch.course_id != course_id:
            raise HTTPException(400, tr("Challenge {id} does not belong to this course.", id=cid))
        ch.display_order = idx
        session.add(ch)
    session.commit()
    notifications.push_content_updated(session, course_id, "challenge", 0)
    return {"message": tr("Challenge order updated.")}


@router.patch("/courses/{course_id}/challenges/{challenge_id}")
async def update_challenge(
    course_id: int,
    challenge_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Rename challenge/change filter."""
    _, _ = user_and_course
    ch = session.get(Challenge, challenge_id)
    if not ch or ch.course_id != course_id:
        raise HTTPException(404, tr("Challenge not found."))
    data = _validate_challenge_payload(await request.json(), session, course_id, exclude_id=ch.id)
    ch.name = data["name"]
    ch.filter_text = data["filter_text"]
    ch.type_filter = data["type_filter"]
    ch.updated_at = datetime.now(timezone.utc)
    session.add(ch)
    session.commit()
    session.refresh(ch)
    notifications.push_content_updated(session, course_id, "challenge", ch.id)
    return {"message": tr("Challenge updated."), "challenge": _challenge_payload(ch, _visible_course_tasks(session, course_id))}


@router.delete("/courses/{course_id}/challenges/{challenge_id}")
def delete_challenge(
    course_id: int,
    challenge_id: int,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Delete challenge (pure configuration — hard delete, no trash)."""
    _, _ = user_and_course
    ch = session.get(Challenge, challenge_id)
    if not ch or ch.course_id != course_id:
        raise HTTPException(404, tr("Challenge not found."))
    name = ch.name
    session.delete(ch)
    session.commit()
    notifications.push_content_updated(session, course_id, "challenge", challenge_id)
    return {"message": tr("Challenge '{name}' deleted.", name=name)}


@router.post("/tasks/{task_id}/duplicate")
async def duplicate_task(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Duplicate task (tutor/admin of the course only).

    Copies all data of the task (without submissions, feedback and hints)
    and inserts the copy directly after the original.
    Workspace tasks: additionally settings, files and access classes;
    asset sync + init build run in the background for the copy.
    """
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    # Check whether the user may edit the task's course
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to duplicate this task."))

    body = await request.json()
    new_title = (body.get("title") or "").strip()
    if not new_title:
        raise HTTPException(400, tr("Title must not be empty."))

    # Copy directly after the original: shift all later tasks back by one
    for other in session.exec(
        select(Task)
        .where(Task.course_id == task.course_id)
        .where(Task.display_order > task.display_order)
    ).all():
        other.display_order += 1
        session.add(other)

    new_task = clone_task(
        session, task, course_id=task.course_id, created_by=user.id,  # type: ignore[arg-type]
        title=new_title, display_order=task.display_order + 1,
    )

    session.commit()
    session.refresh(new_task)
    sync_media_usages(session, task.course_id)
    version_service.mark_created(session, user, "task", new_task.id)

    if task.task_type.value == "workspace":
        _schedule_workspace_sync(new_task.id)

    return {
        "message": tr("Task '{title}' duplicated.", title=new_task.title),
        "task": {
            "id": new_task.id,
            "title": new_task.title,
            "task_type": new_task.task_type.value,
            "display_order": new_task.display_order,
        },
    }


# ═══════════════════════════════════════════════════════════════════
# UPLOAD TASKS (template + sample solution file)
# ═══════════════════════════════════════════════════════════════════

def _load_upload_task(task_id: int, session: Session, user: User) -> Task:
    """Load task + tutor access + upload type (guard for file endpoints)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if user.role != GlobalUserRole.ADMIN and not (membership and
            membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)):
        raise HTTPException(403, tr("No permission to edit this task."))
    if task.task_type != TaskType.UPLOAD:
        raise HTTPException(400, tr("This is not an upload task."))
    return task


async def _save_upload_task_file(task: Task, kind: str, file: UploadFile) -> str:
    """Save template/sample solution file (1 file, replaces the old one).
    Returns the new file name."""
    data = await file.read()
    if len(data) > UPLOAD_MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large (max. {mb} MB).", mb=UPLOAD_MAX_FILE_BYTES // (1024*1024)))
    try:
        name = upload_service.safe_filename(file.filename or "")
    except ValueError:
        raise HTTPException(400, tr("Invalid file name."))
    field = "upload_template" if kind == "template" else "upload_solution_file"
    old = getattr(task, field)
    upload_service.save_task_file(task.id, name, data)
    if old and old != name:
        upload_service.remove_task_file(task.id, old)
    setattr(task, field, name)
    return name


def _serve_upload_file(path) -> FileResponse:
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@router.post("/tasks/{task_id}/upload/template")
async def upload_template_file(
    task_id: int,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Upload template file (one file; replaces the previous one)."""
    task = _load_upload_task(task_id, session, user)
    name = await _save_upload_task_file(task, "template", file)
    session.add(task)
    session.commit()
    session.refresh(task)
    p = upload_service.task_upload_file(task.id, name)
    return {"ok": True, "filename": name,
            "size": p.stat().st_size if p else None}


@router.delete("/tasks/{task_id}/upload/template")
async def delete_template_file(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Remove template file."""
    task = _load_upload_task(task_id, session, user)
    if task.upload_template:
        upload_service.remove_task_file(task.id, task.upload_template)
        task.upload_template = None
        session.add(task)
        session.commit()
        session.refresh(task)
    return {"ok": True}


@router.get("/tasks/{task_id}/upload/template")
async def download_template_file(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Download template file (student for editing, or tutor)."""
    task = session.get(Task, task_id)
    if not task or task.task_type != TaskType.UPLOAD:
        raise HTTPException(404, tr("Task not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if user.role != GlobalUserRole.ADMIN and not membership:
        raise HTTPException(403, tr("No access to this task."))
    is_tutor = user.role == GlobalUserRole.ADMIN or (membership and
                 membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR))
    if not is_tutor and not task.is_visible:
        raise HTTPException(404, tr("Task not found."))
    p = upload_service.task_upload_file(task.id, task.upload_template)
    if not p:
        raise HTTPException(404, tr("No template file for this task."))
    return _serve_upload_file(p)


@router.post("/tasks/{task_id}/upload/solution")
async def upload_solution_file(
    task_id: int,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Upload sample solution file (one file; replaces the previous one)."""
    task = _load_upload_task(task_id, session, user)
    name = await _save_upload_task_file(task, "solution", file)
    session.add(task)
    session.commit()
    session.refresh(task)
    p = upload_service.task_upload_file(task.id, name)
    return {"ok": True, "filename": name,
            "size": p.stat().st_size if p else None}


@router.delete("/tasks/{task_id}/upload/solution")
async def delete_solution_file(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Remove sample solution file."""
    task = _load_upload_task(task_id, session, user)
    if task.upload_solution_file:
        upload_service.remove_task_file(task.id, task.upload_solution_file)
        task.upload_solution_file = None
        session.add(task)
        session.commit()
        session.refresh(task)
    return {"ok": True}


@router.get("/tasks/{task_id}/upload/solution")
async def download_solution_file(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Download sample solution file (tutor only)."""
    task = _load_upload_task(task_id, session, user)
    p = upload_service.task_upload_file(task.id, task.upload_solution_file)
    if not p:
        raise HTTPException(404, tr("No sample solution file for this task."))
    return _serve_upload_file(p)


@router.get("/tasks/{task_id}/submissions/{submission_id}/upload/download")
async def download_submission_upload(
    task_id: int,
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Download submitted file (tutor or the student themselves)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    submission = session.get(Submission, submission_id)
    if not submission or submission.task_id != task.id:
        raise HTTPException(404, tr("Submission not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    is_tutor = user.role == GlobalUserRole.ADMIN or (membership and
                 membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR))
    if not is_tutor and submission.student_id != user.id:
        raise HTTPException(403, tr("No access to this submission."))
    p = upload_service.submission_upload_file(submission.id, submission.upload_file)
    if not p:
        raise HTTPException(404, tr("No file for this submission."))
    return _serve_upload_file(p)


@router.get("/tasks/{task_id}/submissions/upload/download-all")
async def download_all_upload_submissions(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Download all submissions as one zip (tutor/PROF/ADMIN only):
    per student the latest submission, each in a folder named after the
    unique username."""
    task = _load_upload_task(task_id, session, user)
    subs = session.exec(select(Submission).where(Submission.task_id == task.id)).all()
    # Latest submission per student (submitted_at, fallback: id)
    latest: dict[int, Submission] = {}
    for s in subs:
        cur = latest.get(s.student_id)
        if cur is None or (s.submitted_at, s.id) > (cur.submitted_at, cur.id):
            latest[s.student_id] = s
    if not latest:
        raise HTTPException(400, tr("No submissions available."))
    with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
        tmp_name = tmp.name
    try:
        count = 0
        with zipfile.ZipFile(tmp_name, "w", zipfile.ZIP_DEFLATED) as zf:
            for student_id, sub in latest.items():
                p = upload_service.submission_upload_file(sub.id, sub.upload_file)
                student = session.get(User, student_id)
                if p and student:
                    folder = student.username.replace("/", "_")
                    zf.write(p, arcname=f"{folder}/{p.name}")
                    count += 1
        if count == 0:
            raise HTTPException(400, tr("No submission files found."))
    except Exception:
        os.unlink(tmp_name)
        raise
    safe_title = re.sub(r"[^\w\- ]", "", task.title).strip() or tr("Task-{id}", id=task.id)
    return FileResponse(
        tmp_name, media_type="application/zip",
        filename=f"{safe_title}_abgaben.zip",
        background=BackgroundTask(os.unlink, tmp_name),
    )


# ─── Upload viewer (file list + file content, tutor + student) ──────

def _load_submission_for_upload(submission_id: int, session: Session,
                                user: User) -> tuple[Task, Submission]:
    """Submission of an upload task + access (tutor or own student)."""
    submission = session.get(Submission, submission_id)
    if not submission:
        raise HTTPException(404, tr("Submission not found."))
    task = session.get(Task, submission.task_id)
    if not task or task.task_type != TaskType.UPLOAD:
        raise HTTPException(404, tr("Submission not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    is_tutor = user.role == GlobalUserRole.ADMIN or (membership and
                 membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR))
    if not is_tutor and submission.student_id != user.id:
        raise HTTPException(403, tr("No access to this submission."))
    return task, submission


@router.get("/submissions/{submission_id}/upload/files")
async def list_submission_upload_files(
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """File list of the submitted file (zip → unpacked tree)."""
    _, submission = _load_submission_for_upload(submission_id, session, user)
    p = upload_service.submission_upload_file(submission.id, submission.upload_file)
    if not p:
        raise HTTPException(404, tr("No file for this submission."))
    return {"files": upload_service.list_upload_files(p)}


@router.get("/submissions/{submission_id}/upload/files/{path:path}")
async def read_submission_upload_file(
    submission_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Content of a file of the submitted file (viewer, max. 2 MB)."""
    _, submission = _load_submission_for_upload(submission_id, session, user)
    p = upload_service.submission_upload_file(submission.id, submission.upload_file)
    if not p:
        raise HTTPException(404, tr("No file for this submission."))
    try:
        data = upload_service.read_upload_file(p, path)
    except FileNotFoundError:
        raise HTTPException(404, tr("File not found."))
    except ValueError:
        raise HTTPException(400, tr("Invalid file path."))
    is_binary = b"\x00" in data[:1024]
    return Response(
        content=data,
        media_type="application/octet-stream" if is_binary else "text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.patch("/tasks/{task_id}/visibility")
async def toggle_task_visibility(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Toggle visibility of a task (PROF/TUTOR only)."""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))
    
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to change the visibility."))
    
    body = await request.json()
    new_visibility = body.get("is_visible", not task.is_visible)
    task.is_visible = new_visibility
    
    session.add(task)
    session.commit()
    session.refresh(task)
    notifications.push_content_updated(session, task.course_id, "task", task.id,
                                       origin_type="visibility")
    
    status_msg = tr("Task is now visible.") if task.is_visible else tr("Task is now hidden.")
    return {"message": status_msg, "is_visible": task.is_visible}


@router.post("/tasks/{task_id}/reset-own-submissions")
async def reset_own_submissions(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Deletes all own submissions for a task (PROF/TUTOR only).

    Enables tutors/PROFs to reset their own tests in order to
    test the task more thoroughly (student view).
    """
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission."))

    # Find all own submissions (incl. feedback)
    own_subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task_id)
        .where(Submission.student_id == user.id)
    ).all()

    count = 0
    for sub in own_subs:
        for fb in sub.feedback_list:
            session.delete(fb)
        session.delete(sub)
        count += 1

    session.commit()
    return {"message": tr("{n} submission(s) reset.", n=count)}


class TaskReorderRequest(SQLModel):
    task_ids: list[int]


@router.patch("/courses/{course_id}/tasks/reorder")
async def reorder_tasks(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Change the order of tasks in a course (PROF/TUTOR only)."""
    _user, _cid = user_and_course

    body = await request.json()
    task_ids = body.get("task_ids", [])

    if not task_ids:
        return {"message": tr("No tasks to move specified.")}

    # Confirm that all tasks belong to the course
    for tid in task_ids:
        task = session.get(Task, tid)
        if not task or task.course_id != course_id:
            raise HTTPException(400, tr("Task {id} does not belong to this course.", id=tid))

    # Update order
    for idx, tid in enumerate(task_ids):
        task = session.get(Task, tid)
        if task:
            task.display_order = idx
            session.add(task)

    session.commit()

    return {"message": tr("Task order updated.")}


def _annotation_matches(annotation: Optional[str], filter_text: str) -> bool:
    """Annotation filter: semantics like `multi_keyword_matches` (all
    whitespace-separated terms must match as a word prefix)."""
    return multi_keyword_matches(annotation, filter_text)


def _overview_data(
    session: Session,
    course_id: int,
    filter_text: str,
    type_filter: str,
    annotation_filter: str,
):
    """Shared computation for points overview + live dashboard.

    Returns the visible tasks (filtered by title/type), the
    students (filtered by annotation) and the points of the
    latest submission per student/task.
    """
    # All visible tasks of the course
    tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all()

    # All students of the course (annotation filter, e.g. exercise group)
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()
    if annotation_filter:
        memberships = [m for m in memberships if _annotation_matches(m.annotation, annotation_filter)]

    # Task filter
    if filter_text:
        tasks = [t for t in tasks if multi_keyword_matches(t.title, filter_text)]
    type_values = parse_type_filter(type_filter)
    if type_values:
        tasks = [t for t in tasks if t.task_type.value in type_values]

    # Compute scores — batched (2 queries instead of one per student/task pair).
    # Previously: N×M submission queries + N×M lazy-load queries for feedback_list.
    task_ids = [t.id for t in tasks]
    student_ids = [m.user_id for m in memberships]

    # All submissions (only needed columns, no solution texts) for the
    # visible tasks/students in one query. Sorted ascending →
    # the last pair is the newest submission (id as tiebreak).
    pair_solve: dict[tuple[int, int], float] = {}    # Sum of solve_time per pair
    pair_latest: dict[tuple[int, int], int] = {}      # id of the newest submission per pair
    if task_ids and student_ids:
        rows = session.execute(
            select(
                Submission.student_id,
                Submission.task_id,
                Submission.id,
                Submission.submitted_at,
                Submission.solve_time_seconds,
            )
            .where(Submission.task_id.in_(task_ids))  # type: ignore[attr-defined]
            .where(Submission.student_id.in_(student_ids))  # type: ignore[attr-defined]
            .order_by(Submission.submitted_at.asc(), Submission.id.asc())  # type: ignore[attr-defined]
        ).all()
        for _sid, _tid, _sub_id, _sub_at, _solve in rows:
            key = (_sid, _tid)
            pair_solve[key] = pair_solve.get(key, 0.0) + (_solve or 0.0)
            pair_latest[key] = _sub_id  # ascending → last wins

    # Feedback only for the newest submissions (1 query).
    fb_by_sub: dict[int, list[Feedback]] = {}
    latest_ids = list(pair_latest.values())
    if latest_ids:
        for fb in session.exec(
            select(Feedback)
            .where(Feedback.submission_id.in_(latest_ids))  # type: ignore[attr-defined]
        ).all():
            fb_by_sub.setdefault(fb.submission_id, []).append(fb)

    scores = {}  # { student_id: { task_id: points } }
    has_override = {}  # { student_id: { task_id: bool } }
    has_submitted = {}  # { student_id: { task_id: bool } }
    has_feedback = {}  # { student_id: { task_id: bool } } — latest submission already graded
    solve_time = {}  # { student_id: { task_id: seconds } } — sum over all attempts

    for m in memberships:
        sid = m.user_id
        scores[sid] = {}
        has_override[sid] = {}
        has_submitted[sid] = {}
        has_feedback[sid] = {}
        solve_time[sid] = {}
        for task in tasks:
            key = (sid, task.id)
            solve_time[sid][task.id] = float(pair_solve.get(key, 0.0))

            human_points = 0.0
            llm_points = 0.0
            override_exists = False
            latest_id = pair_latest.get(key)
            if latest_id is not None:
                has_submitted[sid][task.id] = True
                latest_fb = fb_by_sub.get(latest_id, [])
                has_feedback[sid][task.id] = bool(latest_fb)
                for fb in latest_fb:
                    if fb.source == FeedbackSource.HUMAN:
                        human_points = max(human_points, fb.points_earned)
                        override_exists = True
                    else:
                        llm_points = max(llm_points, fb.points_earned)

            scores[sid][task.id] = human_points if override_exists else llm_points
            has_override[sid][task.id] = override_exists

    max_total = sum(t.max_points for t in tasks)
    return tasks, memberships, scores, has_override, has_submitted, has_feedback, max_total, solve_time


@router.get("/courses/{course_id}/overview")
def get_course_overview(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Overview table: all students x tasks with points."""
    _user, _ = user_and_course

    # Filters from query parameters
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()
    annotation_filter = request.query_params.get("annotation_filter", "").strip()

    tasks, memberships, scores, has_override, has_submitted, has_feedback, max_total, solve_time = _overview_data(
        session, course_id, filter_text, type_filter, annotation_filter
    )

    task_ids = [t.id for t in tasks]
    student_ids = [m.user_id for m in memberships]

    # Load users in one query (instead of m.user → N+1 lazy loads)
    users = {u.id: u for u in session.exec(select(User).where(User.id.in_(student_ids))).all()} if student_ids else {}

    # Total percentage per student
    student_list = []
    for m in memberships:
        student = users.get(m.user_id)
        if student is None:
            continue
        total = sum(scores[m.user_id].get(t.id, 0) for t in tasks)
        student_list.append({
            "id": student.id,
            "username": student.username,
            "name": student.name,
            "total_points": total,
            "annotation": m.annotation,
        })

    # Number of Socratic hints per student/task (all requests; empty dict = 0)
    hint_counts = {sid: {} for sid in student_ids}
    if task_ids and student_ids:
        for he in session.exec(
            select(HintExchange)
            .where(HintExchange.task_id.in_(task_ids))  # type: ignore[attr-defined]
            .where(HintExchange.student_id.in_(student_ids))  # type: ignore[attr-defined]
        ).all():
            hint_counts[he.student_id][he.task_id] = hint_counts[he.student_id].get(he.task_id, 0) + 1

    return {
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "task_type": t.task_type.value,
                "max_points": t.max_points,
            }
            for t in tasks
        ],
        "students": student_list,
        "scores": scores,
        "has_override": has_override,
        "has_submitted": has_submitted,
        "has_feedback": has_feedback,
        "solve_time": solve_time,
        "hint_counts": hint_counts,
        "max_total": max_total,
    }


# ─── Live-Dashboard (anonymisiert) ────────────────────────────────────────

LIVE_HIST_BINS = 10
LIVE_HIST_LABELS = [f"{i * 10}–{i * 10 + 10}" for i in range(LIVE_HIST_BINS - 1)] + ["90–100"]


def _histogram_counts(percentages: list[float]) -> list[int]:
    """Values in the range [0, 1] into 10 histogram bins (0–10 %, 10–20 %, …)."""
    counts = [0] * LIVE_HIST_BINS
    for p in percentages:
        idx = min(LIVE_HIST_BINS - 1, max(0, int(p * LIVE_HIST_BINS)))
        counts[idx] += 1
    return counts


@router.get("/courses/{course_id}/live-stats")
def get_course_live_stats(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Aggregated metrics for the anonymized live dashboard.

    Deliberately without any student-identifying data (no names, no
    IDs) — only totals and histograms over the filtered group.
    """
    _user, _ = user_and_course

    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()
    annotation_filter = request.query_params.get("annotation_filter", "").strip()

    tasks, memberships, scores, _has_override, has_submitted, _has_feedback, max_total, _solve_time = _overview_data(
        session, course_id, filter_text, type_filter, annotation_filter
    )

    count = len(memberships)
    if count == 0:  # Filter matches nobody → no metrics (division by 0)
        return {"available": False, "count": 0}

    totals = [sum(scores[m.user_id].get(t.id, 0) for t in tasks) for m in memberships]
    passed50 = sum(1 for total in totals if max_total > 0 and total / max_total >= 0.5)
    total_pct = [total / max_total if max_total > 0 else 0.0 for total in totals]

    tasks_payload = []
    for task in tasks:
        submitted = [
            scores[m.user_id][task.id]
            for m in memberships
            if has_submitted[m.user_id].get(task.id)
        ]
        pct_vals = [p / task.max_points if task.max_points > 0 else 0.0 for p in submitted]
        tasks_payload.append({
            "id": task.id,
            "title": task.title,
            "task_type": task.task_type.value,
            "max_points": task.max_points,
            "submitted": len(submitted),
            "avg": round(sum(submitted) / len(submitted), 1) if submitted else None,
            "median": round(statistics.median(submitted), 1) if submitted else None,
            "histogram": _histogram_counts(pct_vals),
        })

    return {
        "available": True,
        "count": count,
        "max_total": max_total,
        "stats": {
            "avg": round(sum(totals) / count, 1),
            "median": round(statistics.median(totals), 1),
            "min": min(totals),
            "max": max(totals),
            "passed50": passed50,
        },
        "hist_labels": LIVE_HIST_LABELS,
        "total_histogram": _histogram_counts(total_pct),
        "tasks": tasks_payload,
        "updated_at": utc_iso(datetime.now(timezone.utc)),
    }


@router.get("/courses/{course_id}/live-applet-stats")
async def get_course_live_applet_stats(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Anonymized points distribution of an applet task (@task_applet widget).

    Points of the latest submission of the filtered students (as in the
    live dashboard), as a histogram: up to 20 max points one bin per point
    (rounded down, 2.5 → "2"), otherwise 10 percent bins. Aggregates only.
    """
    annotation_filter = request.query_params.get("annotation_filter", "").strip()
    task_id_raw = request.query_params.get("task_id", "").strip()
    task = session.get(Task, int(task_id_raw)) if task_id_raw.isdigit() else None
    if task is None or task.course_id != course_id or task.task_type != TaskType.APPLET:
        raise HTTPException(400, tr("Not a valid applet task for this course."))
    if not task.is_visible:
        return {"available": False, "count": 0, "error": tr("Task has not been released yet.")}

    _tasks, memberships, scores, _o, has_submitted, _f, _m, _s = _overview_data(
        session, course_id, "", "", annotation_filter
    )
    if not memberships:
        return {"available": False, "count": 0}

    points = [scores[m.user_id].get(task.id, 0.0) for m in memberships
              if has_submitted[m.user_id].get(task.id)]
    mp = task.max_points
    if 0 < mp <= 20:
        labels = [str(i) for i in range(mp + 1)]
        bins = [0] * (mp + 1)
        for p in points:
            bins[min(mp, max(0, int(p + 1e-9)))] += 1
    else:
        labels = [f"{lbl} %" for lbl in LIVE_HIST_LABELS]
        bins = _histogram_counts([p / mp if mp > 0 else 0.0 for p in points])
    return {
        "available": True,
        "count": len(memberships),
        "submitted": len(points),
        "max_points": mp,
        "avg": round(sum(points) / len(points), 1) if points else None,
        "median": round(statistics.median(points), 1) if points else None,
        "labels": labels,
        "bins": bins,
    }


@router.get("/courses/{course_id}/live-mc-stats")
async def get_course_live_mc_stats(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Anonymized answer distribution of an MC task (live dashboard).

    Counts per answer option how often it was chosen in the latest
    submission of the filtered students — aggregates
    (counters) only, no identifying data.
    """
    _user, _ = user_and_course

    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()
    annotation_filter = request.query_params.get("annotation_filter", "").strip()
    task_id_raw = request.query_params.get("task_id", "").strip()

    # The task is selected directly (dropdown) → resolve against all visible
    # tasks of the course, not via the task search.
    task = None
    if task_id_raw.isdigit():
        cand = session.get(Task, int(task_id_raw))
        if (
            cand is not None
            and cand.course_id == course_id
            and cand.is_visible
            and cand.task_type == TaskType.MC
        ):
            task = cand
    if task is None:
        raise HTTPException(400, tr("Not a valid multiple-choice task for this course."))

    try:
        mc = parse_mc_data(task.mc_data)
    except McValidationError as e:
        raise HTTPException(400, str(e))

    _tasks, memberships, _scores, _has_override, _has_submitted, _has_feedback, _max_total, _solve_time = _overview_data(
        session, course_id, filter_text, type_filter, annotation_filter
    )

    count = len(memberships)
    if count == 0:  # Filter matches nobody → no metrics (division by 0)
        return {"available": False, "count": 0}

    # Latest submission per student for this task (sorted ascending
    # → the last one overwrites the earlier ones).
    student_ids = [m.user_id for m in memberships]
    latest: dict[int, Submission] = {}
    if student_ids:
        subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id.in_(student_ids))  # type: ignore[attr-defined]
            .order_by(Submission.submitted_at.asc())  # type: ignore[attr-defined]
        ).all()
        for sub in subs:
            latest[sub.student_id] = sub

    questions = mc["questions"]
    option_votes = [[0] * len(q["options"]) for q in questions]
    exact_correct = [0] * len(questions)
    submitted = 0

    for m in memberships:
        sub = latest.get(m.user_id)
        if sub is None:
            continue
        answers = parse_student_answers(sub.mc_answers)
        if not isinstance(answers, list):
            continue
        submitted += 1
        for qi, q in enumerate(questions):
            if qi >= len(answers) or not isinstance(answers[qi], list):
                continue
            try:
                chosen = {int(i) for i in answers[qi]}
            except (TypeError, ValueError):
                continue
            chosen = {i for i in chosen if 0 <= i < len(q["options"])}
            if not chosen:
                continue
            for i in chosen:
                option_votes[qi][i] += 1
            if chosen == {i for i, o in enumerate(q["options"]) if o["correct"]}:
                exact_correct[qi] += 1

    questions_payload = []
    for qi, q in enumerate(questions):
        questions_payload.append({
            "question": q["question"],
            "points": q["points"],
            "multi_select": q["multi_select"],
            "exact_correct": exact_correct[qi],
            "options": [
                {
                    "label": chr(ord("A") + oi),
                    "text": o["text"],
                    "correct": o["correct"],
                    "votes": option_votes[qi][oi],
                    "pct": round(option_votes[qi][oi] / submitted * 100, 1) if submitted else 0.0,
                }
                for oi, o in enumerate(q["options"])
            ],
        })

    return {
        "available": True,
        "count": count,
        "submitted": submitted,
        "task": {
            "id": task.id,
            "title": task.title,
            "description": task.description or "",
            "max_points": task.max_points,
        },
        "questions": questions_payload,
        "updated_at": utc_iso(datetime.now(timezone.utc)),
    }


# ═══════════════════════════════════════════════════════════════════
# LLM-ASSISTED CREATION
# ═══════════════════════════════════════════════════════════════════

@router.post("/courses/{course_id}/tasks/ai-generate")
async def ai_generate_task(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """
    LLM generates/changes the requested fields of a task (unified).

    Request:
        {
            "task_type": "text",
            "topic": "Recursion",
            "difficulty": "medium",
            "max_points": 10,
            "title": "...",
            "description": "...",
            "model_solution": "...",
            "text_template": "...",
            "generate_fields": {
                "title": true,
                "description": true,
                "solution": true,
                "text_template": true,   // text tasks only
                "applet_params" / "applet_title" / "applet_description" / "applet_code": true
            },
            // applet tasks only: selected applet as context
            "applet_src": "/media/…/x.html#level=2",
            "applet": {"title", "description", "code"}   // unsaved editor state (PROF)
        }
    """
    body = await request.json()

    task_type = body.get("task_type", "text")
    gen = body.get("generate_fields", {}) or {}

    gen_title = bool(gen.get("title"))
    gen_description = bool(gen.get("description"))
    # Sample solution does not apply to MC — there correct answers +
    # feedback + points per question define the grading unambiguously.
    gen_solution = bool(gen.get("solution")) and task_type != "mc"
    # Text template (answer skeleton) applies to text tasks only
    gen_text_template = bool(gen.get("text_template")) and task_type == "text"
    # Workspace task: environment (timeout/limits/internet/artifacts)
    # + files. Unsaved tasks are created automatically after the LLM call
    # (title from LLM/form/topic).
    gen_env = bool(gen.get("env")) and task_type == "workspace"
    gen_files = bool(gen.get("files")) and task_type == "workspace"
    # MC: questions incl. options + feedback per option
    gen_questions = bool(gen.get("questions")) and task_type == "mc"
    # Applet task: hash parameters (#level=2 …) — part of the task, not of the applet
    gen_applet_params = bool(gen.get("applet_params")) and task_type == "applet"
    # Applet itself (medium; the frontend offers this only to PROFs — it is saved
    # only via the media API with PROF rights)
    gen_applet = [f for f in ("applet_title", "applet_description", "applet_code")
                  if gen.get(f) and task_type == "applet"]

    if not (gen_title or gen_description or gen_solution or gen_applet_params or gen_applet
            or gen_text_template or gen_env or gen_files or gen_questions):
        raise HTTPException(400, tr("No fields requested."))

    current_title = (body.get("title") or "").strip()
    current_description = (body.get("description") or "").strip()
    current_solution = (body.get("model_solution") or "").strip()
    current_text_template = (body.get("text_template") or "").strip()

    # ONE LLM call per task (single prompt): all requested fields
    # arise in one pass and automatically fit together.
    # Order of the LLM keys = processing order: implementation
    # first, then sample solution/criteria (relating to the concrete
    # implementation), then task description/title.
    llm_cfg = get_effective_llm_config(session, user_and_course[1])

    response = {
        "title": "",
        "description": "",
        "model_solution": "",
        "text_template": "",
        "mc_data": None,
    }
    latency_ms = 0
    applet_ctx = None  # Applet task: selected medium + parameters

    # Course-wide COURSE CONTEXT at the very front of the prompt — identical for all tutor flows of the
    # course (KV cache reuse, see services/llm_context.py).
    course_context = tutor_course_context(session, course_id)

    if task_type in ("text", "upload", "extern"):
        # ── Text/upload/external task: title/task description/sample solution ──
        # (upload/external: without text_template; the sample solution text =
        # grading criteria.)
        text_fields = [f for f, active in (
            ("title", gen_title),
            ("description", gen_description),
            ("text_template", gen_text_template),
            ("model_solution", gen_solution),
        ) if active]

        # Release DB connection before the long LLM call (otherwise the
        # session holds it for the entire generation; see database/base.py). The
        # rollback only ends the read transaction — ORM objects remain usable.
        session.rollback()

        result = await llm_service.generate_task_fields(
            topic=body.get("topic", ""),
            difficulty=body.get("difficulty", "mittel"),
            task_type=task_type,
            max_points=body.get("max_points", 10),
            generate_fields=text_fields,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_solution,
            current_text_template=current_text_template,
            course_context=course_context,
            config=llm_cfg,
        )

        if not result.get("success"):
            raise HTTPException(500, tr("LLM error: {error}", error=result.get('error') or tr("Unknown error")))

        data = result.get("data") or {}
        latency_ms = result.get("latency_ms", 0)

        # Take over ONLY requested fields from the LLM response.
        if gen_title:
            response["title"] = (data.get("title") or "").strip()
        if gen_description:
            response["description"] = (data.get("description") or "").strip()
        if gen_text_template:
            response["text_template"] = (data.get("text_template") or "").strip()
        if gen_solution:
            response["model_solution"] = (data.get("model_solution") or "").strip()

    elif task_type == "applet":
        # ── Applet task: task + applet in ONE call (fit together).
        # Context = currently selected applet: unsaved editor state
        # (PROF) or file of the selected applet (applet_src).
        fields = [f for f, active in (
            ("applet_code", "applet_code" in gen_applet),
            ("applet_title", "applet_title" in gen_applet),
            ("applet_description", "applet_description" in gen_applet),
            ("applet_params", gen_applet_params),
            ("model_solution", gen_solution),
            ("description", gen_description),
            ("title", gen_title),
        ) if active]
        src = str(body.get("applet_src") or "")
        url, _, params = src.partition("#")
        ap = body.get("applet") if isinstance(body.get("applet"), dict) else None
        m = applet_task_service.find_applet(session, course_id, url.split("/")[-1]) if url else None
        applet_ctx = {"media": m, "params": params}
        if ap is not None:
            ap_title = str(ap.get("title") or "").strip()
            ap_desc = str(ap.get("description") or "").strip()
            ap_code = str(ap.get("code") or "").strip()
        else:
            ap_title = ap_desc = ap_code = ""
            if m:
                ap_title, ap_desc = m.title or "", m.llm_description or ""
                path = MEDIA_DIR / m.file_path
                ap_code = path.read_text(encoding="utf-8") if path.is_file() else ""

        # Release DB connection before the long LLM call (see above)
        session.rollback()

        result = await llm_service.generate_applet_task_fields(
            topic=body.get("topic", ""),
            difficulty=body.get("difficulty", "mittel"),
            max_points=body.get("max_points", 10),
            generate_fields=fields,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_solution,
            current_params=params,
            applet_title=ap_title,
            applet_description=ap_desc,
            applet_code=ap_code,
            course_context=course_context,
            config=llm_cfg,
        )
        if not result.get("success"):
            raise HTTPException(500, tr("LLM error: {error}", error=result.get('error') or tr("Unknown error")))
        data = result.get("data") or {}
        latency_ms = result.get("latency_ms", 0)

        if gen_title:
            response["title"] = (data.get("title") or "").strip()
        if gen_description:
            response["description"] = (data.get("description") or "").strip()
        if gen_solution:
            response["model_solution"] = (data.get("model_solution") or "").strip()
        if gen_applet_params and "applet_params" in data:
            response["applet_params"] = str(data.get("applet_params") or "").strip().lstrip("#")
        if "applet_title" in gen_applet:
            response["applet_title"] = (data.get("applet_title") or "").strip()
        if "applet_description" in gen_applet:
            response["applet_description"] = (data.get("applet_description") or "").strip()
        if "applet_code" in gen_applet:
            code = llm_applet_code(data.get("applet_code"), data.get("applet_code_edits"), ap_code)
            if code is not None:
                response["applet_code"] = code

    elif task_type == "mc":
        # ── MC task: title/introduction/sample solution/questions. The LLM also
        # creates the feedback per option (shown to students after
        # submitting). penalty_enabled remains the manual tutor setting.
        mc_fields: list[str] = []
        if gen_questions:
            mc_fields.append("mc_questions")
        if gen_solution:
            mc_fields.append("model_solution")
        if gen_description:
            mc_fields.append("description")
        if gen_title:
            mc_fields.append("title")

        req_task_id = body.get("task_id")
        mc_task = session.get(Task, req_task_id) if req_task_id else None
        if mc_task is not None and mc_task.course_id != course_id:
            mc_task = None

        # Existing questions as JSON context (for change requests)
        current_questions = ""
        current_penalty = False
        if mc_task and mc_task.mc_data:
            try:
                existing_mc = parse_mc_data(mc_task.mc_data)
                current_penalty = existing_mc.get("penalty_enabled", False)
                current_questions = json.dumps(
                    _mc_tutor_view(existing_mc), ensure_ascii=False)
            except McValidationError:
                pass

        # Release DB connection before the long LLM call (otherwise the
        # session holds it for the entire generation; see database/base.py). The
        # rollback only ends the read transaction — ORM objects remain usable.
        session.rollback()

        result = await llm_service.generate_mc_task_fields(
            topic=body.get("topic", ""),
            difficulty=body.get("difficulty", "mittel"),
            max_points=body.get("max_points", 10),
            generate_fields=mc_fields,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_solution,
            current_questions=current_questions,
            course_context=course_context,
            config=llm_cfg,
        )

        if not result.get("success"):
            raise HTTPException(500, tr("LLM error (MC): {error}", error=result.get('error') or tr("Unknown error")))

        data = result.get("data") or {}
        latency_ms = result.get("latency_ms", 0)

        if gen_title:
            response["title"] = (data.get("title") or "").strip()
        if gen_description:
            response["description"] = (data.get("description") or "").strip()
        if gen_solution:
            response["model_solution"] = (data.get("model_solution") or "").strip()
        if gen_questions:
            mc_payload = {
                "penalty_enabled": current_penalty,
                "questions": data.get("mc_questions"),
            }
            try:
                _mc_validate(mc_payload)
            except McValidationError as e:
                raise HTTPException(
                    502, tr("LLM returned invalid MC questions: {error} — please try again.", error=e))
            response["mc_data"] = mc_payload

    elif task_type == "workspace":
        # ── Workspace task: one LLM call for all requested fields.
        # Files/environment are written directly to disk/DB; title/
        # task description/solution outline are adopted into the form by the UI.
        # Unsaved tasks are created AFTER the LLM call.
        ws_fields: list[str] = []
        if gen_files:
            ws_fields += ["files", "folders"]
        if gen_env:
            ws_fields.append("env")
        if gen_solution:
            ws_fields.append("model_solution")
        if gen_description:
            ws_fields.append("description")
        if gen_title:
            ws_fields.append("title")

        req_task_id = body.get("task_id")
        task = session.get(Task, req_task_id) if req_task_id else None
        if task is not None and task.course_id != course_id:
            task = None

        # Image/engine choice (workspace_image/-engines/proposed_image_spec):
        # REQUIRED if the environment is generated or the task has (yet) no
        # image or no engine (e.g. NEW task with files).
        # For an existing, fully configured task the
        # image/engine choice stays untouched if "env" is not requested
        # — the LLM output for these fields is then ignored.
        require_image_selection = gen_env or (
            gen_files
            and (task is None
                 or not (task.workspace_image and task.workspace_engines))
        )

        # Existing files as LLM context (text, with size caps).
        # ONLY real task files (DB rows): init artifacts (results of
        # .init.sh/.init_hidden.sh) live on the compute engine (asset dir,
        # tracked via init manifest) and are NOT part of the task file tree
        # — so they never go into the LLM context.
        current_files: list[dict] = []
        total_chars = 0
        if task is not None:
            for row in workspace_service.task_files(session, task):
                try:
                    file_bytes = file_disk_path(task.id, row.path).read_bytes()
                except OSError:
                    continue
                try:
                    text = file_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    text = "(binary file)"
                if total_chars >= 120_000:
                    current_files.append({"path": row.path, "content": "(not loaded — context limit)"})
                else:
                    if len(text) > 20_000:
                        text = text[:20_000] + "\n(… truncated …)"
                    total_chars += len(text)
                    current_files.append({"path": row.path, "content": text})
        # "delete_files" only makes sense with existing files (otherwise there is
        # nothing to delete) — so request it only then.
        if gen_files and current_files:
            ws_fields.append("delete_files")
        # Current environment fields as LLM context
        current_env: dict | None = None
        if task is not None:
            current_env = {
                "workspace_timeout": task.workspace_timeout,
                "workspace_cpu": task.workspace_cpu,
                "workspace_memory": task.workspace_memory,
                "workspace_disk_quota": task.workspace_disk_quota,
                "workspace_internet": task.workspace_internet,
                "workspace_main_file": task.workspace_main_file or "",
            }
        # Engine/image spec context:
        # the LLM chooses from registered engines + existing specs or
        # proposes a new spec (proposed_image_spec, UI confirms).
        from services import image_spec_service
        from services.compute_client import ComputeAgentError
        ws_engines: list[dict] = []
        ws_specs: list[dict] = []
        ws_engine_names: set[str] = set()
        if require_image_selection:
            ws_status = workspace_service.status(session, course_id)
            ws_engines = ws_status.get("agents") or []
            if not ws_engines:
                raise HTTPException(
                    400, tr("No compute engine registered — please add an engine in the "
                            "settings (admin console or course) first."))
            ws_engine_names = {a["name"] for a in ws_engines}
            ws_specs = image_spec_service.list_specs(session, course_id)
            # LLM context: per engine the installed image specs (with
            # Dockerfile), so that the LLM chooses a suitable image+engine pair.
            # Offline engine → installed images unknown (empty).
            for a in ws_engines:
                a["installed_specs"] = []
            if ws_specs:
                for a in ws_engines:
                    try:
                        statuses = workspace_service.client_for(a).images_spec_status(
                            [{"name": s["name"], "dockerfile": s["dockerfile"]}
                             for s in ws_specs])
                    except ComputeAgentError:
                        continue
                    for s, st in zip(ws_specs, statuses):
                        if isinstance(st, dict) and st.get("installed"):
                            a["installed_specs"].append(
                                {"name": s["name"], "dockerfile": s["dockerfile"]})

        # Release DB connection before the long LLM call (otherwise the
        # session holds it for the entire generation; see database/base.py). The
        # rollback only ends the read transaction — ORM objects remain usable.
        session.rollback()

        ws_result = await llm_service.generate_workspace_task_fields(
            topic=body.get("topic", ""),
            difficulty=body.get("difficulty", "mittel"),
            max_points=body.get("max_points", 10),
            generate_fields=ws_fields,
            current_title=current_title,
            current_description=current_description,
            current_model_solution=current_solution,
            current_env=current_env,
            current_files=current_files or None,
            engines=ws_engines,
            image_specs=ws_specs,
            course_context=course_context,
            require_image_selection=require_image_selection,
            config=llm_cfg,
        )
        if not ws_result.get("success"):
            raise HTTPException(
                500, tr("LLM error (workspace): {error}",
                        error=ws_result.get('error') or tr("Unknown error")))
        latency_ms = latency_ms + ws_result.get("latency_ms", 0)

        ws_data = ws_result.get("data") or {}
        if gen_title:
            response["title"] = (ws_data.get("title") or "").strip()
        if gen_description:
            response["description"] = (ws_data.get("description") or "").strip()
        if gen_solution:
            response["model_solution"] = (ws_data.get("model_solution") or "").strip()

        try:
            # Output for fields the LLM may NOT edit (not
            # in the ALLOWED FIELDS list) is silently ignored.
            cleaned = validate_workspace_generation(
                ws_data,
                allowed=set(ws_fields) | (set(IMAGE_SELECTION_FIELDS)
                                          if require_image_selection else set()),
            )
        except ValueError as e:
            raise HTTPException(422, tr("Invalid LLM output: {error}", error=e)) from e

        # "From scratch" generation: create the task AFTER the LLM call,
        # so that title/task description/solution outline come directly from the response.
        # ONLY if a task ID is needed for it (env/files) —
        # pure text-field regeneration without a task stays with the UI.
        task_created = False
        if task is None and (gen_env or gen_files):
            existing_tasks = session.exec(
                select(Task)
                .where(Task.course_id == course_id)
                .order_by(Task.display_order.desc())  # type: ignore[attr-defined]
            ).all()
            next_order = existing_tasks[0].display_order + 1 if existing_tasks else 0
            try:
                ws_max_points = int(body.get("max_points", 10))
            except (TypeError, ValueError):
                ws_max_points = 10
            topic_seed = (body.get("topic") or "").strip()
            task = Task(
                course_id=course_id,
                created_by=user_and_course[0].id,  # type: ignore[arg-type]
                title=(response.get("title") or current_title
                       or (topic_seed if topic_seed and topic_seed != "allgemein" else "")
                       or tr("New workspace task",
                             lang=getattr(session.get(Course, course_id), "language", None))),
                task_type=TaskType.WORKSPACE,
                description=(response.get("description") or current_description) or None,
                model_solution=(response.get("model_solution") or current_solution) or None,
                max_points=ws_max_points,
                display_order=next_order,
            )
            session.add(task)
            session.commit()
            session.refresh(task)
            sync_media_usages(session, course_id)
            task_created = True
            version_service.mark_created(session, user_and_course[0], "task", task.id)

        if task is None:
            # Only text fields requested, no existing task → nothing
            # to write; the UI adopts the response into the form.
            response["latency_ms"] = latency_ms
            return response

        ws_changed = False
        # The LLM may also return "env" as null/{} → apply only if a
        # non-empty object is present (otherwise the existing values stay).
        if gen_env and cleaned.get("env"):
            _apply_workspace_env_fields(task, cleaned["env"])
            response["workspace_timeout"] = task.workspace_timeout
            response["workspace_cpu"] = task.workspace_cpu
            response["workspace_memory"] = task.workspace_memory
            response["workspace_disk_quota"] = task.workspace_disk_quota
            response["workspace_internet"] = task.workspace_internet
            response["workspace_main_file"] = task.workspace_main_file
            ws_changed = True
        if gen_files:
            written: list[str] = []
            edited: list[str] = []
            deleted: list[str] = []
            file_warnings: list[str] = []
            for f in cleaned.get("files") or []:
                p = _safe_task_path(f["path"])
                is_edit = "edits" in f
                applied = 0
                if is_edit:
                    # Partial editing of an existing file
                    if workspace_service.get_task_file(session, task, p) is None:
                        raise HTTPException(
                            422, tr("LLM edits for “{path}” not possible: "
                                    "file does not exist in the task.", path=f['path']))
                    try:
                        existing = file_disk_path(task.id, p).read_text(
                            encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as e:
                        raise HTTPException(
                            422, tr("LLM edits for “{path}” not possible: "
                                    "not a readable text file (binary file?).", path=f['path'])) from e
                    try:
                        new_content, applied, warns = file_edits.apply_file_edits(
                            existing, f["edits"])
                    except file_edits.FileEditError as e:
                        raise HTTPException(422, str(e)) from e
                    file_warnings.extend(warns)
                    file_bytes = new_content.encode("utf-8")
                else:
                    file_bytes = f["content"].encode("utf-8")
                _check_workspace_size(session, task, len(file_bytes))
                try:
                    workspace_service.save_task_file(
                        session, task, p, file_bytes, access=f.get("access"))
                except ValueError as e:
                    raise HTTPException(422, str(e)) from e
                if is_edit:
                    edited.append(tr("{path} ({n} edits)", path=f['path'], n=applied))
                else:
                    written.append(f["path"])
            # File deletions ("delete_files"): ONLY real task files (DB
            # rows) — init artifacts (no DB row) are skipped.
            for p in cleaned.get("delete_files") or []:
                sp = _safe_task_path(p)
                if workspace_service.get_task_file(session, task, sp) is None:
                    file_warnings.append(
                        tr("“{path}” not deleted: does not exist as a task file "
                           "(possibly a .init.sh result — managed by the init build).", path=p))
                    continue
                workspace_service.delete_task_file(session, task, sp)
                deleted.append(sp)
            response["workspace_files"] = written
            if edited:
                response["workspace_files_edited"] = edited
            if deleted:
                response["workspace_files_deleted"] = deleted
            if file_warnings:
                response["workspace_file_warnings"] = file_warnings
            if written or edited or deleted:
                ws_changed = True
            # Folder access classes (inheritance to all files below)
            folders = cleaned.get("folders")
            if folders:
                for p, a in folders.items():
                    try:
                        workspace_service.set_folder_access(session, task, p, a)
                    except ValueError as e:
                        raise HTTPException(422, str(e)) from e
                ws_changed = True
        if ws_changed:
            session.add(task)
            session.commit()
            _schedule_workspace_sync(task.id)
        if task_created:
            response["task_created"] = True
            response["task_id"] = task.id
        # Engine + image spec: LLM names must exist (otherwise discard)
        if require_image_selection:
            if "workspace_image" in cleaned:
                name = cleaned["workspace_image"]
                if name and image_spec_service.resolve_spec(session, course_id, name):
                    task.workspace_image = name
                    session.add(task)
                    session.commit()
                response["workspace_image"] = cleaned["workspace_image"] \
                    if (name and task.workspace_image == name) else None
            if "workspace_engines" in cleaned:
                names = [n for n in (cleaned["workspace_engines"] or [])
                         if n in ws_engine_names]
                task.workspace_engines = json.dumps(names) if names else None
                session.add(task)
                session.commit()
                response["workspace_engines"] = names or None
        if cleaned.get("proposed_image_spec"):
            response["proposed_image_spec"] = cleaned["proposed_image_spec"]

    # Save result server-side — even if the page has meanwhile
    # been closed. The open page adopts values + version IDs.
    req_id = body.get("task_id")
    saved_task = session.get(Task, req_id) if req_id else None
    if saved_task is not None and saved_task.course_id == course_id:
        _save_llm_task_result(session, user_and_course[0], saved_task, response, applet_ctx)

    response["latency_ms"] = latency_ms
    return response


def _save_llm_task_result(session: Session, user: User, task: Task, response: dict,
                          applet_ctx: Optional[dict]) -> None:
    """Save LLM result of the task generation directly (like an
    MCP edit): fields into the task, create/update applet, one
    version "LLM" each. Version IDs → response (frontend: AV.adopt)."""
    for f in ("title", "description", "model_solution", "text_template"):
        if response.get(f):
            setattr(task, f, response[f])
    if response.get("mc_data"):
        parsed = parse_mc_data(json.dumps(response["mc_data"]))
        task.mc_data = json.dumps(parsed, ensure_ascii=False)
        task.max_points = mc_total_points(parsed)
    if applet_ctx is not None:
        media = applet_ctx["media"]
        code = response.get("applet_code")
        if code or response.get("applet_title") or response.get("applet_description"):
            v = None
            if media is None and code:
                rel, mime, size = media_service.save_applet(task.course_id, code, "html")
                media = CourseMedia(
                    course_id=task.course_id,
                    title=response.get("applet_title") or task.title,
                    file_path=rel, media_type="applet", mime_type=mime, file_size=size,
                    llm_description=response.get("applet_description") or None,
                    created_by=user.id,  # type: ignore[arg-type]
                )
                session.add(media)
                session.commit()
                session.refresh(media)
                v = version_service.mark_created(session, user, "applet", int(media.id), name="LLM")
            elif media is not None:
                if code:
                    media.file_path, media.mime_type, media.file_size = \
                        media_service.replace_applet(media.file_path, code)
                if response.get("applet_title"):
                    media.title = response["applet_title"]
                if response.get("applet_description"):
                    media.llm_description = response["applet_description"]
                session.add(media)
                session.commit()
                v = version_service.snapshot_current(
                    session, user, "applet", int(media.id), name="LLM", skip_if_same_as_latest=True)
            if media is not None:
                response["applet_id"] = media.id
                response["applet_url"] = media_service.media_url(media)
                response["applet_version_id"] = v["id"] if v else None
        if media is not None:
            params = response.get("applet_params", applet_ctx["params"])
            task.applet_src = media_service.media_url(media) + (f"#{params}" if params else "")
    task.updated_at = datetime.now(timezone.utc)
    session.add(task)
    session.commit()
    sync_media_usages(session, task.course_id)
    v = version_service.snapshot_current(
        session, user, "task", int(task.id), name="LLM", skip_if_same_as_latest=True)
    response["task_version_id"] = v["id"] if v else None


# ═══════════════════════════════════════════════════════════════════
# SUBMISSION REVIEW
# ═══════════════════════════════════════════════════════════════════

@router.get("/courses/{course_id}/tasks/{task_id}/students")
async def get_task_students(
    course_id: int,
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Returns all students of a course who have submissions for a task."""
    # Check access
    _check_course_role(user, course_id, session)

    task = session.get(Task, task_id)
    if not task or task.course_id != course_id:
        raise HTTPException(404, tr("Task not found."))

    # All students of the course
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()

    # For each student check whether submissions exist
    result = []
    for m in memberships:
        student = m.user
        subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task_id)
            .where(Submission.student_id == student.id)
            .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
        ).all()

        has_submissions = len(subs) > 0
        has_override = False
        latest_points = 0.0

        if subs:
            latest_sub = subs[0]
            human_points = 0.0
            llm_points = 0.0
            for fb in latest_sub.feedback_list:
                if fb.source == FeedbackSource.HUMAN:
                    human_points = max(human_points, fb.points_earned)
                    has_override = True
                elif fb.source == FeedbackSource.LLM:
                    llm_points = max(llm_points, fb.points_earned)
            latest_points = human_points if has_override else llm_points

        result.append({
            "id": student.id,
            "name": student.name,
            "username": student.username,
            # Annotations (group) of the membership — for the filter adopted from the
            # overview in the grading page.
            "annotation": m.annotation,
            "has_submissions": has_submissions,
            "latest_points": latest_points,
            "has_override": has_override,
        })

    # Sort by name
    result.sort(key=lambda s: s["name"].lower())

    return {"students": result}


@router.get("/courses/{course_id}/tasks/{task_id}/students/{student_id}/submissions")
async def get_student_submissions(
    course_id: int,
    task_id: int,
    student_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Returns all submissions of a student for a task (for tutor grading)."""
    # Check access
    _check_course_role(user, course_id, session)

    task = session.get(Task, task_id)
    if not task or task.course_id != course_id:
        raise HTTPException(404, tr("Task not found."))

    student = session.get(User, student_id)
    if not student:
        raise HTTPException(404, tr("Student not found."))

    # Load submissions
    subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == student.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()

    submissions = []
    for sub in subs:
        feedback = []
        for fb in sub.feedback_list:
            giver_name = None
            if fb.giver_id:
                giver = session.get(User, fb.giver_id)
                if giver:
                    giver_name = giver.name
            elif fb.source == FeedbackSource.LLM:
                giver_name = "LLM"

            feedback.append({
                "id": fb.id,
                "source": fb.source.value,
                "points_earned": fb.points_earned,
                "comment": fb.comment,
                "giver": giver_name,
                "created_at": utc_iso(fb.created_at) or "",
            })

        submissions.append({
            "id": sub.id,
            "solution": sub.solution,
            "mc_answers": sub.mc_answers,
            # MC: persisted grading result (JSON string) — the
            # review page renders the same card from it as the
            # student view (stays stable on later task edits).
            "mc_result": sub.mc_result,
            "workspace_snapshot": bool(sub.workspace_snapshot),
            "upload_file": sub.upload_file,
            "applet_result": applet_task_service.parse_result(sub.applet_result),
            "attempt_number": sub.attempt_number,
            "submitted_at": utc_iso(sub.submitted_at) or "",
            "status": sub.status.value,
            "solve_time_seconds": sub.solve_time_seconds,
            "feedback": feedback,
        })

    return {
        "task": {
            "id": task.id,
            "title": task.title,
            "task_type": task.task_type.value,
            "description": task.description,
            "model_solution": task.model_solution,
            "upload_template": task.upload_template,
            "has_upload_template": (
                upload_service.task_upload_file(task.id, task.upload_template) is not None),
            "upload_solution_file": task.upload_solution_file,
            "has_upload_solution_file": (
                upload_service.task_upload_file(task.id, task.upload_solution_file) is not None),
            "applet_src": task.applet_src,
            "max_points": task.max_points,
        },
        "student": {
            "id": student.id,
            "name": student.name,
            "username": student.username,
        },
        "submissions": submissions,
    }


@router.post("/tasks/{task_id}/submissions/{submission_id}/feedback")
async def add_feedback_to_submission(
    task_id: int,
    submission_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Tutor gives feedback for a submission.
    If the tutor already has a grading for this submission, it is updated.
    Otherwise a new one is created.
    """
    submission = session.get(Submission, submission_id)
    if not submission or submission.id is None or submission.task_id != task_id:
        raise HTTPException(404, tr("Submission not found."))

    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    # Check access
    _check_course_role(user, task.course_id, session)

    body = await request.json()
    points = float(body.get("points_earned", 0))
    comment = body.get("comment", "").strip()

    # MC: auto-grading without a comment is usual → empty feedback allowed
    if not comment and task.task_type.value != "mc":
        raise HTTPException(400, tr("Feedback text must not be empty."))

    if points < 0 or points > task.max_points:
        raise HTTPException(400, tr("Points must be between 0 and {max}.", max=task.max_points))

    # At most one tutor grading per submission.
    # If one exists: delete and recreate (so that giver_id and created_at are correct)
    existing_feedbacks = session.exec(
        select(Feedback)
        .where(Feedback.submission_id == submission.id)
        .where(Feedback.source == FeedbackSource.HUMAN)
    ).all()

    for existing in existing_feedbacks:
        session.delete(existing)

    # Create new grading
    feedback = Feedback(
        submission_id=submission.id,
        source=FeedbackSource.HUMAN,
        points_earned=points,
        comment=comment,
        giver_id=user.id,
    )
    session.add(feedback)

    # Set status to OVERRIDDEN
    submission.status = SubmissionStatus.OVERRIDDEN
    session.add(submission)

    session.commit()
    session.refresh(feedback)

    # Bell: inform the student about the (manually revised) correction
    notifications.notify_human_feedback(
        session, task.course_id, submission.student_id, task.id, task.title,
        points, task.max_points, user.id, user.name,
    )

    # Compute latest_points of the student for this task (as in student.py)
    student_subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task_id)
        .where(Submission.student_id == submission.student_id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    latest_points = 0.0
    if student_subs:
        latest_sub = student_subs[0]  # newest
        human_points = 0.0
        llm_points = 0.0
        override_exists = False
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                human_points = max(human_points, fb.points_earned)
                override_exists = True
            elif fb.source == FeedbackSource.LLM:
                llm_points = max(llm_points, fb.points_earned)
        latest_points = human_points if override_exists else llm_points

    return {
        "id": feedback.id,
        "source": feedback.source.value,
        "points_earned": feedback.points_earned,
        "comment": feedback.comment,
        "giver": user.name,
        "created_at": utc_iso(feedback.created_at) or "",
        "latest_points": latest_points,
        "max_points": task.max_points,
    }


@router.post("/tasks/{task_id}/manual-feedback")
async def add_manual_feedback(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Tutor/prof grades a student directly — even WITHOUT a student submission
    (all task types; e.g. forgotten submission, group solution or
    external grade transfer). The first call creates an empty submission,
    afterwards the HUMAN feedback on the newest one is replaced.
    Request: {"student_id": int, "points_earned": float, "comment": str}
    """
    body = await request.json()
    student_id = body.get("student_id")
    points = float(body.get("points_earned", 0))
    comment = (body.get("comment") or "").strip()

    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    # Check access
    _check_course_role(user, task.course_id, session)

    if not student_id:
        raise HTTPException(400, tr("student_id is missing."))
    student = session.get(User, student_id)
    if not student:
        raise HTTPException(404, tr("Student not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == student.id)
        .where(UserCourse.course_id == task.course_id)
    ).first()
    if not membership:
        raise HTTPException(404, tr("Student is not in this course."))

    if not comment:
        raise HTTPException(400, tr("Feedback text must not be empty."))
    if points < 0 or points > task.max_points:
        raise HTTPException(400, tr("Points must be between 0 and {max}.", max=task.max_points))

    # Create an empty submission if the student has none yet (otherwise newest)
    assert task.id is not None
    assert student.id is not None
    submission = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == student.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).first()
    if submission is None:
        submission = Submission(
            task_id=task.id,
            student_id=student.id,
            solution="",
            attempt_number=1,
        )
        session.add(submission)
        session.commit()
        session.refresh(submission)
    assert submission.id is not None

    # Replace HUMAN feedback (same logic as add_feedback_to_submission)
    existing_feedbacks = session.exec(
        select(Feedback)
        .where(Feedback.submission_id == submission.id)
        .where(Feedback.source == FeedbackSource.HUMAN)
    ).all()
    for existing in existing_feedbacks:
        session.delete(existing)

    feedback = Feedback(
        submission_id=submission.id,
        source=FeedbackSource.HUMAN,
        points_earned=points,
        comment=comment,
        giver_id=user.id,
    )
    session.add(feedback)

    submission.status = SubmissionStatus.OVERRIDDEN
    session.add(submission)

    session.commit()
    session.refresh(feedback)

    # Bell: inform the student about the correction
    notifications.notify_human_feedback(
        session, task.course_id, student.id, task.id, task.title,
        points, task.max_points, user.id, user.name,
    )

    # latest_points of the student for this task (as in add_feedback_to_submission)
    student_subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task_id)
        .where(Submission.student_id == student.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    latest_points = 0.0
    if student_subs:
        latest_sub = student_subs[0]  # newest
        human_points = 0.0
        llm_points = 0.0
        override_exists = False
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                human_points = max(human_points, fb.points_earned)
                override_exists = True
            elif fb.source == FeedbackSource.LLM:
                llm_points = max(llm_points, fb.points_earned)
        latest_points = human_points if override_exists else llm_points

    return {
        "id": feedback.id,
        "submission_id": submission.id,
        "source": feedback.source.value,
        "points_earned": feedback.points_earned,
        "comment": feedback.comment,
        "giver": user.name,
        "created_at": utc_iso(feedback.created_at) or "",
        "latest_points": latest_points,
        "max_points": task.max_points,
    }


# ═══════════════════════════════════════════════════════════════════
# EXCEL-EXPORT
# ═══════════════════════════════════════════════════════════════════

@router.post("/courses/{course_id}/export-excel")
async def export_excel(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Excel export of the overview table: all students x tasks with points."""
    _, _ = user_and_course

    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    # Query-Parameter
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()

    # All visible tasks of the course
    tasks = list(session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all())

    # Filter by search term
    if filter_text:
        tasks = [t for t in tasks if multi_keyword_matches(t.title, filter_text)]
    type_values = parse_type_filter(type_filter)
    if type_values:
        tasks = [t for t in tasks if t.task_type.value in type_values]

    # All students of the course
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()

    # Annotation filter (e.g. exercise group) — identical to get_course_overview
    annotation_filter = request.query_params.get("annotation_filter", "").strip()
    if annotation_filter:
        memberships = [m for m in memberships if _annotation_matches(m.annotation, annotation_filter)]

    students = [m.user for m in memberships]
    annotations = {m.user_id: m.annotation for m in memberships}

    # Compute scores
    scores = {}  # { student_id: { task_id: points } }
    for student in students:
        scores[student.id] = {}
        for task in tasks:
            subs = session.exec(
                select(Submission)
                .where(Submission.task_id == task.id)
                .where(Submission.student_id == student.id)
                .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
            ).all()

            human_points = 0.0
            llm_points = 0.0
            override_exists = False
            if subs:
                latest_sub = subs[0]
                for fb in latest_sub.feedback_list:
                    if fb.source == FeedbackSource.HUMAN:
                        human_points = max(human_points, fb.points_earned)
                        override_exists = True
                    else:
                        llm_points = max(llm_points, fb.points_earned)

            point_val = human_points if override_exists else llm_points
            scores[student.id][task.id] = point_val

    # Generate Excel file
    excel_bytes = export_service.generate_overview_bytes(
        course_name=course.name,
        students=students,
        tasks=tasks,
        scores=scores,
        session=session,
        filter_text=filter_text or None,
        annotations=annotations,
    )

    filename = f"punktestand_{course.name.replace(' ', '_')}.xlsx"
    return StreamingResponse(
        io.BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ═══════════════════════════════════════════════════════════════════
# KURS-PERFORMANCE-REPORT (LLM)
# ═══════════════════════════════════════════════════════════════════

@router.post("/courses/{course_id}/generate-report")
async def generate_course_report(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Generates a detailed performance report for the course via LLM.

    Collects all data of the filtered tasks (tasks, submissions, feedback,
    hints) and has the LLM create a structured Markdown report.
    """
    user, _ = user_and_course

    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    # Filters from query parameters (identical to get_course_overview)
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()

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

    if not tasks:
        raise HTTPException(400, tr("No tasks found. Adjust the filter."))

    # All students of the course
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).all()

    # Annotation filter (e.g. exercise group) — identical to get_course_overview
    annotation_filter = request.query_params.get("annotation_filter", "").strip()
    if annotation_filter:
        memberships = [m for m in memberships if _annotation_matches(m.annotation, annotation_filter)]

    students = [m.user for m in memberships]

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

    # Format student data (submissions + feedback + hints)
    students_lines = []
    for student in students:
        students_lines.append(f"### {student.name} ({student.username})")

        has_submissions = False
        for task in tasks:
            # All submissions for this student for this task
            subs = session.exec(
                select(Submission)
                .where(Submission.task_id == task.id)
                .where(Submission.student_id == student.id)
                .order_by(Submission.submitted_at.asc())  # type: ignore[attr-defined]
            ).all()

            if not subs:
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

            students_lines.append("")
            students_lines.append(f"- **{task.title}**:")
            students_lines.append(f"  Points: {best_points}/{task.max_points}, attempts: {total_attempts}")
            if solve_times:
                students_lines.append(f"  Working time: avg {avg_time/60:.1f}min, max {max_time/60:.1f}min")

            # Feedback comments of the latest submission (skip empty
            # comments — for MC the comment is empty by design)
            for fb in latest_sub.feedback_list:
                if not fb.comment:
                    continue
                source_label = "LLM" if fb.source == FeedbackSource.LLM else "Tutor"
                students_lines.append(f"  [{source_label}]: {fb.comment[:300]}")

            # MC: feedback texts live in mc_result → compact summary
            # for the LLM (NOT shown in the feedback UI)
            if task.task_type.value == "mc" and latest_sub.mc_result:
                try:
                    mc_lines = mc_report_summary(json.loads(latest_sub.mc_result))
                    students_lines.extend("  " + ln for ln in mc_lines)
                except (json.JSONDecodeError, TypeError):
                    pass

            # Hint requests for this task
            hints = session.exec(
                select(HintExchange)
                .where(HintExchange.task_id == task.id)
                .where(HintExchange.student_id == student.id)
            ).all()
            if hints:
                students_lines.append(f"  Hints requested: {len(hints)} times")
                for h in hints[:3]:
                    students_lines.append(f"    Question: {h.question[:200]}")
                    students_lines.append(f"    Answer: {h.llm_response[:200]}")

        if not has_submissions:
            students_lines.append("  **No submissions**")

        students_lines.append("")

    students_data = "\n".join(students_lines)

    # Determine LLM config
    llm_config = get_effective_llm_config(session, course_id)

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
    session.rollback()

    # Generate report
    logger.info(f"Generate course report for {course.name}: {len(tasks)} tasks, {len(students)} students")
    result = await llm_service.generate_course_report(
        course_name=course.name,
        tasks_data=tasks_data,
        students_data=students_data,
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


# ═══════════════════════════════════════════════════════════════
# WORKSPACE FILES (tutor file manager)
#
# The file tree = the real container file structure. Each file/folder
# has an access class (see docs/user-guide.md §3.3):
#   ✏️ edit      → public, editable (in the student volume)
#   🔒 readonly  → public, read-only (shared on the agent, ro mount)
#   👤 hidden    → private (student never sees it, grading only)
# Effective class = most restrictive of (own, folder ancestors).
# ═══════════════════════════════════════════════════════════════════

def _safe_task_path(path: str) -> str:
    """Validate path (relative, no ..). Returns the sanitized form."""
    p = str(path).replace("\\", "/").lstrip("/")
    if not p or any(x == ".." for x in p.split("/")):
        raise HTTPException(400, tr("Invalid file path."))
    return p


def _require_workspace_task(task: Task) -> None:
    if task.task_type.value != "workspace":
        raise HTTPException(400, tr("Not a workspace task."))


def _init_artifact_data(session: Session, task: Task) -> dict | None:
    """Raw response of the agent ({files: [...], dirs: [...]}) — manifest
    from the first reachable pool agent. None: no init or agent
    not reachable (degraded mode: UI shows no [init] entries).
    """
    from services.compute_client import ComputeAgentError
    if not task_has_init(task):
        return None
    for agent in _task_pool_agents(session, task):
        try:
            return workspace_service.client_for(agent).init_artifacts(
                task.course_id, task.id, "all")
        except ComputeAgentError:
            continue
    return None


def _init_artifact_lookup(session: Session, task: Task) -> dict[str, dict]:
    """Init artifact FILES (manifest) as a map
    {path: {scope, size, is_binary}}."""
    out: dict[str, dict] = {}
    for e in (_init_artifact_data(session, task) or {}).get("files", []):
        p = str(e.get("path") or "")
        if p:
            out[p] = {"scope": e.get("scope"), "size": e.get("size", 0),
                      "is_binary": bool(e.get("is_binary"))}
    return out


def _init_dir_lookup(session: Session, task: Task) -> dict[str, str]:
    """Init FOLDERS (manifest before/after diff of the last build) as a map
    {path: scope} — exactly the folders that .init.sh created
    (incl. empty ones)."""
    out: dict[str, str] = {}
    for e in (_init_artifact_data(session, task) or {}).get("dirs", []):
        p = str(e.get("path") or "")
        if p:
            out[p] = str(e.get("scope") or "")
    return out


def _drop_init_artifact_entries(session: Session, task: Task,
                                paths: list[str]) -> None:
    """Remove init manifest entries on ALL pool agents (best effort).

    Heals disguised task files: an upload that was synced during a running
    init build wrongly ended up in the manifest — the
    entry (and the file on the agent) is removed here. The
    next init build rewrites the manifest; files really
    created by .init.sh are created again on rebuild.
    """
    from services.compute_client import ComputeAgentError
    for p in paths:
        for agent in _task_pool_agents(session, task):
            try:
                workspace_service.client_for(agent).remove_init_artifact(
                    task.course_id, task.id, p)
            except ComputeAgentError as e:
                # 404 = not listed on this agent; agent
                # unreachable = degraded mode (like lookup).
                # Do not swallow silently: a 404 on ALL agents after a
                # previously positive lookup indicates outdated
                # agent code (endpoint missing) — the manifest is then
                # not healed and the file remains "[init]".
                logger.warning(
                    "Init healing (task %s, %s) on %s failed: %s (%s)",
                    task.id, p, agent["name"], e.status, e.message)


def _reject_init_artifact(session: Session, task: Task, path: str) -> None:
    """Reject mutations on [init] artifacts (read-only).

    Init artifacts (results of .init.sh/.init_hidden.sh) live on the
    agent and only arise via a new init build — they are virtual and
    read-only in the tutor file tree.

    Exception: real task files (DB row at the same path). A
    manifest entry for it is a sync/build race artifact (upload during
    a running build) — the entry is removed and the mutation goes through
    normally (the next init build rewrites the manifest).
    """
    if path not in _init_artifact_lookup(session, task):
        return
    if workspace_service.get_task_file(session, task, path) is None:
        raise HTTPException(
            403, tr("Init artifact is read-only (regenerate it with a new init build)."))
    _drop_init_artifact_entries(session, task, [path])


def _reject_init_dir(session: Session, task: Task, p: str) -> None:
    """Reject mutations on/in init folders (read-only): create file/folder,
    move into, delete, change access class.
    Init folders = manifest entries from the before/after diff of the last
    build — exactly the folders that .init.sh created (an explicit
    tutor row for it cannot arise: creating is blocked here,
    and the build only counts folders that did not exist before)."""
    init_dirs = _init_dir_lookup(session, task)
    if not init_dirs:
        return
    q = str(p)
    while q:
        if q in init_dirs:
            raise HTTPException(
                403, tr("Init artifact is read-only (regenerate it with a new init build)."))
        q = q.rsplit("/", 1)[0] if "/" in q else ""


def _assert_path_free(session: Session, task: Task, p: str) -> None:
    """Block creation if the path already exists (file OR folder)."""
    file_paths = {f.path for f in workspace_service.task_files(session, task)}
    disk = file_disk_path(task.id, p)
    if p in file_paths or disk.is_file():
        raise HTTPException(409, tr("File already exists."))
    fm = workspace_service.folder_map(session, task)
    if p in fm or disk.is_dir():
        raise HTTPException(409, tr("Folder already exists."))


_INIT_ACCESS_BY_SCOPE = {"shared": "readonly", "seed": "edit", "private": "hidden"}


def _init_artifact_entries(session: Session, task: Task,
                           order_map: dict[str, int] | None = None) -> list[dict]:
    """Init artifacts (from the agent manifest) as virtual [init] entries
    in the file tree — at the REAL path (target class decides the storage location):
    shared→🔒, seed→✏️, private→👤. Read-only, changeable only via a new
    init build. Without agents: [] (tree then shows only the DB files).

    ``order_map``: maintained display order (task_workspace_orders);
    without an entry = end of the file group (sort_order None)."""
    existing = {f.path for f in workspace_service.task_files(session, task)}
    out = []
    for p, info in sorted(_init_artifact_lookup(session, task).items()):
        if p in existing:
            continue  # DB file wins (init artifact was overwritten)
        acc = _INIT_ACCESS_BY_SCOPE.get(info.get("scope"), "readonly")
        out.append({
            "id": f"init:{info.get('scope')}:{p}",
            "path": p,
            "size": info.get("size", 0),
            "access": acc,
            "file_access": acc,
            "is_binary": info.get("is_binary", False),
            "sort_order": (order_map or {}).get(p),
            "init": True,
            "updated_at": None,
        })
    return out


def _init_dir_entries(session: Session, task: Task) -> list[dict]:
    """Init folders (manifest) as virtual [init] rows in the folder tree
    — access inherits the target folder (store): shared→🔒, seed→✏️ (root =
    editable), private→👤. Explicit tutor rows win (then no
    init flag → editable)."""
    fm = workspace_service.folder_map(session, task)
    out = []
    for p, scope in sorted(_init_dir_lookup(session, task).items()):
        if p in fm:
            continue
        acc = _INIT_ACCESS_BY_SCOPE.get(scope, "readonly")
        out.append({"path": p, "access": acc, "own": None, "init": True})
    return out


def _read_init_artifact(session: Session, task: Task, path: str,
                        scope: str) -> Response:
    """Content of an init artifact (raw bytes + MIME type, so that media
    like PNGs appear in the preview). Pool agents in order."""
    from services.compute_client import ComputeAgentError
    last_err: ComputeAgentError | None = None
    for agent in _task_pool_agents(session, task):
        try:
            _size, data = workspace_service.client_for(agent).init_artifact_file(
                task.course_id, task.id, scope, path)
        except ComputeAgentError as e:
            last_err = e
            continue
        return Response(
            content=data,
            media_type=mimetypes.guess_type(path)[0] or "application/octet-stream",
            headers={"Cache-Control": "no-store"},
        )
    raise HTTPException(502, last_err.message if last_err else tr("No compute engine available"))


def _check_workspace_size(session: Session, task: Task, extra_bytes: int) -> None:
    """Limit the total volume of the task workspace (512 MB)."""
    existing = sum(f.size for f in workspace_service.task_files(session, task))
    if existing + extra_bytes > MAX_WORKSPACE_TOTAL_BYTES:
        raise HTTPException(
            413, tr("Workspace volume exceeded (max. 512 MB in total)."))


@router.get("/tasks/{task_id}/workspace/files")
async def list_workspace_files(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """File tree of the workspace task (all classes, incl. hidden).

    ``files``: effective class ``access`` + explicit ``file_access``.
    ``folders``: explicit folder classes (effective + own setting).
    Plus the init artifacts (.init.sh/.init_hidden.sh results) as
    virtual read-only [init] entries at the real path (without agents: empty)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    files = workspace_service.task_files(session, task)
    fm = workspace_service.folder_map(session, task)
    om = workspace_service.order_map(session, task)
    out_files = [{
        "id": f.id,
        "path": f.path,
        "size": f.size,
        "access": effective_file_access(f.path, f.access, fm),
        "file_access": f.access,
        "is_binary": f.is_binary,
        "sort_order": f.sort_order,
        "updated_at": utc_iso(f.updated_at),
    } for f in files]
    out_files.extend(_init_artifact_entries(session, task, om))
    out_folders = [{
        "path": p,
        "access": effective_folder_access(p, fm),
        "own": fm.get(p),
    } for p in sorted(fm)]
    out_folders.extend(_init_dir_entries(session, task))
    # no-store: after moves/deletes the browser must not show a cached (old)
    # list, otherwise files seem "duplicated".
    return JSONResponse(
        content={
            "files": out_files,
            "folders": out_folders,
            "folder_order": om,  # Folders + [init] artifacts (display only)
            "total": sum(f["size"] for f in out_files),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/tasks/{task_id}/workspace/files/{path:path}")
async def read_workspace_file(
    task_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Load file content (for the editor). Binaries: as octet-stream.

    Missing disk files that are listed as an [init] artifact come
    from the agent (MIME-typed, so that media like PNGs
    appear in the preview)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    p = _safe_task_path(path)
    disk = file_disk_path(task.id, p)
    if not disk.is_file():
        art = _init_artifact_lookup(session, task).get(p)
        if art:
            return _read_init_artifact(session, task, p, str(art.get("scope") or "shared"))
        raise HTTPException(404, tr("File not found."))
    if disk.stat().st_size > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large for the editor (max. 50 MB)."))
    data = disk.read_bytes()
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
async def write_workspace_file(
    task_id: int,
    path: str,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Save text file (editor save)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    p = _safe_task_path(path)
    _reject_init_artifact(session, task, p)
    body = await request.json()
    content = body.get("content")
    if not isinstance(content, str):
        raise HTTPException(422, tr("Field 'content' (string) is missing."))
    data = content.encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large (max. 50 MB)."))
    _check_workspace_size(session, task, len(data))
    row = workspace_service.save_task_file(session, task, p, data)
    _schedule_workspace_sync(task.id)
    fm = workspace_service.folder_map(session, task)
    return {"ok": True, "path": p, "size": row.size,
            "access": effective_file_access(p, row.access, fm)}


@router.post("/tasks/{task_id}/workspace/files")
async def create_workspace_file(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Create a new text file ({path, content})."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    body = await request.json()
    if body.get("path") in (None, ""):
        raise HTTPException(422, tr("Field 'path' is missing."))
    p = _safe_task_path(str(body["path"]))
    _reject_init_artifact(session, task, p)
    _reject_init_dir(session, task, p)
    _assert_path_free(session, task, p)
    content = body.get("content") or ""
    if not isinstance(content, str):
        raise HTTPException(422, tr("Field 'content' must be a string."))
    data = content.encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, tr("File too large (max. 50 MB)."))
    _check_workspace_size(session, task, len(data))
    row = workspace_service.save_task_file(session, task, p, data)
    _schedule_workspace_sync(task.id)
    fm = workspace_service.folder_map(session, task)
    return {"ok": True, "path": p, "size": row.size,
            "access": effective_file_access(p, row.access, fm)}


@router.post("/tasks/{task_id}/workspace/files/move")
async def move_workspace_file(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Move/rename file ({src, dst}) — class change = visibility."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    body = await request.json()
    src = _safe_task_path(str(body.get("src") or ""))
    dst = _safe_task_path(str(body.get("dst") or ""))
    arts = _init_artifact_lookup(session, task)
    blocked = [q for q in (src, dst) if q in arts]
    if blocked:
        real = {f.path for f in workspace_service.task_files(session, task)}
        _drop_init_artifact_entries(session, task,
                                    [q for q in blocked if q in real])
        if any(q not in real for q in blocked):
            raise HTTPException(
                403, tr("Init artifact is read-only (regenerate it with a new init build)."))
    # Moving a DB file into an init folder would turn it into a
    # mixed (editable) folder → block.
    _reject_init_dir(session, task, dst)
    try:
        row = workspace_service.move_task_file(session, task, src, dst)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _schedule_workspace_sync(task.id)
    fm = workspace_service.folder_map(session, task)
    return {"ok": True, "path": row.path, "size": row.size,
            "access": effective_file_access(row.path, row.access, fm)}


@router.post("/tasks/{task_id}/workspace/reorder")
async def reorder_workspace(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Display order of a folder via drag & drop ({order: [paths]}).

    Files, folders AND [init] artifacts are sortable (mixed in
    one group) — purely cosmetic, no file/sync/grading change.
    """
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    body = await request.json()
    order = body.get("order")
    if not isinstance(order, list) or not order or len(order) > 500:
        raise HTTPException(422, tr("Field 'order' (list of paths) is missing or too long."))
    paths = [_safe_task_path(str(p)) for p in order]
    try:
        workspace_service.reorder_workspace(
            session, task, paths,
            virtual_paths=set(_init_artifact_lookup(session, task)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/upload")
async def upload_workspace_file(
    task_id: int,
    file: UploadFile = File(...),
    path: str = Form(...),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Binary-Upload (Datasets etc.)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    p = _safe_task_path(path)
    _reject_init_artifact(session, task, p)
    _reject_init_dir(session, task, p)
    _assert_path_free(session, task, p)
    data = await file.read()
    if len(data) > MAX_WORKSPACE_TOTAL_BYTES:
        raise HTTPException(413, tr("Upload too large (max. 512 MB)."))
    _check_workspace_size(session, task, len(data))
    row = workspace_service.save_task_file(session, task, p, data)
    _schedule_workspace_sync(task.id)
    fm = workspace_service.folder_map(session, task)
    return {"ok": True, "path": p, "size": row.size,
            "access": effective_file_access(p, row.access, fm)}


@router.delete("/tasks/{task_id}/workspace/files/{path:path}")
async def delete_workspace_file(
    task_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Remove file from the task workspace."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    p = _safe_task_path(path)
    _reject_init_artifact(session, task, p)
    workspace_service.delete_task_file(session, task, p)
    _schedule_workspace_sync(task.id)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/access")
async def set_workspace_access(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Set access class of a file or folder.

    Body: {path, is_folder, access: null|"readonly"|"hidden"}
    (null = file: inherit / folder: edit).
    """
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    body = await request.json()
    p = _safe_task_path(str(body.get("path") or ""))
    _reject_init_artifact(session, task, p)
    if body.get("is_folder"):
        # Setting a class creates an explicit row → the init folder
        # would no longer be read-only.
        _reject_init_dir(session, task, p)
    access = body.get("access")
    if access not in (None, "readonly", "hidden"):
        raise HTTPException(422,
                            tr("access must be null, 'readonly' or 'hidden'."))
    try:
        if body.get("is_folder"):
            workspace_service.set_folder_access(session, task, p, access)
        else:
            workspace_service.set_file_access(session, task, p, access)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _schedule_workspace_sync(task.id)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/folders/move")
async def move_workspace_folder(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Move/rename folder ({src, dst}) — DB rows (files +
    folder classes) are moved along."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    body = await request.json()
    src = _safe_task_path(str(body.get("src") or ""))
    dst = _safe_task_path(str(body.get("dst") or ""))
    arts = _init_artifact_lookup(session, task)
    blocked = [a for a in arts if a == src or a.startswith(src + "/")]
    if blocked:
        # Race ghosts (task files wrongly in the manifest):
        # remove entries; real init artifacts stay read-only.
        real = {f.path for f in workspace_service.task_files(session, task)}
        _drop_init_artifact_entries(
            session, task, [q for q in blocked if q in real])
        if any(q not in real for q in blocked):
            raise HTTPException(
                403, tr("Contains init artifacts — these are read-only "
                        "(regenerate them with a new init build)."))
    # Target in/at an init folder → block (coverage with delete: an
    # init folder has artifacts in the subtree and is already blocked above).
    _reject_init_dir(session, task, dst)
    try:
        workspace_service.move_folder(session, task, src, dst)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _schedule_workspace_sync(task.id)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/folders")
async def create_workspace_folder(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Create a (possibly empty) folder ({path}) — persisted
    as a disk directory + explicit row (access=NULL=edit), so it stays
    visible even when empty (tree, student view, fresh volumes)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    body = await request.json()
    p = _safe_task_path(str(body.get("path") or ""))
    _reject_init_artifact(session, task, p)
    _reject_init_dir(session, task, p)
    # Check conflict directly (not via error text): file at the path or
    # explicit folder row → 409 (implicit folder only becomes explicit).
    if (file_disk_path(task.id, p).is_file()
            or p in workspace_service.folder_map(session, task)):
        raise HTTPException(409, tr("File or folder already exists."))
    try:
        workspace_service.create_task_folder(session, task, p)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _schedule_workspace_sync(task.id)
    return {"ok": True}


@router.delete("/tasks/{task_id}/workspace/folders/{path:path}")
async def delete_workspace_folder(
    task_id: int,
    path: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Remove folder subtree: disk (directory incl. contents) + all
    DB rows (files + folder classes, also nested)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    p = _safe_task_path(path)
    _reject_init_dir(session, task, p)
    arts = _init_artifact_lookup(session, task)
    blocked = [a for a in arts if a == p or a.startswith(p + "/")]
    if blocked:
        # Race ghosts (task files wrongly in the manifest):
        # remove entries; real init artifacts stay read-only.
        real = {f.path for f in workspace_service.task_files(session, task)}
        _drop_init_artifact_entries(
            session, task, [q for q in blocked if q in real])
        if any(q not in real for q in blocked):
            raise HTTPException(
                403, tr("Contains init artifacts — these are read-only "
                        "(regenerate them with a new init build)."))
    # Check "not found" directly (not via error text): neither directory
    # nor file/folder rows in the subtree → 404.
    disk = file_disk_path(task.id, p)
    rows = ([f.path for f in workspace_service.task_files(session, task)]
            + list(workspace_service.folder_map(session, task)))
    if not disk.exists() and not any(r == p or r.startswith(p + "/") for r in rows):
        raise HTTPException(404, tr("Folder not found."))
    try:
        workspace_service.delete_task_folder(session, task, p)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _schedule_workspace_sync(task.id)
    return {"ok": True}


@router.post("/tasks/{task_id}/workspace/sync")
async def sync_workspace(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Force re-run of asset sync + init build (sync & init button).

    In contrast to the automatic sync on task save (idempotent via
    the init hash) the init build is forced here: .init.sh runs
    completely anew, the old init artifacts are deleted first and
    then recreated (manifest = exactly the result of this run).
    Caution: downloads in the script are repeated on a force run.

    Runs in the background; the status is afterwards in
    task.workspace_assets_status (poll via GET /tasks/{id}).
    """
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    not_ready = workspace_service.validate_task_ready(session, task)
    if not_ready:
        raise HTTPException(400, not_ready)
    _schedule_workspace_sync(task.id, force=True)
    return {"ok": True, "message": tr("Sync & init started.")}


@router.post("/tasks/{task_id}/workspace/init")
async def workspace_init_build(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Force re-build of the task image (.init.sh) — force-rebuild button.

    The init build is normally idempotent via the init hash;
    here it is forced (script runs completely anew, old init
    artifacts are deleted + recreated). Runs in the background like the sync
    (on_task_saved → init_build per agent).
    """
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    not_ready = workspace_service.validate_task_ready(session, task)
    if not_ready:
        raise HTTPException(400, not_ready)
    _schedule_workspace_sync(task.id, force=True)
    return {"ok": True, "message": tr("Init build started.")}


@router.get("/tasks/{task_id}/workspace/init-status")
async def workspace_init_status(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Live init status per engine (none|ready|building|failed|idle).

    Polled by the task UI while an init build is running
    (or after a force rebuild).
    """
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    from services.compute_client import ComputeAgentError
    if not task_has_init(task):
        return {"agents": [], "status": "none"}
    from services import image_spec_service
    try:
        resolved = image_spec_service.resolve_task_image(session, task)
    except image_spec_service.ImageSpecError as e:
        return {"agents": [], "status": "failed", "error": str(e)}
    if resolved is None:
        return {"agents": [], "status": "failed",
                "error": tr("Workspace image cannot be resolved (image spec missing?)")}
    init_hash = task_init_hash(session, task, resolved["image"])
    agents = _task_pool_agents(session, task)
    out = []
    for agent in agents:
        try:
            st = await asyncio.to_thread(
                workspace_service.client_for(agent).init_status,
                task.course_id, task.id, init_hash)
        except ComputeAgentError as e:
            st = {"status": "failed", "error": e.message}
        st["agent"] = agent["name"]
        st["url"] = agent["url"]
        out.append(st)
    overall = "ready"
    for st in out:
        if st.get("status") in ("failed", "building"):
            overall = st["status"]
            break
        if st.get("status") == "idle":
            overall = "idle"
    return {"agents": out, "status": overall, "init_hash": init_hash}


@router.post("/tasks/{task_id}/workspace/init/stop")
async def workspace_init_stop(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Cancel active init build (per engine of the pool)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    from services.compute_client import ComputeAgentError
    from services import image_spec_service
    if not task_has_init(task):
        return {"ok": True, "stopped": []}
    try:
        resolved = image_spec_service.resolve_task_image(session, task)
    except image_spec_service.ImageSpecError:
        resolved = None
    if resolved is None:
        return {"ok": True, "stopped": []}
    init_hash = task_init_hash(session, task, resolved["image"])
    agents = _task_pool_agents(session, task)
    stopped = []
    for agent in agents:
        try:
            await asyncio.to_thread(
                workspace_service.client_for(agent).init_stop,
                task.course_id, task.id, init_hash)
            stopped.append(agent["name"])
        except ComputeAgentError:
            pass
    return {"ok": True, "stopped": stopped}


# ═══════════════════════════════════════════════════════════════════
# WORKSPACE: SAMPLE SOLUTION TEST RUN (tutor, 🧪 button)
# ═══════════════════════════════════════════════════════════════════

async def _test_run_from_db(session: Session, user: User, run_id: str,
                            stale: bool = False) -> dict:
    """Return persisted test run from the DB (agent 404 fallback).

    stale=True: agent no longer knows the run (e.g. after restart) →
    rows still standing at "running" are set to "killed".
    """
    run = session.exec(select(WorkspaceRun).where(
        WorkspaceRun.run_id == run_id,
        WorkspaceRun.student_id == user.id,
    )).first()
    if run is None:
        raise HTTPException(404, tr("Run not found."))
    if stale and run.status == WorkspaceRunStatus.RUNNING:
        run.status = WorkspaceRunStatus.KILLED
        run.finished_at = datetime.now()
        run.stderr = ((run.stderr or "") +
                      "\n" + tr("[agent] Run no longer available after agent restart")).strip()
        session.add(run)
        session.commit()
        session.refresh(run)
    return {
        "run_id": run.run_id,
        "status": run.status.value,
        "exit_code": run.exit_code,
        "stdout": run.stdout or "",
        "stderr": run.stderr or "",
    }


@router.post("/tasks/{task_id}/workspace/test-run")
async def workspace_test_run(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Sample solution test run (🧪): ephemeral container with fresh
    volume, all task files incl. 👤 injected, runs .test_solution.sh
    (overlay .solution/ + run.sh + test.sh + .test_private.sh).
    The run workspace is deleted deterministically after the final
    status."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    if not workspace_service.is_enabled(session, task.course_id):
        raise HTTPException(503, tr("Compute is not active for this course."))
    from services.compute_client import ComputeAgentError
    agent = workspace_service.pick_task_agent(session, task)
    if agent is None:
        raise HTTPException(503, workspace_service.pick_agent_error(
            session, task.course_id, workspace_service.task_engine_names(task)))
    files = {f.path for f in workspace_service.task_files(session, task)}
    if TEST_SOLUTION_SCRIPT not in files:
        raise HTTPException(
            400, tr("No {script} defined — the sample solution "
                    "cannot be tested.", script=TEST_SOLUTION_SCRIPT))
    client = workspace_service.client_for(agent)
    key = test_run_key(task)
    command = f"bash {TEST_SOLUTION_SCRIPT}"
    try:
        starter = workspace_service.test_run_starter_files(session, task)
        folders = workspace_service.materialize_folders(
            session, task, include_hidden=True)
        spec = workspace_service.workspace_spec_for_agent(session, task, agent)
        await asyncio.to_thread(
            ensure_fresh_workspace, client, key, spec, starter, folders)
        result = await asyncio.to_thread(
            client.start_run, key, command, task.workspace_timeout)
    except ComputeAgentError as e:
        raise HTTPException(
            e.status if e.status in (400, 404, 409, 413, 422) else 502,
            e.message)
    workspace_service.record_run(session, task, user.id, command, result)
    return {
        "run_id": result.get("run_id"),
        "async": True,
        "status": result.get("status", "queued"),
    }


@router.get("/tasks/{task_id}/workspace/test-runs/{run_id}")
async def workspace_test_run_status(
    task_id: int,
    run_id: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Status of a test run (live log); on the final status the
    backend deterministically cleans up the ephemeral run workspace."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    from services.compute_client import ComputeAgentError
    agent = workspace_service.pick_task_agent(session, task)
    if agent is None:
        return await _test_run_from_db(session, user, run_id, stale=True)
    client = workspace_service.client_for(agent)
    key = test_run_key(task)
    try:
        status = await asyncio.to_thread(client.run_status, key, run_id)
    except ComputeAgentError as e:
        if e.status == 404:
            return await _test_run_from_db(session, user, run_id, stale=True)
        raise HTTPException(502, e.message)
    # Normalization: agent delivers stdout/stderr as a list of lines
    for field in ("stdout", "stderr"):
        if isinstance(status.get(field), list):
            status[field] = "\n".join(status[field])
    run = session.exec(select(WorkspaceRun).where(
        WorkspaceRun.run_id == run_id,
        WorkspaceRun.student_id == user.id,
    )).first()
    if run is not None:
        workspace_service.update_run_from_status(session, task, status)
    if status.get("status") not in ("running", "queued"):
        try:
            await asyncio.to_thread(client.delete_workspace, key)
        except ComputeAgentError:
            pass
    return status


@router.post("/tasks/{task_id}/workspace/test-runs/{run_id}/stop")
async def workspace_test_run_stop(
    task_id: int,
    run_id: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Stop running sample solution test run."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    from services.compute_client import ComputeAgentError
    agent = workspace_service.pick_task_agent(session, task)
    if agent is None:
        raise HTTPException(503, tr("No compute agent available."))
    client = workspace_service.client_for(agent)
    key = test_run_key(task)
    try:
        await asyncio.to_thread(client.stop_run, key, run_id)
    except ComputeAgentError as e:
        if e.status == 409:
            raise HTTPException(404, tr("Run is not (or no longer) active."))
        raise HTTPException(502, e.message)
    return {"ok": True}


@router.get("/tasks/{task_id}/workspace/compute-status")
async def workspace_compute_status(
    task_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Compute status for the task UI (degraded mode banner)."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    status = workspace_service.status(session, task.course_id)
    agent = workspace_service.pick_task_agent(session, task)
    status["task_agent"] = agent["name"] if agent else None
    return status


@router.get("/tasks/{task_id}/package")
async def download_task_package(
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Tutor download package (task template): full package incl. .solution/
    .tests/ and compose with verify service. ?role=student delivers the
    student variant (without private files) for handing out."""
    from services.compose_gen import build_package
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    role = request.query_params.get("role") or "tutor"
    if role not in ("tutor", "student"):
        role = "tutor"
    try:
        fname, data = await asyncio.to_thread(build_package, task, role, None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/tasks/{task_id}/submissions/{submission_id}/package")
async def download_submission_package(
    task_id: int,
    submission_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Tutor download package of a submission (student files + private
    files + verify service). ?role=student → student variant only
    (e.g. for handing back to the student)."""
    from services.compose_gen import build_package
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    submission = session.get(Submission, submission_id)
    if not submission or submission.task_id != task.id:
        raise HTTPException(404, tr("Submission not found."))
    role = request.query_params.get("role") or "tutor"
    if role not in ("tutor", "student"):
        role = "tutor"
    try:
        fname, data = await asyncio.to_thread(build_package, task, role, submission)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ═══════════════════════════════════════════════════════════════════
# WORKSPACE: RUN HISTORY (tutor)
# ═══════════════════════════════════════════════════════════════════


@router.get("/tasks/{task_id}/submissions/{submission_id}/runs")
async def list_submission_runs(
    task_id: int,
    submission_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Run history of a submission (grading runs), newest first."""
    task = await _load_workspace_task(task_id, session, user)
    _require_workspace_task(task)
    submission = session.get(Submission, submission_id)
    if not submission or submission.task_id != task.id:
        raise HTTPException(404, tr("Submission not found."))
    runs = session.exec(
        select(WorkspaceRun)
        .where(WorkspaceRun.submission_id == submission.id)
        .order_by(WorkspaceRun.started_at.desc())  # type: ignore[attr-defined]
    ).all()[:20]
    return {
        "runs": [
            {
                "id": r.id,
                "run_id": r.run_id,
                "command": r.command,
                "status": r.status.value,
                "exit_code": r.exit_code,
                "started_at": utc_iso(r.started_at),
                "finished_at": utc_iso(r.finished_at),
                "stdout": (r.stdout or "")[-20_000:],
                "stderr": (r.stderr or "")[-20_000:],
            }
            for r in runs
        ]
    }


# ═══════════════════════════════════════════════════════════════════
# KURS-COMPUTE-SETTINGS (PROF/ADMIN)
# ═══════════════════════════════════════════════════════════════════

def _check_course_prof_admin(user: User, course_id: int, session: Session) -> None:
    """PROF in the course or global admin (change compute settings)."""
    if user.role == GlobalUserRole.ADMIN:
        return
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership or membership.role_in_course != CourseRole.PROF:
        raise HTTPException(403, tr("Only lecturers/admins may change the compute settings."))


def _compute_settings_payload(session: Session, course_id: int) -> dict:
    """Course overrides (None = global) + effectively valid configuration
    (agents without API key)."""
    cs = session.exec(
        select(CourseSettings).where(CourseSettings.course_id == course_id)
    ).first()
    effective = get_effective_compute_config(session, course_id)
    return {
        "overrides": {
            "compute_enabled": cs.compute_enabled if cs else None,
            "compute_gpu_enabled": cs.compute_gpu_enabled if cs else None,
            "compute_agents": cs.compute_agents if cs else None,
        },
        "effective": {
            "enabled": effective["enabled"],
            "gpu_enabled": effective["gpu_enabled"],
            "source": effective["source"],
            "agents": [
                {k: v for k, v in a.items() if k != "key"}
                for a in effective["agents"]
            ],
        },
    }


@router.get("/courses/{course_id}/compute-settings")
async def get_compute_settings(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course overrides + effectively valid compute configuration."""
    _check_course_prof_admin(user, course_id, session)
    return _compute_settings_payload(session, course_id)


@router.get("/courses/{course_id}/compute/engines")
async def course_compute_engines(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Effective compute engines of the course with health + GPU (detected).

    For the UI selection (task editor: engine dropdown, course settings:
    install picker). The health cache (30 s) is deliberately used.

    Read-only: PROF, TUTOR (task editor: engine selection) and admin.
    """
    _check_course_role(user, course_id, session)
    return workspace_service.status(session, course_id)


@router.get("/courses/{course_id}/compute/sessions")
async def course_compute_sessions(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Running workspace sessions of the course per engine
    (task/student/image) — course settings, compute engine dropdown.

    Read-only: PROF, TUTOR and admin (like /compute/engines).
    """
    _check_course_role(user, course_id, session)
    return {"agents": workspace_service.engine_sessions(session, course_id)}


class CourseComputeTestRequest(SQLModel):
    url: Optional[str] = ""
    key: Optional[str] = ""
    name: Optional[str] = ""


@router.post("/courses/{course_id}/compute/test")
async def course_compute_test(
    course_id: int,
    data: CourseComputeTestRequest,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Test a single engine (no cache, fresh health query).

    url+key: directly from the form (new, not yet saved
    course engine); otherwise name: from the effective registry — so
    global engines can be tested too, whose keys stay hidden from
    the course UI.
    """
    _check_course_prof_admin(user, course_id, session)
    from services.compute_client import ComputeAgentError, ComputeClient

    url = (data.url or "").strip().rstrip("/")
    key = data.key or ""
    if not url and data.name:
        agent = next(
            (a for a in workspace_service.get_agents(session, course_id)
             if a["name"] == data.name),
            None,
        )
        if agent is None:
            raise HTTPException(404, tr("Engine {name} is not registered.", name=repr(data.name)))
        url = agent["url"]
        key = agent["key"]
    if not url.startswith("http://") and not url.startswith("https://"):
        return {"ok": False, "error": tr("URL must start with http://.")}
    client = ComputeClient(url=url, key=key or None)
    try:
        info = client.health(timeout=8.0)
        return {
            "ok": bool(info.get("docker")),
            "docker": bool(info.get("docker")),
            "gpu": bool(info.get("gpu")),
            "gpus": info.get("gpus") or [],
            "gpu_info": info.get("gpu_info") or "",
            "workspaces": info.get("workspaces"),
            "error": None if info.get("docker") else tr("Docker daemon not reachable"),
        }
    except ComputeAgentError as e:
        return {"ok": False, "docker": False, "gpu": False,
                "workspaces": None, "error": e.message}


@router.put("/courses/{course_id}/compute-settings")
async def put_compute_settings(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Set course overrides. `null` = reset to global/default.

    Raw JSON instead of Pydantic, so that `null` (reset) remains
    distinguishable from "field missing".
    """
    _check_course_prof_admin(user, course_id, session)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, tr("Invalid JSON.")) from None
    if not isinstance(body, dict):
        raise HTTPException(400, tr("JSON object expected."))

    cs = session.exec(
        select(CourseSettings).where(CourseSettings.course_id == course_id)
    ).first()
    if cs is None:
        cs = CourseSettings(course_id=course_id)

    for key in ("compute_enabled", "compute_gpu_enabled"):
        if key in body:
            val = body[key]
            if val is not None and not isinstance(val, bool):
                raise HTTPException(422, tr("{key} must be true/false/null.", key=key))
            setattr(cs, key, val)

    if "compute_agents" in body:
        val = body["compute_agents"]
        if val is not None:
            if not isinstance(val, str) or not val.strip():
                raise HTTPException(422, tr("compute_agents must be JSON text or null."))
            try:
                parsed = json.loads(val)
            except json.JSONDecodeError as e:
                raise HTTPException(422, tr("compute_agents: invalid JSON ({error})", error=e)) from e
            if not isinstance(parsed, list) or any(not isinstance(a, dict) for a in parsed):
                raise HTTPException(422, tr("compute_agents must be a JSON list of objects."))
        cs.compute_agents = val if val else None

    session.add(cs)
    session.commit()
    return {"ok": True, **_compute_settings_payload(session, course_id)}