"""
AI assistant for staff/admins: one container per user with a headless OpenCode server.
(Everyone else: services/ai_light.py, without a container.)

Runs on the normal compute-agent infrastructure (limits, idle stop, sleep
backup, firewall) under the key ws-0-0-{user}. The backend talks to OpenCode
through the agent's preview tunnel — no extra port. Everything specific to
OpenCode (config, API paths, version) lives in this module.

Persistent: /workspace (files) and /workspace/.ai (OpenCode sessions).
Config, token and log are in /tmp (tmpfs) and never end up in backups.
Plan: docs/LLM-plans/ai-chat-opencode.md
"""

import base64
import hashlib
import json
import logging
import threading
import time
from collections import defaultdict
from pathlib import Path

import httpx
from sqlmodel import Session

from compute_agent.auth import make_token
from compute_agent.image_spec import image_tags as _image_tags
from config import AI_CONTEXT_TOKENS, AI_ENGINE, AI_OUTPUT_TOKENS, PUBLIC_DOMAIN
from database.base import engine
from database.models import GlobalUserRole, User
from prompts.ai_assistant_prompt import AI_ASSISTANT_PROMPT
from services import ai_token
from services.compute_client import ComputeAgentError, ComputeAgentUnavailable, ComputeClient
from services.i18n import tr
from services.settings_resolver import get_effective_llm_config
from services.workspace_service import (
    delete_workspace_backup, workspace_backup_hash, workspace_key, workspace_service)

logger = logging.getLogger(__name__)

OPENCODE_VERSION = "1.19.6"  # pinned: the API client below matches this version
PORT = 4096

# @opencode-ai/plugin is preinstalled on purpose: otherwise OpenCode installs
# it on the first start and does not respond for about a minute.
# ENTRYPOINT []: without the one of the node image, the agent need not wait 3 s
# to see whether the container keeps running.
IMAGE_SPEC = {"name": "ai-assistant", "dockerfile": f"""\
FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \\
    ca-certificates curl git unzip zip jq ripgrep file imagemagick \\
    poppler-utils tesseract-ocr tesseract-ocr-deu pandoc libreoffice-writer-nogui libreoffice-impress-nogui \\
    python3 python3-pip python3-numpy python3-pil python3-matplotlib python3-pandas python3-scipy python3-sympy \\
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --break-system-packages pymupdf python-pptx python-docx openpyxl
RUN npm install -g opencode-ai@{OPENCODE_VERSION} \\
    && mkdir -p /root/.config/opencode && cd /root/.config/opencode \\
    && npm install --no-audit --no-fund @opencode-ai/plugin@{OPENCODE_VERSION} \\
    && npm cache clean --force
WORKDIR /workspace
ENTRYPOINT []
CMD ["bash"]
"""}

_SPEC = {
    "image": _image_tags(IMAGE_SPEC["name"], IMAGE_SPEC["dockerfile"])[0],
    "gpus": "none",
    "internet": True,  # never internal networks (netguard)
    "limits": {"cpu": 2.0, "memory": "2g"},
    "disk_quota_mb": 2048,
    "idle_timeout": 300,  # a restart takes only a few seconds
}



def allowed(user: User | None) -> bool:
    """Container with files and tools? Everyone else chats without one (ai_light.py)."""
    return bool(user and user.role in (GlobalUserRole.STAFF, GlobalUserRole.ADMIN))


def image_tags() -> list[str]:
    """Current image (must survive the pruning of stale spec images)."""
    return [_SPEC["image"]]


def ws_key(user_id: int) -> str:
    return workspace_key(0, 0, user_id)


def _config(model: str) -> dict:
    base = f"https://{PUBLIC_DOMAIN}"
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"aicampus/{model}",
        "small_model": f"aicampus/{model}",
        "enabled_providers": ["aicampus"],
        "share": "disabled",
        "autoupdate": False,
        "snapshot": False,
        "provider": {"aicampus": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "AICampus",
            "options": {"baseURL": f"{base}/api/ai/llm/v1", "apiKey": "{env:AICAMPUS_TOKEN}"},
            "models": {model: {
                "name": model,
                "tool_call": True, "reasoning": True, "attachment": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": AI_CONTEXT_TOKENS, "output": AI_OUTPUT_TOKENS},
            }},
        }},
        "mcp": {"aicampus": {
            "type": "remote",
            "url": f"{base}/mcp",
            "headers": {"Authorization": "Bearer {env:AICAMPUS_TOKEN}"},
            "oauth": False,
            "timeout": 600000,  # image model: up to 180 s per image + queue
        }},
        # No confirmations (user decision); the chat has no UI for "question"
        # and sends the user's page/selection with every message.
        "permission": {"*": "allow", "question": "deny",
                       "websearch": "deny",  # external service (Exa); searching works with webfetch
                       "aicampus_get_user_focus": "deny"},
        "agent": {"campus": {"mode": "primary", "prompt": AI_ASSISTANT_PROMPT}},
        "default_agent": "campus",
    }


