"""
Course references (BibTeX-style library): CRUD + BibTeX import (PROF/TUTOR/Admin).

References are cited in Markdown content via @cite:{key} / @citet:{key} / @citep:{key}.
Resolution, numbering (stable course-wide = display_order) and the
bibliography are rendered by the client renderer (static/js/markdown-renderer.js);
the data source is the "references" field of the script-refmap endpoint (api/script.py).
"""

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session, delete, select

from database.base import get_session
from database.models import ContentVersion, CourseReference, CourseRole, User
from services import bibtex as bib
from services.i18n import tr
from services import notifications
from services import version_service
from services.auth_service import require_course_access
from services.timeutil import utc_iso

router = APIRouter(prefix="/api", tags=["Quellen"])

_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")  # @cite:{key} syntax does not allow ':' or similar


class ReferenceBody(BaseModel):
    key: str = ""
    entry_type: str = "misc"
    authors: list | str = ""  # List OR separator string ("and" / comma)
    title: str = ""
    year: str = ""
    venue: str = ""
    detail: str = ""
    address: str = ""
    doi: str = ""
    url: str = ""
    note: str = ""
    description: str = ""


class BibImportBody(BaseModel):
    bibtex: str


# ─── Helpers ─────────────────────────────────────────────────────────


def _next_order(session: Session, course_id: int) -> int:
    rows = session.exec(
        select(CourseReference.display_order)
        .where(CourseReference.course_id == course_id)
    ).all()
    return (max(rows) + 1) if rows else 0


def _apply_fields(ref: CourseReference, body: ReferenceBody) -> None:
    ref.key = body.key.strip()
    ref.entry_type = (body.entry_type or "misc").strip()[:50]
    ref.authors = bib.split_authors(body.authors) if isinstance(body.authors, str) else (
        [str(a).strip() for a in body.authors if str(a).strip()]
    )
    ref.title = body.title.strip()[:500]
    ref.year = body.year.strip()[:10]
    ref.venue = body.venue.strip()[:300]
    ref.detail = body.detail.strip()[:200]
    ref.address = body.address.strip()[:200]
    ref.doi = body.doi.strip()[:200]
    ref.url = body.url.strip()[:500]
    ref.note = body.note.strip()[:500]
    ref.description = (body.description or "").strip()


def _ref_to_dict(r: CourseReference) -> dict:
    return {
        "id": r.id,
        "key": r.key,
        "entry_type": r.entry_type,
        "authors": r.authors or [],
        "authors_display": " & ".join(r.authors or []),
        "title": r.title or "",
        "year": r.year or "",
        "venue": r.venue or "",
        "detail": r.detail or "",
        "address": r.address or "",
        "doi": r.doi or "",
        "url": r.url or "",
        "note": r.note or "",
        "description": r.description or "",
        "display_order": r.display_order,
        "entry": bib.format_entry(
            r.authors or [], r.title or "", r.year or "",
            r.venue or "", r.detail or "", r.doi or "", r.url or "",
        ),
        "created_at": utc_iso(r.created_at),
    }


def _get_ref(session: Session, course_id: int, ref_id: int) -> CourseReference:
    ref = session.get(CourseReference, ref_id)
    if not ref or ref.course_id != course_id:
        raise HTTPException(404, tr("Reference not found."))
    return ref


# ─── Endpoints ──────────────────────────────────────────────────────


