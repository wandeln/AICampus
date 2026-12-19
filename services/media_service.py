"""
Media library: file storage + MediaUsage reconciliation.

Storage:  data/media/course_{id}/<uuid>.<ext>  (see config.MEDIA_DIR)
Delivery: authenticated route GET /media/{course_id}/{filename} (main.py)
          — no static mount, so media of hidden tasks cannot be
          fetched without course membership.

Single source of truth for embeds is the Markdown itself
(task.description / material.content, reference: /media/{course_id}/<file>).
sync_media_usages() rebuilds the MediaUsage table from it.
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
# SVG is not an image but an applet (save_svg_upload, sanitized) —
# raster remains the only allowed image form.

MAX_VIDEO_BYTES = 500 * 1024 * 1024  # 500 MB (mp4/webm)
MAX_VIDEO_LLM_BYTES = 20 * 1024 * 1024  # 20 MB — cap for LLM metadata generation (base64 transfer)
ALLOWED_VIDEO: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

_FILENAME_RE = re.compile(r"[A-Za-z0-9._\-]+\Z")


class RefEntry(TypedDict):
    """A source reference to a medium (deduplicated per task/material)."""
    task_id: Optional[int]
    material_id: Optional[int]
    location: str
    count: int


class RefInfo(TypedDict):
    """Aggregated reference info per file for the media overview."""
    total: int
    duplicates: list[str]


def media_url(media: CourseMedia) -> str:
    """Public (authenticated) URL of a medium."""
    return f"/media/{media.course_id}/{media.file_path.rsplit('/', 1)[-1]}"


def media_dir_for_course(course_id: int) -> Path:
    d = MEDIA_DIR / f"course_{course_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_upload(course_id: int, filename: str, data: bytes) -> tuple[str, str, int]:
    """Validates + stores an upload.

    Returns: (relative file_path, mime_type, size)
    Raises:  400/413 on invalid upload.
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
    """Overwrites an existing media file at the same path.

    The file name (UUID + extension) stays unchanged so Markdown references
    and stored URLs keep working — only content, MIME type and size
    are updated.

    Returns: (relative file_path, mime_type, size)
    Raises:  400/404/413 on invalid upload.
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
# Videos are streamed to disk in chunks (1 MB) — no RAM peak at
# 500 MB. Range requests for <video> seeking are handled by the
# FileResponse (serve_media, main.py).

def _write_video_file(source: BinaryIO, target: Path, expected_size: Optional[int]) -> int:
    """Streams a video file to disk (1 MB chunks) with size/space/format checks.

    expected_size: known upload size (Content-Length) for the free-space check;
    unknown → conservatively assume MAX_VIDEO_BYTES.
    On errors the partial file is deleted. Returns: size.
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
    # Magic bytes: mp4 → bytes 4-8 = b"ftyp" (after the 4-byte size header);
    # webm/Matroska → EBML header (the first 4 bytes).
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
    """Overwrites an existing video file at the same path (name stays →
    Markdown references keep working).

    Returns: (relative file_path, mime_type, size)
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


# ─── Applets (LLM-generated self-contained files: HTML or SVG) ────
#
# Applets come in two formats (distinguished by file extension —
# no separate media_type):
# - .html: self-contained HTML document, runs in a sandboxed iframe
#   (allow-scripts, without allow-same-origin). validate_applet_content() checks
#   server-side that no external resources are loaded
#   (offline design + security).
# - .svg: raw SVG (static or with SMIL/CSS animations), rendered
#   via <img>. sanitize_svg() strips scripts/embeds BEFORE saving
#   (XSS protection).
# The 200 KB limit (MAX_APPLET_BYTES) applies only to LLM output (api/media.py).

_EXTERNAL_SRC_RE = re.compile(r"""(?:src|href)\s*=\s*["']?\s*(?:https?:)?//""")


def sanitize_svg(data: bytes) -> dict:
    """Sanitizes an SVG for media library/preview (XSS protection).

    Removes script/embed elements (script, foreignObject, iframe, object,
    embed), <style> with script content, event handlers and scriptable URL attributes.
    SMIL and CSS @keyframes animations are preserved.
    Returns {"data": <sanitized bytes>, "hint": <title/desc text>} or {"error": ...}.
    """
    import io
    import xml.etree.ElementTree as ET

    text = data.decode("utf-8", errors="replace")
    text = re.sub(r"<!DOCTYPE[^>]*>", "", text, flags=re.S)  # DTD/Entities brechen ET
    raw = text.encode("utf-8")
    try:
        for _event, (prefix, uri) in ET.iterparse(io.BytesIO(raw), events=("start-ns",)):
            if re.fullmatch(r"ns\d+", prefix or ""):
                continue  # ns\d+ is reserved by ET — prefix is reassigned automatically on output
            ET.register_namespace(prefix, uri)  # original prefixes for clean output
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

    # <title>/<desc> as description hint for the media library
    hint = ""
    for el in root.iter():
        if _local(el.tag) in ("title", "desc") and el.text and el.text.strip():
            hint = el.text.strip()
            break

    out = io.BytesIO()
    ET.ElementTree(root).write(out, encoding="utf-8", xml_declaration=True)
    return {"data": out.getvalue(), "hint": hint[:500]}