# OpenCode reads the MCP tool list only at its start → new code, new start
_MCP_HASH = hashlib.sha256((Path(__file__).parent.parent / "api/mcp_server.py").read_bytes()).hexdigest()

# Idempotent start: keep a healthy server with the same stamp (config + MCP code + day)
# and never interrupt a running answer; otherwise (re)start with a new token.
# Output: used bytes of the workspace.
_START_SCRIPT = r"""
umask 077; mkdir -p /tmp/ai /workspace/.ai /workspace/tmp; cd /workspace
du -sb . 2>/dev/null | cut -f1
# OpenCode's scratch folder: keep it in the workspace (visible to the user, survives the idle stop)
[ -d /tmp/opencode ] || ln -s /workspace/tmp /tmp/opencode
api() { curl -fsS -m 5 -u "opencode:$PW" "http://127.0.0.1:$PORT$1" 2>/dev/null; }
if api /global/health >/dev/null; then
  [ "$(cat /tmp/ai/stamp 2>/dev/null)" = "$STAMP" ] && exit 0
  api /session/status | grep -q '"busy"' && exit 0
fi
if [ -f /tmp/ai/pid ]; then
  P=$(cat /tmp/ai/pid); kill "$P" 2>/dev/null && sleep 1; kill -9 "$P" 2>/dev/null
fi
printf %s "$CONFIG" | base64 -d > /tmp/ai/opencode.json
OPENCODE_CONFIG=/tmp/ai/opencode.json OPENCODE_SERVER_PASSWORD="$PW" \
AICAMPUS_TOKEN="$TOKEN" XDG_DATA_HOME=/workspace/.ai \
OPENCODE_DISABLE_AUTOUPDATE=1 OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_LSP_DOWNLOAD=1 \
nohup setsid opencode serve --hostname 127.0.0.1 --port "$PORT" >/tmp/ai/log 2>&1 &
echo $! > /tmp/ai/pid
i=0; while [ $i -lt 60 ]; do
  api /global/health >/dev/null && { echo "$STAMP" > /tmp/ai/stamp; exit 0; }
  sleep 0.5; i=$((i+1))
done
tail -c 1500 /tmp/ai/log >&2; exit 1
"""


def _start_command(user_id: int, model: str) -> str:
    config = json.dumps(_config(model))
    stamp = hashlib.sha256(
        f"{config}|{_MCP_HASH}|{_START_SCRIPT}|{int(time.time() // 86400)}".encode()).hexdigest()[:16]
    env = {
        "PORT": str(PORT), "STAMP": stamp,
        "PW": ai_token.server_password(user_id),
        "TOKEN": ai_token.create_token(user_id),
        "CONFIG": base64.b64encode(config.encode()).decode(),
    }  # values: URL-safe/base64 characters only → safe in single quotes
    return " ".join(f"{k}='{v}';" for k, v in env.items()) + _START_SCRIPT


def _agent(session: Session) -> dict:
    names = [AI_ENGINE] if AI_ENGINE else None
    agent = workspace_service.pick_agent(session, None, engine_names=names)
    if agent is None:
        raise ComputeAgentUnavailable(workspace_service.pick_agent_error(session))
    return agent


_open_locks: defaultdict[int, threading.Lock] = defaultdict(threading.Lock)


def _open(session: Session, agent: dict, user_id: int) -> ComputeClient | None:
    """Start the container incl. backup restore (blocking, idempotent).

    None while the image is still being built."""
    client = workspace_service.client_for(agent)
    status = client.images_spec_status([IMAGE_SPEC])[0]
    if not status.get("installed"):
        if status.get("failed"):
            logger.error("AI image build failed on %s: %s", agent["name"], status.get("error"))
        client.images_install(IMAGE_SPEC)
        return None
    key = ws_key(user_id)
    with _open_locks[user_id]:  # chat and file view may start it at the same time
        result = client.create_workspace(key, _SPEC, backup=workspace_backup_hash(key))
        if result.get("held"):
            result = client.start_workspace(key)
        if result.get("fresh"):
            workspace_service._restore_backup_if_any(client, key)
    return client


def with_files(session: Session, user_id: int, call):
    """call(client, key) on the user's files (blocking); starts the container if needed."""
    agent, key = _agent(session), ws_key(user_id)
    try:
        return call(workspace_service.client_for(agent), key)
    except ComputeAgentError as e:
        if e.status != 409:  # 409 = container does not exist or is stopped
            raise
    client = _open(session, agent, user_id)
    if client is None:
        raise ComputeAgentError(tr("The AI workspace is being set up. This happens only once and takes a few minutes …"), 503)
    return call(client, key)


