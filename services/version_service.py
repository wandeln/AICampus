"""
Content versions: generic version history for editable elements.

A `ContentVersion` is a snapshot ({title, content, summary, …}) of an
element. Via (entity_type, entity_id) the history is element-type agnostic —
so script chapters, slide decks, applets and tasks can reuse the same
logic + the same API endpoints (sources: MCP edits only).

Reuse via "adapters": each element type registers three functions
(load / course_id_of / apply). `apply` puts the snapshot onto the element
(saving incl. validation + side effects like sync_media_usages). This makes
the version endpoints the autosave path at the same time: a single request
saves the element AND creates/updates the current version.

Semantics:
- create_version  → element is saved with the snapshot + new version
- update_version  → element is saved with the snapshot + version updated
- snapshot_current → version of the CURRENT state without changing the element:
  "Created" on element creation (mark_created), "MCP Edit" after MCP edits
- restore_version → snapshot of an old entry is applied to the element
  (saved) and stored as a new (current) version,
  so the newest version is always the current state.
"""

import base64
import hashlib
import json
import logging
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

from fastapi import HTTPException
from sqlmodel import Session, select

from config import VERSION_SNAPSHOT_DIR

from database.models import (
    ContentVersion,
    Course,
    CourseMaterial,
    CourseMedia,
    CourseReference,
    CourseRole,
    GlobalUserRole,
    MaterialType,
    ScriptSection,
    Task,
    TaskType,
    User,
    UserCourse,
)
from services import media_service
from services import notifications
from services import upload_service
from services import applet_task_service
from services.mc_service import (
    McValidationError,
    mc_total_points,
    parse_mc_data,
)
from services.media_service import sync_media_usages
from services.slides_service import SlideError, parse_slides
from services.i18n import N_, tr
from services.timeutil import utc_iso
from services.workspace_service import (
    apply_workspace_env_fields,
    check_image_spec,
    parse_engine_list,
    schedule_task_sync,
    validate_workspace_provided,
    workspace_service,
)


# ─── Permission ─────────────────────────────────────────────────
def _require_course_tutor(user: User, session: Session, course_id: int) -> None:
    """PROF/TUTOR check (admin always allowed) for the element's course."""
    if user.role == GlobalUserRole.ADMIN:
        return
    m = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not m or m.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to edit this element."))


def _require_course_prof(user: User, session: Session, course_id: int) -> None:
    """PROF check (admin always allowed) — course settings."""
    if user.role == GlobalUserRole.ADMIN:
        return
    m = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not m or m.role_in_course != CourseRole.PROF:
        raise HTTPException(403, tr("Only lecturers may edit the course settings."))


# ─── Entity adapters ───────────────────────────────────────────────
@dataclass
class _Adapter:
    type: str
    load: Callable[[Session, int], Optional[object]]       # element or None
    course_id_of: Callable[[object], int]                   # course of the element
    apply: Callable[[Session, object, dict], None]          # snapshot → element
    prof_only: bool = False                                 # PROF/admin only (instead of tutor)
    owner_only: bool = False                                # personal element: only the user with this ID (not even admins)
    baseline: str = ""                                       # name of the baseline version before the first change (empty = none)


def _profile_load(session: Session, entity_id: int):
    return session.get(User, entity_id)


def _profile_apply(session: Session, entity: User, snapshot: dict) -> None:
    text = snapshot.get("profile") or ""
    if set(snapshot) - {"profile"} or not isinstance(text, str) or len(text) > 50_000:
        raise HTTPException(400, tr("The profile description is too long (max. 50,000 characters)."))
    entity.profile = text if text.strip() else None
    session.add(entity)
    session.commit()
    session.refresh(entity)


def _course_load(session: Session, entity_id: int):
    return session.get(Course, entity_id)


def _course_apply(session: Session, entity: Course, snapshot: dict) -> None:
    from services.course_service import apply_course_settings
    apply_course_settings(session, entity, snapshot)


def _script_load(session: Session, entity_id: int):
    return session.get(ScriptSection, entity_id)


