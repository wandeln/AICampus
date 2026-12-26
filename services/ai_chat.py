"""
AI chat: runs the answers of the assistant in the background.

One asyncio task (Run) per running answer — it continues when the user changes
the page. The browser follows it via stream(); finished answers are in the DB
(AiMessage.parts). After a server restart, resume_interrupted() picks up
answers that are still running in the container.
Container + OpenCode API: services/ai_workspace.py; without container (students): ai_light.py
Plan: docs/LLM-plans/ai-chat-opencode.md
"""

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import httpx
from sqlmodel import Session, select

from config import CAMPUS_TIMEZONE
from database.base import engine
from database.models import AiChat, AiMessage, User
from services import ai_light, ai_workspace, notifications
from services.compute_client import ComputeAgentError
from services.i18n import tr
from services.timeutil import find_zone

logger = logging.getLogger(__name__)

MAX_SECONDS = 3600          # longest answer
_TICK = 0.2                 # stream: collect changes, then send them together
_HISTORY_CHARS = 30_000     # transcript when the OpenCode session is lost


# ─── OpenCode parts → compact parts for the UI ──────────────────────

_WRITE_VERBS = {
    "create": "create", "import": "create", "save": "create",
    "edit": "edit", "set": "edit", "reorder": "edit",
    "delete": "delete", "restore": "restore",
}
_TOOL_TYPES = {
    "create_chapter": "script_section", "create_slide_deck": "slide_deck",
    "create_task": "task", "edit_task": "task", "set_upload_task_file": "task",
    "create_applet": "applet", "edit_applet": "applet",
    "create_course": "course", "edit_course": "course",
    "create_reference": "reference", "edit_reference": "reference", "import_bibtex": "reference",
    "create_image": "media", "edit_image": "media", "import_gallery_item": "media", "edit_profile": "profile",
}
_PATHS = {
    "script_section": "script#chapter-{id}", "slide_deck": "slides/{id}", "task": "tasks/{id}",
    "applet": "applets/{id}", "course": "info", "reference": "references", "media": "media",
}


def _field(output: str, name: str):
    """Top-level field of an MCP result. Not json.loads: OpenCode truncates
    long results (the format — indent=1 — comes from mcp_server._json)."""
    m = re.search(rf'^ "{name}": (.+?),?$', output, re.M)
    try:
        return json.loads(m[1]) if m else None
    except ValueError:
        return None


def _tool_part(part: dict) -> dict:
    state = part.get("state") or {}
    args, output = state.get("input") or {}, state.get("output") or ""
    name = part.get("tool", "")
    tool = name.removeprefix("aicampus_")
    done = {"completed": "done", "error": "error"}.get(state.get("status"), "running")
    out = {"t": "tool", "tool": tool, "state": done}
    verb = _WRITE_VERBS.get(tool.split("_")[0]) if name != tool else None
    if verb:
        kind = _TOOL_TYPES.get(tool) or args.get("type")
        ref = _field(output, "id") or args.get("ref")
        path = _PATHS.get(kind, "")
        course = args.get("course_id") or _field(output, "course_id")
        out |= {"verb": verb, "title": str(_field(output, "title") or args.get("title") or args.get("name") or "")[:200]}
        if done == "done" and course and path and ("{id}" not in path or str(ref).isdigit()):
            out["url"] = f"/courses/{course}/{path.format(id=ref)}"
        if done == "done" and kind == "profile":
            out["url"] = "/settings#profil"
        if done == "done" and verb == "edit" and _field(output, "version_id"):
            out["version_id"] = _field(output, "version_id")
    else:
        detail = next((args[k] for k in ("command", "url", "filePath", "query", "pattern", "description")
                       if args.get(k)), "")
        out["detail"] = str(detail)[:300]
    if done == "error":
        out["error"] = str(state.get("error") or "")[:500]
    return out


def _ui_part(part: dict) -> Optional[dict]:
    if part.get("type") == "text" and not part.get("synthetic"):
        return {"t": "text", "text": part.get("text") or ""}
    if part.get("type") == "tool":
        return _tool_part(part)
    return None  # reasoning, step markers …

_LLM_DOWN = "LLM endpoint unreachable"  # 503 of the proxy (api/ai.py)


# ─── Running answers ────────────────────────────────────────────────

