"""
Backend preview proxy (ASGI routes on the main port).

Browser (iframe/WS) ⇄ here (ASGI, main port) ⇄ agent preview server
(TCP :8701, HMAC op token) ⇄ docker-exec relay ⇄ target server in the
student container.

Why ASGI routes on the main port instead of a raw TCP server on a
second port (formerly :8100): behind an HTTPS reverse proxy a
second published port is only reachable as plain HTTP → mixed content →
the browser blocks iframe/WS. Same-origin (main port) always
works and saves a port to publish.

Browser side:
- HTTP requests (pages, assets, SSE, uploads): streaming route.
- WebSocket: Uvicorn does the browser handshake + frame decoding
  itself (ASGI WebSocket scope); we bridge to the agent link, which
  delivers raw, UNMASKED frames after the 101 (target → agent → us).
  RFC 6455 frame coding is therefore only needed for the agent link:
  decode inbound (unmasked), encode outbound (masked —
  we are the client here).

Auth: access_token cookie (JWT, stateless) + task/course check like the
student API. Key = ws-{course}-{task}-{user} from the SESSION (the user ID
comes from the token, not from the path → no cross-student access).

Response sanitizing: X-Frame-Options + Content-Security-Policy are
removed (otherwise Jupyter & co. block the iframe; local
single-user installation).

Known limitation: absolute asset paths in the previewed app
(e.g. `/static/…`) resolve against the AICampus origin → only
relative paths load reliably (as in the earlier second-port design).
"""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from fastapi import APIRouter, Query, Request, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from sqlmodel import select
from starlette.responses import Response
from starlette.websockets import WebSocket as StarletteWebSocket

from compute_agent.auth import make_token
from compute_agent.preview_pipe import (HeadError, build_request_head,
                                        parse_response_head, read_head)
from config import PREVIEW_BASE_DOMAIN, SECRET_KEY
from services import i18n
from services.i18n import tr

logger = logging.getLogger("aicampus.preview")

_HEAD_TIMEOUT = 90.0   # agent head (incl. relay spawn + target connect)
_BODY_IDLE_TIMEOUT = 120.0  # agent stops delivering the body → abort
_BODY_CAP = 100 * 1024 * 1024   # request body cap (uploads)
_WS_MSG_CAP = 32 * 1024 * 1024  # WS message cap per direction

router = APIRouter()


def _json(status: int, detail: str) -> JSONResponse:
    """JSON error response (status + detail; JSONResponse args in the right order)."""
    return JSONResponse({"detail": detail}, status_code=status)


class _AuthError(Exception):
    """4xx response (status + message) — no tunnel setup needed."""

    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _WsEof(Exception):
    """EOF on the agent link (while reading a frame)."""


# ── Header helpers ─────────────────────────────────────────────────

def _sanitize_cookie(raw: str) -> str | None:
    """Pass on the cookie header without the AICampus access_token.

    Cookies are per HOST (not per port) → the target app (Jupyter & co.)
    sets its own cookies on the same origin, which the browser sends in
    the same cookie header as access_token. Without passing them on,
    the target app loses its sessions (login loop); the access_token
    itself must not reach the container.
    """
    parts = [p.strip() for p in raw.split(";") if p.strip()]
    keep = [p for p in parts if p.split("=", 1)[0].strip() != "access_token"]
    return "; ".join(keep) if keep else None


def _cookie_value(raw: str, name: str) -> str:
    for part in raw.split(";"):
        kv = part.strip()
        if kv.startswith(name + "="):
            return kv.split("=", 1)[1]
    return ""


def _up_headers(headers, *, upgrade: bool) -> list[tuple[str, str]]:
    """Browser headers for the agent link (names lowercase).

    Dropped: host/cookie (→ _sanitize_cookie, added back separately),
    Connection/Keep-Alive/TE (reset by build_request_head),
    proxy headers, sec-websocket-extensions (see below). With `upgrade=True`:
    keep sec-websocket-* + set `Connection: Upgrade`/`Upgrade: websocket`
    (build_request_head recognizes the upgrade from the Connection header).
    """
    out: list[tuple[str, str]] = []
    ws: dict[str, str] = {}
    for name, value in headers.items():
        n = name.lower()
        if n in ("host", "cookie", "connection", "keep-alive",
                 "transfer-encoding", "upgrade", "proxy-authorization",
                 "proxy-authenticate", "te", "trailer"):
            continue
        if n in ("sec-websocket-key", "sec-websocket-version",
                 "sec-websocket-protocol"):
            ws[n] = value
            continue
        if n == "sec-websocket-extensions":
            # NEVER pass on to the target server: permessage-deflate is
            # not proxied through here (browser side internal to Uvicorn,
            # agent link raw here). If a deflate-capable target (e.g.
            # marimo/websockets) negotiated it, it would compress its
            # frames — they would pass through here as plaintext → binary garbage
            # in the browser (JSON.parse error). Targets without deflate
            # (Jupyter/Tornado) ignore it, which is why it only occurred with
            # Marimo.
            continue
        out.append((n, value))
    if upgrade:
        out.append(("upgrade", "websocket"))
        out.append(("connection", "upgrade"))
        if ws.get("sec-websocket-key"):
            out.append(("sec-websocket-key", ws["sec-websocket-key"]))
        out.append(("sec-websocket-version", ws.get("sec-websocket-version", "13")))
        if ws.get("sec-websocket-protocol"):
            out.append(("sec-websocket-protocol", ws["sec-websocket-protocol"]))
    return out


