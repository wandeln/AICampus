"""
Zusatzmaterialien (Info-Tab): Dateien + Ordner je Kurs.

  GET    /api/courses/{cid}/files                  Liste (flach, Client baut Baum)
  POST   /api/courses/{cid}/files/folders          Ordner anlegen       (PROF/TUTOR)
  POST   /api/courses/{cid}/files/upload           1 Datei hochladen    (PROF/TUTOR)
  PATCH  /api/courses/{cid}/files/{id}             umbenennen           (PROF/TUTOR)
  PUT    /api/courses/{cid}/files/arrange          verschieben/sortieren (PROF/TUTOR)
  DELETE /api/courses/{cid}/files/{id}             Soft Delete inkl. Unterbaum
  GET    /api/courses/{cid}/files/{id}/{name}      Download (Mitglieder; ?download=1 erzwingt Speichern)
  GET    /api/courses/{cid}/files/zip[?folder_id=] Ordner / alle Zusatzmaterialien als Zip

Plan: docs/LLM-plans/course-files.md
"""

import mimetypes
import os
import tempfile
import uuid
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from sqlmodel import Session, select

from config import UPLOAD_MAX_FILE_BYTES
from database.base import get_session
from database.models import Course, CourseFile, CourseFileDownload, CourseRole, User, UserCourse
from services import course_files_service as cfs
from services import notifications
from services.auth_service import require_course_access
from services.i18n import tr

router = APIRouter(prefix="/api", tags=["Zusatzmaterialien"])

_ANY = require_course_access(CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)
_EDIT = require_course_access(CourseRole.PROF, CourseRole.TUTOR)


def _node(session: Session, course_id: int, file_id: int) -> CourseFile:
    f = session.get(CourseFile, file_id)
    if not f or f.course_id != course_id:
        raise HTTPException(404, tr("Entry not found."))
    return f


def _folder_id(session: Session, course_id: int, parent_id: Optional[int]) -> Optional[int]:
    """parent_id validieren (None = oberste Ebene)."""
    if parent_id is None:
        return None
    f = _node(session, course_id, parent_id)
    if not f.is_folder:
        raise HTTPException(400, tr("Target is not a folder."))
    return f.id


def _changed(session: Session, course_id: int) -> None:
    notifications.push_content_updated(session, course_id, "course_files", 0)


@router.get("/courses/{course_id}/files")
async def list_files(
    course_id: int,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_ANY),
):
    return [cfs.to_dict(f) for f in cfs.all_nodes(session, course_id)]


