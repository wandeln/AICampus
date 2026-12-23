"""
AI assistant without a container (students): the model only gets the MCP tools
of AICampus, called directly in this process with the user's own rights.

No files, no shell, no memory use per user. The working context of a chat is
its saved history (AiMessage). LLM requests go through the same proxy as those
of the containers (limits, queue: api/ai.py). Runs inside services/ai_chat.py.
"""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
from mcp.server.mcpserver.context import Context
from sqlmodel import Session, select

from config import AI_CONTEXT_TOKENS, AI_OUTPUT_TOKENS, PUBLIC_DOMAIN
from database.base import engine
from database.models import AiMessage, CourseRole, UserCourse
from prompts.ai_assistant_prompt import AI_LIGHT_PROMPT
from services import ai_token
from services.compute_client import ComputeAgentError
from services.i18n import tr

logger = logging.getLogger(__name__)

_PREFIX = "aicampus_"        # same tool names as in OpenCode (prompt, UI)
_MAX_STEPS = 40
_HISTORY_CHARS = 60_000      # earlier messages of the chat
_RESULT_CHARS = 60_000       # one tool result
_CONTEXT_CHARS = AI_CONTEXT_TOKENS * 2  # then the oldest tool results are dropped
_STUDENT_TOOLS = {
    "list_courses", "course_overview", "search_course", "read_script_section", "read_material",
    "read_task", "read_applet", "read_image", "list_media", "list_references",
    "search_references", "list_events", "search_users", "read_profile", "edit_profile",
}


async def _tools(user_id: int) -> list[dict]:
    from api import mcp_server as mcp  # imports half the app
    with Session(engine) as session:
        teaches = session.exec(select(UserCourse).where(
            UserCourse.user_id == user_id, UserCourse.role_in_course != CourseRole.STUDENT)).first()
    # the last four are for staff/admins only
    hidden = mcp._NOT_IN_AI_CHAT | {"get_user_focus", "aicampus_mcp_instructions", "create_course",
                                    "search_gallery", "read_gallery_item", "import_gallery_item"}
    return [{"type": "function", "function": {
                "name": _PREFIX + t.name, "description": t.description, "parameters": t.input_schema}}
            for t in await mcp.server.list_tools()
            if (t.name not in hidden if teaches else t.name in _STUDENT_TOOLS)]


async def _call_tool(user_id: int, name: str, args: dict) -> tuple[str, list[dict]]:
    """→ (text, images as message parts)"""
    from api.mcp_server import server
    headers = {"authorization": f"Bearer {ai_token.create_token(user_id)}"}
    ctx = Context(request_context=SimpleNamespace(request=SimpleNamespace(headers=headers)), mcp_server=server)
    result = await server.call_tool(name, args, ctx)
    text = "\n".join(c.text for c in result.content if c.type == "text")
    images = [{"type": "image_url", "image_url": {"url": f"data:{c.mime_type};base64,{c.data}"}}
              for c in result.content if c.type == "image"]
    if len(text) > _RESULT_CHARS:
        text = text[:_RESULT_CHARS] + "\n[… truncated]"
    return text, images


def _history(chat_id: int, before_id: int) -> list[dict]:
    """Earlier messages (text only), newest first until the limit is reached."""
    with Session(engine) as session:
        rows = session.exec(select(AiMessage).where(AiMessage.chat_id == chat_id, AiMessage.id < before_id)
                            .order_by(AiMessage.id.desc())).all()
    out, size = [], 0
    for m in rows[1:]:  # rows[0] = the current question (sent with its focus)
        text = "\n".join(p["text"] for p in m.parts if p["t"] == "text")
        size += len(text)
        if size > _HISTORY_CHARS:
            break
        if text:
            out.append({"role": m.role, "content": text})
    return out[::-1]


