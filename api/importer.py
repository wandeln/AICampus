"""
Course material import (zip) for PROFs and admins.

Multi-stage LLM wizard: (1) file analysis/staging (multiple zips mergeable),
(2) media import, (3) reference import, (3b) LLM reference extraction, (4) script
chapter planner, (4b) slide planner, (5) script generation, (6) slide decks.
The actual job execution lives in services/import_service.py (stateless
runner with pause/resume/cancel).

This module only provides the REST endpoints:
  POST   /api/courses/{course_id}/import                     (zip upload, 202; again = merge)
  POST   /api/courses/{course_id}/import/files                (single-file upload, 202; again = merge)
  GET    /api/courses/{course_id}/import                      (state/polling)
  POST   /api/courses/{course_id}/import/media                (select/skip)
  POST   /api/courses/{course_id}/import/media/triage         (M3b: edit title/description/recommendation)
  POST   /api/courses/{course_id}/import/media/triage/reset   (M3b: reset triage + re-run)
  POST   /api/courses/{course_id}/import/references           (select/skip)
  POST   /api/courses/{course_id}/import/ref_extract          (LLM reference extraction)
  POST   /api/courses/{course_id}/import/plan                 (start script planner)
  POST   /api/courses/{course_id}/import/slides_plan          (start slide planner)
  PUT    /api/courses/{course_id}/import/plan                 (save plans manually)
  POST   /api/courses/{course_id}/import/script               (generate/skip)
  POST   /api/courses/{course_id}/import/slides               (generate/skip)
  POST   /api/courses/{course_id}/import/pause|resume|cancel  ({stage})
  GET    /api/courses/{course_id}/import/preview?path=        (image/PDF preview)
  DELETE /api/courses/{course_id}/import/files                (remove staged files)
  DELETE /api/courses/{course_id}/import                      (delete import + staging)

Upload formats:
  Zip upload:  RAW body (raw zip bytes, no FormData/multipart!),
               file name via header X-File-Name.
  File upload: multipart form with multiple "files" parts (PDF, TeX,
               Markdown, Office, images, BibTeX — see IMPORT_LOOSE_FILE_EXTS).
"""

import asyncio
import logging
import shutil
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlmodel import Session, select

from config import IMPORT_DIR, IMPORT_MAX_ZIP_BYTES, IMPORT_MIN_FREE_DISK_FACTOR
from database.base import get_session
from database.models import CourseImport
from services import import_service
from services.i18n import tr
from api.course_members import require_prof_or_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Kurs-Import (PROF/Admin)"])


# ─── Request models ──────────────────────────────────────────────

class MediaStartBody(BaseModel):
    paths: Optional[list[str]] = None
    skip: bool = False


class MediaTriageBody(BaseModel):
    """M3b: Triage fields of a medium (all paths with the same content hash).

    Round 3: no separate content field anymore — for "ignore" with
    adoptable content the complete image content is in the description.
    """
    path: str
    title: Optional[str] = None
    description: Optional[str] = None
    recommendation: Optional[str] = None  # import|applet|ignore


class ReferencesStartBody(BaseModel):
    keys: Optional[list[str]] = None
    skip: bool = False


class PlanSaveBody(BaseModel):
    chapters: Optional[list[Any]] = None  # Script plan
    decks: Optional[list[Any]] = None  # Slide plan
    tasks: Optional[list[Any]] = None  # Task plan


class ScriptStartBody(BaseModel):
    skip: bool = False


class SlidesStartBody(BaseModel):
    delete_original: bool = False
    skip: bool = False


class StageControlBody(BaseModel):
    stage: str


class FilesDeleteBody(BaseModel):
    paths: list[str]


# ─── Helpers ───────────────────────────────────────────────────────

def _get_import(session: Session, course_id: int) -> Optional[CourseImport]:
    return session.exec(
        select(CourseImport).where(CourseImport.course_id == course_id)
    ).first()


def _require_import(session: Session, course_id: int) -> CourseImport:
    imp = _get_import(session, course_id)
    if not imp:
        raise HTTPException(404, tr("No import exists for this course."))
    assert imp.id is not None
    return imp


