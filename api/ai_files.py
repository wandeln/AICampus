"""
Files of the AI workspace: attachments in the chat + file view in the settings.

  POST   /api/ai/workspace/attachments     Upload for a chat message → {path}
  GET    /api/ai/workspace/files           File tree
  POST   /api/ai/workspace/files           Create a text file
  GET    /api/ai/workspace/files/{path}    Content (also linked by the assistant)
  PUT    /api/ai/workspace/files/{path}    Save a text file
  DELETE /api/ai/workspace/files/{path}    Delete a file
  POST   /api/ai/workspace/files/move      Move/rename
  POST   /api/ai/workspace/upload          Upload to a path
  …      /api/ai/workspace/folders…        Same for folders
  POST   /api/ai/workspace/reset           Delete container, files and AI context

Same interface as the workspace tasks (js/workspace.js). The files belong to
the user alone; the folder .ai (sessions of the assistant) stays hidden.
"""

import asyncio
import mimetypes
import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel
from sqlmodel import Session

from api.ai import ai_user as _chat_user, safe_path
from database.base import engine
from database.models import User
from services import ai_chat, ai_workspace
from services.compute_client import ComputeAgentError
from services.i18n import tr

router = APIRouter(prefix="/api/ai/workspace", tags=["AI"])

MAX_BYTES = 50 * 1024 * 1024  # = compute_agent MAX_FILE_SIZE
_INLINE = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf"}


def ai_user(user: User = Depends(_chat_user)) -> User:
    if not ai_workspace.allowed(user):
        raise HTTPException(403, tr("The AI assistant is not enabled for you."))
    return user


class FileIn(BaseModel):
    path: str = ""
    content: str = ""


class MoveIn(BaseModel):
    src: str
    dst: str


async def _files(user: User, call):
    """call(client, key) in a thread; agent errors → HTTP errors."""
    def work():
        with Session(engine) as session:
            return ai_workspace.with_files(session, user_id, call)

    user_id = user.id
    try:
        return await asyncio.to_thread(work)
    except ComputeAgentError as e:
        raise HTTPException(502 if e.status == 500 else e.status, e.message)


async def _write(user: User, path: str, data: bytes) -> dict:
    if len(data) > MAX_BYTES:
        raise HTTPException(413, tr("File too large (max. 50 MB)."))
    p = safe_path(path)
    await _files(user, lambda client, key: client.write_file(key, quote(p), data))
    return {"ok": True, "path": p, "size": len(data)}


def _tree(client, key: str) -> tuple[list[dict], list[str]]:
    hidden = (".ai", ".ai/")
    files = [f for f in client.list_files(key) if not f["path"].startswith(hidden[1])]
    dirs = [d for d in client.list_dirs(key) if d != hidden[0] and not d.startswith(hidden[1])]
    return files, dirs


@router.post("/attachments")
async def upload_attachment(file: UploadFile = File(...), user: User = Depends(ai_user)):
    """Save under uploads/ with a free name → {path, size}."""
    data = await file.read(MAX_BYTES + 1)
    name = re.sub(r"[^\w.() -]+", "_", (file.filename or "").replace("\\", "/").split("/")[-1]).strip(" .")
    stem, dot, ext = (name or "file").rpartition(".")
    stem, ext = (stem[:100], dot + ext[:20]) if stem else (ext[:100], "")
    files, _dirs = await _files(user, _tree)
    taken = {f["path"] for f in files}
    path, n = f"uploads/{stem}{ext}", 1
    while path in taken:
        n += 1
        path = f"uploads/{stem} ({n}){ext}"
    return await _write(user, path, data)


@router.get("/files")
async def list_files(response: Response, user: User = Depends(ai_user)):
    files, dirs = await _files(user, _tree)
    response.headers["Cache-Control"] = "no-store"
    return {"files": [{**f, "access": "edit"} for f in files],
            "folders": [{"path": d, "access": "edit", "own": None} for d in dirs]}


@router.post("/files")
async def create_file(data: FileIn, user: User = Depends(ai_user)):
    return await _write(user, data.path, data.content.encode())


@router.post("/files/move")
@router.post("/folders/move")
async def move(data: MoveIn, user: User = Depends(ai_user)):
    src, dst = safe_path(data.src), safe_path(data.dst)
    if dst == src or dst.startswith(src + "/"):
        raise HTTPException(400, tr("A folder cannot be moved into itself."))
    await _files(user, lambda client, key: client.move_file(key, src, dst))
    return {"ok": True, "path": dst}


@router.get("/files/{path:path}")
async def read_file(path: str, user: User = Depends(ai_user)):
    p = safe_path(path)
    data = await _files(user, lambda client, key: client.read_file(key, quote(p)))
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    mime = mimetypes.guess_type(p)[0]
    if mime not in _INLINE:  # never as HTML/SVG: it would run on our origin
        binary = b"\x00" in data[:1024]
        mime = "application/octet-stream" if binary else "text/plain; charset=utf-8"
        if binary:
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(p.split('/')[-1])}"
    return Response(data, media_type=mime, headers=headers)


@router.put("/files/{path:path}")
async def save_file(path: str, data: FileIn, user: User = Depends(ai_user)):
    return await _write(user, path, data.content.encode())


@router.delete("/files/{path:path}")
@router.delete("/folders/{path:path}")
async def delete_path(path: str, user: User = Depends(ai_user)):
    p = safe_path(path)
    await _files(user, lambda client, key: client.delete_file(key, quote(p)))
    return {"ok": True}


@router.post("/folders")
async def create_folder(data: FileIn, user: User = Depends(ai_user)):
    p = safe_path(data.path)
    await _files(user, lambda client, key: client.create_dir(key, p))
    return {"ok": True, "path": p}


@router.post("/upload")
async def upload_file(file: UploadFile = File(...), path: str = Form(...), user: User = Depends(ai_user)):
    return await _write(user, path, await file.read(MAX_BYTES + 1))


@router.post("/reset")
async def reset(user: User = Depends(ai_user)):
    """Everything in the workspace is deleted; the chats stay readable."""
    try:
        await ai_chat.reset_workspace(user.id)
    except ComputeAgentError as e:
        raise HTTPException(502 if e.status == 500 else e.status, e.message)
    return {"ok": True}
