"""Content Gallery: kursübergreifend geteilte Medien (Applets, Bilder, Videos).

Plan/Entscheidungen: docs/LLM-plans/content-gallery.md

Kopier-Semantik — keine Live-Verknüpfung zwischen Kurs und Gallery:
- Teilen:     Kurs-Medium → Datei-Kopie unter GALLERY_DIR + GalleryItem
- Update:     Owner/Admin überschreibt die Gallery-Kopie aus dem Original (version+1)
- Übernehmen: Gallery-Datei → neues CourseMedia im Zielkurs (+ GalleryImport)
- Zurückziehen: Soft-Delete (deleted_at); bestehende Kurs-Kopien bleiben (CC0).

Zugriff: nur globale Rolle STAFF/ADMIN (sehen, liken, übernehmen in Kurse,
in denen man PROF/TUTOR ist). Teilen nur als PROF des Quellkurses (bzw. ADMIN).
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func
from sqlmodel import Session, select

from config import GALLERY_DIR, MEDIA_DIR
from database.models import (
    ContentVersion,
    Course,
    CourseMedia,
    CourseRole,
    GalleryImport,
    GalleryItem,
    GalleryLike,
    GlobalUserRole,
    User,
    UserCourse,
)
from services import media_service, version_service
from services.i18n import tr
from services.timeutil import utc_iso

MEDIA_TYPES = ("applet", "image", "video")
SORTS = ("popular", "imports", "newest", "updated")
_STAFF_ROLES = (CourseRole.PROF, CourseRole.TUTOR)


# ─── Zugriff ──────────────────────────────────────────────────────

def can_use_gallery(session: Session, user: User) -> bool:
    """Gallery nur für Lehrende: globale Rolle STAFF oder ADMIN."""
    return user.role in (GlobalUserRole.ADMIN, GlobalUserRole.STAFF)


def require_gallery_user(session: Session, user: User) -> None:
    if not can_use_gallery(session, user):
        raise HTTPException(403, tr("The gallery is only available to lecturers."))


def can_manage(user: User, item: GalleryItem) -> bool:
    return user.role == GlobalUserRole.ADMIN or item.owner_id == user.id


def import_targets(session: Session, user: User) -> list[dict]:
    """Kurse, in die der User übernehmen darf (PROF/TUTOR, nicht gelöscht)."""
    rows = session.exec(
        select(UserCourse, Course)
        .join(Course, Course.id == UserCourse.course_id)
        .where(
            UserCourse.user_id == user.id,
            UserCourse.role_in_course.in_(_STAFF_ROLES),  # type: ignore[attr-defined]
        )
        .order_by(UserCourse.id.desc())  # type: ignore[attr-defined]
    ).all()
    return [
        {"id": c.id, "name": c.name, "short_info": c.short_info, "role": uc.role_in_course.value}
        for uc, c in rows
    ]


def can_import_into(session: Session, user: User, course_id: int) -> bool:
    if user.role == GlobalUserRole.ADMIN:
        return session.get(Course, course_id) is not None
    return any(t["id"] == course_id for t in import_targets(session, user))


# ─── Dateien ──────────────────────────────────────────────────────

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gallery_path(item: GalleryItem) -> Path:
    return GALLERY_DIR / item.file_path


def resolve_gallery_file(filename: str) -> Optional[Path]:
    if not media_service._FILENAME_RE.match(filename):
        return None
    p = (GALLERY_DIR / filename).resolve()
    if not p.is_relative_to(GALLERY_DIR.resolve()):
        return None
    return p if p.is_file() else None


def item_url(item: GalleryItem) -> str:
    # ?v= als Cache-Buster: Updates schreiben eine neue Datei, aber sicher ist sicher
    return f"/gallery/media/{item.file_path}?v={item.version}"


def _media_file(media: CourseMedia) -> Path:
    p = (MEDIA_DIR / media.file_path).resolve()
    if not p.is_relative_to(MEDIA_DIR.resolve()) or not p.is_file():
        raise HTTPException(404, tr("File of the media item not found."))
    return p


def _copy_to_gallery(src: Path) -> str:
    name = f"{uuid.uuid4().hex}{src.suffix.lower()}"
    shutil.copyfile(src, GALLERY_DIR / name)
    return name


def _delete_gallery_file(filename: str) -> None:
    p = resolve_gallery_file(filename)
    if p:
        try:
            p.unlink()
        except OSError:
            pass


# ─── Credits ──────────────────────────────────────────────────────

def _origin_import(session: Session, media_id: int) -> Optional[GalleryImport]:
    """Stammt das Kurs-Medium aus der Gallery? (jüngste Übernahme)"""
    return session.exec(
        select(GalleryImport)
        .where(GalleryImport.media_id == media_id)
        .order_by(GalleryImport.id.desc())  # type: ignore[attr-defined]
    ).first()


def compute_credits(session: Session, media: CourseMedia, sharer: User,
                    existing: Optional[list] = None) -> list[int]:
    """Autoren: Vorlage (falls aus der Gallery) → Ersteller → alle aus der
    Versions-History → teilende Person. Reihenfolge bleibt, keine Duplikate."""
    ids: list[int] = list(existing or [])
    imp = _origin_import(session, media.id)  # type: ignore[arg-type]
    if imp:
        parent = session.get(GalleryItem, imp.item_id)
        if parent:
            ids += list(parent.credits or [])
    ids.append(media.created_by)
    ids += session.exec(
        select(ContentVersion.created_by)
        .where(ContentVersion.entity_type == media.media_type, ContentVersion.entity_id == media.id)
        .order_by(ContentVersion.created_at)  # type: ignore[arg-type]
    ).all()
    ids.append(sharer.id)  # type: ignore[arg-type]
    out: list[int] = []
    for i in ids:
        if i is not None and i not in out:
            out.append(i)
    return out


def _user_names(session: Session, ids: set[int]) -> dict[int, dict]:
    if not ids:
        return {}
    users = session.exec(select(User).where(User.id.in_(ids))).all()  # type: ignore[attr-defined]
    return {u.id: {"id": u.id, "name": u.name, "username": u.username} for u in users}  # type: ignore[misc]


# ─── Serialisierung ───────────────────────────────────────────────

def _stats(session: Session, ids: list[int], viewer: User) -> tuple[dict, dict, set]:
    if not ids:
        return {}, {}, set()
    likes = dict(session.exec(
        select(GalleryLike.item_id, func.count())
        .where(GalleryLike.item_id.in_(ids))  # type: ignore[attr-defined]
        .group_by(GalleryLike.item_id)
    ).all())
    imports = dict(session.exec(
        select(GalleryImport.item_id, func.count(func.distinct(GalleryImport.course_id)))
        .where(GalleryImport.item_id.in_(ids))  # type: ignore[attr-defined]
        .group_by(GalleryImport.item_id)
    ).all())
    mine = set(session.exec(
        select(GalleryLike.item_id).where(
            GalleryLike.item_id.in_(ids), GalleryLike.user_id == viewer.id  # type: ignore[attr-defined]
        )
    ).all())
    return likes, imports, mine


def serialize(session: Session, items: list[GalleryItem], viewer: User) -> list[dict]:
    ids = [i.id for i in items]
    likes, imports, mine = _stats(session, ids, viewer)  # type: ignore[arg-type]
    user_ids = {i.owner_id for i in items} | {u for i in items for u in (i.credits or [])}
    names = _user_names(session, user_ids)
    course_ids = {i.source_course_id for i in items if i.source_course_id}
    courses = {
        c.id: c.name
        for c in session.exec(select(Course).where(Course.id.in_(course_ids))).all()  # type: ignore[attr-defined]
    } if course_ids else {}
    parent_ids = {i.parent_item_id for i in items if i.parent_item_id}
    parents = {
        p.id: p.title
        for p in session.exec(
            select(GalleryItem).where(GalleryItem.id.in_(parent_ids), GalleryItem.deleted_at.is_(None))  # type: ignore[attr-defined,union-attr]
        ).all()
    } if parent_ids else {}
    out = []
    for i in items:
        out.append({
            "id": i.id,
            "title": i.title,
            "description": i.description,
            "media_type": i.media_type,
            "mime_type": i.mime_type,
            "url": item_url(i),
            "version": i.version,
            "owner": names.get(i.owner_id),
            "credits": [names[u] for u in (i.credits or []) if u in names],
            "source_course": (
                {"id": i.source_course_id, "name": courses[i.source_course_id]}
                if i.source_course_id in courses else None
            ),
            "parent": {"id": i.parent_item_id, "title": parents[i.parent_item_id]} if i.parent_item_id in parents else None,
            "like_count": likes.get(i.id, 0),
            "liked": i.id in mine,
            "import_count": imports.get(i.id, 0),
            "can_manage": can_manage(viewer, i),
            "created_at": utc_iso(i.created_at),
            "updated_at": utc_iso(i.updated_at),
        })
    return out


# ─── Liste / Suche ────────────────────────────────────────────────

def list_items(session: Session, viewer: User, q: Optional[str], media_type: Optional[str],
               sort: Optional[str], offset: int, limit: int) -> dict:
    """Suche: jedes Wort muss in Titel, Beschreibung, Herkunfts-Kursname oder
    Name der teilenden Person vorkommen (UND-Verknüpfung)."""
    stmt = select(GalleryItem).where(GalleryItem.deleted_at.is_(None))  # type: ignore[union-attr]
    if media_type in MEDIA_TYPES:
        stmt = stmt.where(GalleryItem.media_type == media_type)
    for word in (q or "").split()[:8]:
        like = f"%{word}%"
        course_ids = session.exec(select(Course.id).where(Course.name.ilike(like))).all()  # type: ignore[attr-defined]
        user_ids = session.exec(select(User.id).where(User.name.ilike(like))).all()  # type: ignore[attr-defined]
        stmt = stmt.where(
            GalleryItem.title.ilike(like)  # type: ignore[attr-defined]
            | GalleryItem.description.ilike(like)  # type: ignore[attr-defined]
            | GalleryItem.source_course_id.in_(course_ids or [-1])  # type: ignore[union-attr]
            | GalleryItem.owner_id.in_(user_ids or [-1])  # type: ignore[attr-defined]
        )
    items = list(session.exec(stmt).all())
    likes, imports, _ = _stats(session, [i.id for i in items], viewer)  # type: ignore[misc]
    if sort == "popular":
        items.sort(key=lambda i: (likes.get(i.id, 0), imports.get(i.id, 0), i.id), reverse=True)
    elif sort == "imports":
        items.sort(key=lambda i: (imports.get(i.id, 0), likes.get(i.id, 0), i.id), reverse=True)
    elif sort == "updated":
        items.sort(key=lambda i: (i.updated_at, i.id), reverse=True)
    else:  # newest
        items.sort(key=lambda i: (i.created_at, i.id), reverse=True)
    total = len(items)
    page = items[max(0, offset):max(0, offset) + limit]
    return {"items": serialize(session, page, viewer), "total": total,
            "has_more": offset + len(page) < total}


def get_active(session: Session, item_id: int) -> GalleryItem:
    item = session.get(GalleryItem, item_id)
    if not item or item.deleted_at:
        raise HTTPException(404, tr("Gallery item not found."))
    return item


# ─── Teilen / Update ──────────────────────────────────────────────

def _shared_item_for(session: Session, media_id: int) -> Optional[GalleryItem]:
    return session.exec(
        select(GalleryItem).where(
            GalleryItem.source_media_id == media_id,
            GalleryItem.deleted_at.is_(None),  # type: ignore[union-attr]
        )
    ).first()


def _duplicate_of(session: Session, content_hash: str, exclude_id: Optional[int] = None) -> Optional[GalleryItem]:
    stmt = select(GalleryItem).where(
        GalleryItem.content_hash == content_hash,
        GalleryItem.deleted_at.is_(None),  # type: ignore[union-attr]
    )
    if exclude_id:
        stmt = stmt.where(GalleryItem.id != exclude_id)
    return session.exec(stmt).first()


def share_status(session: Session, user: User, media: CourseMedia) -> dict:
    """Infos für den Teilen-Dialog."""
    if media.media_type not in MEDIA_TYPES:
        raise HTTPException(400, tr("This media type cannot be shared."))
    item = _shared_item_for(session, media.id)  # type: ignore[arg-type]
    h = _sha256(_media_file(media))
    dup = _duplicate_of(session, h, exclude_id=item.id if item else None)
    imp = _origin_import(session, media.id)  # type: ignore[arg-type]
    parent = session.get(GalleryItem, imp.item_id) if imp else None
    credits = compute_credits(session, media, user, item.credits if item else None)
    names = _user_names(session, set(credits))
    return {
        "item": serialize(session, [item], user)[0] if item else None,
        "unchanged": bool(item and item.content_hash == h),
        "duplicate_of": serialize(session, [dup], user)[0] if dup else None,
        "parent": {"id": parent.id, "title": parent.title} if parent and not parent.deleted_at else None,
        "credits": [names[u] for u in credits if u in names],
    }


def share(session: Session, user: User, media: CourseMedia, title: str, description: str) -> tuple[GalleryItem, bool]:
    """Neu teilen bzw. (Owner/Admin) bestehenden Eintrag aktualisieren.
    Returns: (item, created)."""
    if media.media_type not in MEDIA_TYPES:
        raise HTTPException(400, tr("This media type cannot be shared."))
    title = (title or "").strip()[:300]
    description = (description or "").strip()[:2000]
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))
    if not description:
        raise HTTPException(400, tr("Please provide a description (important for search)."))
    src = _media_file(media)
    h = _sha256(src)
    item = _shared_item_for(session, media.id)  # type: ignore[arg-type]
    dup = _duplicate_of(session, h, exclude_id=item.id if item else None)
    if dup:
        raise HTTPException(409, tr("This media item is already in the gallery: “{title}”.", title=dup.title))
    now = datetime.now()

    if item:
        if not can_manage(user, item):
            raise HTTPException(403, tr("Only the person who shared the media item (or an admin) may update it."))
        if item.content_hash != h:
            old = item.file_path
            item.file_path = _copy_to_gallery(src)
            _delete_gallery_file(old)
            item.content_hash = h
            item.file_size = src.stat().st_size
            item.mime_type = media.mime_type
            item.version += 1
        item.title, item.description = title, description
        item.credits = compute_credits(session, media, user, item.credits)
        item.updated_at = item.rights_accepted_at = now
        session.add(item)
        session.commit()
        session.refresh(item)
        return item, False

    imp = _origin_import(session, media.id)  # type: ignore[arg-type]
    item = GalleryItem(
        title=title,
        description=description,
        media_type=media.media_type,
        mime_type=media.mime_type,
        file_path=_copy_to_gallery(src),
        file_size=src.stat().st_size,
        content_hash=h,
        owner_id=user.id,  # type: ignore[arg-type]
        credits=compute_credits(session, media, user),
        source_course_id=media.course_id,
        source_media_id=media.id,
        parent_item_id=imp.item_id if imp else None,
        created_at=now, updated_at=now, rights_accepted_at=now,
    )
    session.add(item)
    session.commit()
    session.refresh(item)
    return item, True


# ─── Übernehmen ───────────────────────────────────────────────────

def import_item(session: Session, user: User, item: GalleryItem, course_id: int) -> tuple[CourseMedia, bool]:
    """Gallery-Medium in die Medienbibliothek eines Kurses kopieren.
    Gibt es dort schon eine identische Datei, wird diese wiederverwendet.
    Returns: (media, created)."""
    src = gallery_path(item)
    if not src.is_file():
        raise HTTPException(404, tr("Gallery file not found."))
    media = None
    for cand in session.exec(
        select(CourseMedia).where(CourseMedia.course_id == course_id, CourseMedia.content_hash == item.content_hash)
    ).all():
        p = MEDIA_DIR / cand.file_path
        if p.is_file() and _sha256(p) == item.content_hash:  # Hash in der DB kann nach Edits veraltet sein
            media = cand
            break
    created = media is None
    if created:
        name = f"{uuid.uuid4().hex}{src.suffix.lower()}"
        shutil.copyfile(src, media_service.media_dir_for_course(course_id) / name)
        media = CourseMedia(
            course_id=course_id,
            title=item.title,
            file_path=f"course_{course_id}/{name}",
            media_type=item.media_type,
            mime_type=item.mime_type,
            file_size=item.file_size,
            content_hash=item.content_hash,
            llm_description=item.description,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(media)
        session.commit()
        session.refresh(media)
        if media.media_type in ("applet", "image"):
            version_service.mark_created(session, user, media.media_type, media.id, name=tr("Imported from gallery"))  # type: ignore[arg-type]
    session.add(GalleryImport(
        item_id=item.id, item_version=item.version, user_id=user.id,  # type: ignore[arg-type]
        course_id=course_id, media_id=media.id,  # type: ignore[arg-type]
    ))
    session.commit()
    return media, created  # type: ignore[return-value]


# ─── Likes / Metadaten / Zurückziehen ─────────────────────────────

def toggle_like(session: Session, user: User, item: GalleryItem) -> bool:
    like = session.exec(
        select(GalleryLike).where(GalleryLike.item_id == item.id, GalleryLike.user_id == user.id)
    ).first()
    if like:
        session.delete(like)
    else:
        session.add(GalleryLike(item_id=item.id, user_id=user.id))  # type: ignore[arg-type]
    session.commit()
    return like is None


def shared_media_ids(session: Session, media_ids: list[int]) -> dict[int, int]:
    """Kurs-Medium-ID → aktive Gallery-Item-ID (Badge in der Medienbibliothek)."""
    if not media_ids:
        return {}
    rows = session.exec(
        select(GalleryItem.source_media_id, GalleryItem.id).where(
            GalleryItem.source_media_id.in_(media_ids),  # type: ignore[union-attr]
            GalleryItem.deleted_at.is_(None),  # type: ignore[union-attr]
        )
    ).all()
    return {m: i for m, i in rows}