@router.post("/courses/{course_id}/files/folders")
async def create_folder(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    body = await request.json()
    name = cfs.clean_name(body.get("name"))
    if not name:
        raise HTTPException(400, tr("Please enter a name."))
    parent_id = _folder_id(session, course_id, body.get("parent_id"))
    folder = CourseFile(
        course_id=course_id, parent_id=parent_id, is_folder=True, mime="",
        name=cfs.unique_name(session, course_id, parent_id, name),
        sort_order=cfs.next_order(session, course_id, parent_id), created_by=uc[0].id,
    )
    session.add(folder)
    session.commit()
    session.refresh(folder)
    _changed(session, course_id)
    return cfs.to_dict(folder)


@router.post("/courses/{course_id}/files/upload")
async def upload_file(
    course_id: int,
    file: UploadFile = File(...),
    parent_id: Optional[int] = Form(None),
    path: str = Form(""),   # relativer Pfad beim Ordner-Upload, z. B. „Woche 1/blatt.pdf"
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    user = uc[0]
    parts = [cfs.clean_name(p) for p in (path or file.filename or "").split("/")]
    parts = [p for p in parts if p]
    name = parts[-1] if parts else cfs.clean_name(file.filename)
    if not name:
        raise HTTPException(400, tr("Invalid file name."))

    # Erst auf Disk streamen (Größenlimit), dann DB-Zeile anlegen
    d = cfs.course_dir(course_id)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".upload_{uuid.uuid4().hex}"
    size = 0
    try:
        with tmp.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > UPLOAD_MAX_FILE_BYTES:
                    raise HTTPException(
                        413, tr("“{name}” is too large (max. {mb} MB).", name=name, mb=UPLOAD_MAX_FILE_BYTES // (1024 * 1024)))
                out.write(chunk)

        pid = _folder_id(session, course_id, parent_id)
        for folder_name in parts[:-1]:  # Ordnerstruktur des Uploads nachbauen
            pid = cfs.ensure_folder(session, course_id, pid, folder_name, user.id).id
        mime = mimetypes.guess_type(name)[0] or file.content_type or "application/octet-stream"
        f = CourseFile(
            course_id=course_id, parent_id=pid, is_folder=False,
            name=cfs.unique_name(session, course_id, pid, name), size=size, mime=mime[:150],
            sort_order=cfs.next_order(session, course_id, pid), created_by=user.id,
        )
        session.add(f)
        session.flush()
        tmp.replace(cfs.blob_path(f))
        session.commit()
        session.refresh(f)
    finally:
        tmp.unlink(missing_ok=True)
    _changed(session, course_id)
    return cfs.to_dict(f)


@router.patch("/courses/{course_id}/files/{file_id}")
async def rename_file(
    course_id: int,
    file_id: int,
    request: Request,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    f = _node(session, course_id, file_id)
    name = cfs.clean_name((await request.json()).get("name"))
    if not name:
        raise HTTPException(400, tr("Please enter a name."))
    if name != f.name:
        f.name = cfs.unique_name(session, course_id, f.parent_id, name)
        if not f.is_folder:
            f.mime = (mimetypes.guess_type(f.name)[0] or f.mime)[:150]
        f.updated_at = datetime.now()
        session.add(f)
        session.commit()
        session.refresh(f)
        _changed(session, course_id)
    return cfs.to_dict(f)


@router.put("/courses/{course_id}/files/arrange")
async def arrange_files(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    """Neue Reihenfolge eines Ordners: alle `ids` landen (in dieser
    Reihenfolge) in `parent_id` — Verschieben + Sortieren in einem."""
    body = await request.json()
    parent_id = _folder_id(session, course_id, body.get("parent_id"))
    ids = [int(i) for i in body.get("ids") or []]
    nodes = cfs.all_nodes(session, course_id)
    by_id = {n.id: n for n in nodes}
    if any(i not in by_id for i in ids):
        raise HTTPException(404, tr("Entry not found."))
    for i in ids:
        if parent_id is not None and by_id[i].is_folder and parent_id in cfs.subtree_ids(nodes, i):
            raise HTTPException(400, tr("A folder cannot be moved into itself."))
    for pos, i in enumerate(ids, start=1):
        n = by_id[i]
        n.parent_id, n.sort_order = parent_id, pos
        session.add(n)
    session.commit()
    _changed(session, course_id)
    return {"ok": True}


@router.delete("/courses/{course_id}/files/{file_id}")
async def delete_file(
    course_id: int,
    file_id: int,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    f = _node(session, course_id, file_id)
    n = cfs.soft_delete_subtree(session, f)
    _changed(session, course_id)
    return {"deleted": n}


@router.get("/courses/{course_id}/files/zip")
async def download_zip(
    course_id: int,
    folder_id: Optional[int] = None,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_ANY),
):
    """Ordner (folder_id) oder alle Zusatzmaterialien als Zip (temporär auf Disk)."""
    if folder_id is not None:
        name = _node(session, course_id, _folder_id(session, course_id, folder_id)).name
    else:
        name = tr("Files {course}", course=session.get(Course, course_id).name)
    nodes = cfs.all_nodes(session, course_id)
    d = cfs.course_dir(course_id)
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".zip_", dir=d)
    os.close(fd)
    try:
        files = await run_in_threadpool(cfs.write_zip, nodes, folder_id, Path(tmp))
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise
    for f in files:
        _track_download(session, uc[0], f)
    return FileResponse(
        tmp, media_type="application/zip", filename=f"{cfs.clean_name(name) or tr('Files')}.zip",
        background=BackgroundTask(Path(tmp).unlink, missing_ok=True),
    )


@router.get("/courses/{course_id}/files/{file_id}/{filename:path}")
async def download_file(
    course_id: int,
    file_id: int,
    filename: str,
    download: bool = False,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_ANY),
):
    f = _node(session, course_id, file_id)
    p = cfs.blob_path(f)
    if f.is_folder or not p.is_file():
        raise HTTPException(404, tr("File not found."))
    _track_download(session, uc[0], f)
    return FileResponse(
        p, media_type=f.mime or "application/octet-stream", filename=f.name,
        content_disposition_type="inline" if cfs.is_inline(f.mime) and not download else "attachment",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=300"},
    )


def _track_download(session: Session, user: User, f: CourseFile) -> None:
    """Nur Studierende zählen; Dedupe 10 min (PDF-Viewer lädt per Range-Requests)."""
    member = session.exec(
        select(UserCourse).where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == f.course_id)
    ).first()
    if not member or member.role_in_course != CourseRole.STUDENT:
        return
    since = datetime.now() - timedelta(minutes=10)
    if session.exec(
        select(CourseFileDownload.id)
        .where(CourseFileDownload.user_id == user.id)
        .where(CourseFileDownload.file_id == f.id)
        .where(CourseFileDownload.created_at >= since)
    ).first():
        return
    session.add(CourseFileDownload(course_id=f.course_id, file_id=f.id, user_id=user.id))
    session.commit()
