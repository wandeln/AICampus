"""
Kurs-Material-Import (Zip) für PROFs und Admins.

Mehrstufiger LLM-Wizard: (1) Dateianalyse/Staging (mehrfache Zips mergbar),
(2) Medien-Import, (3) Quellen-Import, (3b) LLM-Quellen-Extraktion, (4) Skript-
Kapitel-Planner, (4b) Folien-Planner, (5) Skript-Generierung, (6) Slide-Decks.
Die eigentliche Job-Ausführung liegt in services/import_service.py (stateless
Runner mit Pause/Resume/Cancel).

Diese Module stellt nur die REST-Endpunkte bereit:
  POST   /api/courses/{course_id}/import                     (Zip-Upload, 202; erneut = Merge)
  POST   /api/courses/{course_id}/import/files                (Einzeldatei-Upload, 202; erneut = Merge)
  GET    /api/courses/{course_id}/import                      (State/Polling)
  POST   /api/courses/{course_id}/import/media                (auswählen/skip)
  POST   /api/courses/{course_id}/import/media/triage         (M3b: Titel/Beschreibung/Empfehlung editieren)
  POST   /api/courses/{course_id}/import/media/triage/reset   (M3b: Triage zurücksetzen + neu ausführen)
  POST   /api/courses/{course_id}/import/references           (auswählen/skip)
  POST   /api/courses/{course_id}/import/ref_extract          (LLM-Quellen-Extraktion)
  POST   /api/courses/{course_id}/import/plan                 (Skript-Planner starten)
  POST   /api/courses/{course_id}/import/slides_plan          (Folien-Planner starten)
  PUT    /api/courses/{course_id}/import/plan                 (Pläne manuell speichern)
  POST   /api/courses/{course_id}/import/script               (generieren/skip)
  POST   /api/courses/{course_id}/import/slides               (generieren/skip)
  POST   /api/courses/{course_id}/import/pause|resume|cancel  ({stage})
  GET    /api/courses/{course_id}/import/preview?path=        (Bild/PDF-Vorschau)
  DELETE /api/courses/{course_id}/import/files                (gestagte Dateien entfernen)
  DELETE /api/courses/{course_id}/import                      (Import + Staging löschen)

Upload-Formate:
  Zip-Upload:  RAW Body (rohe Zip-Bytes, kein FormData/multipart!),
               Dateiname via Header X-File-Name.
  Datei-Upload: Multipart-Formular mit mehreren Teilen „files“ (PDF, TeX,
               Markdown, Office, Bilder, BibTeX — see IMPORT_LOOSE_FILE_EXTS).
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


# ─── Request-Modelle ──────────────────────────────────────────────

class MediaStartBody(BaseModel):
    paths: Optional[list[str]] = None
    skip: bool = False


class MediaTriageBody(BaseModel):
    """M3b: Triage-Felder eines Mediums (alle Pfade mit gleichem Content-Hash).

    Runde 3: kein separates Content-Feld mehr — bei „ignore“ mit
    übernehmbarem Inhalt steckt der komplette Bildinhalt in der Beschreibung.
    """
    path: str
    title: Optional[str] = None
    description: Optional[str] = None
    recommendation: Optional[str] = None  # import|applet|ignore


class ReferencesStartBody(BaseModel):
    keys: Optional[list[str]] = None
    skip: bool = False


class PlanSaveBody(BaseModel):
    chapters: Optional[list[Any]] = None  # Skript-Plan
    decks: Optional[list[Any]] = None  # Folien-Plan
    tasks: Optional[list[Any]] = None  # Aufgaben-Plan


class ScriptStartBody(BaseModel):
    skip: bool = False


class SlidesStartBody(BaseModel):
    delete_original: bool = False
    skip: bool = False


class StageControlBody(BaseModel):
    stage: str


class FilesDeleteBody(BaseModel):
    paths: list[str]


# ─── Helfer ───────────────────────────────────────────────────────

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


# Job-Functionen pro Stufe (für Resume: stateless Neustart mit (course_id, import_id))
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
    """Zip-Upload (RAW-Body) → Staging; startet die Datei-Analyse (filemap).

    Bei bestehendem Import wird die neue Zip in dieselbe Staging gemerged
    (mehrere Zips pro Import); die filemap läuft dann idempotent neu.
    """
    user, course_id, _ = auth
    zip_name = Path(request.headers.get("x-file-name") or "upload.zip").name[:300]
    existing = _get_import(session, course_id)

    # Größen-/Platz-Checks vor dem Streamen (wenn Content-Length bekannt)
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
        job_id = uuid.uuid4().hex  # 32 Hex-Zeichen
        staging = import_service.staging_dir(course_id, job_id)
        staging.mkdir(parents=True, exist_ok=True)
        zip_path = staging / "upload_1.zip"

    # Streamen (1-MB-Blöcke liefert Starlette), Größe beim Schreiben überwachen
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
        # Bei Merge nur die neue Zip löschen — die bestehende Staging bleibt erhalten!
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
        # Alte Extraktions-Fehler aus misslungenen Läufen bereinigen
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
    """Einzeldatei-Upload (Multipart, mehrere Teile „files“) → dieselbe
    Staging wie der Zip-Upload; startet die Datei-Analyse (filemap).

    Nur Dateitypen, die das Import-System verarbeitet (PDF, TeX, Markdown,
    Office, Bilder, BibTeX) — Zips laufen über den RAW-Body-Endpunkt.
    Bei bestehendem Import wird gemerged; die filemap läuft idempotent neu.
    """
    user, course_id, _ = auth
    if not files or not any((f.filename or "").strip() for f in files):
        raise HTTPException(400, tr("No file selected."))
    existing = _get_import(session, course_id)

    # Größen-/Platz-Checks vor dem Speichern (Content-Length = ganzer Multipart-Body)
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
        job_id = uuid.uuid4().hex  # 32 Hex-Zeichen
        staging = import_service.staging_dir(course_id, job_id)
        is_merge = False

    try:
        _added, warnings = await asyncio.to_thread(
            import_service.store_loose_files,
            staging,
            [(f.filename or "", f.file) for f in files],
        )
    except ValueError as exc:
        # Bei neuem Import die (leere bzw. teilweise) Staging aufräumen;
        # bei Merge bleibt das Staging erhalten (wie beim Zip-Upload).
        if not is_merge:
            shutil.rmtree(staging, ignore_errors=True)
        raise HTTPException(400, str(exc))
    except OSError as exc:
        logger.error("Import-Datei-Upload fehlgeschlagen: %s", exc)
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
        # Alte Extraktions-Fehler aus misslungenen Läufen bereinigen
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
    """Aktueller Import-State für die UI (Polling)."""
    _, course_id, _ = auth
    imp = _get_import(session, course_id)
    if imp and imp.filemap_status == "done" and not (imp.report or {}).get("references_detected"):
        # Lazy Quellen-Detektion (einmalig nach Filemap-Ende; greift auch für
        # ältere Imports, deren Manifest noch keine .bib-Typen kannte).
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


# ─── Stufe 2: Medien ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/media")
async def start_media(
    body: MediaStartBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Ausgewählte Medien in den Kurs importieren (oder Stufe überspringen)."""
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
        # Extension-Fallback: altes Manifest kennt svg/eps noch nicht als Typ
        if not m or (m.get("type") not in ("image", "figure_pdf", "svg", "eps", "scan_figure")
                     and not p.lower().endswith((".svg", ".eps"))):
            raise HTTPException(400, tr("Invalid media path: {path}", path=p))

    paths = list(dict.fromkeys(body.paths))  # dedup, Reihenfolge erhalten
    # Auswahl persistieren → Resume ohne Parameter liest sie aus report.
    # Alte Fehler-Warnings aus vorherigen (misslungenen) Läufe bereinigen.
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
    """M3b: Titel/Beschreibung/Empfehlung eines Mediums editieren.

    Alle Manifest-Einträge mit dem gleichen Content-Hash (Hash-Gruppe) werden
    aktualisiert; die Triage-States liegen in file_map[doc]["images"] (die
    überleben damit filemap-Neuläufe)."""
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

    # Hash-Gruppe: alle Einträge mit gleichem Content-Hash (sonst nur der Pfad)
    h = str(me.get("hash") or "")
    group = [m["path"] for m in (imp.manifest or [])
             if m.get("path") == body.path or (h and m.get("hash") == h)]

    patch: dict[str, Any] = {}
    if body.title is not None:
        patch["title"] = body.title.strip()[:200]
    if body.description is not None:
        # Runde 3: bei „ignore“ mit Inhalt enthält die Beschreibung den
        # kompletten Bildinhalt → großzügiger Cap.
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
    """M3b: LLM-Triage für alle noch nicht importierten Medien zurücksetzen
    und die idempotente filemap-Stage neu ausführen (Neu-Triage mit dem
    aktuellen Prompt)."""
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

    # NICHT imp hier committen: reset_media_triage läuft in eigener Session —
    # ein Commit der in-session (stale) Instanz würde den Reset überschreiben.
    n = import_service.reset_media_triage(imp.id)
    import_service.set_stage_status(imp.id, "filemap", "running")
    import_service.spawn_job(import_service.run_filemap_job(course_id, imp.id))
    return {"reset": n,
            "message": tr("Triage reset ({n} media items) — the LLM triage runs again.", n=n)}