def validate_applet_content(content: str, fmt: str = "html") -> Optional[bytes]:
    """Validates applet content. Returns the sanitized bytes for SVG (which
    get stored), None for HTML. Raises 400/413 on violations.

    The 200 KB limit for LLM output is checked by the caller (api/media.py).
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
    """Derive the applet format (html|svg) from the file path."""
    return "svg" if file_path.lower().endswith(".svg") else "html"


def save_applet(course_id: int, content: str, fmt: str = "html") -> tuple[str, str, int]:
    """Validates + stores a new applet (HTML or SVG).

    Returns: (relative file_path, mime_type, size)
    """
    sanitized = validate_applet_content(content, fmt)
    data = sanitized if sanitized is not None else content.encode("utf-8")
    course_dir = media_dir_for_course(course_id)
    ext = ".svg" if fmt == "svg" else ".html"
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (course_dir / stored_name).write_bytes(data)
    return f"course_{course_id}/{stored_name}", "image/svg+xml" if fmt == "svg" else "text/html", len(data)


def replace_applet(rel_path: str, content: str, fmt: Optional[str] = None) -> tuple[str, str, int]:
    """Overwrites an applet file at the same path.

    The file name stays unchanged so Markdown references and stored
    URLs keep working. fmt defaults to the file extension.

    Returns: (relative file_path, mime_type, size)
    Raises:  400/404/413 on invalid content or missing file.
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
    """Sanitizes + stores an uploaded SVG file as an applet.

    Returns: (relative file_path, mime_type, size)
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
    """Rasterizes an SVG to PNG (for vision-based metadata generation)."""
    try:
        import cairosvg
    except ImportError as e:
        raise HTTPException(400, tr("SVG cannot be rasterized (cairosvg not installed).")) from e
    try:
        return cairosvg.svg2png(bytestring=data, output_width=output_width)
    except Exception as e:  # noqa: BLE001 — cairosvg raises various exceptions on broken SVGs
        raise HTTPException(400, tr("SVG cannot be rasterized: {error}", error=str(e))) from e


# ─── Avatare (Profilbilder, user-spezifisch) ──────────────────────
#
# Separate directory (AVATAR_DIR), since avatars are not tied to a course
# and do not belong in the course media library (CourseMedia).

def avatar_url(avatar_rel: Optional[str]) -> str:
    """URL of the profile picture; without a custom picture the default variant.

    `avatar_rel` is the DB value (relative path `avatars/<uuid>.<ext>`).
    """
    return f"/avatars/{avatar_rel.rsplit('/', 1)[-1]}" if avatar_rel else DEFAULT_AVATAR_URL


def _shrink_avatar(data: bytes, ext: str) -> tuple[bytes, str] | None:
    """Scales an oversized profile picture down until it fits the limit.

    Keeps the format (GIF → first frame as PNG). Returns (bytes, ext)
    or None if it cannot be made to fit (≤256 px edge and still too large).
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
    """Validates + stores a profile picture upload.

    Oversized images are downscaled automatically; only if that is not
    enough is 413 returned.

    Returns: (relative file_path, mime_type)
    Raises:  400/413 on invalid upload.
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
    """Resolves a file name to a safe file under AVATAR_DIR.

    Returns: path (if the file exists) or None.
    """
    if not _FILENAME_RE.match(filename):
        return None
    p = (AVATAR_DIR / filename).resolve()
    if not p.is_relative_to(AVATAR_DIR.resolve()):
        return None
    return p if p.is_file() else None


def delete_avatar_file(rel_path: str) -> None:
    """Deletes a profile picture on disk (best effort)."""
    try:
        p = (AVATAR_DIR / rel_path.rsplit("/", 1)[-1]).resolve()
        if p.is_relative_to(AVATAR_DIR.resolve()) and p.is_file():
            p.unlink()
    except OSError:
        pass  # file already missing or FS problem — DB entry is deleted anyway


# ─── Avatar-Verlauf (Versions-History, Undo) ─────────────────────

# Number of versions kept per user — older ones are removed when saving
# new versions (file + row).
AVATAR_HISTORY_LIMIT = 20


def record_avatar_version(session: Session, user_id: int, file_path: str) -> None:
    """Saves a profile picture as a history entry (before replace/remove).

    The file stays on disk — it now belongs to the history.
    Dedupe: the same image is not versioned twice (otherwise deleting
    one entry would take the other's file with it).
    Call before `session.commit()` — the row is persisted with the following
    commit. Pruned to `AVATAR_HISTORY_LIMIT` (best effort).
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
    """Resolves a file name to a safe file under MEDIA_DIR/course_{id}.

    Returns: path (if the file exists) or None.
    """
    if not _FILENAME_RE.match(filename):
        return None
    p = (MEDIA_DIR / f"course_{course_id}" / filename).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()):
        return None
    return p if p.is_file() else None