@dataclass(eq=False)
class Run:
    chat_id: int
    message_id: int
    user_id: int
    session_id: Optional[str] = None
    offset: Optional[int] = None    # OpenCode messages before this answer
    status: str = "starting"        # starting | building | queued | unreachable | working | done
    parts: dict[str, dict] = field(default_factory=dict)  # OpenCode part ID → UI part
    revs: dict[str, int] = field(default_factory=dict)    # part ID → last change
    rev: int = 0
    own: set[str] = field(default_factory=set)            # OpenCode messages of this answer
    error: str = ""
    stopped: bool = False
    watchers: int = 0
    oc: Optional[ai_workspace.OpenCode] = None
    task: Optional[asyncio.Task] = None

    def put(self, part_id: str, ui: Optional[dict]) -> None:
        if ui is not None and self.parts.get(part_id) != ui:
            self.rev += 1
            self.parts[part_id], self.revs[part_id] = ui, self.rev

    def load(self, messages: list[dict]) -> None:
        """Complete state from the container (authoritative)."""
        for m in messages[self.offset or 0:]:
            info = m["info"]
            if info["role"] != "assistant" or info.get("summary"):
                continue
            self.own.add(info["id"])
            for part in m["parts"]:
                self.put(part["id"], _ui_part(part))
            if info.get("error"):
                self.set_error(info["error"])

    def set_error(self, error: dict) -> None:
        if error.get("name") == "MessageAbortedError":
            self.stopped = True
        else:
            self.error = str((error.get("data") or {}).get("message") or error.get("name") or "")[:500]
            if _LLM_DOWN in self.error:
                self.error = tr("The language model is not reachable.")

    def handle(self, event: dict) -> bool:
        """Apply a live event → True when the answer is finished."""
        kind, p = event["type"], event.get("properties") or {}
        if p.get("sessionID") != self.session_id:
            return False
        if kind == "message.updated":
            if p["info"]["role"] == "assistant" and not p["info"].get("summary"):
                self.own.add(p["info"]["id"])
        elif kind == "message.part.updated":
            if p["part"]["messageID"] in self.own:
                self.put(p["part"]["id"], _ui_part(p["part"]))
        elif kind == "message.part.delta":
            old = self.parts.get(p["partID"])
            if old and old["t"] == "text" and p.get("field") == "text":
                self.put(p["partID"], {"t": "text", "text": old["text"] + p["delta"]})
        elif kind == "session.status":
            st = p["status"]
            self.status = ("working" if st["type"] != "retry"
                           else "unreachable" if _LLM_DOWN in st.get("message", "") else "queued")
        elif kind == "session.updated" and self.offset == 0:  # later: keep a user-defined title
            _save_title(self.chat_id, p["info"].get("title") or "")
        elif kind == "session.error" and p.get("error"):
            self.set_error(p["error"])
        return kind == "session.idle"


_runs: dict[int, Run] = {}  # chat_id → running answer
_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)  # user: container + sessions


def running(chat_id: int) -> bool:
    return chat_id in _runs


def _save_title(chat_id: int, title: str) -> None:
    """Title generated by OpenCode (replaces the provisional one)."""
    if not title or title.startswith("New session"):
        return
    with Session(engine) as session:
        chat = session.get(AiChat, chat_id)
        if chat and chat.title != title[:200]:
            chat.title = title[:200]
            session.commit()


def _start(run: Run, prompt: Optional[list[dict]]) -> None:
    _runs[run.chat_id] = run
    run.task = asyncio.create_task(_run(run, prompt))


def send(session: Session, user: User, chat: AiChat, text: str, focus: Optional[dict],
         files: list[str], timezone: Optional[str] = None) -> list[AiMessage]:
    """Save the message and start the answer → [user message, answer].
    files: paths in the AI workspace (already uploaded); timezone: of the browser."""
    now = datetime.now()
    question = AiMessage(chat_id=chat.id, role="user", created_at=now,
                         parts=[{"t": "file", "path": f} for f in files] + [{"t": "text", "text": text}])
    answer = AiMessage(chat_id=chat.id, role="assistant", status="running", created_at=now)
    chat.updated_at = now
    session.add(question)
    session.flush()  # lower ID than the answer
    session.add(answer)
    session.commit()
    prompt = [{"type": "text", "text": text}] if text else []
    if files:
        prompt.insert(0, {"type": "text", "synthetic": True, "text": _attachments(files)})
    if focus:
        prompt.insert(0, {"type": "text", "synthetic": True, "text":
                          f"<focus>\n{json.dumps(focus, ensure_ascii=False, indent=1)}\n</focus>"})
    prompt.insert(0, {"type": "text", "synthetic": True, "text": _now(timezone)})
    _start(Run(chat.id, answer.id, user.id, chat.session_id), prompt)
    notifications.push_to_user(user.id, {"event": "ai_chat", "chat_id": chat.id})
    return [question, answer]


