"""
Content Versions: generische Versions-History für bearbeitbare Elemente.

Ein `ContentVersion` ist ein Snapshot ({title, content, summary, …}) eines
Elements. Über (entity_type, entity_id) ist die History elementtyp-agnostisch —
so können Skript-Kapitel, Slide-Decks, Applets und Aufgaben dieselbe
Logik + dieselben API-Endpoints wiederverwenden (Quellen: nur MCP-Edits).

Wiederverwendung über "Adapter": Jeder Elementtyp registriert drei Funktionen
(load / course_id_of / apply). `apply` setzt den Snapshot auf das Element
(Speichern inkl. Validierung + Seiteneffekten wie sync_media_usages). Damit
sind die Versions-Endpoints zugleich der Autosave-Pfad: ein einziger Request
speichert das Element UND legt/aktualisiert die aktuelle Version.

Semantik:
- create_version  → Element wird mit dem Snapshot gespeichert + neue Version
- update_version  → Element wird mit dem Snapshot gespeichert + Version geupdatet
- snapshot_current → Version des AKTUELLEN Zustands ohne Element-Änderung:
  „Erstellt“ bei Element-Anlage (mark_created), „MCP Edit“ nach MCP-Edits
- restore_version → Snapshot eines alten Eintrags wird auf das Element
  angewendet (gespeichert) und als neue (aktuelle) Version hinterlegt,
  sodass immer die neueste Version = aktueller Zustand ist.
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


# ─── Berechtigung ─────────────────────────────────────────────────
def _require_course_tutor(user: User, session: Session, course_id: int) -> None:
    """PROF/TUTOR-Check (Admin darf immer) für das Element-Kurs."""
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
    """PROF-Check (Admin darf immer) — Kurs-Einstellungen."""
    if user.role == GlobalUserRole.ADMIN:
        return
    m = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not m or m.role_in_course != CourseRole.PROF:
        raise HTTPException(403, tr("Only lecturers may edit the course settings."))


# ─── Entity-Adapter ───────────────────────────────────────────────
@dataclass
class _Adapter:
    type: str
    load: Callable[[Session, int], Optional[object]]       # Element oder None
    course_id_of: Callable[[object], int]                   # Kurs des Elements
    apply: Callable[[Session, object, dict], None]          # Snapshot → Element
    prof_only: bool = False                                 # nur PROF/Admin (statt Tutor)
    baseline: str = ""                                       # Name der Ausgangs-Version vor der ersten Änderung (leer = keine)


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
    # Feld „media“ (früher „html“ — alte Dev-Snapshots ohne Migration); das
    # Format leitet replace_applet aus der Datei-Extension ab.
    content = snapshot.get("media") or snapshot.get("html") or ""
    if not content.strip():
        raise HTTPException(400, tr("The applet code must not be empty."))
    fmt = media_service.applet_format_of(entity.file_path)
    try:
        media_service.validate_applet_content(content, fmt)
    except HTTPException:
        # Rollback über einen Formatwechsel: der Content gehört ins andere
        # Format → Datei erst umbenennen (Referenzen reparieren), dann schreiben.
        other = "svg" if fmt == "html" else "html"
        media_service.validate_applet_content(content, other)  # wirft bei echtem Fehler
        media_service.switch_applet_format(session, entity.course_id, entity, other)
    # Gleicher Dateipfad → Markdown-Referenzen bleiben gültig.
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


# Bild-Medien (Raster, media_type="image"): der Snapshot trägt das Bild als
# Data-URL (Feld „image“). Wie bei Applets gilt: gleicher Dateipfad →
# Markdown-Referenzen bleiben gültig. Hinweis: der Data-URL landet in der DB
# (ContentVersion.snapshot) — pro Version ≈ Bildgröße (KISS; bei Bedarf später
# auf Datei-Snapshots umstellen).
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
    # 1) Bilddatei: jede Version trägt eine eigene Datei-Kopie (image_file, s.
    #    _capture_image_file) → deren Bytes auf den aktuellen Pfad zurückschreiben
    #    (gleicher Pfad → Markdown-Referenzen bleiben gültig). Ohne image_file
    #    (reine Titel-Änderung / Auto-Save) bleibt die aktuelle Datei stehen.
    image_file = (snapshot.get("image_file") or "").strip()
    if image_file:
        src = (media_service.MEDIA_DIR / image_file).resolve()
        if src.is_relative_to(media_service.MEDIA_DIR.resolve()) and src.is_file():
            rel_path, mime, size = media_service.replace_file(entity.file_path, src.name, src.read_bytes())
            entity.file_path = rel_path
            entity.mime_type = mime
            entity.file_size = size
        else:
            logger.warning("Bild-Restore: Version-Kopie fehlt (%s) — aktuelle Datei bleibt.", image_file)
    # 2) Sonderfall: Data-URL im Snapshot (z. B. künftige Bild-Editierung).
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
    """Sichert die aktuelle Bilddatei pro Version (Kopie auf Disk) → Restore
    kann das Bild des jeweiligen Zeitpunkts wiederherstellen. Bytes bleiben auf
    Disk (nicht im JSONB) → Snapshot bleibt klein. Dedup per SHA-256: nur bei
    geänderter Datei eine neue Kopie, sonst wird die Kopie der Vorversion
    referenziert (reine Titel-Auto-Saves duplizieren nichts). Best-effort:
    Fehler dürfen den Auto-Save nicht blockieren."""
    try:
        path = media_service.MEDIA_DIR / entity.file_path
        if not path.is_file():
            logger.warning("Bild-Version %s: Datei fehlt (%s).", v.id, entity.file_path)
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
            image_file = prev_snap["image_file"]  # Datei unverändert → Kopie übernehmen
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
        logger.warning("Bild-Version %s: Datei-Sicherung fehlgeschlagen: %s", v.id, e)


def _task_load(session: Session, entity_id: int):
    return session.get(Task, entity_id)


def _task_apply(session: Session, entity: Task, snapshot: dict) -> None:
    """Versions-Snapshot auf die Aufgabe anwenden (gleiche Validierung wie
    create/update_task). Der Agent-Sync wird dabei automatisch mit
    angestoßen — aber nur, wenn die Aufgabe lauffähig ist
    (Image-Spec + Engine-Pool gesetzt)."""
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
    # Multiple-Choice: mc_data validieren (gleiche Regeln wie
    # create/update_task). Bei Fragen überschreibt die Punkte-Summe der
    # Fragen die eingegebenen Max.-Punkte; bei anderen Typen wird
    # mc_data entsorgt.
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
        entity.workspace_image = check_image_spec(
            session, entity.course_id, snapshot.get("workspace_image"))
    # Upload: Dateinamen anwenden — NUR wenn explizit im Snapshot
    # (Versions-Restore; die UI-Payloads verwalten die Dateien über eigene
    # Endpoints und liefern die Keys nicht). Stale-Dateien (nicht mehr
    # referenziert) werden von der Platte entfernt.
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
        # Typ-Wechsel weg von Upload: Dateien + Felder entsorgen
        upload_service.remove_task_file(entity.id, entity.upload_template)
        upload_service.remove_task_file(entity.id, entity.upload_solution_file)
        entity.upload_template = None
        entity.upload_solution_file = None
    # Applet: Medium (+ #Parameter) prüfen; andere Typen haben keins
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
        # Selbstheilung: Stub-Skripte direkt anlegen, wenn der Datei-Baum
        # leer ist (z. B. per Typ-Wechsel gerade erst Workspace geworden) —
        # unabhängig vom lauffähigen Zustand (Image/Engine), damit der Tutor
        # die Skripte sofort sieht.
        try:
            workspace_service.ensure_system_stubs(session, entity)
        except Exception as e:  # noqa: BLE001 — Stubs dürfen den Save nicht blockieren
            logger.warning("System-Stubs (task %s): %s", entity.id, e)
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


# ─── Hilfsfunktionen ──────────────────────────────────────────────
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
    """Element laden + Tutor-Berechtigung prüfen. → (adapter, entity)."""
    adapter = _get_adapter(entity_type)
    entity = adapter.load(session, entity_id)
    if entity is None:
        raise HTTPException(404, tr("Element not found."))
    if adapter.prof_only:
        _require_course_prof(user, session, adapter.course_id_of(entity))
    else:
        _require_course_tutor(user, session, adapter.course_id_of(entity))
    return adapter, entity


def _get_version_checked(session: Session, user: User, version_id: int):
    """Version laden + über das Element die Tutor-Berechtigung prüfen.
    → (version, adapter, entity)."""
    v = session.get(ContentVersion, version_id)
    if not v:
        raise HTTPException(404, tr("Version not found."))
    adapter, entity = _load_entity_checked(session, user, v.entity_type, v.entity_id)
    return v, adapter, entity


def _current_snapshot(entity_type: str, entity) -> dict:
    """Snapshot des aktuellen Element-Zustands (gleiche Felder wie die
    jeweiligen apply-Adapter)."""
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
        # Bild-Bytes bewusst NICHT im Snapshot (→ klein/schnell, kein 5-MB
        # JSONB pro Version): Versions-History für Bilder = Titel/Beschreibung;
        # die Datei liegt separat auf Disk (s. _image_apply).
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
            # Workspace-Konfig mitsichern: _task_apply setzt engines/image
            # beim Restore bedingungslos aus dem Snapshot.
            "workspace_timeout": entity.workspace_timeout,
            "workspace_cpu": entity.workspace_cpu,
            "workspace_memory": entity.workspace_memory,
            "workspace_disk_quota": entity.workspace_disk_quota,
            "workspace_internet": entity.workspace_internet,
            "workspace_main_file": entity.workspace_main_file or "",
            "workspace_engines": entity.workspace_engines,
            "workspace_image": entity.workspace_image,
            # Upload: Dateinamen (die Dateien selbst landen im
            # File-Snapshot via _capture_task_files).
            "upload_template": entity.upload_template or "",
            "upload_solution_file": entity.upload_solution_file or "",
            "applet_src": entity.applet_src or "",
        }
    raise HTTPException(400, tr("State snapshots are not supported for this element type."))


def _push_live_update(session: Session, entity_type: str, entity) -> None:
    """SSE-Live-Update: Version aus dem aktuellen Zustand angelegt/gespeichert
    → alle offenen Kurs-Seiten (MCP, Browser-Editor, LLM — gleicher Pfad)
    refetchen. Defensiv: push_content_updated ist selbst try/except umhüllt."""
    # Kurs-Einstellungen: der Kurs selbst ist das Element (kein course_id-Feld)
    course_id = entity.id if entity_type == "course" else getattr(entity, "course_id", None)
    if course_id is None:
        return
    # Seiten, die das Element einbetten (Applet/Bild/@task:/@cite), updaten
    # zentral in push_content_updated mit.
    notifications.push_content_updated(session, int(course_id), entity_type, int(entity.id))


def snapshot_current(
    session: Session,
    user: User,
    entity_type: str,
    entity_id: int,
    name: str = "",
    skip_if_same_as_latest: bool = False,
) -> Optional[dict]:
    """Version aus dem AKTUELLEN Element-Zustand anlegen (Element bleibt
    unverändert) — z. B. „MCP Edit“ nach einem MCP-Edit oder „Erstellt“
    bei der Element-Anlage. Rollback: restore_version().

    `skip_if_same_as_latest`: Wenn der Zustand exakt der letzten Version
    entspricht (z. B. MCP-Edit ohne tatsächliche Änderung), wird keine
    Version angelegt → None."""
    _adapter, entity = _load_entity_checked(session, user, entity_type, entity_id)
    snapshot = _current_snapshot(entity_type, entity)
    if skip_if_same_as_latest:
        latest = session.exec(
            select(ContentVersion)
            .where(ContentVersion.entity_type == entity_type)
            .where(ContentVersion.entity_id == entity_id)
            .order_by(ContentVersion.updated_at.desc(), ContentVersion.id.desc())  # type: ignore[attr-defined]
        ).first()
        if latest is not None and latest.snapshot == snapshot:
            logger.info(
                "snapshot_current: %s %s — keine neue Version (identisch mit v%s).",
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
    """Elemente ohne „Erstellt“-Version (z. B. Kurse): vor der ersten Änderung
    den Ausgangszustand sichern, damit er wiederherstellbar bleibt."""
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
    """Initial-Version (Default „Erstellt“) für neu angelegte Elemente
    (Web-UI, LLM, MCP, Duplikate). Fehler dürfen die Element-Anlage nicht
    blockieren."""
    label = (name or "").strip()[:200] or tr("Created")
    try:
        return snapshot_current(session, user, entity_type, entity_id, name=label)
    except Exception as e:  # noqa: BLE001
        session.rollback()  # sonst bliebe die Session abgebrochen → nächster
                            # Commit im Aufrufer würde 500en (Initial-Version
                            # bleibt bewusst best-effort)
        logger.warning("Initial-Version '%s' fehlgeschlagen (%s %s): %s",
                       label, entity_type, entity_id, e)
        return None


def _capture_task_files(session: Session, v: ContentVersion) -> None:
    """Workspace-Dateibau in Task-Versionen aufnehmen (Version B):
    bei Workspace-Aufgaben tar + Meta-JSON sichern, bei anderen
    Aufgabentypen die Referenz veralten (None). Auto-Save feuert bei
    jeder Tipp-Pause — der Digest-Check in capture_version_snapshot
    überspringt das Rewrite, wenn sich nichts geändert hat.

    Fehler dürfen den Auto-Save nicht blockieren (Feld-Snapshot bleibt
    unabhängig davon zuverlässig erhalten).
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
        logger.warning("Version-Dateibau (task %s, version %s): %s",
                       task.id, v.id, e)
        return
    if v.file_snapshot and not new_rel:
        # Aufgabentyp ohne Dateibau: verwaister Snapshot-Ordner aufräumen
        shutil.rmtree(VERSION_SNAPSHOT_DIR / str(v.id), ignore_errors=True)
    v.file_snapshot = new_rel
    # Upload: Dateinamen in die Versions-Snapshot-Daten nachpflegen — die
    # UI-Payloads enthalten sie nicht (eigene Endpoints), der Restore
    # (_task_apply + UI-Hook) braucht sie aber.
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