@router.get("/courses/{course_id}/references")
async def list_references(
    course_id: int,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """All references of the course (order = citation number)."""
    refs = session.exec(
        select(CourseReference)
        .where(CourseReference.course_id == course_id)
        .order_by(CourseReference.display_order.asc())  # type: ignore[attr-defined]
        .order_by(CourseReference.id.asc())  # type: ignore[attr-defined]
    ).all()
    return [_ref_to_dict(r) for r in refs]


@router.post("/courses/{course_id}/references")
async def create_reference(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Create a new reference (manually)."""
    user, _ = user_and_course
    body = ReferenceBody(**(await request.json()))
    key = (body.key or "").strip()
    if not _KEY_RE.fullmatch(key):
        raise HTTPException(
            400, tr("Invalid reference key (allowed: letters, digits, _ and -).")
        )
    exists = session.exec(
        select(CourseReference)
        .where(CourseReference.course_id == course_id)
        .where(CourseReference.key == key)
    ).first()
    if exists:
        raise HTTPException(409, tr("The key '{key}' already exists in this course.", key=key))

    ref = CourseReference(
        course_id=course_id, created_by=user.id,  # type: ignore[arg-type]
        display_order=_next_order(session, course_id),
    )
    _apply_fields(ref, body)
    session.add(ref)
    session.commit()
    session.refresh(ref)
    version_service.mark_created(session, user, "reference", ref.id)
    return _ref_to_dict(ref)


@router.put("/courses/{course_id}/references/{ref_id}")
async def update_reference(
    course_id: int,
    ref_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Edit reference (all fields, incl. key)."""
    ref = _get_ref(session, course_id, ref_id)
    body = ReferenceBody(**(await request.json()))
    new_key = (body.key or "").strip()
    if not _KEY_RE.fullmatch(new_key):
        raise HTTPException(
            400, tr("Invalid reference key (allowed: letters, digits, _ and -).")
        )
    if new_key != ref.key:
        clash = session.exec(
            select(CourseReference)
            .where(CourseReference.course_id == course_id)
            .where(CourseReference.key == new_key)
        ).first()
        if clash:
            raise HTTPException(409, tr("The key '{key}' already exists in this course.", key=new_key))
    _apply_fields(ref, body)
    session.add(ref)
    session.commit()
    session.refresh(ref)
    # Live update: open script/slides previews refresh the refmap
    # (otherwise citations only resolve after a reload).
    notifications.push_content_updated(session, course_id, "reference", ref_id)
    return _ref_to_dict(ref)


@router.delete("/courses/{course_id}/references/{ref_id}")
async def delete_reference(
    course_id: int,
    ref_id: int,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Delete reference (existing @cite: references in the content show ❓)."""
    ref = _get_ref(session, course_id, ref_id)
    key = ref.key
    # Also clean up the reference's version history
    session.exec(delete(ContentVersion)
                 .where(ContentVersion.entity_type == "reference")
                 .where(ContentVersion.entity_id == ref_id))
    session.delete(ref)
    session.commit()
    # Live update: citations in open previews now show ❓.
    notifications.push_content_updated(session, course_id, "reference", ref_id)
    return {"message": tr("Reference '{key}' deleted.", key=key)}


@router.patch("/courses/{course_id}/references/reorder")
async def reorder_references(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Change the order of the references (PROF/TUTOR only).

    CAUTION: citation numbers = position in the order —
    moving one therefore changes the numbers of all references.
    """
    body = await request.json()
    ref_ids = body.get("reference_ids", [])
    if not ref_ids:
        return {"message": tr("No references to move specified.")}
    for rid in ref_ids:
        ref = session.get(CourseReference, rid)
        if not ref or ref.course_id != course_id:
            raise HTTPException(400, tr("Reference {id} does not belong to this course.", id=rid))
    for idx, rid in enumerate(ref_ids):
        ref = session.get(CourseReference, rid)
        if ref:
            ref.display_order = idx
            session.add(ref)
    session.commit()
    # Live update: numbers = position → all citations have changed.
    # entity_id is ignored by the client (trigger only).
    notifications.push_content_updated(session, course_id, "reference", int(ref_ids[0]))
    return {"message": tr("Reference order updated.")}


@router.post("/courses/{course_id}/references/import-bibtex")
async def import_bibtex(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Read pasted BibTeX; existing keys are skipped."""
    user, _ = user_and_course
    body = BibImportBody(**(await request.json()))
    entries = bib.parse_bibtex(body.bibtex or "")
    imported = 0
    skipped = 0
    errors: list[str] = []
    created_refs: list[CourseReference] = []
    order = _next_order(session, course_id)
    for e in entries:
        key = e["key"]
        if not _KEY_RE.fullmatch(key):
            errors.append(
                tr("'{key}': invalid key (allowed: letters, digits, _ and -) — skipped.", key=key)
            )
            continue
        exists = session.exec(
            select(CourseReference)
            .where(CourseReference.course_id == course_id)
            .where(CourseReference.key == key)
        ).first()
        if exists:
            skipped += 1
            continue
        data = bib.entry_to_reference(e)
        ref = CourseReference(
            course_id=course_id, created_by=user.id, key=key,  # type: ignore[arg-type]
            display_order=order, **data,
        )
        session.add(ref)
        created_refs.append(ref)
        order += 1
        imported += 1
    session.commit()
    for r in created_refs:
        version_service.mark_created(session, user, "reference", r.id)
    return {
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
        "message": (
            tr("{n} references imported, {skipped} skipped (key already exists).", n=imported, skipped=skipped)
            if skipped else tr("{n} references imported.", n=imported)
        ),
    }
