"""
Medienbibliothek: Datei-Speicherung + MediaUsage-Reconciliation.

Speicherort:  data/media/course_{id}/<uuid>.<ext>  (siehe config.MEDIA_DIR)
Versand:      authentifizierte Route GET /media/{course_id}/{filename} (main.py)
              — kein Static-Mount, damit Medien versteckter Aufgaben nicht
              ohne Kurs-Membership abrufbar sind.

Single Source of Truth für Einbindungen ist das Markdown selbst
(task.description / material.content, Referenz: /media/{course_id}/<datei>).
sync_media_usages() baut die MediaUsage-Tabelle daraus neu auf.
"""

import re
import shutil
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Optional, TypedDict

from fastapi import HTTPException
from sqlmodel import Session, func, select

from config import AVATAR_DIR, DEFAULT_AVATAR_URL, MEDIA_DIR
from services.i18n import tr
from database.models import (
    AvatarHistoryEntry,
    Course,
    CourseMaterial,
    CourseMedia,
    MaterialType,
    MediaUsage,
    ScriptSection,
    Task,
)

# ─── Upload-Limits & Whitelist ────────────────────────────────────
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB (Applets: HTML/SVG)
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB (Raster-Bilder, z.B. animierte WebP-Teaser)
MAX_APPLET_BYTES = 200 * 1024  # 200 KB (LLM-generiertes HTML, inkl. inline JS/CSS)
MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB (Profilbilder)
ALLOWED_MEDIA: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
# SVG ist kein Bild, sondern ein Applet (save_svg_upload, sanitized) —
# Raster bleibt die einzige erlaubte Bild-Form.

MAX_VIDEO_BYTES = 500 * 1024 * 1024  # 500 MB (mp4/webm)
MAX_VIDEO_LLM_BYTES = 20 * 1024 * 1024  # 20 MB — Cap für die LLM-Metadaten-Generierung (Base64-Versand)
ALLOWED_VIDEO: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

_FILENAME_RE = re.compile(r"[A-Za-z0-9._\-]+\Z")


class RefEntry(TypedDict):
    """Eine Quellen-Referenz auf ein Medium (pro Aufgabe/Material dedupliziert)."""
    task_id: Optional[int]
    material_id: Optional[int]
    location: str
    count: int


class RefInfo(TypedDict):
    """Aggregierte Referenz-Infos pro Datei für die Medien-Übersicht."""
    total: int
    duplicates: list[str]


def media_url(media: CourseMedia) -> str:
    """Öffentliche (authentifizierte) URL eines Mediums."""
    return f"/media/{media.course_id}/{media.file_path.rsplit('/', 1)[-1]}"


def media_dir_for_course(course_id: int) -> Path:
    d = MEDIA_DIR / f"course_{course_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_upload(course_id: int, filename: str, data: bytes) -> tuple[str, str, int]:
    """Validiert + speichert einen Upload.

    Returns: (relativer file_path, mime_type, size)
    Raises:  400/413 bei ungültigem Upload.
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_MEDIA:
        allowed = ", ".join(sorted(ALLOWED_MEDIA))
        raise HTTPException(400, tr("File type not allowed. Allowed: {allowed}", allowed=allowed))
    if not data:
        raise HTTPException(400, tr("File is empty."))
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, tr("File too large (max. {mb} MB).", mb=MAX_IMAGE_BYTES // (1024 * 1024)))

    course_dir = media_dir_for_course(course_id)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (course_dir / stored_name).write_bytes(data)
    return f"course_{course_id}/{stored_name}", ALLOWED_MEDIA[ext], len(data)


def replace_file(rel_path: str, filename: str, data: bytes) -> tuple[str, str, int]:
    """Überschreibt eine bestehende Medium-Datei am selben Pfad.

    Der Dateiname (UUID + Extension) bleibt unverändert, damit Markdown-Referenzen
    und gespeicherte URLs weiter funktionieren — nur Inhalt, MIME-Type und Größe
    werden aktualisiert.

    Returns: (relativer file_path, mime_type, size)
    Raises:  400/404/413 bei ungültigem Upload.
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_MEDIA:
        allowed = ", ".join(sorted(ALLOWED_MEDIA))
        raise HTTPException(400, tr("File type not allowed. Allowed: {allowed}", allowed=allowed))
    if not data:
        raise HTTPException(400, tr("File is empty."))
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, tr("File too large (max. {mb} MB).", mb=MAX_IMAGE_BYTES // (1024 * 1024)))

    p = (MEDIA_DIR / rel_path).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()) or not p.is_file():
        raise HTTPException(404, tr("Existing file not found."))
    p.write_bytes(data)
    return rel_path, ALLOWED_MEDIA[ext], len(data)