def _script_apply(session: Session, entity: ScriptSection, snapshot: dict) -> None:
    title = (snapshot.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    entity.title = title
    entity.content = snapshot.get("content") or ""
    entity.summary = snapshot.get("summary") or ""
    entity.updated_at = datetime.now(timezone.utc)
    session.add(entity)
    session.commit()
    session.refresh(entity)
    sync_media_usages(session, entity.course_id)


def _slide_load(session: Session, entity_id: int):
    m = session.get(CourseMaterial, entity_id)
    if not m or m.material_type != MaterialType.SLIDES:
        return None
    return m


def _slide_apply(session: Session, entity: CourseMaterial, snapshot: dict) -> None:
    title = (snapshot.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    content = snapshot.get("content") or ""
    try:
        parse_slides(content)
    except SlideError as e:
        raise HTTPException(400, str(e))
    entity.title = title
    entity.content = content
    entity.summary = snapshot.get("summary") or ""
    entity.updated_at = datetime.now(timezone.utc)
    session.add(entity)
    session.commit()
    session.refresh(entity)
    sync_media_usages(session, entity.course_id)


def _applet_load(session: Session, entity_id: int):
    m = session.get(CourseMedia, entity_id)
    if not m or m.media_type != "applet":
        return None
    return m


def _applet_apply(session: Session, entity: CourseMedia, snapshot: dict) -> None:
    title = (snapshot.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    # Field "media" (formerly "html" — old dev snapshots without migration); the
    # format is derived by replace_applet from the file extension.
    content = snapshot.get("media") or snapshot.get("html") or ""
    if not content.strip():
        raise HTTPException(400, tr("The applet code must not be empty."))
    fmt = media_service.applet_format_of(entity.file_path)
    try:
        media_service.validate_applet_content(content, fmt)
    except HTTPException:
        # Rollback across a format change: the content belongs to the other
        # format → rename the file first (repair references), then write.
        other = "svg" if fmt == "html" else "html"
        media_service.validate_applet_content(content, other)  # raises on a real error
        media_service.switch_applet_format(session, entity.course_id, entity, other)
    # Same file path → Markdown references stay valid.
    rel_path, mime, size = media_service.replace_applet(entity.file_path, content)
    entity.title = title
    entity.file_path = rel_path
    entity.mime_type = mime
    entity.file_size = size
    entity.llm_description = (snapshot.get("llm_description") or "").strip() or None
    session.add(entity)
    session.commit()
    session.refresh(entity)
    sync_media_usages(session, entity.course_id)


# Image media (raster, media_type="image"): the snapshot carries the image as
# data URL (field "image"). As with applets: same file path →
# Markdown references stay valid. Note: the data URL ends up in the DB
# (ContentVersion.snapshot) — per version ≈ image size (KISS; switch to
# file snapshots later if needed).
_IMAGE_DATA_URL_RE = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$")
_IMAGE_MIME_TO_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


def _image_load(session: Session, entity_id: int):
    m = session.get(CourseMedia, entity_id)
    if not m or m.media_type != "image":
        return None
    return m


def _image_apply(session: Session, entity: CourseMedia, snapshot: dict) -> None:
    title = (snapshot.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    # 1) Image file: each version carries its own file copy (image_file, see
    #    _capture_image_file) → write its bytes back to the current path
    #    (same path → Markdown references stay valid). Without image_file
    #    (title-only change / auto-save) the current file stays in place.
    image_file = (snapshot.get("image_file") or "").strip()
    if image_file:
        src = (media_service.MEDIA_DIR / image_file).resolve()
        if src.is_relative_to(media_service.MEDIA_DIR.resolve()) and src.is_file():
            rel_path, mime, size = media_service.replace_file(entity.file_path, src.name, src.read_bytes())
            entity.file_path = rel_path
            entity.mime_type = mime
            entity.file_size = size
        else:
            logger.warning("Image restore: version copy missing (%s) — current file stays.", image_file)
    # 2) Special case: data URL in the snapshot (e.g. future image editing).
    data_url = (snapshot.get("image") or "").strip()
    if data_url:
        m = _IMAGE_DATA_URL_RE.fullmatch(data_url)
        if not m:
            raise HTTPException(400, tr("The image (data URL PNG/JPEG/WebP) in the snapshot is invalid."))
        raw = base64.b64decode(m.group(2))
        ext = _IMAGE_MIME_TO_EXT[m.group(1)]
        rel_path, mime, size = media_service.replace_file(entity.file_path, "image" + ext, raw)
        entity.file_path = rel_path
        entity.mime_type = mime
        entity.file_size = size
    entity.title = title
    entity.llm_description = (snapshot.get("llm_description") or "").strip() or None
    session.add(entity)
    session.commit()
    session.refresh(entity)
    sync_media_usages(session, entity.course_id)


def _capture_image_file(session: Session, v: ContentVersion, entity) -> None:
    """Saves the current image file per version (copy on disk) → restore
    can recover the image of the respective point in time. Bytes stay on
    disk (not in the JSONB) → snapshot stays small. Dedup via SHA-256: a new
    copy only if the file changed, otherwise the previous version's copy is
    referenced (pure title auto-saves duplicate nothing). Best effort:
    errors must not block the auto-save."""
    try:
        path = media_service.MEDIA_DIR / entity.file_path
        if not path.is_file():
            logger.warning("Image version %s: file missing (%s).", v.id, entity.file_path)
            return
        raw = path.read_bytes()
        h = hashlib.sha256(raw).hexdigest()
        prev = session.exec(
            select(ContentVersion)
            .where(ContentVersion.entity_type == "image")
            .where(ContentVersion.entity_id == entity.id)
            .where(ContentVersion.id != v.id)
            .order_by(ContentVersion.id.desc())
        ).first()
        prev_snap = (prev.snapshot or {}) if prev is not None else {}
        if prev_snap.get("image_hash") == h and prev_snap.get("image_file"):
            image_file = prev_snap["image_file"]  # file unchanged → reuse the copy
        else:
            ext = Path(entity.file_path).suffix or ".png"
            rel = f"versions/{entity.id}-v{v.id}{ext}"
            dest = media_service.MEDIA_DIR / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            image_file = rel
        snap = dict(v.snapshot or {})
        snap["image_hash"] = h
        snap["image_file"] = image_file
        v.snapshot = snap
        session.add(v)
        session.commit()
        session.refresh(v)
    except Exception as e:  # noqa: BLE001
        session.rollback()
        logger.warning("Image version %s: file backup failed: %s", v.id, e)


def _task_load(session: Session, entity_id: int):
    return session.get(Task, entity_id)


def _task_apply(session: Session, entity: Task, snapshot: dict) -> None:
    """Apply a version snapshot to the task (same validation as
    create/update_task). The agent sync is triggered automatically
    — but only if the task is runnable
    (image spec + engine pool set)."""
    title = (snapshot.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    entity.title = title
    try:
        task_type = TaskType(snapshot.get("task_type") or "text")
    except ValueError:
        raise HTTPException(400, tr("Invalid task type: {type}", type=repr(snapshot.get("task_type"))))
    entity.task_type = task_type
    entity.description = snapshot.get("description") or ""
    ms = snapshot.get("model_solution")
    entity.model_solution = None if ms in (None, "") else ms
    try:
        mp = int(snapshot.get("max_points"))
    except (TypeError, ValueError):
        raise HTTPException(400, tr("Max. points must be a number."))
    if mp < 0:
        raise HTTPException(400, tr("Max. points must be at least 0."))
    entity.max_points = mp
    ma = snapshot.get("max_attempts")
    entity.max_attempts = None if ma in (None, "") else int(ma)
    dl = snapshot.get("deadline")
    entity.deadline = None if dl in (None, "") else dl
    tt = snapshot.get("text_template")
    entity.text_template = None if tt in (None, "") else tt
    entity.is_visible = bool(snapshot.get("is_visible", False))
    entity.hints_enabled = bool(snapshot.get("hints_enabled", True))
    entity.auto_grading_enabled = bool(snapshot.get("auto_grading_enabled", True))
    entity.solution_release = snapshot.get("solution_release") or "never"
    # Multiple choice: validate mc_data (same rules as
    # create/update_task). For questions the points sum of the
    # questions overrides the entered max points; for other types
    # mc_data is discarded.
    raw_mc = snapshot.get("mc_data")
    if task_type == TaskType.MC:
        if raw_mc is None or (isinstance(raw_mc, str) and not raw_mc.strip()):
            entity.mc_data = None
        else:
            if not isinstance(raw_mc, str):
                raise HTTPException(400, tr("mc_data must be a JSON string."))
            try:
                mc_parsed = parse_mc_data(raw_mc)
            except McValidationError as e:
                raise HTTPException(400, tr("Multiple choice error: {error}", error=e))
            entity.mc_data = json.dumps(mc_parsed, ensure_ascii=False)
            entity.max_points = mc_total_points(mc_parsed)
    elif entity.mc_data:
        entity.mc_data = None
    if task_type == TaskType.WORKSPACE:
        apply_workspace_env_fields(entity, snapshot)
        entity.workspace_engines = parse_engine_list(snapshot.get("workspace_engines"))
        try:
            entity.workspace_image = check_image_spec(
                session, entity.course_id, snapshot.get("workspace_image"))
        except HTTPException:  # spec deleted since then → "not set yet"
            entity.workspace_image = None
    # Upload: apply file names — ONLY if explicitly in the snapshot
    # (version restore; the UI payloads manage the files via their own
    # endpoints and do not deliver the keys). Stale files (no longer
    # referenced) are removed from disk.
    if task_type == TaskType.UPLOAD:
        if "upload_template" in snapshot or "upload_solution_file" in snapshot:
            new_t = (snapshot.get("upload_template") or "").strip() or None
            new_s = (snapshot.get("upload_solution_file") or "").strip() or None
            for old in (entity.upload_template, entity.upload_solution_file):
                if old and old not in (new_t, new_s):
                    upload_service.remove_task_file(entity.id, old)
            entity.upload_template = new_t
            entity.upload_solution_file = new_s
    elif entity.task_type == TaskType.UPLOAD:
        # type change away from upload: discard files + fields
        upload_service.remove_task_file(entity.id, entity.upload_template)
        upload_service.remove_task_file(entity.id, entity.upload_solution_file)
        entity.upload_template = None
        entity.upload_solution_file = None
    # Applet: check medium (+ #parameter); other types have none
    if task_type == TaskType.APPLET:
        if "applet_src" in snapshot:
            try:
                entity.applet_src = applet_task_service.normalize_applet_src(
                    session, entity.course_id, snapshot.get("applet_src"))
            except applet_task_service.AppletTaskError as e:
                raise HTTPException(400, str(e))
    else:
        entity.applet_src = None
    validate_workspace_provided(session, entity)
    entity.updated_at = datetime.now(timezone.utc)
    session.add(entity)
    session.commit()
    session.refresh(entity)
    sync_media_usages(session, entity.course_id)
    if task_type == TaskType.WORKSPACE:
        # Self-healing: create stub scripts directly if the file tree
        # is empty (e.g. just became a workspace via a type change) —
        # independent of the runnable state (image/engine), so the tutor
        # sees the scripts immediately.
        try:
            workspace_service.ensure_system_stubs(session, entity)
        except Exception as e:  # noqa: BLE001 — stubs must not block the save
            logger.warning("System stubs (task %s): %s", entity.id, e)
        if workspace_service.validate_task_ready(session, entity) is None:
            schedule_task_sync(entity.id)


def _reference_load(session: Session, entity_id: int):
    return session.get(CourseReference, entity_id)


def _reference_apply(session: Session, entity: CourseReference, snapshot: dict) -> None:
    title = (snapshot.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    entity.key = snapshot.get("key") or entity.key
    entity.entry_type = snapshot.get("entry_type") or "misc"
    entity.authors = snapshot.get("authors") or []
    entity.title = title
    entity.year = snapshot.get("year") or ""
    entity.venue = snapshot.get("venue") or ""
    entity.detail = snapshot.get("detail") or ""
    entity.address = snapshot.get("address") or ""
    entity.doi = snapshot.get("doi") or ""
    entity.url = snapshot.get("url") or ""
    entity.note = snapshot.get("note") or ""
    entity.description = snapshot.get("description") or ""
    session.add(entity)
    session.commit()
    session.refresh(entity)


ADAPTERS: dict[str, _Adapter] = {
    "course": _Adapter(
        type="course",
        load=_course_load,
        course_id_of=lambda e: e.id,
        apply=_course_apply,
        prof_only=True,
        baseline=N_("Initial state"),
    ),
    "profile": _Adapter(  # own profile description (entity_id = user ID)
        type="profile",
        load=_profile_load,
        course_id_of=lambda e: None,
        apply=_profile_apply,
        owner_only=True,
        baseline=N_("Initial state"),
    ),
    "script_section": _Adapter(
        type="script_section",
        load=_script_load,
        course_id_of=lambda e: e.course_id,
        apply=_script_apply,
    ),
    "slide_deck": _Adapter(
        type="slide_deck",
        load=_slide_load,
        course_id_of=lambda e: e.course_id,
        apply=_slide_apply,
    ),
    "applet": _Adapter(
        type="applet",
        load=_applet_load,
        course_id_of=lambda e: e.course_id,
        apply=_applet_apply,
    ),
    "image": _Adapter(
        type="image",
        load=_image_load,
        course_id_of=lambda e: e.course_id,
        apply=_image_apply,
    ),
    "task": _Adapter(
        type="task",
        load=_task_load,
        course_id_of=lambda e: e.course_id,
        apply=_task_apply,
    ),
    "reference": _Adapter(
        type="reference",
        load=_reference_load,
        course_id_of=lambda e: e.course_id,
        apply=_reference_apply,
    ),
}


# ─── Helper functions ──────────────────────────────────────────────
def _get_adapter(entity_type: str) -> _Adapter:
    a = ADAPTERS.get(entity_type)
    if not a:
        raise HTTPException(400, tr("Unknown element type."))
    return a


def _version_to_dict(v: ContentVersion, include_snapshot: bool = False) -> dict:
    d = {
        "id": v.id,
        "name": v.name,
        "created_at": utc_iso(v.created_at),
        "updated_at": utc_iso(v.updated_at),
    }
    if include_snapshot:
        d["snapshot"] = v.snapshot
    return d


def _load_entity_checked(session: Session, user: User, entity_type: str, entity_id: int):
    """Load the element + check tutor permission. → (adapter, entity)."""
    adapter = _get_adapter(entity_type)
    entity = adapter.load(session, entity_id)
    if entity is None:
        raise HTTPException(404, tr("Element not found."))
    if adapter.owner_only:
        if entity.id != user.id:
            raise HTTPException(403, tr("No permission to edit this element."))
    elif adapter.prof_only:
        _require_course_prof(user, session, adapter.course_id_of(entity))
    else:
        _require_course_tutor(user, session, adapter.course_id_of(entity))
    return adapter, entity


def _get_version_checked(session: Session, user: User, version_id: int):
    """Load the version + check tutor permission via the element.
    → (version, adapter, entity)."""
    v = session.get(ContentVersion, version_id)
    if not v:
        raise HTTPException(404, tr("Version not found."))
    adapter, entity = _load_entity_checked(session, user, v.entity_type, v.entity_id)
    return v, adapter, entity


def _current_snapshot(entity_type: str, entity) -> dict:
    """Snapshot of the element's current state (same fields as the
    respective apply adapters)."""
    if entity_type == "profile":
        return {"profile": entity.profile or ""}
    if entity_type == "course":
        return {
            "name": entity.name,
            "short_info": entity.short_info or "",
            "description": entity.description or "",
            "teaser_media_id": entity.teaser_media_id,
            "language": entity.language,
        }
    if entity_type in ("script_section", "slide_deck"):
        return {
            "title": entity.title,
            "content": entity.content or "",
            "summary": entity.summary or "",
        }
    if entity_type == "applet":
        path = media_service.MEDIA_DIR / entity.file_path
        if not path.is_file():
            raise HTTPException(404, tr("Applet file is missing (element broken)."))
        return {
            "title": entity.title,
            "media": path.read_text(encoding="utf-8"),
            "llm_description": entity.llm_description or "",
        }
    if entity_type == "image":
        # Image bytes deliberately NOT in the snapshot (→ small/fast, no 5 MB
        # JSONB per version): version history for images = title/description;
        # the file lives separately on disk (see _image_apply).
        return {
            "title": entity.title,
            "llm_description": entity.llm_description or "",
        }
    if entity_type == "reference":
        return {
            "key": entity.key,
            "entry_type": entity.entry_type or "misc",
            "authors": entity.authors or [],
            "title": entity.title or "",
            "year": entity.year or "",
            "venue": entity.venue or "",
            "detail": entity.detail or "",
            "address": entity.address or "",
            "doi": entity.doi or "",
            "url": entity.url or "",
            "note": entity.note or "",
            "description": entity.description or "",
        }
    if entity_type == "task":
        return {
            "title": entity.title,
            "task_type": entity.task_type.value,
            "description": entity.description or "",
            "model_solution": entity.model_solution or "",
            "max_points": entity.max_points,
            "max_attempts": entity.max_attempts,
            "deadline": entity.deadline or "",
            "text_template": entity.text_template or "",
            "is_visible": entity.is_visible,
            "hints_enabled": entity.hints_enabled,
            "auto_grading_enabled": entity.auto_grading_enabled,
            "solution_release": entity.solution_release,
            "mc_data": entity.mc_data or "",
            # Also save the workspace config: _task_apply sets engines/image
            # unconditionally from the snapshot on restore.
            "workspace_timeout": entity.workspace_timeout,
            "workspace_cpu": entity.workspace_cpu,
            "workspace_memory": entity.workspace_memory,
            "workspace_disk_quota": entity.workspace_disk_quota,
            "workspace_internet": entity.workspace_internet,
            "workspace_main_file": entity.workspace_main_file or "",
            "workspace_engines": entity.workspace_engines,
            "workspace_image": entity.workspace_image,
            # Upload: file names (the files themselves land in the
            # file snapshot via _capture_task_files).
            "upload_template": entity.upload_template or "",
            "upload_solution_file": entity.upload_solution_file or "",
            "applet_src": entity.applet_src or "",
        }
    raise HTTPException(400, tr("State snapshots are not supported for this element type."))


def _push_live_update(session: Session, entity_type: str, entity) -> None:
    """SSE live update: version created/saved from the current state
    → all open course pages (MCP, browser editor, LLM — same path)
    refetch. Defensive: push_content_updated wraps itself in try/except."""
    if entity_type == "profile":
        notifications.push_to_user(entity.id, {"event": "profile_updated"})  # aicampusWatchProfile (base.html)
        return
    # course settings: the course itself is the element (no course_id field)
    course_id = entity.id if entity_type == "course" else getattr(entity, "course_id", None)
    if course_id is None:
        return
    # Pages that embed the element (applet/image/@task:/@cite) are updated
    # centrally in push_content_updated too.
    notifications.push_content_updated(session, int(course_id), entity_type, int(entity.id))


def _same_state(latest: ContentVersion, snapshot: dict, entity) -> bool:
    """Does the version match the current state? Images: the stored snapshot
    additionally has the hash of the file (_capture_image_file)."""
    if latest.entity_type == "image":
        path = media_service.MEDIA_DIR / entity.file_path
        file_hash = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        old = dict(latest.snapshot or {})
        old.pop("image_file", None)
        return old == {**snapshot, "image_hash": file_hash}
    return latest.snapshot == snapshot


def snapshot_current(
    session: Session,
    user: User,
    entity_type: str,
    entity_id: int,
    name: str = "",
    skip_if_same_as_latest: bool = False,
) -> Optional[dict]:
    """Create a version from the CURRENT element state (the element stays
    unchanged) — e.g. "MCP Edit" after an MCP edit or "Created"
    on element creation. Rollback: restore_version().

    `skip_if_same_as_latest`: if the state (incl. workspace files) exactly matches the latest version
    (e.g. MCP edit without an actual change), no
    version is created → None."""
    _adapter, entity = _load_entity_checked(session, user, entity_type, entity_id)
    snapshot = _current_snapshot(entity_type, entity)
    if skip_if_same_as_latest:
        latest = session.exec(
            select(ContentVersion)
            .where(ContentVersion.entity_type == entity_type)
            .where(ContentVersion.entity_id == entity_id)
            .order_by(ContentVersion.updated_at.desc(), ContentVersion.id.desc())  # type: ignore[attr-defined]
        ).first()
        if latest is not None and _same_state(latest, snapshot, entity) and (
                entity_type != "task"
                or workspace_service.version_files_unchanged(session, entity, latest.id)):
            logger.info(
                "snapshot_current: %s %s — no new version (identical to v%s).",
                entity_type, entity_id, latest.id,
            )
            return None
    v = ContentVersion(
        entity_type=entity_type,
        entity_id=entity_id,
        snapshot=snapshot,
        name=(name or "").strip()[:200],
        created_by=user.id,
    )
    session.add(v)
    session.commit()
    session.refresh(v)
    if entity_type == "image":
        _capture_image_file(session, v, entity)
    _capture_task_files(session, v)
    _push_live_update(session, entity_type, entity)
    return _version_to_dict(v)


def ensure_baseline(session: Session, user: User, entity_type: str, entity_id: int) -> None:
    """Elements without a "Created" version (e.g. courses): secure the initial
    state before the first change so it stays restorable."""
    name = _get_adapter(entity_type).baseline
    if not name:
        return
    has_version = session.exec(
        select(ContentVersion.id)
        .where(ContentVersion.entity_type == entity_type)
        .where(ContentVersion.entity_id == entity_id)
    ).first()
    if not has_version:
        snapshot_current(session, user, entity_type, entity_id, name=tr(name))


def mark_created(session: Session, user: User, entity_type: str, entity_id: int,
                 name: Optional[str] = None) -> Optional[dict]:
    """Initial version (default "Created") for newly created elements
    (web UI, LLM, MCP, duplicates). Errors must not block the
    element creation."""
    label = (name or "").strip()[:200] or tr("Created")
    try:
        return snapshot_current(session, user, entity_type, entity_id, name=label)
    except Exception as e:  # noqa: BLE001
        session.rollback()  # otherwise the session would stay aborted → the next
                            # commit in the caller would 500 (initial version
                            # deliberately stays best-effort)
        logger.warning("Initial version '%s' failed (%s %s): %s",
                       label, entity_type, entity_id, e)
        return None


def _capture_task_files(session: Session, v: ContentVersion) -> None:
    """Include the workspace file build in task versions (version B):
    for workspace tasks save tar + meta JSON, for other
    task types invalidate the reference (None). Auto-save fires on
    every typing pause — the digest check in capture_version_snapshot
    skips the rewrite if nothing changed.

    Errors must not block the auto-save (the field snapshot is still
    preserved reliably regardless).
    """
    if v.entity_type != "task":
        return
    task = session.get(Task, v.entity_id)
    if task is None:
        return
    try:
        if task.task_type == TaskType.WORKSPACE:
            new_rel = workspace_service.capture_version_snapshot(
                session, task, v.id)
        elif task.task_type == TaskType.UPLOAD:
            new_rel = upload_service.capture_version_snapshot(task, v.id)
        else:
            new_rel = None
    except Exception as e:  # noqa: BLE001
        logger.warning("Version file build (task %s, version %s): %s",
                       task.id, v.id, e)
        return
    if v.file_snapshot and not new_rel:
        # task type without file build: clean up orphaned snapshot folder
        shutil.rmtree(VERSION_SNAPSHOT_DIR / str(v.id), ignore_errors=True)
    v.file_snapshot = new_rel
    # Upload: add file names to the version snapshot data — the
    # UI payloads do not contain them (own endpoints), but the restore
    # (_task_apply + UI hook) needs them.
    if task.task_type == TaskType.UPLOAD:
        snap = dict(v.snapshot or {})
        if (snap.get("upload_template") or "") != (task.upload_template or "") \
                or (snap.get("upload_solution_file") or "") != (task.upload_solution_file or ""):
            snap["upload_template"] = task.upload_template or ""
            snap["upload_solution_file"] = task.upload_solution_file or ""
            v.snapshot = snap
    session.add(v)
    session.commit()
    session.refresh(v)


# ─── Operations ──────────────────────────────────────────────────
def current_snapshot(session: Session, user: User, entity_type: str, entity_id: int) -> dict:
    """Current element state as a snapshot (live update in the editor)."""
    _, entity = _load_entity_checked(session, user, entity_type, entity_id)
    return _current_snapshot(entity_type, entity)


def list_versions(session: Session, user: User, entity_type: str, entity_id: int) -> list[dict]:
    _load_entity_checked(session, user, entity_type, entity_id)  # permission check only
    rows = session.exec(
        select(ContentVersion)
        .where(ContentVersion.entity_type == entity_type)
        .where(ContentVersion.entity_id == entity_id)
        .order_by(ContentVersion.updated_at.desc(), ContentVersion.id.desc())  # type: ignore[attr-defined]
    ).all()
    # Author per version (created_by) — a single batch lookup of the names.
    user_ids = {v.created_by for v in rows if v.created_by}
    authors = ({
        u.id: (u.name or u.username)
        for u in session.exec(select(User).where(User.id.in_(user_ids))).all()  # type: ignore[attr-defined]
    } if user_ids else {})
    out = []
    for v in rows:
        d = _version_to_dict(v)
        d["author"] = authors.get(v.created_by)
        out.append(d)
    return out


def create_version(session: Session, user: User, entity_type: str, entity_id: int, snapshot: dict) -> dict:
    """Save the element with the snapshot + create a new version (autosave start)."""
    adapter, entity = _load_entity_checked(session, user, entity_type, entity_id)
    ensure_baseline(session, user, entity_type, entity_id)
    adapter.apply(session, entity, snapshot)
    v = ContentVersion(
        entity_type=entity_type,
        entity_id=entity_id,
        snapshot=dict(snapshot or {}),
        created_by=user.id,
    )
    session.add(v)
    session.commit()
    session.refresh(v)
    if entity_type == "image":
        _capture_image_file(session, v, entity)
    _capture_task_files(session, v)
    _push_live_update(session, entity_type, entity)
    return _version_to_dict(v)


def update_version(session: Session, user: User, version_id: int, snapshot: dict) -> dict:
    """Save the element with the snapshot + update the current version (autosave)."""
    v, adapter, entity = _get_version_checked(session, user, version_id)
    adapter.apply(session, entity, snapshot)
    v.snapshot = dict(snapshot or {})
    v.updated_at = datetime.now(timezone.utc)
    session.add(v)
    session.commit()
    session.refresh(v)
    if v.entity_type == "image":
        _capture_image_file(session, v, entity)
    _capture_task_files(session, v)
    _push_live_update(session, v.entity_type, entity)
    return _version_to_dict(v)


def rename_version(session: Session, user: User, version_id: int, name: str) -> dict:
    v, _, _ = _get_version_checked(session, user, version_id)
    v.name = (name or "").strip()[:200]
    session.add(v)
    session.commit()
    session.refresh(v)
    return _version_to_dict(v)


def delete_version(session: Session, user: User, version_id: int) -> dict:
    v, _, _ = _get_version_checked(session, user, version_id)
    session.delete(v)
    session.commit()
    if v.file_snapshot:
        shutil.rmtree(VERSION_SNAPSHOT_DIR / str(v.id), ignore_errors=True)
    return {"message": tr("Version deleted.")}


def restore_version(session: Session, user: User, version_id: int) -> dict:
    """Restore an old snapshot: apply it to the element (save)
    and store it as a new (current) version. Returns the new version
    incl. snapshot so the editor can update client-side."""
    v, adapter, entity = _get_version_checked(session, user, version_id)
    snapshot = dict(v.snapshot or {})
    # Restore the workspace file build FIRST (before the fields, so that
    # a failed restore leaves no mixed state — the
    # DB rows roll back automatically without a commit, the disk build via
    # the backup).
    restored_files = False
    backup = None
    # Detect upload vs. workspace snapshot by path (version_snapshots/
    # {id}/upload_files vs. …/workspace.tar.gz) — the current task type
    # does not always match that of the snapshot time.
    is_upload_snap = v.file_snapshot is not None \
        and v.file_snapshot.endswith("upload_files")
    if v.file_snapshot and v.entity_type == "task":
        try:
            if is_upload_snap:
                backup = upload_service.restore_version_snapshot(
                    entity.id, v.file_snapshot)
            else:
                backup = workspace_service.restore_version_snapshot(
                    session, entity, v.file_snapshot)
            restored_files = True
            adapter.apply(session, entity, snapshot)
            if is_upload_snap:
                upload_service.discard_restore_backup(backup)
            else:
                workspace_service.discard_version_snapshot_backup(backup)
        except Exception:
            if is_upload_snap:
                upload_service.rollback_restore_backup(entity.id, backup)
            else:
                workspace_service.rollback_version_snapshot_backup(entity.id, backup)
            raise
    else:
        adapter.apply(session, entity, snapshot)
    nv = ContentVersion(
        entity_type=v.entity_type,
        entity_id=v.entity_id,
        snapshot=snapshot,
        created_by=user.id,
    )
    session.add(nv)
    session.commit()
    session.refresh(nv)
    # The new (current) version carries the same file state — as its
    # own copy (simple delete semantics).
    if restored_files:
        try:
            if is_upload_snap:
                nv.file_snapshot = upload_service.copy_version_snapshot(v.id, nv.id)
            else:
                nv.file_snapshot = workspace_service.copy_version_snapshot(v.id, nv.id)
            session.add(nv)
            session.commit()
            session.refresh(nv)
        except Exception as e:  # noqa: BLE001
            logger.warning("Version snapshot copy (version %s→%s): %s",
                           v.id, nv.id, e)
    _push_live_update(session, v.entity_type, entity)
    return _version_to_dict(nv, include_snapshot=True)
