"""
AI assistant: chat API for the browser + LLM proxy for the user containers.

  GET    /api/ai/chats                   Chats (newest first)
  POST   /api/ai/messages                Send a message (without chat_id: new chat)
  GET    /api/ai/chats/{id}/messages     History
  GET    /api/ai/chats/{id}/stream       Live output of the running answer (SSE)
  POST   /api/ai/chats/{id}/stop         Stop the running answer
  PATCH  /api/ai/chats/{id}              Rename
  DELETE /api/ai/chats/{id}              Delete
  DELETE /api/ai/chats                   Delete all
  GET    /api/ai/task-courses?ids=       Courses of tasks (@task:ID in the chat)
  POST   /api/ai/undo/{version_id}       Undo an edit of the assistant

  GET  /api/ai/llm/v1/models             Configured model
  POST /api/ai/llm/v1/chat/completions   OpenAI-compatible, streaming

LLM proxy auth: internal container token (services/ai_token.py). The containers
cannot reach the LLM directly (netguard) and never see its real API key; model
and endpoint always come from the settings, not from the request.
Plan: docs/LLM-plans/ai-chat-opencode.md
"""

import asyncio
import json
import logging
import posixpath
import time
from collections import Counter

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, col, delete, select

from api.mcp_context import ClientContextIn, to_row
from api.mcp_server import focus_info
from config import AI_MAX_CONCURRENT, AI_MAX_CONCURRENT_USER
from database.base import engine, get_session
from database.models import AiChat, AiMessage, ContentVersion, Task, User
from services import ai_chat, ai_token, ai_workspace, version_service
from services.auth_service import get_current_user
from services.i18n import tr
from services.settings_resolver import get_effective_llm_config
from services.timeutil import utc_iso

router = APIRouter(prefix="/api/ai", tags=["AI"])
logger = logging.getLogger(__name__)


# ─── Chat ───────────────────────────────────────────────────────────

class MessageIn(BaseModel):
    chat_id: int | None = None
    content: str = Field(default="", max_length=20_000)
    files: list[str] = Field(default=[], max_length=20)  # paths from POST /api/ai/workspace/attachments
    context: ClientContextIn | None = None  # open page + selection (js/mcp-context.js)
    timezone: str | None = Field(default=None, max_length=64)  # of the browser (IANA)


class ChatUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=200)


def ai_user(user: User = Depends(get_current_user)) -> User:
    if not ai_token.ai_allowed(user):
        raise HTTPException(403, tr("The AI assistant is not enabled for you."))
    return user


def safe_path(path: str) -> str:
    """Relative path in the AI workspace (without the folder of the AI sessions)."""
    p = posixpath.normpath(path.replace("\\", "/").lstrip("/"))
    if p == "." or p.split("/")[0] in ("..", ".ai") or not p.isprintable():
        raise HTTPException(400, tr("Invalid file path"))
    return p


def _chat(session: Session, user: User, chat_id: int) -> AiChat:
    chat = session.get(AiChat, chat_id)
    if chat is None or chat.user_id != user.id:
        raise HTTPException(404, tr("Chat not found."))
    return chat


def _chat_dict(chat: AiChat) -> dict:
    return {"id": chat.id, "title": chat.title, "unread": chat.unread,
            "running": ai_chat.running(chat.id), "updated_at": utc_iso(chat.updated_at)}


def _message_dict(m: AiMessage) -> dict:
    return {"id": m.id, "role": m.role, "parts": m.parts, "status": m.status,
            "error": m.error, "created_at": utc_iso(m.created_at)}


@router.get("/chats")
async def list_chats(session: Session = Depends(get_session), user: User = Depends(ai_user)):
    ai_chat.resume_interrupted(session, user.id)
    chats = session.exec(select(AiChat).where(AiChat.user_id == user.id)
                         .order_by(AiChat.updated_at.desc())).all()
    return [_chat_dict(c) for c in chats]


@router.post("/messages")
async def send_message(data: MessageIn, session: Session = Depends(get_session),
                       user: User = Depends(ai_user)):
    text = data.content.strip()
    files = [safe_path(f) for f in data.files]
    if files and not ai_workspace.allowed(user):
        raise HTTPException(403, tr("The AI assistant is not enabled for you."))
    if not text and not files:
        raise HTTPException(400, tr("The message is empty."))
    if data.chat_id is None:
        chat = AiChat(user_id=user.id, title=" ".join((text or files[0].split("/")[-1]).split())[:60])
        session.add(chat)
        session.flush()
    else:
        chat = _chat(session, user, data.chat_id)
        if ai_chat.running(chat.id):
            raise HTTPException(409, tr("The assistant is still answering."))
    focus = None
    if data.context and data.context.url.startswith("/courses/"):
        focus = focus_info(session, user, ai_token.AiToken(user.id), to_row(user.id, data.context))
    messages = ai_chat.send(session, user, chat, text, focus, files, data.timezone)
    return {"chat": _chat_dict(chat), "messages": [_message_dict(m) for m in messages]}


