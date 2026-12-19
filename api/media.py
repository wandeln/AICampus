"""
Media endpoints: upload, list, edit, delete (per course).

Roles: PROF (in the course) + admin. The tab page is only visible to PROF/admin;
tutors get media via PROF (permission may be extended later).

Files end up in data/media/course_{id}/ with UUID names.
Delivery runs via the authenticated route GET /media/{course_id}/{filename}
(see main.py) — no static mount, so that media of hidden content
cannot be fetched without course membership.
"""

import base64
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func
from sqlmodel import Session, select

from config import MEDIA_DIR
from database.base import get_session
from database.models import Course, CourseMedia, CourseRole, MediaUsage, ScriptSection, User
from services.auth_service import require_course_access
from services.llm_service import LLMService
from services.settings_resolver import get_effective_llm_config
from services import gallery_service
from services import image_service
from services import media_service
from services import notifications
from services import trash_service
from services import version_service
from services.media_service import RefInfo
from services.content_edits import ContentEditError, _resolve_span
from services.timeutil import utc_iso
from services.i18n import N_, tr

router = APIRouter(prefix="/api", tags=["Medien"])
llm_service = LLMService()

# Reference image for applet generation (medium from the library or
# uploaded/drawn): raster formats only (SVG is no vision input), and the
# base64 payload stays below the 10 MB upload limit of the frontend.
REFERENCE_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}
MAX_REFERENCE_IMAGE_B64 = 14 * 1024 * 1024  # ≈ 10 MB binary → 13.4 MB base64
_REFERENCE_IMAGE_URL_RE = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$")


def _apply_html_edits(html: str, edits: object) -> str:
    """Applies the LLM edit list ("html_edits") to the applet HTML.

    Analogous to "content_edits" in the script (api/script.py): only "replace_span"
    with an "old" anchor occurring uniquely in the HTML. Raises HTTPException(400)
    if an edit is invalid or ambiguous (anchor not found/ambiguous,
    overlap, unknown op) — then the HTML stays unchanged."""
    if not isinstance(edits, list) or not edits:
        raise HTTPException(400, tr("Invalid LLM response: “html_edits” is not a (non-empty) list of edit objects."))
    spans: list[tuple[int, int, str]] = []  # (start, end, replacement)
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise HTTPException(400, tr("LLM edit not applicable: edit {n} is not an object.", n=i + 1))
        op = str(edit.get("op") or "").strip()
        if op != "replace_span":
            raise HTTPException(400, tr("LLM edit not applicable: unknown “op” {op} (edit {n}).", op=repr(op), n=i + 1))
        old = str(edit.get("old") or "")
        new = str(edit.get("new") or "")
        try:
            s, e = _resolve_span(html, old)
        except ContentEditError as err:
            raise HTTPException(400, str(err))
        spans.append((s, e, new))
    # Overlap check: insertion points (zero width) only conflict if they lie
    # STRICTLY inside another span.
    for a in range(len(spans)):
        for b in range(a + 1, len(spans)):
            a1, a2, _ = spans[a]
            b1, b2, _ = spans[b]
            if a1 == a2 or b1 == b2:
                p = a1 if a1 == a2 else b1
                lo, hi = (b1, b2) if a1 == a2 else (a1, a2)
                if lo < p < hi:
                    raise HTTPException(400, tr("LLM edit not applicable: edits overlap."))
            elif a1 < b2 and b1 < a2:
                raise HTTPException(400, tr("LLM edit not applicable: edits overlap."))
    spans.sort(key=lambda sp: (sp[0], sp[1]))
    parts: list[str] = []
    pos = 0
    for s, e, repl in spans:
        parts.append(html[pos:s])
        parts.append(repl)
        pos = e
    parts.append(html[pos:])
    return "".join(parts)


def _get_media(session: Session, course_id: int, media_id: int) -> CourseMedia:
    media = session.get(CourseMedia, media_id)
    if not media or media.course_id != course_id:
        raise HTTPException(404, tr("Media item not found."))
    return media


# MediaUsage.location is stored (in German) in the DB and evaluated in the logic
# by prefix → translate into the UI language only on output.
_LOC_PREFIXES = {"Aufgabe: ": N_("Task: {title}"), "Skript: ": N_("Lecture notes: {title}"),
                 "Slides: ": N_("Slides: {title}")}
_LOC_FIXED = {"Kurs-Beschreibung": N_("Course description"), "Kurs-Teaser": N_("Course teaser")}


def _location_label(loc: str) -> str:
    if loc in _LOC_FIXED:
        return tr(_LOC_FIXED[loc])
    for prefix, key in _LOC_PREFIXES.items():
        if loc.startswith(prefix):
            return tr(key, title=loc.removeprefix(prefix))
    return loc