def _build_up_head(method: str, target: str,
                   headers: list[tuple[str, str]], token: str,
                   port: int, host: str | None = None) -> bytes:
    """Head for the agent link.

    `host`: original host (e.g. the preview subdomain) — MUST be
    passed on: target apps (esp. JupyterServer) compare
    Origin/Referer with the Host header (XSRF/XSSI protection); if
    127.0.0.1:<port> arrived, it would block all browser requests with
    Origin/Referer (opening files, creating files, WebSockets).
    Fallback only if the request arrives without a Host.
    """
    hdrs = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in headers]
    host_hdr = host or f"127.0.0.1:{port}"
    return build_request_head(
        method, target, hdrs,
        extra=[(b"x-agent-token", token.encode("latin-1")),
               (b"host", host_hdr.encode("latin-1"))])


def _parse_preview_path(rest: str, query: str) -> tuple[int | None, str]:
    """rest = '<port>' or '<port>/<subpath…>' → (port, upstream path).

    The upstream path is percent-encoded anew (ASGI delivers it decoded);
    the query stays raw. Invalid port → (None, "").
    """
    port_str, _, sub = rest.partition("/")
    if not port_str.isdigit() or not (0 < int(port_str) <= 65535):
        return None, ""
    up = "/" + quote(sub, safe="/") if sub else ""
    if query:
        up += "?" + query
    return int(port_str), up


# ── Subdomain preview ─────────────────────────────────────────────
# Every workspace web app gets its own subdomain:
#   https://<task>-<port>-<user>-<h6>.<PREVIEW_BASE_DOMAIN>/<app-path>
# The apps run on / (no base path). The subdomain is only a
# routing hint — auth remains the access_token cookie (user must
# match the label user) + the usual task/course check. The cookie
# is initially missing on the foreign domain → handoff ticket (one-shot,
# see preview_handoff) sets it on the first visit.

# Review labels: …-r<submission>-<h6> — the review target is part of the
# subdomain itself so that ALL requests to it (including app-internal
# XHR/WebSocket without a query) route to the review workspace.
_LABEL_RE = re.compile(
    r"^(\d{1,9})-(\d{1,5})-(\d{1,9})(?:-r(\d{1,9}))?-([0-9a-f]{6})$")
_TICKET_TTL = 60  # seconds (handoff ticket)
_used_tickets: dict[str, float] = {}  # jti → expiry (one-shot)


def _label_h6(task_id: int, port: int, user_id: int,
              review: int | None = None) -> str:
    """24-bit tag from the SECRET (label practically unguessable; auth
    remains the cookie — the tag only prevents arbitrary
    subdomains from routing to workspaces)."""
    rv = f":r{review}" if review is not None else ""
    return hashlib.sha256(
        f"{SECRET_KEY}|preview-subdomain|{task_id}:{port}:{user_id}{rv}"
        .encode()).hexdigest()[:6]


def preview_label(task_id: int, port: int, user_id: int,
                  review: int | None = None) -> str:
    """Stable subdomain label for (task, port, user[, review])."""
    return (f"{task_id}-{port}-{user_id}"
            + (f"-r{review}" if review is not None else "")
            + f"-{_label_h6(task_id, port, user_id, review)}")


def _parse_label_host(host: str):
    """Host (without port) → (task, port, user, h6, review) for a
    preview subdomain, otherwise None (review=None = live workspace)."""
    if not PREVIEW_BASE_DOMAIN:
        return None
    suffix = "." + PREVIEW_BASE_DOMAIN
    if not host.endswith(suffix):
        return None
    m = _LABEL_RE.match(host[: -len(suffix)])
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(5),
            int(m.group(4)) if m.group(4) else None)


def _query_param(query_b: bytes, name: str) -> str:
    for k, v in parse_qsl(query_b.decode("latin-1"), keep_blank_values=True):
        if k == name:
            return v
    return ""