@router.get("/chats/{chat_id}/messages")
async def list_messages(chat_id: int, session: Session = Depends(get_session),
                        user: User = Depends(ai_user)):
    chat = _chat(session, user, chat_id)
    if chat.unread:
        chat.unread = False
        session.commit()
    rows = session.exec(select(AiMessage).where(AiMessage.chat_id == chat_id).order_by(AiMessage.id)).all()
    return {"chat": _chat_dict(chat), "messages": [_message_dict(m) for m in rows]}


@router.get("/chats/{chat_id}/stream")
async def stream_answer(chat_id: int, user: User = Depends(ai_user)):
    with Session(engine) as session:  # none is held while streaming
        _chat(session, user, chat_id)
    return StreamingResponse(ai_chat.stream(chat_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/chats/{chat_id}/stop")
async def stop_answer(chat_id: int, session: Session = Depends(get_session), user: User = Depends(ai_user)):
    _chat(session, user, chat_id)
    await ai_chat.stop(chat_id)
    return {"ok": True}


@router.patch("/chats/{chat_id}")
async def rename_chat(chat_id: int, data: ChatUpdate, session: Session = Depends(get_session),
                      user: User = Depends(ai_user)):
    chat = _chat(session, user, chat_id)
    chat.title = data.title.strip() or chat.title
    session.commit()
    return _chat_dict(chat)


@router.delete("/chats/{chat_id}")
async def delete_chat(chat_id: int, session: Session = Depends(get_session), user: User = Depends(ai_user)):
    """Delete the chat; its OpenCode session is removed at the next start of an answer."""
    chat = _chat(session, user, chat_id)
    await ai_chat.stop(chat_id)
    session.exec(delete(AiMessage).where(AiMessage.chat_id == chat_id))
    session.delete(chat)
    session.commit()
    return {"ok": True}


@router.delete("/chats")
async def delete_all_chats(session: Session = Depends(get_session), user: User = Depends(ai_user)):
    await ai_chat.stop_all(user.id)
    ids = session.exec(select(AiChat.id).where(AiChat.user_id == user.id)).all()
    session.exec(delete(AiMessage).where(col(AiMessage.chat_id).in_(ids)))
    session.exec(delete(AiChat).where(col(AiChat.id).in_(ids)))
    session.commit()
    return {"ok": True}


@router.get("/task-courses")
async def task_courses(ids: str = Query(max_length=1000), session: Session = Depends(get_session),
                       user: User = Depends(ai_user)):
    """{task ID: course ID} for the user's courses — the chat then loads the
    task boxes via the script-refmap of the course (which checks visibility)."""
    wanted = [int(i) for i in ids.split(",") if i.isdigit()][:100]
    rows = session.exec(select(Task.id, Task.course_id).where(col(Task.id).in_(wanted))).all()
    allowed = ai_token.course_access(session, user.id)
    return {task_id: course_id for task_id, course_id in rows if course_id in allowed}


@router.post("/undo/{version_id}")
async def undo_edit(version_id: int, force: bool = False, session: Session = Depends(get_session),
                    user: User = Depends(ai_user)):
    """Restore the state before the edit that created this version
    (409 if the element was changed again since then, unless force)."""
    version = session.get(ContentVersion, version_id)
    if version is None:
        raise HTTPException(404, tr("Version not found."))
    same = select(ContentVersion).where(ContentVersion.entity_type == version.entity_type,
                                        ContentVersion.entity_id == version.entity_id)
    before = session.exec(same.where(ContentVersion.id < version_id)
                          .order_by(ContentVersion.id.desc())).first()
    if before is None:
        raise HTTPException(404, tr("There is no earlier version."))
    if not force and session.exec(same.where(ContentVersion.id > version_id)).first():
        raise HTTPException(409, tr("The element was changed again since then."))
    version_service.restore_version(session, user, before.id)  # checks the rights
    return {"ok": True}


# ─── LLM proxy ──────────────────────────────────────────────────────

_QUEUE_TIMEOUT = 45.0   # below the usual 60 s proxy timeouts → 429, client retries
_KEEPALIVE = 15.0       # SSE comment while the model is silent (long prompts)
_MAX_BODY = 50 * 1024 * 1024
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)

# In-process limits (one uvicorn worker): protect grading/hints from the chat.
_running: Counter[int] = Counter()
_closing: set[asyncio.Task] = set()  # keeps references to the close tasks


def _authorize(request: Request) -> tuple[int, dict]:
    """→ (user_id, LLM config); own short session (none is held while streaming)."""
    with Session(engine) as session:
        token = ai_token.verify_token(
            session, request.headers.get("authorization", "").removeprefix("Bearer ").strip(), request.headers)
        if token is None:
            raise HTTPException(401, "Invalid or expired AI token")
        return token.user_id, get_effective_llm_config(session)


async def _acquire(user_id: int) -> None:
    deadline = time.monotonic() + _QUEUE_TIMEOUT
    while _running.total() >= AI_MAX_CONCURRENT or _running[user_id] >= AI_MAX_CONCURRENT_USER:
        if time.monotonic() > deadline:
            raise HTTPException(429, "AI is busy — please retry", headers={"Retry-After": "5"})
        await asyncio.sleep(0.25)
    _running[user_id] += 1


def _release(user_id: int) -> None:
    _running[user_id] -= 1
    if _running[user_id] <= 0:
        del _running[user_id]


@router.get("/llm/v1/models")
async def llm_models(request: Request):
    _user_id, cfg = _authorize(request)
    return {"object": "list", "data": [{"id": cfg["model"], "object": "model"}]}


@router.post("/llm/v1/chat/completions")
async def llm_chat(request: Request):
    user_id, cfg = _authorize(request)
    if int(request.headers.get("content-length") or 0) > _MAX_BODY:
        raise HTTPException(413, "Request too large")
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid JSON body")
    body["model"] = cfg["model"]
    stream = bool(body.get("stream"))
    if stream:
        body["stream_options"] = {"include_usage": True}

    await _acquire(user_id)
    started = time.monotonic()
    client = httpx.AsyncClient(timeout=_TIMEOUT)
    usage: dict = {}

    def finish() -> None:
        # Synchronous on purpose: after a client abort every await is cancelled
        # as well, and the slot would stay occupied forever.
        _release(user_id)
        logger.info("[AI] llm user=%s in=%s out=%s %.1fs", user_id,
                    usage.get("prompt_tokens"), usage.get("completion_tokens"),
                    time.monotonic() - started)
        task = asyncio.create_task(client.aclose())
        _closing.add(task)
        task.add_done_callback(_closing.discard)

    streaming = False
    try:
        upstream = await client.send(
            client.build_request(
                "POST", cfg["api_url"].rstrip("/") + "/chat/completions", json=body,
                headers={"Authorization": f"Bearer {cfg['api_key']}"}),
            stream=True)
        if stream and upstream.status_code == 200:
            streaming = True
            return _RelayResponse(_relay(upstream, usage), finish)
        data = await upstream.aread()
        try:
            payload = json.loads(data)
        except ValueError:
            payload = {"error": {"message": data.decode(errors="replace")[:500]}}
        if isinstance(payload, dict):
            usage.update(payload.get("usage") or {})
        return JSONResponse(payload, status_code=upstream.status_code)
    except httpx.HTTPError as e:
        logger.warning("[AI] LLM unreachable: %s", type(e).__name__)
        raise HTTPException(503, "LLM endpoint unreachable")
    finally:
        if not streaming:
            finish()


class _RelayResponse(StreamingResponse):
    """SSE response that calls finish() in every case (end, error, client gone)."""

    def __init__(self, content, finish):
        super().__init__(content, media_type="text/event-stream",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self._finish = finish

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._finish()


async def _relay(upstream: httpx.Response, usage: dict):
    """Pass the LLM stream through; token counts go into usage."""
    lines = upstream.aiter_lines().__aiter__()
    pending = asyncio.ensure_future(lines.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=_KEEPALIVE)
            if not done:
                yield b": keep-alive\n\n"
                continue
            try:
                line = pending.result()
            except StopAsyncIteration:
                return
            except httpx.HTTPError as e:
                logger.warning("[AI] LLM stream aborted: %s", type(e).__name__)
                yield b'data: {"error": {"message": "LLM stream aborted"}}\n\n'
                return
            if '"usage":{' in line or '"usage": {' in line:
                try:
                    usage.update(json.loads(line.removeprefix("data:")).get("usage") or {})
                except ValueError:
                    pass
            yield line.encode() + b"\n"
            pending = asyncio.ensure_future(lines.__anext__())
    finally:
        pending.cancel()
