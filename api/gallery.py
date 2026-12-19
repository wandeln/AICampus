"""Content Gallery API (s. services/gallery_service.py).

GET    /api/gallery/items                       Liste (q, type, sort, offset, limit)
GET    /api/gallery/targets                     Kurse, in die übernommen werden darf
POST   /api/gallery/items/{id}/like             👍 umschalten
POST   /api/gallery/items/{id}/import           {course_id} → Medium in den Kurs kopieren
PATCH  /api/gallery/items/{id}                  {title, description} (Owner/Admin)
DELETE /api/gallery/items/{id}                  zurückziehen (Owner/Admin)
GET    /api/courses/{cid}/media/{mid}/gallery   Status für den Teilen-Dialog (PROF)
POST   /api/courses/{cid}/media/{mid}/gallery   teilen / aktualisieren (PROF, CC0)
Datei-Versand: GET /gallery/media/{filename} (main.py, wegen Applet-Script-Injektion)
"""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlmodel import Session

from database.base import get_session
from database.models import CourseMedia, CourseRole, User
from services import gallery_service, media_service
from services.auth_service import get_current_user, require_course_access
from services.i18n import tr

router = APIRouter(prefix="/api", tags=["gallery"])


def _gallery_user(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
) -> User:
    gallery_service.require_gallery_user(session, user)
    return user


@router.get("/gallery/items")
async def list_items(
    q: Optional[str] = None,
    media_type: Optional[str] = Query(None, alias="type"),
    sort: Optional[str] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    session: Session = Depends(get_session),
    user: User = Depends(_gallery_user),
):
    return gallery_service.list_items(session, user, q, media_type, sort, offset, limit)


@router.get("/gallery/targets")
async def import_targets(
    session: Session = Depends(get_session),
    user: User = Depends(_gallery_user),
):
    return {"courses": gallery_service.import_targets(session, user)}


@router.post("/gallery/items/{item_id}/like")
async def toggle_like(
    item_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(_gallery_user),
):
    item = gallery_service.get_active(session, item_id)
    liked = gallery_service.toggle_like(session, user, item)
    return {"item": gallery_service.serialize(session, [item], user)[0], "liked": liked}


@router.post("/gallery/items/{item_id}/import")
async def import_item(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(_gallery_user),
):
    body = await request.json()
    try:
        course_id = int(body.get("course_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, tr("No course selected."))
    if not gallery_service.can_import_into(session, user, course_id):
        raise HTTPException(403, tr("You are not allowed to import media into this course."))
    item = gallery_service.get_active(session, item_id)
    media, created = gallery_service.import_item(session, user, item, course_id)
    url = media_service.media_url(media)
    return {
        "message": tr("Imported into the media library.") if created
        else tr("This media item already exists in the course."),
        "created": created,
        "media": {"id": media.id, "title": media.title, "url": url, "course_id": course_id},
        "snippet": f"![{media.title}]({url})",
        "item": gallery_service.serialize(session, [item], user)[0],
    }


@router.patch("/gallery/items/{item_id}")
async def update_item(
    item_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(_gallery_user),
):
    item = gallery_service.get_active(session, item_id)
    if not gallery_service.can_manage(user, item):
        raise HTTPException(403, tr("No permission."))
    body = await request.json()
    title = (body.get("title") or "").strip()[:300]
    description = (body.get("description") or "").strip()[:2000]
    if not title or not description:
        raise HTTPException(400, tr("Title and description must not be empty."))
    item.title, item.description = title, description
    item.updated_at = datetime.now()
    session.add(item)
    session.commit()
    session.refresh(item)
    return {"item": gallery_service.serialize(session, [item], user)[0]}


@router.delete("/gallery/items/{item_id}")
async def withdraw_item(
    item_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(_gallery_user),
):
    item = gallery_service.get_active(session, item_id)
    if not gallery_service.can_manage(user, item):
        raise HTTPException(403, tr("No permission."))
    item.deleted_at = datetime.now()
    session.add(item)
    session.commit()
    return {"message": tr("Removed from the gallery. Copies already imported into courses are kept.")}


def _course_media(session: Session, course_id: int, media_id: int) -> CourseMedia:
    media = session.get(CourseMedia, media_id)
    if not media or media.course_id != course_id:
        raise HTTPException(404, tr("Media item not found."))
    return media


@router.get("/courses/{course_id}/media/{media_id}/gallery")
async def share_status(
    course_id: int,
    media_id: int,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF)),
):
    user, _ = user_and_course
    gallery_service.require_gallery_user(session, user)
    media = _course_media(session, course_id, media_id)
    status = gallery_service.share_status(session, user, media)
    status["media"] = {
        "id": media.id, "title": media.title, "description": media.llm_description or "",
        "media_type": media.media_type, "mime_type": media.mime_type,
        "url": media_service.media_url(media),
    }
    return status


@router.post("/courses/{course_id}/media/{media_id}/gallery")
async def share_media(
    course_id: int,
    media_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF)),
):
    user, _ = user_and_course
    gallery_service.require_gallery_user(session, user)
    body = await request.json()
    if body.get("accept_cc0") is not True:
        raise HTTPException(400, tr("Please agree to release under CC0."))
    media = _course_media(session, course_id, media_id)
    item, created = gallery_service.share(session, user, media, body.get("title", ""), body.get("description", ""))
    return {
        "message": tr("Shared in the gallery. Thank you!") if created else tr("Gallery item updated."),
        "item": gallery_service.serialize(session, [item], user)[0],
    }