def _now(timezone: Optional[str]) -> str:
    """Date, time and time zone of the user (unknown → campus zone)."""
    try:
        zone = find_zone(timezone or CAMPUS_TIMEZONE)
    except ValueError:
        zone = find_zone(CAMPUS_TIMEZONE)
    return f"<now>{datetime.now(zone):%A, %Y-%m-%d %H:%M}, {zone.key}</now>"


def _attachments(files: list[str]) -> str:
    return "<attachments>\n" + "\n".join(f"/workspace/{f}" for f in files) + "\n</attachments>"


def resume_interrupted(session: Session, user_id: int) -> None:
    """Continue following answers that lost their task (server restart)."""
    rows = session.exec(
        select(AiMessage, AiChat).join(AiChat, AiChat.id == AiMessage.chat_id)
        .where(AiChat.user_id == user_id, AiMessage.status == "running")).all()
    for message, chat in rows:
        if chat.id not in _runs:
            _start(Run(chat.id, message.id, user_id, chat.session_id, message.session_offset), None)


async def stop(chat_id: int) -> None:
    run = _runs.get(chat_id)
    if run is None:
        return
    run.stopped = True
    if run.oc and run.offset is not None:
        try:
            await run.oc.abort(run.session_id)  # → session.idle ends the run
            return
        except (ComputeAgentError, httpx.HTTPError):
            logger.warning("[AI] abort failed (chat %s)", chat_id)
    run.task.cancel()


async def stop_all(user_id: int) -> None:
    """Stop all running answers of the user and wait for them."""
    runs = [r for r in _runs.values() if r.user_id == user_id]
    for run in runs:
        run.stopped = True
        run.task.cancel()
    if runs:
        await asyncio.wait({r.task for r in runs})


async def reset_workspace(user_id: int) -> None:
    """Delete the files and sessions of the AI workspace (the chats stay readable)."""
    def work() -> None:
        with Session(engine) as session:
            ai_workspace.reset(session, user_id)

    await stop_all(user_id)
    async with _locks[user_id]:
        await asyncio.to_thread(work)


async def _abort_quietly(run: Run) -> None:
    if run.oc and run.session_id:
        try:
            await run.oc.abort(run.session_id)
        except (ComputeAgentError, httpx.HTTPError):
            pass


async def _run(run: Run, prompt: Optional[list[dict]]) -> None:
    try:
        async with asyncio.timeout(MAX_SECONDS):
            await _answer(run, prompt)
    except asyncio.CancelledError:
        if not run.stopped:  # server shutdown: stays "running" → resume_interrupted
            _runs.pop(run.chat_id, None)
            raise
        await _abort_quietly(run)
    except TimeoutError:
        run.error = tr("The answer took too long and was stopped.")
        await _abort_quietly(run)
    except ComputeAgentError as e:
        logger.warning("[AI] chat %s: %s", run.chat_id, e)
        run.error = str(e)[:500]
    except Exception:  # noqa: BLE001
        logger.exception("[AI] chat %s failed", run.chat_id)
        run.error = tr("The connection to the AI workspace was lost.")
    _finish(run)


def _finish(run: Run) -> None:
    status = "stopped" if run.stopped else "error" if run.error else "done"
    try:
        with Session(engine) as session:
            message, chat = session.get(AiMessage, run.message_id), session.get(AiChat, run.chat_id)
            if message and chat:  # not deleted in the meantime
                message.parts = [p for p in run.parts.values() if p.get("text") != ""]
                for p in message.parts:
                    if p.get("state") == "running":
                        p["state"] = "error"
                message.status, message.error = status, "" if run.stopped else run.error
                chat.updated_at = datetime.now()
                chat.unread = run.watchers == 0
                session.commit()
    finally:
        run.status = "done"
        _runs.pop(run.chat_id, None)
        notifications.push_to_user(run.user_id, {"event": "ai_chat", "chat_id": run.chat_id})


def _ensure(user_id: int):
    with Session(engine) as session:
        return ai_workspace.ensure(session, user_id)


async def _ensure_async(user_id: int):
    """_ensure in a thread. On stop, wait for it: the caller's lock must not be
    released earlier, otherwise two starts would kill each other's server."""
    job = asyncio.ensure_future(asyncio.to_thread(_ensure, user_id))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.wait({job})
        raise