# ─── Operationen ──────────────────────────────────────────────────
def current_snapshot(session: Session, user: User, entity_type: str, entity_id: int) -> dict:
    """Aktueller Element-Zustand als Snapshot (Live-Update im Editor)."""
    _, entity = _load_entity_checked(session, user, entity_type, entity_id)
    return _current_snapshot(entity_type, entity)


def list_versions(session: Session, user: User, entity_type: str, entity_id: int) -> list[dict]:
    _load_entity_checked(session, user, entity_type, entity_id)  # nur Berechtigungs-Check
    rows = session.exec(
        select(ContentVersion)
        .where(ContentVersion.entity_type == entity_type)
        .where(ContentVersion.entity_id == entity_id)
        .order_by(ContentVersion.updated_at.desc(), ContentVersion.id.desc())  # type: ignore[attr-defined]
    ).all()
    # Autor je Version (created_by) — einmalige Batch-Lookup der Namen.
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
    """Element mit Snapshot speichern + neue Version anlegen (Autosave-Start)."""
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
    """Element mit Snapshot speichern + aktuelle Version aktualisieren (Autosave)."""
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
    """Alten Snapshot wiederherstellen: auf das Element anwenden (speichern)
    und als neue (aktuelle) Version hinterlegen. Liefert die neue Version
    inkl. Snapshot, damit der Editor clientseitig aktualisiert werden kann."""
    v, adapter, entity = _get_version_checked(session, user, version_id)
    snapshot = dict(v.snapshot or {})
    # Workspace-Dateibau ZUERST wiederherstellen (vor den Feldern, damit
    # ein fehlgeschlagener Restore keinen Mixed-State hinterlässt — die
    # DB-Rows rollen ohne Commit automatisch zurück, der Disk-Bau über
    # das Backup).
    restored_files = False
    backup = None
    # Upload- vs. Workspace-Snapshot per Pfad erkennen (version_snapshots/
    # {id}/upload_files vs. …/workspace.tar.gz) — die aktuelle Task-Typ
    # stimmt mit dem des Snapshot-Zeitpunkts nicht immer überein.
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
    # Die neue (aktuelle) Version trägt denselben Datei-Stand — als
    # eigene Kopie (einfache Delete-Semantik).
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
            logger.warning("Version-Snapshot-Kopie (version %s→%s): %s",
                           v.id, nv.id, e)
    _push_live_update(session, v.entity_type, entity)
    return _version_to_dict(nv, include_snapshot=True)