def delete_file(file_path: str) -> None:
    """Deletes the file on disk (best effort)."""
    try:
        p = (MEDIA_DIR / file_path).resolve()
        if p.is_relative_to(MEDIA_DIR.resolve()) and p.is_file():
            p.unlink()
    except OSError:
        pass  # file already missing or FS problem — DB entry is deleted anyway


# ─── Referenz-Scan + Reconciliation ───────────────────────────────

def _reference_pattern(course_id: int) -> re.Pattern[str]:
    return re.compile(rf"/media/{course_id}/([A-Za-z0-9._\-]+)")


def _task_media_text(t: Task) -> str:
    """Task text in which media may be referenced
    (task description + applet of an applet task)."""
    return (t.description or "") + ("\n" + t.applet_src if t.applet_src else "")


def _scan_references(session: Session, course_id: int) -> dict[str, list[RefEntry]]:
    """Scans all tasks & materials of the course for /media/{id}/<file> references.

    Returns: {filename: [RefEntry, ...]} (deduplicated per source;
    count = how often referenced within the same source)
    """
    pattern = _reference_pattern(course_id)
    refs: dict[str, dict[str, RefEntry]] = {}

    def add(fname: str, task_id: Optional[int], material_id: Optional[int], location: str) -> None:
        bucket = refs.setdefault(fname, {})
        # Script chapters have no material_id — the location string
        # ("Script: <title>") distinguishes them from one another.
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
    """All course contents that embed something (media file name, @task:, @cite …).

    match: substring (str) or compiled regex.
    Returns: (entity_type, entity_id) pairs with the same types as the
    live-update events: "task" / "slide_deck" / "script_section" — so that
    when embedded elements change only the affected pages update.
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
    """Which content references which media file (entity IDs per filename).

    Returns: {filename: {"task": [ids], "slide_deck": [ids],
    "script_section": [ids], ...}} — for the AICampus export:
    "select only used" relative to the selected contents.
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
    """Rebuilds a course's MediaUsage entries from the Markdown content.

    Call after: task/material create/update/delete/duplicate + media delete.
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
            continue  # reference to unknown medium (e.g. deleted)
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
    """Replaces Markdown references to a renamed media file in all
    course contents (same fields as the reference scan)."""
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
    """Format change of an applet (html↔svg): file rename (same
    UUID), MIME update + repair of Markdown references.

    The content stays unchanged — the actual conversion is done by the
    LLM (applet studio / MCP). Raises 400/404 on invalid format or
    missing file.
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
    """Additional reference info per file for the media overview.

    Returns: {filename: {"total": n, "duplicates": [location, ...]}}
    (duplicates = sources in which the medium appears multiple times)
    """
    result: dict[str, RefInfo] = {}
    for fname, entries in _scan_references(session, course_id).items():
        total = sum(e["count"] for e in entries)
        duplicates = [e["location"] for e in entries if e["count"] > 1]
        result[fname] = {"total": total, "duplicates": duplicates}
    return result


def all_media_for_course(session: Session, course_id: int) -> list[dict]:
    """All media of the course for LLM prompts (e.g. task description).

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
    """Prompt block with embeddable media for student LLM answers
    (task hints, script questions) — incl. embedding rules.

    Only media that students already see: referenced in visible
    script chapters, slide decks or tasks (soft-deleted rows are filtered
    globally by database/soft_delete.py). No HTML applets (iframe too small in chat).
    Empty string if there are no such media.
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
    """Visible media not referenced in any script chapter.

    For the LLM prompt, so the LLM can embed suitable media.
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