def _media_to_dict(
    m: CourseMedia,
    usages: list[MediaUsage],
    counts: dict[str, RefInfo],
    section_ids: dict[str, int] | None = None,
) -> dict:
    fname = m.file_path.rsplit("/", 1)[-1]
    c = counts.get(fname, {"total": 0, "duplicates": []})
    section_ids = section_ids or {}

    def usage_dict(u: MediaUsage) -> dict:
        # Script chapter: location is stored as "Skript: <Titel>" —
        # chapter ID is resolved via title (no DB column needed).
        section_id = None
        if u.location.startswith("Skript: "):
            section_id = section_ids.get(u.location.removeprefix("Skript: "))
        return {
            "location": _location_label(u.location),
            "course_settings": u.location.startswith("Kurs-"),  # Description / teaser
            "task_id": u.task_id,
            "material_id": u.material_id,
            "section_id": section_id,
        }

    return {
        "id": m.id,
        "title": m.title,
        "url": media_service.media_url(m),
        "media_type": m.media_type,
        "mime_type": m.mime_type,
        "file_size": m.file_size,
        "llm_description": m.llm_description,
        "usages": [usage_dict(u) for u in usages],
        "ref_count": c["total"],
        "duplicate_in": [_location_label(loc) for loc in c["duplicates"]],
        "created_at": utc_iso(m.created_at),
    }


# Filter values for the usage count (keep in sync with the frontend selection in
# templates/course/media.html).
_USAGE_COUNT_FILTERS = {
    "none": lambda n: n == 0,
    "exactly-1": lambda n: n == 1,
    "at-least-1": lambda n: n >= 1,
    "more-than-1": lambda n: n >= 2,
}
_MEDIA_FILTERS = ("all", "duplicate", "no-desc", *_USAGE_COUNT_FILTERS)
_MEDIA_SORTS = ("newest", "oldest", "title-asc", "title-desc")


def _filtered_media(
    session: Session,
    course_id: int,
    q: str | None,
    media_filter: str | None,
    counts: dict[str, RefInfo],
) -> list[CourseMedia]:
    """All (not yet sorted) media of the course, filtered by search/filter."""
    stmt = select(CourseMedia).where(CourseMedia.course_id == course_id)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            (CourseMedia.title.ilike(like))  # type: ignore[attr-defined]
            | (CourseMedia.llm_description.ilike(like))  # type: ignore[attr-defined]
        )
    media_list = list(session.exec(stmt).all())
    if not media_list:
        return []
    if media_filter in _USAGE_COUNT_FILTERS:
        usage_counts = dict(
            session.exec(
                select(MediaUsage.media_id, func.count())
                .where(MediaUsage.media_id.in_([m.id for m in media_list]))  # type: ignore[attr-defined]
                .group_by(MediaUsage.media_id)  # type: ignore[attr-defined]
            ).all()
        )
        pred = _USAGE_COUNT_FILTERS[media_filter]
        media_list = [m for m in media_list if pred(usage_counts.get(m.id, 0))]  # type: ignore[arg-type]
        if not media_list:
            return []
    if media_filter == "no-desc":
        media_list = [m for m in media_list if not (m.llm_description or "").strip()]
    if media_filter == "duplicate":
        media_list = [
            m
            for m in media_list
            if counts.get(m.file_path.rsplit("/", 1)[-1], {}).get("duplicates")
        ]
    return media_list


def _sorted_media(media_list: list[CourseMedia], sort: str | None) -> list[CourseMedia]:
    """Sorting as in the frontend selection; ID as tiebreaker for stable pages."""
    created = lambda m: m.created_at or datetime.min
    if sort == "oldest":
        media_list.sort(key=lambda m: (created(m), m.id))
    elif sort == "title-asc":
        media_list.sort(key=lambda m: (m.title.casefold(), m.id))
    elif sort == "title-desc":
        media_list.sort(key=lambda m: (m.title.casefold(), m.id), reverse=True)
    else:  # "newest" (Default)
        media_list.sort(key=lambda m: (created(m), m.id), reverse=True)
    return media_list