async def _connect(run: Run) -> bool:
    """Container, server and session ready → True if the session is new."""
    async with _locks[run.user_id]:
        while (oc := await _ensure_async(run.user_id)) is None:
            run.status = "building"
            await asyncio.sleep(10)
        run.status, run.oc = "starting", oc
        existing = await oc.sessions()
        with Session(engine) as session:
            known = set(session.exec(select(AiChat.session_id).where(AiChat.user_id == run.user_id)).all())
        for sid in existing:
            if sid not in known:  # chat was deleted
                await oc.delete_session(sid)
        if run.session_id in existing:
            return False
        run.session_id = await oc.create_session()
        with Session(engine) as session:
            chat = session.get(AiChat, run.chat_id)
            if chat:
                chat.session_id = run.session_id
                session.commit()
        return True


def _transcript(run: Run) -> str:
    """Previous messages as text (the OpenCode session no longer exists)."""
    with Session(engine) as session:
        rows = session.exec(select(AiMessage).where(AiMessage.chat_id == run.chat_id)
                            .order_by(AiMessage.id)).all()
    lines = [f"{m.role}: " + "\n".join(p.get("text") or p["path"] for p in m.parts if p["t"] in ("text", "file"))
             for m in rows[:-2]]  # without the current question + answer
    return "\n\n".join(lines)[-_HISTORY_CHARS:]


def _has_container(user_id: int) -> bool:
    with Session(engine) as session:
        return ai_workspace.allowed(session.get(User, user_id))


async def _answer(run: Run, prompt: Optional[list[dict]]) -> None:
    if not _has_container(run.user_id):
        if prompt is None:
            raise ComputeAgentError(tr("The answer was interrupted by a server restart. Please send the message again."))
        return await ai_light.answer(run, prompt, _tool_part)
    is_new = await _connect(run)
    oc, sid = run.oc, run.session_id
    if prompt is None and (is_new or run.offset is None):
        raise ComputeAgentError(tr("The answer was interrupted by a server restart. Please send the message again."))
    if prompt is not None:
        if oc.disk:
            prompt.insert(0, {"type": "text", "synthetic": True, "text":
                              f"<workspace>{oc.disk} used</workspace>"})
        history = _transcript(run) if is_new else ""
        if history:
            prompt.insert(0, {"type": "text", "synthetic": True, "text":
                              f"<earlier_conversation>\n{history}\n</earlier_conversation>"})
        offset = len(await oc.messages(sid))
        with Session(engine) as session:
            message = session.get(AiMessage, run.message_id)
            if message is None:
                return  # chat deleted
            message.session_offset = offset
            session.commit()

    failures, checked = 0, time.monotonic()
    while True:
        try:
            async for event in oc.events():
                if event["type"] == "server.connected":
                    if prompt is not None:
                        await oc.prompt(sid, prompt)
                        prompt, run.offset = None, offset
                    else:
                        run.load(await oc.messages(sid))
                        if not await oc.busy(sid):
                            return
                    run.status = "working"
                elif run.handle(event):
                    break
                elif time.monotonic() - checked > 60:
                    # Safety net for missed events; the request also keeps the
                    # container awake (idle stop on the agent).
                    checked = time.monotonic()
                    if not await oc.busy(sid):
                        break
            else:
                raise httpx.ReadError("event stream ended")
            run.load(await oc.messages(sid))
            return
        except (httpx.HTTPError, ComputeAgentError) as e:
            failures += 1
            if prompt is not None or failures > 5:
                raise
            logger.info("[AI] chat %s: reconnecting (%s)", run.chat_id, type(e).__name__)
            await asyncio.sleep(2)


async def stream(chat_id: int):
    """SSE lines: {"parts": {id: part}, "status"} with the changes, at the end
    {"done": true} (the browser then loads the saved message)."""
    run = _runs.get(chat_id)
    if run is not None:
        run.watchers += 1
        seen, status, quiet = 0, None, 0.0
        try:
            while run.status != "done":
                if run.rev > seen or run.status != status:
                    changed = {k: run.parts[k] for k, rev in run.revs.items() if rev > seen}
                    seen, status, quiet = run.rev, run.status, 0.0
                    yield f"data: {json.dumps({'parts': changed, 'status': status}, ensure_ascii=False)}\n\n"
                elif quiet >= 15:
                    quiet = 0.0
                    yield ": ping\n\n"
                await asyncio.sleep(_TICK)
                quiet += _TICK
        finally:
            run.watchers -= 1
    yield 'data: {"done": true}\n\n'