def _status(imp: CourseImport, stage: str) -> str:
    return getattr(imp, f"{stage}_status")


# Job functions per stage (for resume: stateless restart with (course_id, import_id))
_STAGE_JOBS = {
    "filemap": import_service.run_filemap_job,
    "media": import_service.run_media_job,
    "references": import_service.run_references_job,
    "ref_extract": import_service.run_ref_extract_job,
    "plan": import_service.run_planner_job,
    "slides_plan": import_service.run_slides_planner_job,
    "script": import_service.run_script_job,
    "slides": import_service.run_slides_job,
    "tasks_plan": import_service.run_tasks_planner_job,
    "tasks": import_service.run_tasks_job,
}


# ─── Upload + State ───────────────────────────────────────────────

@router.post("/courses/{course_id}/import", status_code=202)
async def start_import(
    request: Request,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Zip upload (RAW body) → staging; starts the file analysis (filemap).

    With an existing import the new zip is merged into the same staging
    (multiple zips per import); the filemap then re-runs idempotently.
    """
    user, course_id, _ = auth
    zip_name = Path(request.headers.get("x-file-name") or "upload.zip").name[:300]
    existing = _get_import(session, course_id)

    # Size/space checks before streaming (if Content-Length is known)
    total = int(request.headers.get("content-length") or 0)
    if total > IMPORT_MAX_ZIP_BYTES:
        raise HTTPException(
            413, tr("Zip file too large (max. {mb} MB).", mb=IMPORT_MAX_ZIP_BYTES // (1024 * 1024))
        )
    if total > 0 and shutil.disk_usage(IMPORT_DIR).free < total * IMPORT_MIN_FREE_DISK_FACTOR:
        raise HTTPException(507, tr("Not enough free disk space for the import."))

    is_merge = existing is not None
    if is_merge:
        active = [
            s for s in import_service.IMPORT_STAGES
            if _status(existing, s) in ("running", "paused")
        ]
        if active:
            raise HTTPException(
                409, tr("An import job is currently running – please pause or cancel it first.")
            )
        staging = import_service.staging_dir(course_id, existing.job_id)
        staging.mkdir(parents=True, exist_ok=True)
        n = len(list(staging.glob("upload*.zip"))) + 1
        zip_path = staging / f"upload_{n}.zip"
        job_id = existing.job_id
    else:
        job_id = uuid.uuid4().hex  # 32 hex characters
        staging = import_service.staging_dir(course_id, job_id)
        staging.mkdir(parents=True, exist_ok=True)
        zip_path = staging / "upload_1.zip"

    # Stream (Starlette delivers 1 MB blocks), monitor size while writing
    written = 0
    try:
        with zip_path.open("wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
                written += len(chunk)
                if written > IMPORT_MAX_ZIP_BYTES:
                    raise HTTPException(413, tr("Zip file exceeds the allowed limit."))
        if not zipfile.is_zipfile(zip_path):
            raise HTTPException(400, tr("The uploaded file is not a valid zip archive."))
    except HTTPException:
        # On merge delete only the new zip — the existing staging is retained!
        zip_path.unlink(missing_ok=True)
        if not is_merge:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    except OSError:
        zip_path.unlink(missing_ok=True)
        if not is_merge:
            shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(500, tr("Upload could not be saved."))

    if is_merge:
        imp = existing
        report = dict(imp.report or {})
        uploads = list(report.get("uploads") or [imp.zip_name])
        if zip_name not in uploads:
            uploads.append(zip_name)
        # Clean up old extraction errors from failed runs
        report = {
            **report,
            "uploads": uploads,
            "errors": [
                e for e in (report.get("errors") or [])
                if not import_service.report_entry_is(e, import_service.ZIP_EXTRACTION_FAILED)
            ],
        }
        imp.report = report
        imp.updated_at = datetime.now()
        session.add(imp)
        session.commit()
        session.refresh(imp)
        assert imp.id is not None
        import_service.spawn_job(import_service.run_filemap_job(course_id, imp.id))
        return {
            "message": (
                tr("Additional zip file added ({name}) – the file analysis continues.", name=zip_name)
            ),
            "import_id": imp.id,
        }

    imp = CourseImport(
        course_id=course_id, job_id=job_id, zip_name=zip_name, created_by=user.id,
        report={"uploads": [zip_name]},
    )
    session.add(imp)
    session.commit()
    session.refresh(imp)
    assert imp.id is not None

    import_service.spawn_job(import_service.run_filemap_job(course_id, imp.id))
    return {"message": tr("Import started."), "import_id": imp.id}


@router.post("/courses/{course_id}/import/files", status_code=202)
async def start_import_files(
    request: Request,
    files: list[UploadFile] = File(...),
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Single-file upload (multipart, multiple "files" parts) → the same
    staging as the zip upload; starts the file analysis (filemap).

    Only file types the import system processes (PDF, TeX, Markdown,
    Office, images, BibTeX) — zips go through the RAW body endpoint.
    With an existing import it is merged; the filemap re-runs idempotently.
    """
    user, course_id, _ = auth
    if not files or not any((f.filename or "").strip() for f in files):
        raise HTTPException(400, tr("No file selected."))
    existing = _get_import(session, course_id)

    # Size/space checks before saving (Content-Length = entire multipart body)
    total = int(request.headers.get("content-length") or 0)
    if total > IMPORT_MAX_ZIP_BYTES:
        raise HTTPException(
            413, tr("Upload too large (max. {mb} MB).", mb=IMPORT_MAX_ZIP_BYTES // (1024 * 1024))
        )
    if total > 0 and shutil.disk_usage(IMPORT_DIR).free < total * IMPORT_MIN_FREE_DISK_FACTOR:
        raise HTTPException(507, tr("Not enough free disk space for the import."))

    if existing is not None:
        active = [
            s for s in import_service.IMPORT_STAGES
            if _status(existing, s) in ("running", "paused")
        ]
        if active:
            raise HTTPException(
                409, tr("An import job is currently running – please pause or cancel it first.")
            )
        staging = import_service.staging_dir(course_id, existing.job_id)
        job_id = existing.job_id
        is_merge = True
    else:
        job_id = uuid.uuid4().hex  # 32 hex characters
        staging = import_service.staging_dir(course_id, job_id)
        is_merge = False

    try:
        _added, warnings = await asyncio.to_thread(
            import_service.store_loose_files,
            staging,
            [(f.filename or "", f.file) for f in files],
        )
    except ValueError as exc:
        # On a new import clean up the (empty or partial) staging;
        # on merge the staging is retained (as with the zip upload).
        if not is_merge:
            shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(400, str(exc))
    except OSError as exc:
        logger.error("Import file upload failed: %s", exc)
        if not is_merge:
            shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(500, tr("Upload could not be saved."))

    names = [Path(f.filename or "").name for f in files]
    display = names[0] if len(names) == 1 else tr("{n} files", n=len(names))

    if is_merge:
        imp = existing
        report = dict(imp.report or {})
        uploads = list(report.get("uploads") or [imp.zip_name])
        for n in names:
            if n not in uploads:
                uploads.append(n)
        # Clean up old extraction errors from failed runs
        report = {
            **report,
            "uploads": uploads,
            "errors": [
                e for e in (report.get("errors") or [])
                if not import_service.report_entry_is(e, import_service.ZIP_EXTRACTION_FAILED)
            ],
        }
        imp.report = report
        imp.updated_at = datetime.now()
        session.add(imp)
        session.commit()
        session.refresh(imp)
        assert imp.id is not None
        if warnings:
            import_service.append_report(imp.id, warnings=warnings)
        import_service.spawn_job(import_service.run_filemap_job(course_id, imp.id))
        return {
            "message": (
                tr("Additional file(s) added ({name}) – the file analysis continues.", name=display)
            ),
            "import_id": imp.id,
        }

    imp = CourseImport(
        course_id=course_id, job_id=job_id, zip_name=display[:300], created_by=user.id,
        report={"uploads": names},
    )
    session.add(imp)
    session.commit()
    session.refresh(imp)
    assert imp.id is not None
    if warnings:
        import_service.append_report(imp.id, warnings=warnings)

    import_service.spawn_job(import_service.run_filemap_job(course_id, imp.id))
    return {"message": tr("Import started."), "import_id": imp.id}


@router.get("/courses/{course_id}/import")
async def get_import(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Current import state for the UI (polling)."""
    _, course_id, _ = auth
    imp = _get_import(session, course_id)
    if imp and imp.filemap_status == "done" and not (imp.report or {}).get("references_detected"):
        # Lazy reference detection (once after the filemap ends; also applies to
        # older imports whose manifest did not yet know .bib types).
        refs = await asyncio.to_thread(import_service.detect_references, course_id, imp.id)
        if refs is not None:
            imp.reference_map = refs
            report = dict(imp.report or {})
            report["references_detected"] = True
            imp.report = report
            session.add(imp)
            session.commit()
            session.refresh(imp)
    return {"import": import_service.serialize_import(imp) if imp else None}


# ─── Stage 2: media ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/media")
async def start_media(
    body: MediaStartBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Import selected media into the course (or skip the stage)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "media") in ("running", "paused"):
        raise HTTPException(409, tr("The media import is already running."))

    if body.skip:
        import_service.set_stage_status(imp.id, "media", "skipped")
        return {"message": tr("Media import skipped.")}

    if not body.paths:
        raise HTTPException(400, tr("No media selected."))

    by_path = {m["path"]: m for m in (imp.manifest or [])}
    for p in body.paths:
        m = by_path.get(p)
        # Extension fallback: old manifest does not yet know svg/eps as a type
        if not m or (m.get("type") not in ("image", "figure_pdf", "svg", "eps", "scan_figure")
                     and not p.lower().endswith((".svg", ".eps"))):
            raise HTTPException(400, tr("Invalid media path: {path}", path=p))

    paths = list(dict.fromkeys(body.paths))  # dedupe, keep order
    # Persist selection → resume without parameters reads it from the report.
    # Clean up old error warnings from previous (failed) runs.
    report = dict(imp.report or {})
    report["warnings"] = [w for w in (report.get("warnings") or [])
                          if not import_service.report_entry_is(w, import_service.MEDIA_NOT_IMPORTED)]
    imp.report = {**report, "media_options": {"paths": paths}}
    imp.updated_at = datetime.now()
    session.add(imp)
    session.commit()

    import_service.set_stage_status(imp.id, "media", "running")
    import_service.spawn_job(import_service.run_media_job(course_id, imp.id, paths))
    return {"message": tr("Importing {n} media items.", n=len(paths))}


@router.post("/courses/{course_id}/import/media/triage")
async def edit_media_triage(
    body: MediaTriageBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """M3b: Edit title/description/recommendation of a medium.

    All manifest entries with the same content hash (hash group) are
    updated; the triage states live in file_map[doc]["images"] (which
    thus survive filemap re-runs)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)
    if imp.filemap_status not in ("done", "error"):
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "media") in ("running", "paused"):
        raise HTTPException(409, tr("The media import is currently running — please wait."))

    if body.recommendation is not None and body.recommendation not in ("import", "applet", "ignore"):
        raise HTTPException(400, tr("Invalid recommendation („import“, „applet“ or „ignore“ expected)."))

    me = next((m for m in (imp.manifest or []) if m.get("path") == body.path), None)
    if not me or me.get("type") not in ("image", "figure_pdf", "svg", "eps", "scan_figure"):
        raise HTTPException(404, tr("Media path not in the manifest: {path}", path=body.path))

    # Hash group: all entries with the same content hash (otherwise only the path)
    h = str(me.get("hash") or "")
    group = [m["path"] for m in (imp.manifest or [])
             if m.get("path") == body.path or (h and m.get("hash") == h)]

    patch: dict[str, Any] = {}
    if body.title is not None:
        patch["title"] = body.title.strip()[:200]
    if body.description is not None:
        # Round 3: for "ignore" with content the description contains the
        # complete image content → generous cap.
        patch["description"] = body.description.strip()[:4000]
    if body.recommendation is not None:
        patch["recommendation"] = body.recommendation
        patch["status"] = "done"
    if not patch:
        raise HTTPException(400, tr("No fields to change provided."))

    import_service.edit_media_triage(imp.id, group, patch)
    return {"updated": len(group)}


@router.post("/courses/{course_id}/import/media/triage/reset", status_code=202)
async def reset_media_triage(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """M3b: Reset LLM triage for all media not yet imported
    and re-run the idempotent filemap stage (re-triage with the
    current prompt)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)
    if imp.filemap_status not in ("done", "error", "interrupted"):
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "filemap") in ("running", "paused"):
        raise HTTPException(409, tr("The file analysis is currently running — please wait."))
    if _status(imp, "media") in ("running", "paused"):
        raise HTTPException(409, tr("The media import is currently running — please wait."))
    for stage in import_service.IMPORT_STAGES:
        if stage != "filemap" and _status(imp, stage) in ("running", "paused"):
            raise HTTPException(409, tr("Stage „{stage}“ is still running — please wait or pause it.", stage=stage))

    # Do NOT commit imp here: reset_media_triage runs in its own session —
    # a commit of the in-session (stale) instance would overwrite the reset.
    n = import_service.reset_media_triage(imp.id)
    import_service.set_stage_status(imp.id, "filemap", "running")
    import_service.spawn_job(import_service.run_filemap_job(course_id, imp.id))
    return {"reset": n,
            "message": tr("Triage reset ({n} media items) — the LLM triage runs again.", n=n)}


# ─── Stage 3: references ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/references")
async def start_references(
    body: ReferencesStartBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Import selected references into the course reference library (or skip the stage)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "references") in ("running", "paused"):
        raise HTTPException(409, tr("The reference import is already running."))
    if not (imp.report or {}).get("references_detected"):
        refs = await asyncio.to_thread(import_service.detect_references, course_id, imp.id)
        if refs is not None:
            imp.reference_map = refs
            report = dict(imp.report or {})
            report["references_detected"] = True
            imp.report = report
            session.add(imp)
            session.commit()

    if body.skip:
        import_service.set_stage_status(imp.id, "references", "skipped")
        return {"message": tr("Reference import skipped.")}

    if not body.keys:
        raise HTTPException(400, tr("No references selected."))

    refmap = imp.reference_map or {}
    for k in body.keys:
        if k not in refmap:
            raise HTTPException(400, tr("Unknown reference: {key}", key=k))

    keys = list(dict.fromkeys(body.keys))  # dedupe, keep order
    # Persist selection → resume without parameters reads it from the report.
    # Clean up old error warnings from previous (failed) runs.
    report = dict(imp.report or {})
    report["warnings"] = [w for w in (report.get("warnings") or [])
                          if not import_service.report_entry_is(w, import_service.REFERENCE_NOT_IMPORTED)]
    imp.report = {**report, "references_options": {"keys": keys}}
    imp.updated_at = datetime.now()
    session.add(imp)
    session.commit()

    import_service.set_stage_status(imp.id, "references", "running")
    import_service.spawn_job(import_service.run_references_job(course_id, imp.id, keys))
    return {"message": tr("Importing {n} references.", n=len(keys))}


# ─── Stage 3b: LLM reference extraction ───────────────────────────

@router.post("/courses/{course_id}/import/ref_extract")
async def start_ref_extract(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Start LLM reference extraction from text and bib files (with dedupe)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "ref_extract") in ("running", "paused"):
        raise HTTPException(409, tr("The reference extraction is already running."))

    import_service.set_stage_status(imp.id, "ref_extract", "running")
    import_service.spawn_job(import_service.run_ref_extract_job(course_id, imp.id))
    return {"message": tr("LLM reference extraction started.")}


# ─── Stage 4: chapter plan ────────────────────────────────────────

@router.post("/courses/{course_id}/import/plan")
async def start_planner(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Start agentic planner → proposal for chapter headings."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "plan") in ("running", "paused"):
        raise HTTPException(409, tr("The planner is already running."))
    if not any(m.get("read_path") for m in (imp.manifest or [])):
        raise HTTPException(
            400, tr("No text files in the import – no chapter plan can be created.")
        )

    import_service.set_stage_status(imp.id, "plan", "running")
    import_service.spawn_job(import_service.run_planner_job(course_id, imp.id))
    return {"message": tr("Planner started.")}


@router.post("/courses/{course_id}/import/slides_plan")
async def start_slides_planner(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Start agentic slide planner → proposal for the slide deck structure."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "slides_plan") in ("running", "paused"):
        raise HTTPException(409, tr("The slides planner is already running."))
    if not any(m.get("read_path") for m in (imp.manifest or [])):
        raise HTTPException(
            400, tr("No text files in the import – no slides plan can be created.")
        )

    import_service.set_stage_status(imp.id, "slides_plan", "running")
    import_service.spawn_job(import_service.run_slides_planner_job(course_id, imp.id))
    return {"message": tr("Slides planner started.")}


@router.put("/courses/{course_id}/import/plan")
async def save_plan(
    body: PlanSaveBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Save script and/or slide plan manually (rename/order/activate).

    Existing links (section_id/material_id) and statuses are taken
    per index from the client-side plan (own UI → 1:1 mapping).
    """
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if body.chapters is None and body.decks is None and body.tasks is None:
        raise HTTPException(400, tr("Nothing to save (specify chapters, decks and/or tasks)."))
    if _status(imp, "plan") in ("running", "paused"):
        raise HTTPException(409, tr("The plan cannot be changed while the planner is running."))

    messages: list[str] = []
    if body.chapters is not None:
        normalized = import_service.normalize_plan(body.chapters)
        for i, ch in enumerate(normalized):
            if i < len(body.chapters) and isinstance(body.chapters[i], dict):
                raw = body.chapters[i]
                if isinstance(raw.get("section_id"), int):
                    ch["section_id"] = raw["section_id"]
                if isinstance(raw.get("material_id"), int):
                    ch["material_id"] = raw["material_id"]
                for key in ("script_status", "slides_status"):
                    if raw.get(key) in ("pending", "done", "error"):
                        ch[key] = raw[key]
                for key in ("script_error", "slides_error"):
                    if isinstance(raw.get(key), str):
                        ch[key] = raw[key][:500]
        imp.chapter_plan = normalized
        if normalized and _status(imp, "plan") in ("pending", "error"):
            imp.plan_status = "done"  # manually created plan counts as done
        messages.append(tr("Plan saved ({n} chapters).", n=len(normalized)))
    if body.decks is not None:
        decks = import_service.normalize_slides_plan(body.decks)
        for i, d in enumerate(decks):
            if i < len(body.decks) and isinstance(body.decks[i], dict):
                raw = body.decks[i]
                if isinstance(raw.get("material_id"), int):
                    d["material_id"] = raw["material_id"]
                if raw.get("slides_status") in ("pending", "done", "error"):
                    d["slides_status"] = raw["slides_status"]
                if isinstance(raw.get("slides_error"), str):
                    d["slides_error"] = raw["slides_error"][:500]
        imp.slides_plan = decks
        messages.append(tr("Slides plan: {n} decks.", n=len(decks)))
    if body.tasks is not None:
        tasks = import_service.normalize_tasks_plan(body.tasks)
        for i, t in enumerate(tasks):
            if i < len(body.tasks) and isinstance(body.tasks[i], dict):
                raw = body.tasks[i]
                if isinstance(raw.get("task_id"), int):
                    t["task_id"] = raw["task_id"]
                if raw.get("tasks_status") in ("pending", "done", "error"):
                    t["tasks_status"] = raw["tasks_status"]
                if isinstance(raw.get("tasks_error"), str):
                    t["tasks_error"] = raw["tasks_error"][:500]
        imp.tasks_plan = tasks
        if tasks and _status(imp, "tasks_plan") in ("pending", "error"):
            imp.tasks_plan_status = "done"  # manually created plan counts as done
        messages.append(tr("Task plan: {n} tasks.", n=len(tasks)))
    imp.updated_at = datetime.now()
    session.add(imp)
    session.commit()
    return {"message": " ".join(messages)}


# ─── Stage 4: script ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/script")
async def start_script(
    body: Optional[ScriptStartBody] = None,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Convert active chapters verbatim into script sections (or skip)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "script") in ("running", "paused"):
        raise HTTPException(409, tr("The lecture notes generation is already running."))

    if body and body.skip:
        import_service.set_stage_status(imp.id, "script", "skipped")
        return {"message": tr("Lecture notes generation skipped.")}

    if not any(c.get("enabled") for c in (imp.chapter_plan or [])):
        raise HTTPException(400, tr("No active chapter in the plan – please activate one in the plan."))

    import_service.set_stage_status(imp.id, "script", "running")
    import_service.spawn_job(import_service.run_script_job(course_id, imp.id))
    return {"message": tr("Lecture notes generation started.")}


# ─── Stage 5: slides ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/slides")
async def start_slides(
    body: SlidesStartBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Generate slide decks for active chapters (or skip the stage)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "slides") in ("running", "paused"):
        raise HTTPException(409, tr("The slides generation is already running."))

    if body.skip:
        import_service.set_stage_status(imp.id, "slides", "skipped")
        return {"message": tr("Slides generation skipped.")}

    if not any(d.get("enabled") for d in import_service.get_slides_plan(imp)):
        raise HTTPException(400, tr("No active deck in the slides plan – please activate one in the slides plan."))

    imp.report = {**(imp.report or {}), "slides_options": {"delete_original": body.delete_original}}
    imp.updated_at = datetime.now()
    session.add(imp)
    session.commit()

    import_service.set_stage_status(imp.id, "slides", "running")
    import_service.spawn_job(import_service.run_slides_job(course_id, imp.id))
    return {"message": tr("Slides generation started.")}


# ─── Stage 6: exercise tasks ────────────────────────────────────────

@router.post("/courses/{course_id}/import/tasks_plan")
async def start_tasks_planner(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Start agentic task planner → proposals for exercise tasks."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "tasks_plan") in ("running", "paused"):
        raise HTTPException(409, tr("The task planner is already running."))
    if not any(m.get("read_path") for m in (imp.manifest or [])):
        raise HTTPException(
            400, tr("No text files in the import – no task suggestions can be created.")
        )

    import_service.set_stage_status(imp.id, "tasks_plan", "running")
    import_service.spawn_job(import_service.run_tasks_planner_job(course_id, imp.id))
    return {"message": tr("Task planner started.")}


@router.post("/courses/{course_id}/import/tasks")
async def start_tasks(
    body: Optional[ScriptStartBody] = None,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Import active exercise tasks verbatim (1 LLM call per task — initially invisible)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "tasks") in ("running", "paused"):
        raise HTTPException(409, tr("The task import is already running."))

    if body and body.skip:
        import_service.set_stage_status(imp.id, "tasks", "skipped")
        return {"message": tr("Task import skipped.")}

    if not any(t.get("enabled") for t in (imp.tasks_plan or [])):
        raise HTTPException(400, tr("No active task in the plan – please activate one in the task plan."))

    import_service.set_stage_status(imp.id, "tasks", "running")
    import_service.spawn_job(import_service.run_tasks_job(course_id, imp.id))
    return {"message": tr("Task import started.")}


# ─── Pause / Resume / Cancel ────────────────────────────────────────

def _control_stage(imp: CourseImport, stage: str) -> str:
    """Validate stage and return it as key (status is queried by the caller)."""
    if stage not in import_service.IMPORT_STAGES:
        raise HTTPException(400, tr("Unknown stage: {stage}", stage=stage))
    return stage


@router.post("/courses/{course_id}/import/pause")
async def pause_stage(
    body: StageControlBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Pause active stage (job stops at the next gate)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)
    stage = _control_stage(imp, body.stage)
    if _status(imp, stage) != "running":
        raise HTTPException(400, tr("Stage is not running – cannot be paused."))

    import_service.set_stage_status(imp.id, stage, "paused")
    return {"message": tr("Stage {stage} paused.", stage=stage)}


@router.post("/courses/{course_id}/import/resume")
async def resume_stage(
    body: StageControlBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Resume paused/interrupted stage (job is restarted statelessly)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)
    stage = _control_stage(imp, body.stage)
    if _status(imp, stage) not in ("paused", "interrupted"):
        raise HTTPException(400, tr("Stage is not paused – cannot be resumed."))

    import_service.set_stage_status(imp.id, stage, "running")
    import_service.spawn_job(_STAGE_JOBS[stage](course_id, imp.id))
    return {"message": tr("Stage {stage} is being resumed.", stage=stage)}


@router.post("/courses/{course_id}/import/cancel")
async def cancel_stage(
    body: StageControlBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Cancel active/throttled stage (already finished units are retained)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)
    stage = _control_stage(imp, body.stage)
    if _status(imp, stage) not in ("running", "paused"):
        raise HTTPException(400, tr("Stage is not running – cannot be cancelled."))

    import_service.set_stage_status(imp.id, stage, "cancelled")
    return {"message": tr("Stage {stage} cancelled.", stage=stage)}


# ─── Preview + delete ────────────────────────────────────────────

@router.get("/courses/{course_id}/import/preview")
async def preview_file(
    path: str = Query(...),
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Preview of a media file from staging (images + PDF, strictly validated)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    p = import_service.resolve_preview_path(course_id, imp.id, path)
    if p is None or not p.is_file():
        raise HTTPException(404, tr("File not found."))

    ext = p.suffix.lower()
    if ext == ".pdf":
        return FileResponse(p, media_type="application/pdf")
    if ext == ".svg":
        # deliver sanitized — raw SVG in a tab could execute scripts
        sanitized = import_service.sanitize_svg(p.read_bytes())
        if "error" in sanitized:
            raise HTTPException(415, tr("SVG preview not possible: {error}", error=sanitized["error"]))
        return Response(content=sanitized["data"], media_type="image/svg+xml")
    if ext == ".md":
        # M3: transcribed PDF sidecar as readable text (quality check)
        return Response(content=p.read_text(encoding="utf-8", errors="replace"),
                        media_type="text/plain; charset=utf-8")
    media_type = import_service.IMAGE_MIME.get(ext, "application/octet-stream")
    return FileResponse(p, media_type=media_type)


# ─── Staging files ────────────────────────────────────────────

@router.delete("/courses/{course_id}/import/files")
async def delete_staged_files(
    body: FilesDeleteBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Remove staged files (staging + manifest + digests + maps)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    active = [
        s for s in import_service.IMPORT_STAGES
        if _status(imp, s) in ("running", "paused")
    ]
    if active:
        raise HTTPException(
            409, tr("A job is currently running – please pause or cancel it first.")
        )
    if not body.paths:
        raise HTTPException(400, tr("No paths specified."))

    n = await asyncio.to_thread(
        import_service.remove_staged_files,
        course_id, imp.id, list(dict.fromkeys(body.paths)),
    )
    return {"message": tr("{n} file(s) removed.", n=n), "removed": n}


@router.delete("/courses/{course_id}/import")
async def delete_import(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Delete import row + staging directory (only if no stage is active)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    active = [
        s for s in import_service.IMPORT_STAGES
        if _status(imp, s) in ("running", "paused")
    ]
    if active:
        raise HTTPException(
            409, tr("A job is currently running – please pause or cancel it first.")
        )

    import_service.delete_import(course_id, imp.id)
    return {"message": tr("Import deleted.")}