def _load_media_payload(
    session: Session,
    course_id: int,
    q: str | None = None,
    media_filter: str | None = None,
    sort: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> list[dict] | dict:
    """Media of the course incl. usage locations (for the media overview).

    Without `limit`: complete list (older consumers, e.g. applet studio).
    With `limit` (+ `offset`): pagination → {"items", "total", "has_more"}.
    The expensive usage details are only loaded for the current page
    — with 100–1000 media per course this relieves the server on
    scroll-loading of the media overview.
    """
    # Reference info per file (course-wide; basis for the "duplicate" filter and warnings).
    counts = media_service.reference_counts(session, course_id)
    media_list = _sorted_media(
        _filtered_media(session, course_id, q, media_filter, counts), sort
    )
    total = len(media_list)
    offset = max(0, offset)
    if limit is None:
        page = media_list
    else:
        page = media_list[offset:offset + limit]
    if not page:
        if limit is None:
            return []
        return {"items": [], "total": total, "has_more": False}
    usages = session.exec(
        select(MediaUsage).where(MediaUsage.media_id.in_([m.id for m in page]))  # type: ignore[attr-defined]
    ).all()
    # Title → chapter ID, to link "Skript: <Titel>" occurrences.
    section_ids = {
        s.title: s.id
        for s in session.exec(
            select(ScriptSection).where(ScriptSection.course_id == course_id)
        ).all()
        if s.id is not None
    }
    shared = gallery_service.shared_media_ids(session, [m.id for m in page])  # type: ignore[misc]
    items = [
        {**_media_to_dict(m, [u for u in usages if u.media_id == m.id], counts, section_ids),
         "gallery_item_id": shared.get(m.id)}  # type: ignore[arg-type]
        for m in page
    ]
    if limit is None:
        return items
    return {"items": items, "total": total, "has_more": offset + len(items) < total}


@router.get("/courses/{course_id}/media")
async def list_media(
    course_id: int,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
    q: Optional[str] = None,
    media_filter: Optional[str] = Query(None, alias="filter"),
    sort: Optional[str] = None,
    offset: int = 0,
    limit: Optional[int] = Query(None, ge=1, le=200),
):
    """Media of the course incl. usage locations.

    Without `limit`: complete list (backwards compat, e.g. applet studio,
    slides image selection). With `limit` (+ `offset`): pagination →
    {"items", "total", "has_more"} — so the media overview only loads
    the visible page. `q`/`filter`/`sort` filter & sort
    server-side (unclear values are ignored).
    """
    q = q.strip() if q and q.strip() else None
    if media_filter is not None and media_filter not in _MEDIA_FILTERS:
        media_filter = None
    if sort is not None and sort not in _MEDIA_SORTS:
        sort = None
    return _load_media_payload(
        session, course_id, q=q, media_filter=media_filter, sort=sort, offset=offset, limit=limit
    )


async def _generate_image_meta(file_path: str, mime: str, llm_cfg) -> tuple[str, str]:
    """Title + description via text LLM (multimodal) from a saved
    image file. Best effort: if it fails, ("","") remains (title fallback)."""
    try:
        p = media_service.MEDIA_DIR / file_path
        if not p.is_file():
            return "", ""
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        meta = await llm_service.describe_media_image(image_base64=b64, mime_type=mime, config=llm_cfg)
        if meta.get("success"):
            d = meta.get("data", {}) or {}
            return (d.get("title") or "").strip(), (d.get("description") or "").strip()
    except Exception:  # noqa: BLE001 — metadata is optional
        pass
    return "", ""


@router.post("/courses/{course_id}/media")
async def upload_media(
    course_id: int,
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    llm_description: Optional[str] = Form(None),
    version: bool = Form(False),
    generate_meta: bool = Form(False),
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Upload medium (PNG/JPG/WebP/GIF, max. 5 MB; SVG → applet, sanitized;
    video mp4/webm, max. 500 MB — chunked to disk, without RAM peak).

    `version=True` (raster images only): additionally creates an image version.
    `generate_meta=True` (raster images only): title + description via LLM from
    the image (media studio; explicitly passed fields take precedence)."""
    user, _ = user_and_course
    ext = Path(file.filename or "").suffix.lower()
    if ext == ".svg":
        rel_path, mime, size = media_service.save_svg_upload(course_id, await file.read())
        media_type = "applet"
    elif ext in media_service.ALLOWED_VIDEO:
        # run_in_threadpool: the chunk reads run blocking from the spool file
        rel_path, mime, size = await run_in_threadpool(
            media_service.save_video_upload, course_id, file.filename or "upload.mp4", file.file, file.size
        )
        media_type = "video"
    else:
        rel_path, mime, size = media_service.save_upload(course_id, file.filename or "upload.png", await file.read())
        media_type = "image"

    gen_title = gen_desc = ""
    if generate_meta and media_type == "image":
        llm_cfg = dict(get_effective_llm_config(session, course_id))
        session.rollback()  # Release DB connection before the LLM call
        gen_title, gen_desc = await _generate_image_meta(rel_path, mime, llm_cfg)

    default_title = (file.filename or "Medium").rsplit(".", 1)[0]
    media = CourseMedia(
        course_id=course_id,
        title=(title or "").strip() or gen_title or default_title,
        file_path=rel_path,
        media_type=media_type,
        mime_type=mime,
        file_size=size,
        llm_description=(llm_description or "").strip() or (gen_desc or None),
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(media)
    session.commit()
    session.refresh(media)
    # Live update: media are not versioned → no central event
    # (SVG uploads are treated as applets so that studio tabs update as well).
    notifications.push_content_updated(
        session, course_id, "applet" if media.media_type == "applet" else "media", media.id)

    version_id = None
    if version and media.media_type == "image":
        v = version_service.mark_created(session, user, "image", media.id)  # type: ignore[arg-type]
        version_id = v["id"] if v else None
    counts = media_service.reference_counts(session, course_id)
    d = _media_to_dict(media, [], counts)
    if version_id:
        d["version_id"] = version_id
    return {
        "message": tr("Media item '{title}' uploaded.", title=media.title),
        "media": d,
    }


@router.put("/courses/{course_id}/media/{media_id}/file")
async def replace_media_file(
    course_id: int,
    media_id: int,
    file: UploadFile = File(...),
    version: bool = Form(False),
    generate_meta: bool = Form(False),
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Replaces the file of a medium (same path → Markdown references stay valid).

    The file type must match the medium type (video ← mp4/webm, image ← raster).
    `version=True` (raster images only): additionally creates an image version
    (e.g. media studio: crop or image replacement). `generate_meta=True`
    (raster images only): title + description anew via LLM from the image."""
    user, _ = user_and_course
    media = _get_media(session, course_id, media_id)
    if media.media_type == "video":
        rel_path, mime, size = await run_in_threadpool(
            media_service.replace_video_file, media.file_path, file.filename or "upload.mp4", file.file, file.size
        )
    else:
        rel_path, mime, size = media_service.replace_file(
            media.file_path, file.filename or "upload.png", await file.read()
        )

    media.file_path = rel_path
    media.mime_type = mime
    media.file_size = size
    session.add(media)
    session.commit()
    session.refresh(media)

    if generate_meta and media.media_type == "image":
        llm_cfg = dict(get_effective_llm_config(session, course_id))
        session.rollback()  # Release read txn before the LLM call
        gen_title, gen_desc = await _generate_image_meta(rel_path, mime, llm_cfg)
        if gen_title:
            media.title = gen_title
        if gen_desc:
            media.llm_description = gen_desc
        session.add(media)
        session.commit()
        session.refresh(media)

    version_id = None
    if version and media.media_type == "image":
        v = version_service.snapshot_current(
            session, user, "image", media.id, name=tr("File replaced (upload/crop)")  # type: ignore[arg-type]
        )
        version_id = v["id"] if v else None
    # Live update: pages embedding the medium reload it (cache bust).
    notifications.push_content_updated(session, course_id, "media", media.id)
    counts = media_service.reference_counts(session, course_id)
    d = _media_to_dict(media, [], counts)
    if version_id:
        d["version_id"] = version_id
    return {"message": tr("File replaced."), "media": d}


# ─── Applets (LLM-generated, self-contained HTML media) ──────────────
#
# The applet studio (course/applet_studio.html) uses these endpoints:
# LLM generation (does NOT save) → adjust manually/LLM → save
# (create new or replace). Files: data/media/course_{id}/<uuid>.html.
# Embedding via <iframe sandbox="allow-scripts"> (media library,
# script, tasks — see markdown-renderer.js).

def llm_applet_code(code: object, edits: object, existing: str, fmt: str = "html") -> Optional[str]:
    """Applet code from an LLM response: complete code OR partial
    edits to the existing code (replace_span) → validated code; None if
    the LLM omitted the code (existing code remains). Without
    existing code, code is mandatory. Error → HTTPException."""
    content = (code or "").strip() if isinstance(code, str) else ""
    if not content and edits:
        if not existing:
            raise HTTPException(400, tr("The LLM returned partial edits, but there is no applet to edit yet. Please try again."))
        content = _apply_html_edits(existing, edits)
    if not content:
        if not existing:
            raise HTTPException(502, tr("The LLM did not return any applet code."))
        return None
    if len(content.encode("utf-8")) > media_service.MAX_APPLET_BYTES:
        raise HTTPException(502, tr("The LLM returned applet code that exceeds the limit of {kb} KB. Please try again with a more precise request.", kb=media_service.MAX_APPLET_BYTES // 1024))
    try:
        media_service.validate_applet_content(content, fmt)
    except HTTPException as e:
        raise HTTPException(502, tr("The LLM did not return valid applet code: {error}", error=e.detail))
    return content


@router.post("/courses/{course_id}/media/applet-llm")
async def generate_applet_llm(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """LLM creates/changes applet code (HTML or SVG) + title + description (does NOT save).

    Body: {"prompt": str, "format": "html"|"svg" (optional, default html),
           "existing_media": str (optional, for refinement),
           "current_title": str (optional — existing title, context for the LLM),
           "current_description": str (optional — existing description, context for the LLM),
           "generate_fields": {"title": true, "description": true, "media": true}
           (optional — default: all; the LLM may only change the enabled
           fields, non-enabled ones remain unchanged),
           "media_id": int (optional — image medium from the library as reference),
           "image_data_url": str (optional — uploaded/drawn image),
           "console_errors": list[str] (optional — console errors from the preview, HTML only)}
    media_id and image_data_url are mutually exclusive.
    """
    body = await request.json()
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, tr("Please describe what the applet should show."))
    fmt = (body.get("format") or "html").strip().lower()
    if fmt not in ("html", "svg"):
        raise HTTPException(400, tr("“format” must be “html” or “svg”."))
    gen = body.get("generate_fields", {}) or {}
    generate_fields = [f for f in ("title", "description", "media") if gen.get(f)]
    if not generate_fields:
        raise HTTPException(400, tr("No fields requested."))
    existing_media = (body.get("existing_media") or "").strip()
    current_title = (body.get("current_title") or "").strip()
    current_description = (body.get("current_description") or "").strip()
    raw_media_id = body.get("media_id")
    image_data_url = (body.get("image_data_url") or "").strip()

    # Console errors from the preview (diagnostic hint for the LLM): only
    # non-empty strings, max. 2000 characters each, max. 10 errors in total.
    raw_console_errors = body.get("console_errors")
    console_errors: Optional[list[str]] = None
    if raw_console_errors is not None:
        if not isinstance(raw_console_errors, list) or len(raw_console_errors) > 20:
            raise HTTPException(400, tr("Invalid field “console_errors” (expected a list of at most 20 error strings)."))
        console_errors = [str(e).strip()[:2000] for e in raw_console_errors if str(e).strip()][:10] or None

    # ── Resolve reference image (medium from the library OR upload) ──
    image_url: Optional[str] = None
    if raw_media_id is not None and image_data_url:
        raise HTTPException(400, tr("Please choose either a media item from the library OR an uploaded image — not both."))
    if raw_media_id is not None:
        try:
            ref_media = _get_media(session, course_id, int(raw_media_id))
        except (TypeError, ValueError):
            raise HTTPException(400, tr("Invalid media ID."))
        if ref_media.media_type != "image" or ref_media.mime_type not in REFERENCE_IMAGE_MIMES:
            raise HTTPException(400, tr("The selected media item cannot be used as a reference image (images only: PNG, JPEG, WebP)."))
        ref_path = MEDIA_DIR / ref_media.file_path
        if not ref_path.is_file():
            raise HTTPException(404, tr("The file of the reference media item was not found."))
        image_url = f"data:{ref_media.mime_type};base64," + base64.b64encode(ref_path.read_bytes()).decode("ascii")
    elif image_data_url:
        m = _REFERENCE_IMAGE_URL_RE.fullmatch(image_data_url)
        if not m:
            raise HTTPException(400, tr("Invalid reference image (expected PNG/JPEG/WebP as data URL)."))
        if len(m.group(2)) > MAX_REFERENCE_IMAGE_B64:
            raise HTTPException(413, tr("Reference image too large (max. approx. 10 MB)."))
        image_url = image_data_url

    llm_cfg = dict(get_effective_llm_config(session, course_id))

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
    session.rollback()

    result = await llm_service.generate_applet(
        prompt=prompt,
        generate_fields=generate_fields,
        existing_media=existing_media,
        current_title=current_title,
        current_description=current_description,
        image_data_url=image_url,
        console_errors=console_errors,
        config=llm_cfg,
        format=fmt,
    )
    if not result.get("success"):
        raise HTTPException(502, tr("LLM error: {error}", error=result.get("error") or tr("Unknown error")))

    data = result.get("data", {})
    response: dict = {"edits_applied": 0}
    if "title" in generate_fields:
        response["title"] = (data.get("title") or "").strip()
    if "description" in generate_fields:
        response["description"] = (data.get("description") or "").strip()
    if "media" in generate_fields:
        media_content = llm_applet_code(data.get("media"), data.get("media_edits"), existing_media, fmt)
        if media_content is not None:
            response["media"] = media_content
            if not (data.get("media") or "").strip():
                response["edits_applied"] = len(data.get("media_edits") or [])
        # otherwise: LLM omitted the code key → code stays unchanged
    return response


@router.post("/courses/{course_id}/media/applet")
async def create_applet_media(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Create a new applet medium (HTML or SVG from the applet studio).

    Body: {"title": str, "llm_description": str, "media": str,
           "format": "html"|"svg" (optional, default html)}
    """
    user, _ = user_and_course
    body = await request.json()
    title = (body.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    description = (body.get("llm_description") or "").strip()
    fmt = (body.get("format") or "html").strip().lower()
    if fmt not in ("html", "svg"):
        raise HTTPException(400, tr("“format” must be “html” or “svg”."))

    rel_path, mime, size = media_service.save_applet(course_id, body.get("media") or "", fmt)

    media = CourseMedia(
        course_id=course_id,
        title=title,
        file_path=rel_path,
        media_type="applet",
        mime_type=mime,
        file_size=size,
        llm_description=description or None,
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(media)
    session.commit()
    session.refresh(media)
    version = version_service.mark_created(session, user, "applet", media.id)

    counts = media_service.reference_counts(session, course_id)
    media_dict = _media_to_dict(media, [], counts)
    if version:
        media_dict["version_id"] = version["id"]
    return {"message": tr("Applet '{title}' created.", title=media.title), "media": media_dict}


@router.put("/courses/{course_id}/media/{media_id}/applet")
async def update_applet_media(
    course_id: int,
    media_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Replaces the code of an applet (same path → Markdown references
    stay valid). The format is derived from the file extension.

    Body: {"media": str (optional), "title": str (optional), "llm_description": str (optional)}
    """
    media = _get_media(session, course_id, media_id)
    if media.media_type != "applet":
        raise HTTPException(400, tr("This media item is not an applet."))
    body = await request.json()

    if body.get("media"):
        rel_path, mime, size = media_service.replace_applet(media.file_path, body["media"])
        media.file_path = rel_path
        media.mime_type = mime
        media.file_size = size
    if "title" in body:
        title = (body.get("title") or "").strip()
        if not title:
            raise HTTPException(400, tr("Title must not be empty."))
        media.title = title
    if "llm_description" in body:
        media.llm_description = (body.get("llm_description") or "").strip() or None

    session.add(media)
    session.commit()
    session.refresh(media)

    counts = media_service.reference_counts(session, course_id)
    return {"message": tr("Applet updated."), "media": _media_to_dict(media, [], counts)}


@router.get("/courses/{course_id}/media/{media_id}/applet")
async def get_applet_media(
    course_id: int,
    media_id: int,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Applet source (HTML/SVG + metadata) or image info for the media studio."""
    media = _get_media(session, course_id, media_id)
    if media.media_type == "image":
        # Image: no code, but the URL (the studio loads the <img> from it).
        return {
            "id": media.id,
            "title": media.title,
            "llm_description": media.llm_description or "",
            "media": "",
            "format": "image",
            "url": media_service.media_url(media),
        }
    if media.media_type != "applet":
        raise HTTPException(400, tr("This media item is not an applet."))
    path = media_service.MEDIA_DIR / media.file_path
    if not path.is_file():
        raise HTTPException(404, tr("File not found."))
    return {
        "id": media.id,
        "title": media.title,
        "llm_description": media.llm_description or "",
        "media": path.read_text(encoding="utf-8"),
        "format": media_service.applet_format_of(media.file_path),
        "url": media_service.media_url(media),
    }


@router.post("/courses/{course_id}/media/{media_id}/applet-format")
async def switch_applet_format_endpoint(
    course_id: int,
    media_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Change the format of an applet (html↔svg).

    Renames the file (same UUID, different extension) and repairs the
    Markdown references in script/slides/tasks. The code remains
    unchanged — the actual conversion is done by the LLM (prompt in the
    applet studio). Beforehand a version "format change" is created
    (undo: list_versions + restore_version).

    Body: {"format": "html"|"svg"}
    """
    user, _ = user_and_course
    media = _get_media(session, course_id, media_id)
    if media.media_type != "applet":
        raise HTTPException(400, tr("This media item is not an applet."))
    body = await request.json()
    fmt = (body.get("format") or "").strip().lower()
    if fmt not in ("html", "svg"):
        raise HTTPException(400, tr("“format” must be “html” or “svg”."))
    old_format = media_service.applet_format_of(media.file_path)
    if old_format == fmt:
        raise HTTPException(400, tr("The applet already has the format “{format}”.", format=fmt))
    # Safety snapshot of the old state (rollback via the version history)
    version_service.snapshot_current(session, user, "applet", media.id, name=tr("Format change → {format}", format=fmt))
    media_service.switch_applet_format(session, course_id, media, fmt)

    target = tr("an HTML applet") if fmt == "html" else tr("an SVG")
    counts = media_service.reference_counts(session, course_id)
    return {
        "message": tr("Format switched to “{format}” — please adapt the code accordingly (manually or via LLM, e.g. “Please convert the following {old_format} as faithfully as possible into {target}”).",
                      format=fmt, old_format=old_format, target=target),
        "media": _media_to_dict(media, [], counts),
    }


# ─── Images (LLM generation, text→image via the global image endpoint) ──
#
# The media studio (course/applet_studio.html) uses these endpoints for the
# "image" format: generate (does NOT save) → save (create new or replace the
# file of an existing image medium). Files:
# data/media/course_{id}/<uuid>.png  (media_type = "image").

def _decode_image_data_url(data_url: str) -> tuple[str, bytes]:
    """Validates a data URL (PNG/JPEG/WebP) and returns (mime, bytes)."""
    m = _REFERENCE_IMAGE_URL_RE.fullmatch(data_url or "")
    if not m:
        raise HTTPException(400, tr("Invalid image (expected PNG, JPEG or WebP as data URL)."))
    if len(m.group(2)) > MAX_REFERENCE_IMAGE_B64:
        raise HTTPException(413, tr("Image too large (max. approx. 10 MB)."))
    return m.group(1), base64.b64decode(m.group(2))


@router.post("/courses/{course_id}/media/image-llm")
async def generate_image_llm(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Generates an image (text→image) AND saves it directly as a medium.

    The server has the bytes from the AI → they land directly on disk (file +
    medium + initial version). The client only gets a URL, no 5 MB
    base64 round trip.

    Body: {"prompt": str, "size"?: str, "media_id"?: int, "edit"?: bool}
    media_id set → file of the existing image medium is replaced
    (regeneration), otherwise a new medium is created.
    edit=True (only with media_id) → image editing (image→image): the current
    image of the medium is the basis, `prompt` describes the change.
    Returns: {"media": {id, url, version_id, …}, "title", "description", "latency_ms"}
    """
    user, _ = user_and_course
    body = await request.json()
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, tr("Please describe the image to be generated."))
    size = (body.get("size") or image_service.DEFAULT_IMAGE_SIZE).strip()
    media_id = body.get("media_id")
    edit = bool(body.get("edit", False))
    if edit and media_id is None:
        raise HTTPException(400, tr("Editing requires an existing image."))

    base_bytes: Optional[bytes] = None
    base_mime = "image/png"
    if edit:
        media = _get_media(session, course_id, media_id)
        if media.media_type != "image":
            raise HTTPException(400, tr("This media item is not an image."))
        base_path = media_service.MEDIA_DIR / media.file_path
        if not base_path.is_file():
            raise HTTPException(404, tr("Source image not found."))
        base_bytes = base_path.read_bytes()
        base_mime = media.mime_type or "image/png"
        # Downscale a large source image before the edit call (longest edge),
        # so that transmission + the model do not get an excessively large input.
        ds_bytes, ds_mime = image_service.downscale_for_edit(base_bytes)
        if ds_mime:
            base_bytes, base_mime = ds_bytes, ds_mime

    llm_cfg = dict(get_effective_llm_config(session, course_id))
    # Release DB connection before the long AI call (see generate_applet_llm).
    session.rollback()

    if edit:
        result = await image_service.edit_image(prompt=prompt, base_image=(base_bytes, base_mime), size=size, config=llm_cfg)
    else:
        result = await image_service.generate_image(prompt=prompt, size=size, config=llm_cfg)
    if not result.get("success"):
        raise HTTPException(502, tr("Image error: {error}", error=result.get("error") or tr("Unknown error")))
    data = result["data"]
    png_bytes = data["png_bytes"]
    mime = data["mime"]
    latency_ms = data.get("latency_ms", 0)

    # Title + description via text LLM (multimodal) — best effort; if it
    # fails, the image remains usable (title fallback = prompt).
    title = description = ""
    try:
        b64 = base64.b64encode(png_bytes).decode("ascii")
        meta = await llm_service.describe_media_image(image_base64=b64, mime_type=mime, config=llm_cfg)
        if meta.get("success"):
            d = meta.get("data", {}) or {}
            title = (d.get("title") or "").strip()
            description = (d.get("description") or "").strip()
    except Exception:  # noqa: BLE001 — metadata is optional
        pass
    final_title = title or (prompt if len(prompt) <= 80 else prompt[:77] + "…")

    ext = image_service._MIME_TO_EXT[mime]
    if media_id is not None:
        # Regeneration: replace file of the existing image medium (same
        # path → Markdown references stay valid).
        media = _get_media(session, course_id, media_id)
        if media.media_type != "image":
            raise HTTPException(400, tr("This media item is not an image."))
        rel_path, mime, n_bytes = media_service.replace_file(media.file_path, "image" + ext, png_bytes)
        media.file_path = rel_path
        media.mime_type = mime
        media.file_size = n_bytes
        media.title = final_title
        media.llm_description = description or None
        session.add(media)
        session.commit()
        session.refresh(media)
        version = version_service.snapshot_current(session, user, "image", media.id)
    else:
        rel_path, mime, n_bytes = media_service.save_upload(course_id, "generated" + ext, png_bytes)
        media = CourseMedia(
            course_id=course_id,
            title=final_title,
            file_path=rel_path,
            media_type="image",
            mime_type=mime,
            file_size=n_bytes,
            llm_description=description or None,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(media)
        session.commit()
        session.refresh(media)
        version = version_service.mark_created(session, user, "image", media.id)
    notifications.push_content_updated(session, course_id, "media", media.id)

    counts = media_service.reference_counts(session, course_id)
    media_dict = _media_to_dict(media, [], counts)
    if version:
        media_dict["version_id"] = version["id"]
    return {
        "media": media_dict,
        "title": title,
        "description": description,
        "latency_ms": latency_ms,
        "size": size,
    }


@router.post("/courses/{course_id}/media/image")
async def create_image_media(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Create a new image medium from the media studio (base64 payload).

    Body: {"title": str, "llm_description": str, "image_data_url": "data:image/png;base64,…"}
    """
    user, _ = user_and_course
    body = await request.json()
    title = (body.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    description = (body.get("llm_description") or "").strip()
    mime, raw = _decode_image_data_url((body.get("image_data_url") or "").strip())
    ext = image_service._MIME_TO_EXT[mime]

    rel_path, mime, size = media_service.save_upload(course_id, "generated" + ext, raw)
    media = CourseMedia(
        course_id=course_id,
        title=title,
        file_path=rel_path,
        media_type="image",
        mime_type=mime,
        file_size=size,
        llm_description=description or None,
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(media)
    session.commit()
    session.refresh(media)
    version = version_service.mark_created(session, user, "image", media.id)
    notifications.push_content_updated(session, course_id, "media", media.id)

    counts = media_service.reference_counts(session, course_id)
    media_dict = _media_to_dict(media, [], counts)
    # Include the initial version (ID) → studio autosave adopts it instead of
    # creating a second version (same logic as the other element types).
    if version:
        media_dict["version_id"] = version["id"]
    return {"message": tr("Image “{title}” created.", title=media.title), "media": media_dict}


@router.post("/courses/{course_id}/media/{media_id}/generate-metadata")
async def generate_media_metadata(
    course_id: int,
    media_id: int,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Generates title + description via LLM for an existing medium and saves them.

    Video (mp4): multimodal analysis (frames + audio track) — only up to
    MAX_VIDEO_LLM_BYTES, above that 400 (title/description then manual).
    """
    media = _get_media(session, course_id, media_id)
    path = media_service.MEDIA_DIR / media.file_path
    if not path.is_file():
        raise HTTPException(404, tr("File not found."))

    is_video = (media.mime_type or "").startswith("video/")
    vision_mime = "image/png"
    if is_video:
        if media.file_size > media_service.MAX_VIDEO_LLM_BYTES:
            raise HTTPException(
                400,
                tr("Video too large for automatic generation (max. {mb} MB) — please enter title and description manually.",
                   mb=media_service.MAX_VIDEO_LLM_BYTES // (1024 * 1024)),
            )
        media_base64 = base64.b64encode(path.read_bytes()).decode("ascii")
    else:
        # SVG (vector) rasterize first — the vision API cannot handle raw SVG.
        if media.mime_type == "image/svg+xml":
            png = media_service.svg_to_png(path.read_bytes())
            media_base64 = base64.b64encode(png).decode("ascii")
            vision_mime = "image/png"
        else:
            media_base64 = base64.b64encode(path.read_bytes()).decode("ascii")
            vision_mime = media.mime_type or "image/png"
    llm_cfg = get_effective_llm_config(session, course_id)

    # Release DB connection before the long LLM call (otherwise the
    # session holds the DB connection for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
    session.rollback()

    if is_video:
        result = await llm_service.describe_media_video(video_base64=media_base64, config=llm_cfg)
    else:
        result = await llm_service.describe_media_image(
            image_base64=media_base64, mime_type=vision_mime, config=llm_cfg
        )
    if not result.get("success"):
        raise HTTPException(502, tr("LLM error: {error}", error=result.get("error") or tr("Unknown error")))

    title = result.get("data", {}).get("title", "").strip()
    description = result.get("data", {}).get("description", "").strip()
    if title:
        media.title = title
    if description:
        media.llm_description = description
    session.add(media)
    session.commit()
    session.refresh(media)

    counts = media_service.reference_counts(session, course_id)
    return {
        "message": tr("Title and description generated."),
        "media": _media_to_dict(media, [], counts),
    }


@router.patch("/courses/{course_id}/media/{media_id}")
async def update_media(
    course_id: int,
    media_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Change title / description."""
    media = _get_media(session, course_id, media_id)
    body = await request.json()

    if "title" in body:
        title = (body.get("title") or "").strip()
        if not title:
            raise HTTPException(400, tr("Title must not be empty."))
        media.title = title
    if "llm_description" in body:
        val = body.get("llm_description")
        media.llm_description = (val or "").strip() or None

    session.add(media)
    session.commit()
    session.refresh(media)
    return {"message": tr("Medium updated."), "media": _media_to_dict(media, [], {})}


@router.delete("/courses/{course_id}/media/{media_id}")
async def delete_media(
    course_id: int,
    media_id: int,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Move medium to the trash (file is retained).

    Reversible: only `deleted_at` is set; versions, usages and file
    remain. Restore: course settings → trash. Permanent
    deletion only via CLI purge.
    """
    media = _get_media(session, course_id, media_id)
    title = media.title
    media_type = media.media_type

    trash_service.soft_delete(session, media)
    # Resolve teaser reference if this medium was the course teaser.
    # media_id from the path: `media` is expired after the commit, a refresh
    # fails on the soft-delete filter (ObjectDeletedError → 500).
    course = session.get(Course, course_id)
    if course and course.teaser_media_id == media_id:
        course.teaser_media_id = None
        session.add(course)
        session.commit()
    # Live update: open media lists/studio tabs remove the tile.
    # (media_id from the path — `media.id` would be expired after the commit)
    notifications.push_content_updated(
        session, course_id, "applet" if media_type == "applet" else "media", media_id)
    return {"message": tr("Media item '{title}' moved to trash.", title=title)}


@router.post("/courses/{course_id}/media/{media_id}/duplicate")
async def duplicate_applet_media(
    course_id: int,
    media_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Duplicate applet/image (new file with new UUID name → Markdown references
    of the original stay untouched).

    Body: {"title": str (optional, default: "<original title> (copy)")}
    """
    user, _ = user_and_course
    media = _get_media(session, course_id, media_id)
    if media.media_type not in ("applet", "image"):
        raise HTTPException(400, tr("Only applets and images can be duplicated."))
    body = await request.json()
    course = session.get(Course, course_id)
    title = (body.get("title") or "").strip() or tr("{title} (copy)", lang=course.language if course else None, title=media.title)
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))

    path = media_service.MEDIA_DIR / media.file_path
    if not path.is_file():
        raise HTTPException(404, tr("File not found."))
    if media.media_type == "image":
        # Binary copy of the image (new file, new UUID — original remains).
        rel_path, mime, size = media_service.save_upload(
            course_id, "dup" + path.suffix, path.read_bytes(),
        )
    else:
        rel_path, mime, size = media_service.save_applet(
            course_id, path.read_text(encoding="utf-8"),
            media_service.applet_format_of(media.file_path),
        )

    new_media = CourseMedia(
        course_id=course_id,
        title=title,
        file_path=rel_path,
        media_type=media.media_type,
        mime_type=mime,
        file_size=size,
        llm_description=media.llm_description,
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(new_media)
    session.commit()
    session.refresh(new_media)
    version_service.mark_created(session, user, media.media_type, new_media.id)

    counts = media_service.reference_counts(session, course_id)
    msg = (tr("Image '{title}' duplicated.", title=new_media.title) if media.media_type == "image"
           else tr("Applet '{title}' duplicated.", title=new_media.title))
    return {"message": msg, "media": _media_to_dict(new_media, [], counts)}