# ─── Video (mp4/webm) ─────────────────────────────────────────────────
# Videos werden chunkweise (1 MB) auf Disk gestreamt — kein RAM-Peak bei
# 500 MB. Range-Requests für das <video>-Seeking kommen von der
# FileResponse (serve_media, main.py).

def _write_video_file(source: BinaryIO, target: Path, expected_size: Optional[int]) -> int:
    """Streamt eine Video-Datei auf Disk (1-MB-Chunks) mit Größen-/Platz-/Format-Checks.

    expected_size: bekannte Upload-Größe (Content-Length) für den freien-Platz-Check;
    unbekannt → konservativ MAX_VIDEO_BYTES ansetzen.
    Bei Fehlern wird die Teil-Datei gelöscht. Returns: size.
    """
    free = shutil.disk_usage(target.parent).free
    if free < 1.5 * (expected_size or MAX_VIDEO_BYTES):
        raise HTTPException(507, tr("Not enough free disk space for the video."))
    size = 0
    try:
        with target.open("wb") as out:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise HTTPException(413, tr("Video too large (max. {mb} MB).", mb=MAX_VIDEO_BYTES // (1024 * 1024)))
                out.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    if size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(400, tr("File is empty."))
    # Magic-Bytes: mp4 → Bytes 4-8 = b"ftyp" (nach 4-Byte-Size-Header);
    # webm/Matroska → EBML-Header (die ersten 4 Bytes).
    with target.open("rb") as f:
        head = f.read(12)
    is_mp4 = len(head) >= 8 and head[4:8] == b"ftyp"
    is_webm = head[:4] == b"\x1a\x45\xdf\xa3"
    if not (is_mp4 or is_webm):
        target.unlink(missing_ok=True)
        raise HTTPException(400, tr("Invalid video (expected mp4 or webm)."))
    return size


def save_video_upload(course_id: int, filename: str, source: BinaryIO, expected_size: Optional[int] = None) -> tuple[str, str, int]:
    """Validiert + speichert einen Video-Upload (mp4/webm, chunkweise, s. _write_video_file).

    Returns: (relativer file_path, mime_type, size)
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_VIDEO:
        allowed = ", ".join(sorted(ALLOWED_VIDEO))
        raise HTTPException(400, tr("File type not allowed. Allowed: {allowed}", allowed=allowed))
    course_dir = media_dir_for_course(course_id)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    size = _write_video_file(source, course_dir / stored_name, expected_size)
    return f"course_{course_id}/{stored_name}", ALLOWED_VIDEO[ext], size


def replace_video_file(rel_path: str, filename: str, source: BinaryIO, expected_size: Optional[int] = None) -> tuple[str, str, int]:
    """Überschreibt eine bestehende Video-Datei am selben Pfad (Name bleibt →
    Markdown-Referenzen funktionieren weiter).

    Returns: (relativer file_path, mime_type, size)
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_VIDEO:
        allowed = ", ".join(sorted(ALLOWED_VIDEO))
        raise HTTPException(400, tr("File type not allowed. Allowed: {allowed}", allowed=allowed))
    p = (MEDIA_DIR / rel_path).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()) or not p.is_file() or p.suffix.lower() not in ALLOWED_VIDEO:
        raise HTTPException(404, tr("Existing video file not found."))
    size = _write_video_file(source, p, expected_size)
    return rel_path, ALLOWED_VIDEO[ext], size


# ─── Applets (LLM-generierte self-contained Dateien: HTML oder SVG) ────
#
# Applets gibt es in zwei Formaten (Unterscheidung: Datei-Extension —
# kein separates media_type):
# - .html: self-contained HTML-Dokument, läuft in einem sandboxed Iframe
#   (allow-scripts, ohne allow-same-origin). validate_applet_content() prüft
#   serverseitig, dass keine externen Ressourcen geladen werden
#   (Offline-Design + Sicherheit).
# - .svg: rohe SVG (statisch oder mit SMIL/CSS-Animationen), gerendert
#   via <img>. sanitize_svg() entfernt Skripte/Embeds VOR dem Speichern
#   (XSS-Schutz).
# Das 200-KB-Limit (MAX_APPLET_BYTES) gilt nur für LLM-Output (api/media.py).

_EXTERNAL_SRC_RE = re.compile(r"""(?:src|href)\s*=\s*["']?\s*(?:https?:)?//""")


def sanitize_svg(data: bytes) -> dict:
    """SVG für Medienbibliothek/Preview sanitisieren (XSS-Schutz).

    Entfernt Skript-/Embed-Elemente (script, foreignObject, iframe, object,
    embed), <style> mit Skriptinhalten, Event-Handler und skriptbare URL-Attribute.
    SMIL- und CSS-@keyframes-Animationen bleiben erhalten.
    Liefert {"data": <sanitized bytes>, "hint": <Title-/Desc-Text>} oder {"error": ...}.
    """
    import io
    import xml.etree.ElementTree as ET

    text = data.decode("utf-8", errors="replace")
    text = re.sub(r"<!DOCTYPE[^>]*>", "", text, flags=re.S)  # DTD/Entities brechen ET
    raw = text.encode("utf-8")
    try:
        for _event, (prefix, uri) in ET.iterparse(io.BytesIO(raw), events=("start-ns",)):
            if re.fullmatch(r"ns\d+", prefix or ""):
                continue  # ns\d+ ist von ET reserviert — Prefix wird bei der Ausgabe automatisch neu vergeben
            ET.register_namespace(prefix, uri)  # ursprüngliche Präfixe für saubere Ausgabe
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        return {"error": tr("SVG cannot be parsed: {error}", error=str(exc))}

    def _local(name: Any) -> str:
        if not isinstance(name, str):
            return ""
        return name.rsplit("}", 1)[-1].lower()

    if _local(root.tag) != "svg":
        return {"error": tr("Not an SVG: root element '{tag}' is not svg.", tag=_local(root.tag) or "?")}

    def _strip(el) -> None:
        for child in list(el):
            ln = _local(child.tag)
            if ln in ("script", "foreignobject", "iframe", "object", "embed"):
                el.remove(child)
                continue
            if ln == "style" and child.text and re.search(
                r"expression|javascript:|@import|url\(\s*['\"]?\s*https?:", child.text, re.I
            ):
                el.remove(child)
                continue
            _strip(child)
        for attr in list(el.attrib):
            if _local(attr).startswith("on"):
                del el.attrib[attr]
                continue
            if _local(attr) in ("href", "src", "srcset", "data") and re.match(
                r"\s*(javascript:|vbscript:|data:text/|https?://)", el.attrib[attr], re.I
            ):
                del el.attrib[attr]

    _strip(root)

    # <title>/<desc> als Beschreibungshinweis für die Medien-Bibliothek
    hint = ""
    for el in root.iter():
        if _local(el.tag) in ("title", "desc") and el.text and el.text.strip():
            hint = el.text.strip()
            break

    out = io.BytesIO()
    ET.ElementTree(root).write(out, encoding="utf-8", xml_declaration=True)
    return {"data": out.getvalue(), "hint": hint[:500]}


def validate_applet_content(content: str, fmt: str = "html") -> Optional[bytes]:
    """Validiert Applet-Content. Returns für SVG die sanitized Bytes (die
    gespeichert werden), für HTML None. Raises 400/413 bei Verstößen.

    Das 200-KB-Limit für LLM-Output wird vom Caller (api/media.py) geprüft.
    """
    if not content or not content.strip():
        raise HTTPException(400, tr("The applet code is empty."))
    if fmt == "svg":
        data = content.encode("utf-8")
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, tr("Applet SVG too large (max. {mb} MB).", mb=MAX_UPLOAD_BYTES // (1024 * 1024)))
        result = sanitize_svg(data)
        if "error" in result:
            raise HTTPException(400, tr("Invalid SVG: {error}", error=result["error"]))
        return result["data"]
    if fmt != "html":
        raise HTTPException(400, tr("Applet format must be “html” or “svg”."))
    if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, tr("Applet HTML too large (max. {mb} MB).", mb=MAX_UPLOAD_BYTES // (1024 * 1024)))
    low = content.lower()
    if "<html" not in low or "</html>" not in low:
        raise HTTPException(400, tr("Invalid applet HTML (must be a complete HTML document)."))
    if _EXTERNAL_SRC_RE.search(content):
        raise HTTPException(400, tr("Applets must not load external resources (no CDN links/URLs in src/href)."))
    return None


def applet_format_of(file_path: str) -> str:
    """Applet-Format (html|svg) aus dem Dateipfad ableiten."""
    return "svg" if file_path.lower().endswith(".svg") else "html"


def save_applet(course_id: int, content: str, fmt: str = "html") -> tuple[str, str, int]:
    """Validiert + speichert ein neues Applet (HTML oder SVG).

    Returns: (relativer file_path, mime_type, size)
    """
    sanitized = validate_applet_content(content, fmt)
    data = sanitized if sanitized is not None else content.encode("utf-8")
    course_dir = media_dir_for_course(course_id)
    ext = ".svg" if fmt == "svg" else ".html"
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (course_dir / stored_name).write_bytes(data)
    return f"course_{course_id}/{stored_name}", "image/svg+xml" if fmt == "svg" else "text/html", len(data)


def replace_applet(rel_path: str, content: str, fmt: Optional[str] = None) -> tuple[str, str, int]:
    """Überschreibt eine Applet-Datei am selben Pfad.

    Der Dateiname bleibt unverändert, damit Markdown-Referenzen und gespeicherte
    URLs weiter funktionieren. fmt defaultet auf die Datei-Extension.

    Returns: (relativer file_path, mime_type, size)
    Raises:  400/404/413 bei ungültigem Content bzw. fehlender Datei.
    """
    if fmt is None:
        fmt = applet_format_of(rel_path)
    if applet_format_of(rel_path) != fmt:
        raise HTTPException(404, tr("Existing applet file not found (format does not match)."))
    sanitized = validate_applet_content(content, fmt)
    data = sanitized if sanitized is not None else content.encode("utf-8")
    p = (MEDIA_DIR / rel_path).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()) or not p.is_file():
        raise HTTPException(404, tr("Existing applet file not found."))
    p.write_bytes(data)
    return rel_path, "image/svg+xml" if fmt == "svg" else "text/html", len(data)


def save_svg_upload(course_id: int, data: bytes) -> tuple[str, str, int]:
    """Sanitisiert + speichert eine hochgeladene SVG-Datei als Applet.

    Returns: (relativer file_path, mime_type, size)
    """
    if not data:
        raise HTTPException(400, tr("File is empty."))
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, tr("File too large (max. {mb} MB).", mb=MAX_UPLOAD_BYTES // (1024 * 1024)))
    result = sanitize_svg(data)
    if "error" in result:
        raise HTTPException(400, tr("Invalid SVG: {error}", error=result["error"]))
    course_dir = media_dir_for_course(course_id)
    stored_name = f"{uuid.uuid4().hex}.svg"
    (course_dir / stored_name).write_bytes(result["data"])
    return f"course_{course_id}/{stored_name}", "image/svg+xml", len(result["data"])


def svg_to_png(data: bytes, output_width: int = 1200) -> bytes:
    """Rasterisiert eine SVG zu PNG (für die Vision-basierte Metadaten-Generierung)."""
    try:
        import cairosvg
    except ImportError as e:
        raise HTTPException(400, tr("SVG cannot be rasterized (cairosvg not installed).")) from e
    try:
        return cairosvg.svg2png(bytestring=data, output_width=output_width)
    except Exception as e:  # noqa: BLE001 — cairosvg wirft diverse Exceps bei defekten SVGs
        raise HTTPException(400, tr("SVG cannot be rasterized: {error}", error=str(e))) from e


# ─── Avatare (Profilbilder, user-spezifisch) ──────────────────────
#
# Eigenes Verzeichnis (AVATAR_DIR), da Avatare keinem Kurs zugeordnet sind
# und nicht in die Kurs-Medien-Bibliothek (CourseMedia) gehören.

def avatar_url(avatar_rel: Optional[str]) -> str:
    """URL des Profilbilds; ohne eigenes Bild die Standard-Variante.

    `avatar_rel` ist der DB-Wert (relativer Pfad `avatars/<uuid>.<ext>`).
    """
    return f"/avatars/{avatar_rel.rsplit('/', 1)[-1]}" if avatar_rel else DEFAULT_AVATAR_URL


def _shrink_avatar(data: bytes, ext: str) -> tuple[bytes, str] | None:
    """Skaliert ein zu großes Profilbild herunter, bis es ins Limit passt.

    Behält das Format bei (GIF → erstes Frame als PNG). Returns (bytes, ext)
    oder None, wenn nicht unterzubringen (≤256 px Kante und noch zu groß).
    """
    try:
        from io import BytesIO
        from PIL import Image
    except ImportError:
        return None

    try:
        im = Image.open(BytesIO(data))
        im.load()
    except Exception:
        return None

    if ext == ".gif":
        im, fmt, quality, ext = im.convert("RGB"), "PNG", None, ".png"
    elif ext == ".png":
        fmt, quality = "PNG", None
    elif ext in (".jpg", ".jpeg"):
        im, fmt, quality = im.convert("RGB"), "JPEG", 85
    elif ext == ".webp":
        fmt, quality = "WEBP", 85
    else:
        return None

    while True:
        out = BytesIO()
        save_kwargs = {"quality": quality} if quality else {"optimize": True}
        im.save(out, fmt, **save_kwargs)
        if out.tell() <= MAX_AVATAR_BYTES:
            return out.getvalue(), ext
        w, h = im.size
        if min(w, h) <= 256:
            return None
        im = im.resize((max(1, round(w * 0.75)), max(1, round(h * 0.75))), Image.LANCZOS)


def save_avatar(filename: str, data: bytes) -> tuple[str, str]:
    """Validiert + speichert ein Profilbild-Upload.

    Zu große Bilder werden automatisch herunterskaliert; erst wenn das nicht
    reicht, wird mit 413 geantwortet.

    Returns: (relativer file_path, mime_type)
    Raises:  400/413 bei ungültigem Upload.
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_MEDIA:
        allowed = ", ".join(sorted(ALLOWED_MEDIA))
        raise HTTPException(400, tr("File type not allowed. Allowed: {allowed}", allowed=allowed))
    if not data:
        raise HTTPException(400, tr("File is empty."))
    if len(data) > MAX_AVATAR_BYTES:
        shrunk = _shrink_avatar(data, ext)
        if shrunk is None:
            raise HTTPException(413, tr("Profile picture too large (max. {mb} MB).", mb=MAX_AVATAR_BYTES // (1024 * 1024)))
        data, ext = shrunk

    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (AVATAR_DIR / stored_name).write_bytes(data)
    return f"avatars/{stored_name}", ALLOWED_MEDIA[ext]


def resolve_avatar_path(filename: str) -> Path | None:
    """Löst einen Dateinamen auf eine sichere Datei unter AVATAR_DIR.

    Returns: Pfad (wenn Datei existiert) oder None.
    """
    if not _FILENAME_RE.match(filename):
        return None
    p = (AVATAR_DIR / filename).resolve()
    if not p.is_relative_to(AVATAR_DIR.resolve()):
        return None
    return p if p.is_file() else None


def delete_avatar_file(rel_path: str) -> None:
    """Löscht ein Profilbild auf der Festplatte (best effort)."""
    try:
        p = (AVATAR_DIR / rel_path.rsplit("/", 1)[-1]).resolve()
        if p.is_relative_to(AVATAR_DIR.resolve()) and p.is_file():
            p.unlink()
    except OSError:
        pass  # Datei fehlt schon oder FS-Problem — DB-Eintrag wird trotzdem gelöscht


# ─── Avatar-Verlauf (Versions-History, Undo) ─────────────────────

# Anzahl der behaltenen Versionen je User — ältere werden beim Einspeichern
# neuer Versionen (Datei + Zeile) entfernt.
AVATAR_HISTORY_LIMIT = 20


def record_avatar_version(session: Session, user_id: int, file_path: str) -> None:
    """Sichert ein Profilbild als History-Eintrag (vor Ersetzen/Entfernen).

    Die Datei bleibt auf der Platte — sie gehört jetzt zum Verlauf.
    Dedupe: dasselbe Bild wird nicht doppelt versioniert (sonst würde ein
    Löschen des einen Eintrags die Datei des anderen mitnehmen).
    Aufruf vor `session.commit()` — die Zeile wird mit dem folgenden
    Commit fest. Pruned nach `AVATAR_HISTORY_LIMIT` (best effort).
    """
    exists = session.exec(
        select(AvatarHistoryEntry).where(
            AvatarHistoryEntry.user_id == user_id,
            AvatarHistoryEntry.file_path == file_path,
        )
    ).first()
    if exists:
        return
    session.add(AvatarHistoryEntry(user_id=user_id, file_path=file_path))
    session.flush()
    count = session.exec(
        select(func.count()).where(AvatarHistoryEntry.user_id == user_id)
    ).one()
    excess = count - AVATAR_HISTORY_LIMIT
    if excess > 0:
        oldest = session.exec(
            select(AvatarHistoryEntry)
            .where(AvatarHistoryEntry.user_id == user_id)
            .order_by(AvatarHistoryEntry.id)
            .limit(excess)
        ).all()
        for entry in oldest:
            rel = entry.file_path
            session.delete(entry)
            session.flush()
            delete_avatar_file(rel)


def resolve_media_path(course_id: int, filename: str) -> Path | None:
    """Löst einen Dateinamen auf eine sichere Datei unter MEDIA_DIR/course_{id}.

    Returns: Pfad (wenn Datei existiert) oder None.
    """
    if not _FILENAME_RE.match(filename):
        return None
    p = (MEDIA_DIR / f"course_{course_id}" / filename).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()):
        return None
    return p if p.is_file() else None


def delete_file(file_path: str) -> None:
    """Löscht die Datei auf der Festplatte (best effort)."""
    try:
        p = (MEDIA_DIR / file_path).resolve()
        if p.is_relative_to(MEDIA_DIR.resolve()) and p.is_file():
            p.unlink()
    except OSError:
        pass  # Datei fehlt schon oder FS-Problem — DB-Eintrag wird trotzdem gelöscht


# ─── Referenz-Scan + Reconciliation ───────────────────────────────

def _reference_pattern(course_id: int) -> re.Pattern[str]:
    return re.compile(rf"/media/{course_id}/([A-Za-z0-9._\-]+)")


def _task_media_text(t: Task) -> str:
    """Aufgaben-Text, in dem Medien referenziert sein können
    (Aufgabenstellung + Applet einer Applet-Aufgabe)."""
    return (t.description or "") + ("\n" + t.applet_src if t.applet_src else "")


def _scan_references(session: Session, course_id: int) -> dict[str, list[RefEntry]]:
    """Scannt alle Aufgaben & Materialien des Kurses auf /media/{id}/<datei>-Referenzen.

    Returns: {filename: [RefEntry, ...]} (pro Quelle dedupliziert;
    count = wie oft in derselben Quelle referenziert)
    """
    pattern = _reference_pattern(course_id)
    refs: dict[str, dict[str, RefEntry]] = {}

    def add(fname: str, task_id: Optional[int], material_id: Optional[int], location: str) -> None:
        bucket = refs.setdefault(fname, {})
        # Skript-Kapitel haben kein material_id — der Location-String
        # ("Skript: <Titel>") unterscheidet sie voneinander.
        key = f"task:{task_id}" if task_id else f"material:{material_id}|{location}"
        if key in bucket:
            bucket[key]["count"] += 1
        else:
            bucket[key] = {
                "task_id": task_id,
                "material_id": material_id,
                "location": location,
                "count": 1,
            }

    for t in session.exec(select(Task).where(Task.course_id == course_id)).all():
        for fname in pattern.findall(_task_media_text(t)):
            add(fname, t.id, None, f"Aufgabe: {t.title}")

    for mat in session.exec(
        select(CourseMaterial).where(CourseMaterial.course_id == course_id)
    ).all():
        kind = "Skript" if mat.material_type == MaterialType.SCRIPT else "Slides"
        for fname in pattern.findall(mat.content or ""):
            add(fname, None, mat.id, f"{kind}: {mat.title}")

    for s in session.exec(
        select(ScriptSection).where(ScriptSection.course_id == course_id)
    ).all():
        for fname in pattern.findall(s.content or ""):
            add(fname, None, None, f"Skript: {s.title}")

    # Kurs-Einstellungen: Beschreibung (Markdown) + Teaser-Medium
    course = session.get(Course, course_id)
    if course:
        for fname in pattern.findall(course.description or ""):
            add(fname, None, None, "Kurs-Beschreibung")
        teaser = session.get(CourseMedia, course.teaser_media_id) if course.teaser_media_id else None
        if teaser:
            add(teaser.file_path.rsplit("/", 1)[-1], None, None, "Kurs-Teaser")

    return {fname: list(bucket.values()) for fname, bucket in refs.items()}


def referencing_entities(session: Session, course_id: int, match: "str | re.Pattern",
                         with_tasks: bool = True) -> list[tuple[str, int]]:
    """Alle Kurs-Inhalte, die etwas einbetten (Medium-Dateiname, @task:, @cite …).

    match: Substring (str) oder kompiliertes Regex.
    Returns: (entity_type, entity_id)-Paare mit denselben Typen wie die
    Live-Update-Events: "task" / "slide_deck" / "script_section" — damit
    bei Änderungen eingebetteter Elemente nur die betroffenen Seiten updaten.
    """
    def hit(text: str | None) -> bool:
        if not text:
            return False
        return match in text if isinstance(match, str) else match.search(text) is not None

    out: list[tuple[str, int]] = []
    if with_tasks:
        for t in session.exec(select(Task).where(Task.course_id == course_id)).all():
            if hit(_task_media_text(t)):
                out.append(("task", int(t.id)))
    for mat in session.exec(
        select(CourseMaterial).where(CourseMaterial.course_id == course_id)
    ).all():
        if mat.material_type == MaterialType.SLIDES and hit(mat.content):
            out.append(("slide_deck", int(mat.id)))
    for s in session.exec(
        select(ScriptSection).where(ScriptSection.course_id == course_id)
    ).all():
        if hit(s.content):
            out.append(("script_section", int(s.id)))
    return out


def reference_map_by_entity(session: Session, course_id: int) -> dict[str, dict[str, list[int]]]:
    """Welcher Inhalt referenziert welche Medium-Datei (Entity-IDs pro Filename).

    Returns: {filename: {"task": [ids], "slide_deck": [ids],
    "script_section": [ids], ...}} — für den AICampus-Export:
    „Nur verwendete auswählen" relativ zu den ausgewählten Inhalten.
    """
    pattern = _reference_pattern(course_id)
    out: dict[str, dict[str, set[int]]] = {}

    def add(fname: str, kind: str, entity_id: int) -> None:
        out.setdefault(fname, {}).setdefault(kind, set()).add(entity_id)

    for t in session.exec(select(Task).where(Task.course_id == course_id)).all():
        for fname in pattern.findall(_task_media_text(t)):
            add(fname, "task", t.id)
    for mat in session.exec(
        select(CourseMaterial).where(CourseMaterial.course_id == course_id)
    ).all():
        if mat.content:
            kind = "slide_deck" if mat.material_type == MaterialType.SLIDES else "script_material"
            for fname in pattern.findall(mat.content):
                add(fname, kind, mat.id)
    for s in session.exec(
        select(ScriptSection).where(ScriptSection.course_id == course_id)
    ).all():
        if s.content:
            for fname in pattern.findall(s.content):
                add(fname, "script_section", s.id)
    course = session.get(Course, course_id)
    if course:
        for fname in pattern.findall(course.description or ""):
            add(fname, "course", course_id)
        teaser = session.get(CourseMedia, course.teaser_media_id) if course.teaser_media_id else None
        if teaser:
            add(teaser.file_path.rsplit("/", 1)[-1], "course", course_id)
    return {fname: {k: sorted(v) for k, v in kinds.items()} for fname, kinds in out.items()}


def sync_media_usages(session: Session, course_id: int) -> None:
    """Rebaut die MediaUsage-Einträge eines Kurses aus dem Markdown-Inhalt.

    Aufrufen nach: Task/Material create/update/delete/duplicate + Media delete.
    """
    media_list = session.exec(
        select(CourseMedia).where(CourseMedia.course_id == course_id)
    ).all()
    if media_list:
        for u in session.exec(
            select(MediaUsage).where(MediaUsage.media_id.in_([m.id for m in media_list]))  # type: ignore[attr-defined]
        ).all():
            session.delete(u)

    by_filename = {m.file_path.rsplit("/", 1)[-1]: m for m in media_list}
    for fname, entries in _scan_references(session, course_id).items():
        media = by_filename.get(fname)
        if not media:
            continue  # Referenz auf unbekanntes Medium (z.B. gelöscht)
        for e in entries:
            session.add(
                MediaUsage(
                    media_id=media.id,  # type: ignore[arg-type]
                    task_id=e["task_id"],
                    material_id=e["material_id"],
                    location=e["location"],
                )
            )
    session.commit()


def _replace_references(session: Session, course_id: int, old_fname: str, new_fname: str) -> None:
    """Ersetzt Markdown-Referenzen auf eine umbenannte Medium-Datei in allen
    Kurs-Inhalten (dieselben Felder wie der Referenz-Scan)."""
    for t in session.exec(select(Task).where(Task.course_id == course_id)).all():
        if t.description and old_fname in t.description:
            t.description = t.description.replace(old_fname, new_fname)
            session.add(t)
        if t.applet_src and old_fname in t.applet_src:
            t.applet_src = t.applet_src.replace(old_fname, new_fname)
            session.add(t)
    for mat in session.exec(select(CourseMaterial).where(CourseMaterial.course_id == course_id)).all():
        if mat.content and old_fname in mat.content:
            mat.content = mat.content.replace(old_fname, new_fname)
            session.add(mat)
    for s in session.exec(select(ScriptSection).where(ScriptSection.course_id == course_id)).all():
        if s.content and old_fname in s.content:
            s.content = s.content.replace(old_fname, new_fname)
            session.add(s)


def switch_applet_format(session: Session, course_id: int, media: CourseMedia, new_format: str) -> None:
    """Formatwechsel eines Applets (html↔svg): Datei-Umbenennung (gleiche
    UUID), MIME-Update + Reparatur der Markdown-Referenzen.

    Der Content bleibt unverändert — die eigentliche Umwandlung macht das
    LLM (Applet-Studio / MCP). Wirft 400/404 bei ungültigem Format bzw.
    fehlender Datei.
    """
    if new_format not in ("html", "svg"):
        raise HTTPException(400, tr("Format must be “html” or “svg”."))
    cur = applet_format_of(media.file_path)
    if cur == new_format:
        raise HTTPException(400, tr("The applet already has the format “{format}”.", format=cur))
    p = (MEDIA_DIR / media.file_path).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()) or not p.is_file():
        raise HTTPException(404, tr("Applet file is missing."))
    old_fname = p.name
    new_fname = f"{p.stem}.{new_format}"
    p.rename(p.with_name(new_fname))
    _replace_references(session, course_id, old_fname, new_fname)
    media.file_path = f"course_{course_id}/{new_fname}"
    media.mime_type = "image/svg+xml" if new_format == "svg" else "text/html"
    session.add(media)
    session.commit()
    session.refresh(media)
    sync_media_usages(session, course_id)


def reference_counts(session: Session, course_id: int) -> dict[str, RefInfo]:
    """Zusätzliche Referenz-Infos pro Datei für die Medien-Übersicht.

    Returns: {filename: {"total": n, "duplicates": [location, ...]}}
    (duplicates = Quellen, in denen das Medium mehrfach vorkommt)
    """
    result: dict[str, RefInfo] = {}
    for fname, entries in _scan_references(session, course_id).items():
        total = sum(e["count"] for e in entries)
        duplicates = [e["location"] for e in entries if e["count"] > 1]
        result[fname] = {"total": total, "duplicates": duplicates}
    return result


def all_media_for_course(session: Session, course_id: int) -> list[dict]:
    """Alle Medien des Kurses für LLM-Prompts (z.B. Aufgabenstellung).

    Returns: [{"title", "description", "url"}]
    """
    return [
        {
            "title": m.title,
            "description": (m.llm_description or "").strip(),
            "url": media_url(m),
        }
        for m in session.exec(
            select(CourseMedia).where(CourseMedia.course_id == course_id).order_by(CourseMedia.id)
        ).all()
    ]


def student_media_context(session: Session, course_id: int) -> str:
    """Prompt-Block mit einbettbaren Medien für studentische LLM-Antworten
    (Aufgaben-Hinweise, Skript-Fragen) — inkl. Einbettungs-Regeln.

    Nur Medien, die Studierende bereits sehen: referenziert in sichtbaren
    Skript-Kapiteln, Slide-Decks oder Aufgaben (soft-gelöschte Zeilen filtert
    database/soft_delete.py global). Keine HTML-Applets (Iframe im Chat zu klein).
    Leerer String, wenn es keine solchen Medien gibt.
    """
    pattern = _reference_pattern(course_id)
    used: set[str] = set()
    for model in (ScriptSection, CourseMaterial):
        for content in session.exec(
            select(model.content).where(model.course_id == course_id, model.is_visible == True)  # noqa: E712
        ).all():
            used.update(pattern.findall(content or ""))
    for desc in session.exec(
        select(Task.description).where(Task.course_id == course_id, Task.is_visible == True)  # noqa: E712
    ).all():
        used.update(pattern.findall(desc or ""))

    lines = []
    for m in session.exec(select(CourseMedia).where(CourseMedia.course_id == course_id).order_by(CourseMedia.id)).all():
        fname = m.file_path.rsplit("/", 1)[-1]
        if fname not in used or fname.lower().endswith((".html", ".htm")):
            continue
        desc = " ".join((m.llm_description or "").split())  # einzeilig (Listenformat)
        lines.append(f"- {m.title}{' — ' + desc if desc else ''} | ![{m.title}]({media_url(m)})")
    if not lines:
        return ""
    return (
        "MEDIEN DES KURSES (für Studierende sichtbar; Titel — Beschreibung | Einbindung-Snippet):\n"
        + "\n".join(lines)
        + "\nMEDIEN EINBINDEN:"
        + "\n- Nur wenn ein Medium die Antwort wirklich verbessert, bette es als Markdown-Bild ein: ![Kurze Beschreibung](/media/…) — mit exakt einem Pfad aus der obigen Liste (Bilder, SVG und Videos gehen gleich). Erfinde KEINE anderen Pfade und hänge KEIN {#fig:…}-Label an."
        + "\n- In der Regel höchstens 1 Medium pro Antwort (maximal 2)."
        + "\n- Schreibe einen /media/…-Pfad NIEMALS als Text, Link oder in Backticks — im Fließtext nennst du ein Medium nur bei seinem Titel bzw. verweist per @fig:label auf eine Skript-Abbildung."
    )


def unused_media_for_script(session: Session, course_id: int) -> list[dict]:
    """Sichtbare Medien, die in keinem Skript-Kapitel referenziert sind.

    Für den LLM-Prompt, damit das LLM passende Medien einbinden kann.
    Returns: [{"title", "description", "url"}]
    """
    pattern = _reference_pattern(course_id)
    used: set[str] = set()
    for s in session.exec(
        select(ScriptSection).where(ScriptSection.course_id == course_id)
    ).all():
        used.update(pattern.findall(s.content or ""))

    result = []
    for m in session.exec(
        select(CourseMedia).where(CourseMedia.course_id == course_id)
    ).all():
        fname = m.file_path.rsplit("/", 1)[-1]
        if fname in used:
            continue
        result.append({
            "title": m.title,
            "description": (m.llm_description or "").strip(),
            "url": media_url(m),
        })
    return result