def _ticket_create(task_id: int, port: int, user_id: int, next_path: str) -> str:
    """One-shot handoff ticket (JWT, 60 s): allows setting the
    access_token cookie on the subdomain for exactly this user/
    task/port."""
    from services import auth_service
    return auth_service.create_access_token(
        {"sub": user_id, "pv": 1, "task": task_id, "port": port,
         "next": next_path, "jti": secrets.token_hex(8)},
        expires_delta=timedelta(seconds=_TICKET_TTL))


def _ticket_check(ticket: str, task_id: int, port: int, user_id: int):
    """Validate a ticket (signature, expiry, binding, one-shot).
    Returns the bound target path or None."""
    from services import auth_service
    now = time.time()
    if len(_used_tickets) > 4096:
        for jti in [j for j, exp in _used_tickets.items() if exp < now]:
            _used_tickets.pop(jti, None)
    payload = auth_service.decode_access_token(ticket) if ticket else None
    if not payload or payload.get("pv") != 1:
        return None
    if payload.get("sub") != user_id:
        return None
    if payload.get("task") != task_id or payload.get("port") != port:
        return None
    jti = payload.get("jti")
    if not isinstance(jti, str) or jti in _used_tickets:
        return None
    _used_tickets[jti] = now + _TICKET_TTL
    nxt = payload.get("next") or "/"
    if (not isinstance(nxt, str) or not nxt.startswith("/")
            or nxt.startswith("//") or "\\" in nxt):
        nxt = "/"
    return nxt


def _error_page(status: int, title: str, hint: str = "") -> Response:
    hint_html = f"<p class='hint'>{hint}</p>" if hint else ""
    html = (
        f"<!doctype html><html lang='{i18n.get_lang()}'><head><meta charset='utf-8'>"
        "<title>AICampus-Preview</title></head>"
        "<body style='font-family:system-ui,sans-serif;max-width:42em;"
        "margin:5em auto;color:#374151;padding:0 1em'>"
        f"<h2 style='font-size:1.25rem'>{title}</h2>{hint_html}"
        "</body></html>")
    return Response(html, status_code=status, media_type="text/html",
                    headers={"Cache-Control": "no-store"})