# ─── Stufe 3: Quellen ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/references")
async def start_references(
    body: ReferencesStartBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Ausgewählte Quellen in die Kurs-Quellenbibliothek importieren (oder Stufe überspringen)."""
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

    keys = list(dict.fromkeys(body.keys))  # dedup, Reihenfolge erhalten
    # Auswahl persistieren → Resume ohne Parameter liest sie aus report.
    # Alte Fehler-Warnings aus vorherigen (misslungenen) Läufen bereinigen.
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


# ─── Stufe 3b: LLM-Quellen-Extraktion ───────────────────────────

@router.post("/courses/{course_id}/import/ref_extract")
async def start_ref_extract(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """LLM-Quellen-Extraktion aus Text- und Bib-Dateien starten (mit Dedup)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    if imp.filemap_status != "done":
        raise HTTPException(400, tr("The file analysis must be completed first."))
    if _status(imp, "ref_extract") in ("running", "paused"):
        raise HTTPException(409, tr("The reference extraction is already running."))

    import_service.set_stage_status(imp.id, "ref_extract", "running")
    import_service.spawn_job(import_service.run_ref_extract_job(course_id, imp.id))
    return {"message": tr("LLM reference extraction started.")}


# ─── Stufe 4: Kapitel-Plan ────────────────────────────────────────

@router.post("/courses/{course_id}/import/plan")
async def start_planner(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Agentic Planner starten → Vorschlag für Kapitel-Überschriften."""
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
    """Agentic Folien-Planner starten → Vorschlag für die Slide-Deck-Struktur."""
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
    """Skript- und/oder Folien-Plan manuell speichern (Umbenennen/Reihenfolge/aktivieren).

    Bestehende Verknüpfungen (section_id/material_id) und Statuse werden
    pro Index aus dem client-seitigen Plan übernommen (eigene UI → 1:1-Mapping).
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
            imp.plan_status = "done"  # manuell erstellter Plan zählt als fertig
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
            imp.tasks_plan_status = "done"  # manuell erstellter Plan zählt als fertig
        messages.append(tr("Task plan: {n} tasks.", n=len(tasks)))
    imp.updated_at = datetime.now()
    session.add(imp)
    session.commit()
    return {"message": " ".join(messages)}


# ─── Stufe 4: Skript ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/script")
async def start_script(
    body: Optional[ScriptStartBody] = None,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Aktive Kapitel wortgetreu in Skript-Sektionen konvertieren (oder überspringen)."""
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


# ─── Stufe 5: Folien ──────────────────────────────────────────────

@router.post("/courses/{course_id}/import/slides")
async def start_slides(
    body: SlidesStartBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Slide-Decks für aktive Kapitel generieren (oder Stufe überspringen)."""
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


# ─── Stufe 6: Übungsaufgaben ────────────────────────────────────────

@router.post("/courses/{course_id}/import/tasks_plan")
async def start_tasks_planner(
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Agentic Aufgaben-Planner starten → Vorschläge für Übungsaufgaben."""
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
    """Aktive Übungsaufgaben wortgetreu importieren (1 LLM-Call je Aufgabe — zunächst unsichtbar)."""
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
    """Stufe validieren und als Key zurückgeben (Status wird vom Caller abgefragt)."""
    if stage not in import_service.IMPORT_STAGES:
        raise HTTPException(400, tr("Unknown stage: {stage}", stage=stage))
    return stage


@router.post("/courses/{course_id}/import/pause")
async def pause_stage(
    body: StageControlBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Aktive Stufe pausieren (Job stoppt am nächsten Gate)."""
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
    """Gepauste/interruptete Stufe fortsetzen (Job wird stateless neu gestartet)."""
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
    """Aktive/gedrosselte Stufe abbrechen (bereits fertige Units bleiben erhalten)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)
    stage = _control_stage(imp, body.stage)
    if _status(imp, stage) not in ("running", "paused"):
        raise HTTPException(400, tr("Stage is not running – cannot be cancelled."))

    import_service.set_stage_status(imp.id, stage, "cancelled")
    return {"message": tr("Stage {stage} cancelled.", stage=stage)}


# ─── Preview + Löschen ────────────────────────────────────────────

@router.get("/courses/{course_id}/import/preview")
async def preview_file(
    path: str = Query(...),
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Vorschau einer Medien-Datei aus dem Staging (Bilder + PDF, strikt validiert)."""
    _, course_id, _ = auth
    imp = _require_import(session, course_id)

    p = import_service.resolve_preview_path(course_id, imp.id, path)
    if p is None or not p.is_file():
        raise HTTPException(404, tr("File not found."))

    ext = p.suffix.lower()
    if ext == ".pdf":
        return FileResponse(p, media_type="application/pdf")
    if ext == ".svg":
        # sanitized ausliefern — rohes SVG im Tab könnte Skripte ausführen
        sanitized = import_service.sanitize_svg(p.read_bytes())
        if "error" in sanitized:
            raise HTTPException(415, tr("SVG preview not possible: {error}", error=sanitized["error"]))
        return Response(content=sanitized["data"], media_type="image/svg+xml")
    if ext == ".md":
        # M3: transkribiertes PDF-Sidecar als lesbarer Text (Qualitätsprüfung)
        return Response(content=p.read_text(encoding="utf-8", errors="replace"),
                        media_type="text/plain; charset=utf-8")
    media_type = import_service.IMAGE_MIME.get(ext, "application/octet-stream")
    return FileResponse(p, media_type=media_type)


# ─── Staging-Dateien ────────────────────────────────────────────

@router.delete("/courses/{course_id}/import/files")
async def delete_staged_files(
    body: FilesDeleteBody,
    session: Session = Depends(get_session),
    auth: tuple = Depends(require_prof_or_admin()),
):
    """Gestagte Dateien entfernen (Staging + Manifest + Digests + Maps)."""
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
    """Import-Zeile + Staging-Verzeichnis löschen (nur wenn keine Stufe aktiv)."""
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