def _shrink(messages: list[dict]) -> None:
    """Drop the oldest tool results when the context gets too long."""
    size = sum(len(str(m.get("content") or "")) for m in messages if not isinstance(m.get("content"), list))
    for m in messages[:-1]:
        if size <= _CONTEXT_CHARS:
            return
        if m["role"] == "tool":
            size -= len(m["content"])
            m["content"] = "[removed to save space — call the tool again if needed]"


async def _step(run, client: httpx.AsyncClient, body: dict, step: int) -> tuple[str, list[dict]]:
    """One LLM request → (text, tool calls); the text appears live in the chat."""
    text, calls = "", {}
    url = f"https://{PUBLIC_DOMAIN}/api/ai/llm/v1/chat/completions"
    for attempt in range(20):
        headers = {"Authorization": f"Bearer {ai_token.create_token(run.user_id)}"}
        async with client.stream("POST", url, json=body, headers=headers) as res:
            if res.status_code == 429:  # queue of the proxy is full
                run.status = "queued"
                await asyncio.sleep(3)
                continue
            if res.status_code != 200:
                logger.error("[AI] LLM %s: %s", res.status_code, (await res.aread())[:500])
                raise ComputeAgentError(tr("The language model is not reachable."), 502)
            run.status = "working"
            async for line in res.aiter_lines():
                if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                    continue
                chunk = json.loads(line[5:])
                if chunk.get("error"):
                    raise ComputeAgentError(tr("The language model is not reachable."), 502)
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        text += delta["content"]
                        run.put(f"text-{step}", {"t": "text", "text": text})
                    for c in delta.get("tool_calls") or []:
                        call = calls.setdefault(c.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        fn = c.get("function") or {}
                        call["id"] = c.get("id") or call["id"]
                        call["name"] = fn.get("name") or call["name"]
                        call["arguments"] += fn.get("arguments") or ""
        return text, list(calls.values())
    raise ComputeAgentError(tr("The language model is not reachable."), 503)


async def answer(run, prompt: list[dict], tool_part) -> None:
    """Answer the prompt (text parts); run: ai_chat.Run, tool_part: its UI format."""
    messages = [{"role": "system", "content": AI_LIGHT_PROMPT},
                *_history(run.chat_id, run.message_id),
                {"role": "user", "content": "\n\n".join(p["text"] for p in prompt)}]
    tools = await _tools(run.user_id)
    names = {t["function"]["name"] for t in tools}
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as client:
        for step in range(_MAX_STEPS):
            _shrink(messages)
            text, calls = await _step(run, client, {
                "messages": messages, "tools": tools, "stream": True, "max_tokens": AI_OUTPUT_TOKENS}, step)
            if not calls:
                return
            messages.append({"role": "assistant", "content": text, "tool_calls": [
                {"id": c["id"] or f"call-{step}-{i}", "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}} for i, c in enumerate(calls)]})
            pictures = []
            for i, c in enumerate(calls):
                state = {"status": "running", "input": {}}
                part = {"tool": c["name"], "state": state}
                try:
                    args = json.loads(c["arguments"] or "{}")
                    if c["name"] not in names or not isinstance(args, dict):
                        raise ValueError("Unknown tool or invalid arguments")
                    state["input"] = args
                    run.put(f"tool-{step}-{i}", tool_part(part))
                    # own task = own context: the MCP server marks it as an AI call
                    output, images = await asyncio.create_task(
                        _call_tool(run.user_id, c["name"].removeprefix(_PREFIX), args))
                    pictures += images
                    state |= {"status": "completed", "output": output}
                except Exception as e:  # noqa: BLE001 — the model sees the error and reacts
                    output = f"Error: {e}"
                    state |= {"status": "error", "error": str(e)}
                run.put(f"tool-{step}-{i}", tool_part(part))
                messages.append({"role": "tool", "tool_call_id": messages[-1 - i]["tool_calls"][i]["id"],
                                 "content": output})
            if pictures:
                messages.append({"role": "user", "content": [{"type": "text", "text": "[images from the tools]"}, *pictures]})
    raise ComputeAgentError(tr("The answer took too long and was stopped."), 504)