class PreviewSubdomainMiddleware:
    """Routes preview subdomains directly to the preview proxy.

    Only active if PREVIEW_BASE_DOMAIN is set and the host is a
    label '<task>-<port>-<user>-<h6>' of the base domain; all
    other requests pass through unchanged (inner app).

    Deliberately raw ASGI (not BaseHTTPMiddleware): WebSocket scopes
    must be handled as well. HTTP+WS delegate to the
    usual route functions (preview_http/preview_ws) — same
    auth/task logic as in path mode.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = ""
        for n, v in scope.get("headers") or ():
            if n == b"host":
                host = v.decode("latin-1").lower()
                if host.rsplit(":", 1)[-1].isdigit() and ":" in host:
                    host = host.rsplit(":", 1)[0]
                break
        parsed = _parse_label_host(host)
        if parsed is None:
            await self.app(scope, receive, send)
            return
        task_id, port, user_id, h6, review_id = parsed
        # Outermost layer (before the language middleware): error pages in
        # the UI language of the label user
        i18n.set_lang(i18n.lang_of_user(user_id))
        if not hmac.compare_digest(
                _label_h6(task_id, port, user_id, review_id), h6):
            # Unknown subdomain: do not leak details
            if scope["type"] == "http":
                await _error_page(404, tr("Unknown preview."))(scope, receive, send)
            else:
                await StarletteWebSocket(scope, receive, send).close(code=4404)
            return

        path = scope.get("path") or "/"
        ticket = _query_param(scope.get("query_string") or b"", "ticket")
        if path == "/__preview_auth":
            await self._auth(scope, receive, send, task_id, port, user_id,
                             ticket)
            return

        cookie = ""
        for n, v in scope.get("headers") or ():
            if n == b"cookie":
                cookie = v.decode("latin-1")
                break
        from services import auth_service
        payload = auth_service.decode_access_token(
            _cookie_value(cookie, "access_token"))
        unauth = not payload or payload.get("sub") != user_id
        if unauth:
            # Browsers (esp. Chrome) load the PWA manifest WITHOUT
            # cookies (manifest fetch with credentials: omit, see
            # w3c/manifest#776 / Chromium 40734972). Without an exception
            # every app with a manifest (e.g. Marimo) floods the console
            # with 403s. The manifest is public app metadata
            # (name/icons, no workspace data) → the label user
            # (HMAC-verified) serves as identity; the
            # task/course checks in _resolve remain in place.
            manifest_fetch = (
                scope["type"] == "http" and path == "/manifest.json"
                and scope.get("method") in ("GET", "HEAD"))
            if not manifest_fetch:
                if scope["type"] == "http":
                    await _error_page(
                        403, tr("Access denied."),
                        tr("Open the task in AICampus — the link is only valid for your own session."))(scope, receive, send)
                else:
                    await StarletteWebSocket(scope, receive,
                                             send).close(code=1008)
                return

        rest = f"{port}/{path.lstrip('/')}"
        if review_id is not None:
            # Inject the review label as a review param into the query; the
            # routes (_split_review) pick it up and filter it out before
            # forwarding. The label is authoritative
            # (HMAC-verified) — existing review params
            # are replaced.
            qs = parse_qsl(scope.get("query_string") or b"",
                           keep_blank_values=True)
            qs = [(k, v) for k, v in qs if k != "review"]
            qs.append(("review", str(review_id)))
            scope["query_string"] = urlencode(qs).encode("latin-1")
        if scope["type"] == "http":
            response = await preview_http(
                task_id, rest, Request(scope, receive),
                trusted_user_id=user_id if unauth else None)
            await response(scope, receive, send)
        else:
            await preview_ws(task_id, rest,
                             StarletteWebSocket(scope, receive, send))

    @staticmethod
    async def _auth(scope, receive, send, task_id: int, port: int,
                    user_id: int, ticket: str) -> None:
        """Handoff: ticket → access_token cookie on the subdomain → 302."""
        if scope["type"] != "http":
            await StarletteWebSocket(scope, receive, send).close(code=1008)
            return
        nxt = _ticket_check(ticket, task_id, port, user_id)
        if nxt is None:
            resp = _error_page(
                403, tr("Handoff expired."),
                tr("Please reopen the preview via AICampus."))
            await resp(scope, receive, send)
            return
        from services import auth_service
        resp = RedirectResponse(nxt, status_code=302)
        resp.set_cookie(
            "access_token",
            auth_service.create_access_token({"sub": user_id}),
            httponly=True, secure=True, samesite="lax",
            max_age=8 * 3600, path="/")
        await resp(scope, receive, send)


# ── Agent link: TCP + WS frames + chunked ──────────────────────

async def _connect_agent(agent_url: str):
    """Raw connection to the agent's public port (same as the API: the agent
    front answers /ws-preview/… itself, see compute_agent/preview.py)."""
    split = urlsplit(agent_url)
    host = split.hostname or "127.0.0.1"
    port = split.port or (443 if split.scheme == "https" else 80)
    return await asyncio.wait_for(
        asyncio.open_connection(host, port), timeout=5)


async def _aclose(writer) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


def _encode_frame(opcode: int, payload: bytes) -> bytes:
    """WS frame for the agent link (we are the client → masked)."""
    head = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        head.append(0x80 | n)
    elif n < 1 << 16:
        head.append(0x80 | 126)
        head += n.to_bytes(2, "big")
    else:
        head.append(0x80 | 127)
        head += n.to_bytes(8, "big")
    mask = os.urandom(4)
    head += mask
    head += bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(head)


class _FrameReader:
    """Reads UNMASKED WS frames from the agent link (the target server
    is the server on its connection). Optional leftover buffer
    for frame bytes from the 101 head read."""

    def __init__(self, reader: asyncio.StreamReader,
                 pending: bytes = b"") -> None:
        self._r = reader
        self._buf = pending

    async def _take(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = await self._r.read(65536)
            if not chunk:
                raise _WsEof()
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    async def next(self) -> tuple[bool, int, bytes] | None:
        """(fin, opcode, payload); None = EOF."""
        try:
            b0, b1 = await self._take(2)
        except _WsEof:
            return None
        fin = bool(b0 & 0x80)
        op = b0 & 0x0F
        if b0 & 0x70:
            raise ValueError("RSV-Bits gesetzt (WS-Extension nicht unterstützt)")
        if b1 & 0x80:
            raise ValueError("Masked Frame von Server erwartet")
        n = b1 & 0x7F
        if n == 126:
            n = int.from_bytes(await self._take(2), "big")
        elif n == 127:
            n = int.from_bytes(await self._take(8), "big")
        if n > _WS_MSG_CAP:
            raise ValueError("WS-Frame zu groß")
        payload = await self._take(n) if n else b""
        return fin, op, payload


class _ChunkedDecoder:
    """Decodes the chunked framing of the agent link (the agent forwards
    the target's chunked encoding as raw bytes; ASGI/Starlette
    re-chunks the body itself)."""

    def __init__(self) -> None:
        self._buf = b""
        self._chunk = -1  # -1 = size line pending
        self._done = False

    def feed(self, data: bytes) -> bytes:
        if self._done:
            return b""
        self._buf += data
        out = bytearray()
        while True:
            if self._chunk < 0:
                idx = self._buf.find(b"\r\n")
                if idx < 0:
                    if len(self._buf) > 32:
                        raise ValueError("Chunk-Size defekt")
                    break
                line = self._buf[:idx].decode("latin-1")
                try:
                    self._chunk = int(line.split(";", 1)[0].strip() or "0", 16)
                except ValueError:
                    raise ValueError("Chunk-Size defekt") from None
                self._buf = self._buf[idx + 2:]
                if self._chunk == 0:
                    self._done = True  # ignore trailers
                    break
            n = min(self._chunk, len(self._buf))
            out += self._buf[:n]
            self._buf = self._buf[n:]
            self._chunk -= n
            if self._chunk == 0:
                if len(self._buf) < 2:
                    break
                self._buf = self._buf[2:]  # chunk CRLF
        return bytes(out)


# ── Auth + routing (sync, runs in the executor) ──────────────────────

def _split_review(query: str) -> tuple[int | None, str]:
    """Split the preview query into (review_submission_id, forwarded query).

    review=<id>: preview from the REVIEW workspace of this submission
    (path mode: from the browser; subdomain mode: injected by the middleware from the
    review label). The parameter is filtered out of the query before
    forwarding — the previewed app should not
    see it.
    """
    review = None
    kept = []
    for k, v in parse_qsl(query or "", keep_blank_values=True):
        if k == "review" and review is None:
            review = v
        else:
            kept.append((k, v))
    if review is None:
        return None, urlencode(kept)
    try:
        review_id = int(review)
    except ValueError:
        raise _AuthError(400, tr("Invalid review parameter."))
    if review_id <= 0:
        raise _AuthError(400, tr("Invalid review parameter."))
    return review_id, urlencode(kept)


def _resolve_sync(task_id: int, token: str,
                  trusted_user_id: int | None = None,
                  review_submission_id: int | None = None):
    """Cookie auth + task/course check + agent pick.

    trusted_user_id replaces the cookie auth with the label user
    (HMAC-verified subdomain) — only for cookie-free browser
    fetches without data character (PWA manifest, see middleware). The
    task/course membership is checked in that case too.

    review_submission_id: preview from the review workspace (separate
    workspace per submission). Access as in the review workspace: student
    only their own submission, otherwise PROF/tutor/global admin.

    Returns (agent_url, agent_key, workspace_key, user_id);
    None = degraded (503); raises _AuthError on 4xx.
    """
    from database.base import Session, engine
    from database.models import (GlobalUserRole, Submission, Task, User,
                                 UserCourse, CourseRole)
    from services import auth_service
    from services.workspace_service import workspace_key, workspace_service

    if trusted_user_id is not None:
        user_id = trusted_user_id
    else:
        payload = auth_service.decode_access_token(token) if token else None
        if not payload:
            raise _AuthError(401, tr("Not authenticated."))
        user_id = payload.get("sub")
    if not user_id:
        raise _AuthError(401, tr("Invalid token."))
    with Session(engine) as session:
        user = session.get(User, user_id)
        if user is None:
            raise _AuthError(401, tr("Not authenticated."))
        task = session.get(Task, task_id)
        if task is None:
            raise _AuthError(404, tr("Task not found."))
        membership = session.exec(
            select(UserCourse)
            .where(UserCourse.user_id == user.id)
            .where(UserCourse.course_id == task.course_id)
        ).first()
        if not membership or membership.role_in_course not in (
                CourseRole.STUDENT, CourseRole.TUTOR, CourseRole.PROF):
            raise _AuthError(403, tr("No access to this task."))
        if task.task_type.value != "workspace":
            raise _AuthError(400, tr("Not a workspace task."))
        if not workspace_service.is_enabled(session, task.course_id):
            return None
        if workspace_service.validate_task_ready(session, task):
            return None
        agent = workspace_service.pick_task_agent(session, task)
        if agent is None:
            return None
        if review_submission_id is not None:
            submission = session.get(Submission, review_submission_id)
            if submission is None or submission.task_id != task.id:
                raise _AuthError(404, tr("Submission not found."))
            if submission.student_id != user.id:
                if not (user.role == GlobalUserRole.ADMIN
                        or membership.role_in_course in (
                            CourseRole.PROF, CourseRole.TUTOR)):
                    raise _AuthError(
                        403, tr("Access to your own submissions only."))
            key = workspace_service.review_key(task, review_submission_id)
        else:
            key = workspace_key(task.course_id, task.id, user.id)
        return (agent["url"], agent.get("key") or "", key, user.id)


async def _resolve(task_id: int, token: str,
                   trusted_user_id: int | None = None,
                   review_submission_id: int | None = None):
    """_resolve_sync in the executor (DB) with a timeout."""
    # to_thread (instead of run_in_executor): carries over the ContextVars → tr()
    # returns the request's UI language
    return await asyncio.wait_for(
        asyncio.to_thread(
            _resolve_sync, task_id, token, trusted_user_id,
            review_submission_id),
        timeout=20)


# ── Routes ────────────────────────────────────────────────────────

@router.api_route(
    "/preview/{task_id}/{rest:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
)
async def preview_http(task_id: int, rest: str, request: Request,
                       trusted_user_id: int | None = None):
    """HTTP preview: streams request/response to the agent preview server.

    trusted_user_id: set only by the subdomain middleware (cookie-free
    PWA manifest fetches, see there).
    """
    try:
        review_id, fwd_query = _split_review(request.url.query)
    except _AuthError as e:
        return _json(e.status, e.message)
    port, up_path = _parse_preview_path(rest, fwd_query)
    if port is None:
        return _json(400, tr("Invalid port."))

    try:
        ctx = await _resolve(task_id, _cookie_value(
            request.headers.get("cookie", ""), "access_token"),
            trusted_user_id=trusted_user_id,
            review_submission_id=review_id)
    except _AuthError as e:
        return _json(e.status, e.message)
    except Exception:
        logger.warning("Preview proxy: auth/task check failed",
                       exc_info=True)
        return _json(500, tr("Internal error."))
    if ctx is None:
        return _json(503, tr("Workspace currently unavailable."))
    agent_url, agent_key, key, user_id = ctx

    method = request.method
    has_body = method in ("POST", "PUT", "PATCH", "DELETE")
    cl = request.headers.get("content-length")
    if has_body and cl is None:
        return _json(411, tr("Content-Length required."))
    if has_body and cl is not None:
        try:
            if int(cl) > _BODY_CAP:
                return _json(413, tr("File too large."))
        except ValueError:
            return _json(400, tr("Invalid Content-Length."))

    cookie = _sanitize_cookie(request.headers.get("cookie", ""))
    headers = _up_headers(request.headers, upgrade=False)
    if cookie:
        headers.append(("cookie", cookie))
    token = make_token(agent_key, f"ws:{key}",
                       task_id=task_id, student_id=user_id)

    try:
        a_reader, a_writer = await _connect_agent(agent_url)
    except (OSError, asyncio.TimeoutError):
        return _json(503, tr("Preview server of the compute engine unreachable."))

    try:
        a_writer.write(_build_up_head(
            method, f"/ws-preview/{key}/preview/{port}{up_path}",
            headers, token, port, host=request.headers.get("host")))
        await a_writer.drain()
        try:
            async for chunk in request.stream():
                a_writer.write(chunk)
                await a_writer.drain()
        except (OSError, ConnectionResetError, BrokenPipeError):
            await _aclose(a_writer)
            return _json(502, tr("Request body could not be forwarded."))

        # Response head from the agent
        try:
            resp_head_b, resp_leftover = await asyncio.wait_for(
                read_head(a_reader), timeout=_HEAD_TIMEOUT)
        except (HeadError, asyncio.TimeoutError, OSError):
            await _aclose(a_writer)
            return _json(502, tr("Target server in the workspace unreachable."))
        try:
            status, resp_headers = parse_response_head(resp_head_b)
        except HeadError:
            await _aclose(a_writer)
            return _json(502, tr("Invalid target response."))
        if status == 101:
            # WS upgrade never arrives here (Uvicorn → websocket scope)
            await _aclose(a_writer)
            return _json(502, tr("Unexpected upgrade — use WebSocket."))
    except Exception:
        await _aclose(a_writer)
        logger.warning("Preview proxy (HTTP): tunnel setup failed",
                       exc_info=True)
        return _json(502, tr("Target server in the workspace unreachable."))

    is_chunked = any(n == b"transfer-encoding" and b"chunked" in v
                     for n, v in resp_headers)
    hdrs: dict[str, str] = {}
    for n, v in resp_headers:
        if n in (b"connection", b"keep-alive", b"transfer-encoding",
                 b"x-frame-options", b"content-security-policy",
                 b"content-security-policy-report-only"):
            continue
        hdrs[n.decode("latin-1")] = v.decode("latin-1")
    # Preview subdomains show workspace apps (user content) → never index
    hdrs["x-robots-tag"] = "noindex, nofollow"
    # Path mode: relative Location headers of the workspace server (e.g.
    # Jupyter: 302 → /tree) would run against the AICampus app
    # itself without a prefix (404). Subdomain mode: the app runs on / → Location
    # stays. (Absolute/foreign locations also stay unchanged.)
    if status in (301, 302, 303, 307, 308) and "location" in hdrs:
        loc = hdrs["location"]
        host = request.headers.get("host", "").lower().rsplit(":", 1)[0]
        if loc.startswith("/") and not loc.startswith("//") \
                and _parse_label_host(host) is None:
            new = f"/preview/{task_id}/{port}{loc}"
            if review_id is not None:
                new += ("&" if "?" in new else "?") + f"review={review_id}"
            hdrs["location"] = new
    decoder = _ChunkedDecoder() if is_chunked else None

    async def _body():
        # a_writer belongs here from now on (closed at stream end —
        # the agent reliably closes after the body EOD).
        try:
            if resp_leftover:
                out = decoder.feed(resp_leftover) if decoder else resp_leftover
                if out:
                    yield out
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        a_reader.read(65536), timeout=_BODY_IDLE_TIMEOUT)
                except asyncio.TimeoutError:
                    break  # agent dead silent → end stream (leak protection)
                if not chunk:
                    break
                if decoder:
                    out = decoder.feed(chunk)
                    if out:
                        yield out
                else:
                    yield chunk
        except ValueError:
            logger.warning("Preview proxy (HTTP): chunked body broken",
                           exc_info=True)
        finally:
            await _aclose(a_writer)

    return StreamingResponse(_body(), status_code=status, headers=hdrs)


@router.websocket("/preview/{task_id}/{rest:path}")
async def preview_ws(task_id: int, rest: str, websocket: WebSocket):
    """WS preview: bridges browser frames (uvicorn-decoded) to the
    agent link (raw frames after the 101)."""
    try:
        review_id, fwd_query = _split_review(websocket.url.query)
    except _AuthError:
        await websocket.close(code=1008)
        return
    port, up_path = _parse_preview_path(rest, fwd_query)
    if port is None:
        await websocket.close(code=1008)
        return

    try:
        ctx = await _resolve(task_id, _cookie_value(
            websocket.headers.get("cookie", ""), "access_token"),
            review_submission_id=review_id)
    except _AuthError:
        await websocket.close(code=1008)
        return
    except Exception:
        logger.warning("Preview proxy (WS): auth/task check failed",
                       exc_info=True)
        await websocket.close(code=1011)
        return
    if ctx is None:
        await websocket.close(code=1013)
        return
    agent_url, agent_key, key, user_id = ctx
    token = make_token(agent_key, f"ws:{key}",
                       task_id=task_id, student_id=user_id)

    try:
        a_reader, a_writer = await _connect_agent(agent_url)
    except (OSError, asyncio.TimeoutError):
        await websocket.close(code=1013)
        return

    cookie = _sanitize_cookie(websocket.headers.get("cookie", ""))
    headers = _up_headers(websocket.headers, upgrade=True)
    if cookie:
        headers.append(("cookie", cookie))

    try:
        a_writer.write(_build_up_head(
            "GET", f"/ws-preview/{key}/preview/{port}{up_path}",
            headers, token, port, host=websocket.headers.get("host")))
        await a_writer.drain()
        resp_head_b, resp_leftover = await asyncio.wait_for(
            read_head(a_reader), timeout=_HEAD_TIMEOUT)
        status, resp_headers = parse_response_head(resp_head_b)
    except (OSError, HeadError, asyncio.TimeoutError, ValueError):
        await _aclose(a_writer)
        await websocket.close(code=1011)
        return
    if status != 101:
        await _aclose(a_writer)
        await websocket.close(code=1011)
        return

    # Pass the subprotocol negotiated by the target (if any) on to the
    # browser handshake.
    sub = next((v for n, v in resp_headers if n == b"sec-websocket-protocol"),
               None)
    try:
        await websocket.accept(
            subprotocol=sub.decode("latin-1") if sub else None)
    except Exception:
        await _aclose(a_writer)
        return

    frames = _FrameReader(a_reader, resp_leftover)

    async def _browser_to_agent() -> None:
        try:
            while True:
                msg = await websocket.receive()
                t = msg["type"]
                if t == "websocket.receive":
                    if "text" in msg:
                        opcode, payload = 0x1, msg["text"].encode("utf-8")
                    else:
                        opcode, payload = 0x2, msg.get("bytes") or b""
                    if len(payload) > _WS_MSG_CAP:
                        a_writer.write(_encode_frame(0x8, struct.pack(">H", 1009)))
                        await a_writer.drain()
                        return
                    try:
                        a_writer.write(_encode_frame(opcode, payload))
                        await a_writer.drain()
                    except Exception:
                        return
                elif t == "websocket.disconnect":
                    code = msg.get("code") or 1000
                    if not (1000 <= code <= 4999):
                        code = 1000
                    try:
                        a_writer.write(_encode_frame(0x8, struct.pack(">H", code)))
                        await a_writer.drain()
                    except Exception:
                        pass
                    return
        except Exception:
            pass

    async def _agent_to_browser() -> None:
        buf = bytearray()
        cur: int | None = None
        try:
            while True:
                try:
                    fr = await frames.next()
                except Exception:
                    raise
                if fr is None:
                    break
                fin, op, payload = fr
                if op == 0x8:  # close: echo + close the browser side
                    code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 1000
                    try:
                        a_writer.write(_encode_frame(0x8, payload[:2] or b""))
                        await a_writer.drain()
                    except Exception:
                        pass
                    if not (1000 <= code <= 4999):
                        code = 1000
                    await websocket.close(code=code)
                    return
                if op == 0x9:  # ping → pong (browser side is handled by uvicorn)
                    a_writer.write(_encode_frame(0xA, payload))
                    await a_writer.drain()
                    continue
                if op == 0xA:  # pong: ignore
                    continue
                if op != 0x0:  # data frame (continuation = 0)
                    cur = op
                buf.extend(payload)
                if len(buf) > _WS_MSG_CAP:
                    try:
                        a_writer.write(_encode_frame(0x8, struct.pack(">H", 1009)))
                        await a_writer.drain()
                    except Exception:
                        pass
                    await websocket.close(code=1009)
                    return
                if fin:  # (reassembled) message complete
                    if cur == 0x1:
                        await websocket.send({"type": "websocket.send",
                                              "text": buf.decode("utf-8", "replace")})
                    else:
                        await websocket.send({"type": "websocket.send",
                                              "bytes": bytes(buf)})
                    buf = bytearray()
                    cur = None
        except Exception:
            logger.warning("Preview WS: agent pump ended (error)",
                           exc_info=True)
        # EOF without close frame
        try:
            await websocket.close(code=1001)
        except Exception:
            pass

    t1 = asyncio.create_task(_browser_to_agent())
    t2 = asyncio.create_task(_agent_to_browser())
    try:
        done, _pending = await asyncio.wait({t1, t2},
                                            return_when=asyncio.FIRST_COMPLETED)
        for t in (t1, t2):
            t.cancel()
        for t in (t1, t2):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        # Also close the agent writer when the handler is cancelled (client RST, shutdown)
        # — otherwise the agent pump waits forever for
        # EOF and the relay eats the container's pids limit.
        await _aclose(a_writer)
    # Browser side possibly still open (agent EOF without close)
    try:
        await websocket.close(code=1001)
    except Exception:
        pass


@router.get("/preview-handoff/{task_id}")
async def preview_handoff(request: Request,
                          task_id: int,
                          port: int = Query(0),
                          path: str = Query("/"),
                          review: int | None = Query(None)):
    """302 to the preview subdomain (only with PREVIEW_BASE_DOMAIN).

    First visit: creates the access_token cookie on the subdomain via a
    one-shot handoff ticket (/__preview_auth) and then shows the
    app at `path`. The browser follows the chain in an iframe OR a new tab
    — the UI uses only this URL, it does not know the label.

    review=<submission_id>: review workspace — the subdomain itself
    carries the review target (label …-r<id>-…), all requests to it
    route to the submission, auth check as in the review workspace.
    """
    if not PREVIEW_BASE_DOMAIN:
        return _json(400, tr("Preview subdomains are not configured."))
    if not (1 <= port <= 65535):
        return _json(400, tr("Invalid port."))
    nxt = (path or "/").strip()
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        return _json(400, tr("Invalid path."))
    if review is not None and review <= 0:
        return _json(400, tr("Invalid submission."))
    try:
        ctx = await _resolve(task_id, _cookie_value(
            request.headers.get("cookie", ""), "access_token"),
            review_submission_id=review)
    except _AuthError as e:
        return _json(e.status, e.message)
    except Exception:
        logger.warning("Preview handoff: auth/task check failed",
                       exc_info=True)
        return _json(500, tr("Internal error."))
    if ctx is None:
        return _json(503, tr("Workspace currently unavailable."))
    _agent_url, _agent_key, _key, user_id = ctx
    if not user_id:
        return _json(401, tr("Not authenticated."))
    ticket = _ticket_create(task_id, port, user_id, nxt)
    label = preview_label(task_id, port, user_id, review)
    return RedirectResponse(
        url=(f"https://{label}.{PREVIEW_BASE_DOMAIN}"
             f"/__preview_auth?ticket={ticket}"),
        status_code=302)
