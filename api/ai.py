"""
AI assistant: LLM proxy for the user containers.

  GET  /api/ai/llm/v1/models             Configured model
  POST /api/ai/llm/v1/chat/completions   OpenAI-compatible, streaming

Auth: internal container token (services/ai_token.py). The containers cannot
reach the LLM directly (netguard) and never see its real API key; model and
endpoint always come from the settings, not from the request.
Plan: docs/LLM-plans/ai-chat-opencode.md
"""

import asyncio
import json
import logging
import time
from collections import Counter

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import Session

from config import AI_MAX_CONCURRENT, AI_MAX_CONCURRENT_USER
from database.base import engine
from services import ai_token
from services.settings_resolver import get_effective_llm_config

router = APIRouter(prefix="/api/ai", tags=["AI"])
logger = logging.getLogger(__name__)

_QUEUE_TIMEOUT = 45.0   # below the usual 60 s proxy timeouts → 429, client retries
_KEEPALIVE = 15.0       # SSE comment while the model is silent (long prompts)
_MAX_BODY = 50 * 1024 * 1024
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)

# In-process limits (one uvicorn worker): protect grading/hints from the chat.
_running: Counter[int] = Counter()
_closing: set[asyncio.Task] = set()  # keeps references to the close tasks


def _authorize(authorization: str | None) -> tuple[int, dict]:
    """→ (user_id, LLM config); own short session (none is held while streaming)."""
    with Session(engine) as session:
        token = ai_token.verify_token(session, (authorization or "").removeprefix("Bearer ").strip())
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
async def llm_models(authorization: str | None = Header(default=None)):
    _user_id, cfg = _authorize(authorization)
    return {"object": "list", "data": [{"id": cfg["model"], "object": "model"}]}


@router.post("/llm/v1/chat/completions")
async def llm_chat(request: Request, authorization: str | None = Header(default=None)):
    user_id, cfg = _authorize(authorization)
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