def ensure(session: Session, user_id: int) -> "OpenCode | None":
    """Start container + OpenCode server if needed (blocking, idempotent).

    Returns the API client, or None while the image is still being built.
    ComputeAgentError with a UI-suitable message on failure."""
    if not PUBLIC_DOMAIN:
        raise ComputeAgentError(tr("The AI assistant requires PUBLIC_DOMAIN to be configured."), 503)
    agent = _agent(session)
    model = get_effective_llm_config(session)["model"]
    client = _open(session, agent, user_id)
    if client is None:
        return None
    run = client.exec_sync(ws_key(user_id), _start_command(user_id, model), timeout=60)
    if run.get("exit_code") != 0:
        logger.error("OpenCode start failed (user %s): %s", user_id, (run.get("stderr") or "")[-1500:])
        raise ComputeAgentError(tr("The AI assistant could not be started."), 502)
    return OpenCode(agent, user_id, disk_usage=(run.get("stdout") or "").strip())


def reset(session: Session, user_id: int) -> None:
    """Delete container, files and sessions; the next use starts empty."""
    agent, key = _agent(session), ws_key(user_id)
    delete_workspace_backup(key)
    workspace_service.client_for(agent).delete_workspace(key)
    delete_in_background(user_id, skip=agent["url"])  # leftovers from an engine change


def delete_in_background(user_id: int, skip: str | None = None) -> None:
    """Delete container, files and sessions of a user on all engines (best effort)."""
    def work() -> None:
        key = ws_key(user_id)
        delete_workspace_backup(key)
        with Session(engine) as session:
            agents = workspace_service.get_agents(session, None)
        for agent in agents:
            if agent["url"] == skip:
                continue
            try:
                workspace_service.client_for(agent).delete_workspace(key)
            except ComputeAgentError as e:
                logger.warning("AI workspace %s on %s not deleted: %s", key, agent["name"], e)

    threading.Thread(target=work, daemon=True).start()


class OpenCode:
    """Minimal async client for the OpenCode server in the user's container."""

    def __init__(self, agent: dict, user_id: int, disk_usage: str = ""):
        # e.g. "0.8 of 2 GB" ("" = not measured)
        self.disk = (f"{int(disk_usage) / 2**30:.1f} of {_SPEC['disk_quota_mb'] / 1024:g} GB"
                     if disk_usage.isdigit() else "")
        self._key = ws_key(user_id)
        self._agent_key = workspace_service.client_for(agent).key
        self._base = f"{agent['url'].rstrip('/')}/ws-preview/{self._key}/preview/{PORT}"
        self._auth = ("opencode", ai_token.server_password(user_id))

    def _headers(self) -> dict:
        return {"X-Agent-Token": make_token(self._agent_key, f"ws:{self._key}")}

    async def _call(self, method: str, path: str, body: dict | None = None):
        async with httpx.AsyncClient(auth=self._auth, timeout=60) as client:
            res = await client.request(method, self._base + path, json=body, headers=self._headers())
        if res.status_code >= 400:
            raise ComputeAgentError(f"OpenCode {method} {path}: {res.status_code} {res.text[:300]}", 502)
        return res.json() if res.content else None

    async def create_session(self, title: str = "") -> str:
        return (await self._call("POST", "/session", {"title": title} if title else {}))["id"]

    async def sessions(self) -> list[str]:
        """IDs of the chat sessions (without sub-sessions of agents)."""
        return [s["id"] for s in await self._call("GET", "/session") if not s.get("parentID")]

    async def delete_session(self, session_id: str) -> None:
        await self._call("DELETE", f"/session/{session_id}")

    async def prompt(self, session_id: str, parts: list[dict]) -> None:
        """Start an answer (returns immediately; progress via events())."""
        await self._call("POST", f"/session/{session_id}/prompt_async", {"parts": parts})

    async def abort(self, session_id: str) -> None:
        await self._call("POST", f"/session/{session_id}/abort")

    async def messages(self, session_id: str) -> list[dict]:
        """[{"info": {role, time, error…}, "parts": [text|reasoning|tool…]}, …]"""
        return await self._call("GET", f"/session/{session_id}/message")

    async def busy(self, session_id: str) -> bool:
        status = await self._call("GET", "/session/status")
        return (status.get(session_id) or {}).get("type", "idle") != "idle"

    async def events(self):
        """Live events of all sessions: {"type": …, "properties": {…}}.

        First event: server.connected (send prompts only after it). Ends when
        the connection drops → reconnect and re-read messages()."""
        timeout = httpx.Timeout(30, read=90)  # the server sends heartbeats
        async with httpx.AsyncClient(auth=self._auth, timeout=timeout) as client:
            async with client.stream("GET", self._base + "/event", headers=self._headers()) as res:
                if res.status_code != 200:
                    raise ComputeAgentError(f"OpenCode /event: {res.status_code}", 502)
                async for line in res.aiter_lines():
                    if line.startswith("data:"):
                        yield json.loads(line[5:])
