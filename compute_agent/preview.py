"""
Workspace preview server of the agent (raw asyncio, second agent port).

Why not FastAPI/ASGI: Uvicorn intercepts `Upgrade: websocket`
requests and converts them into the ASGI WebSocket flow — the raw
HTTP→101 passthrough needed for the relay tunnel is not possible
via ASGI. The server is therefore its own asyncio server — and the FRONT of
the agent: it listens on the public agent port (config.PORT), handles
/ws-preview/… itself and passes every other connection byte-for-byte to
the API (uvicorn on 127.0.0.1:API_INTERNAL_PORT). One port per engine
for API + preview (SSH tunnels forward only that port). Additionally on the
legacy PREVIEW_PORT (compose network). The only preview client is the
backend preview proxy (services/preview_proxy.py).

Request (from the backend):  <METHOD> /ws-preview/{key}/preview/{port}{target}
Auth: X-Agent-Token (HMAC, op = ws:{key}) — manually via verify_token_raw.
Upstream: app path <target> DIRECTLY — the preview apps run on /
(subdomain preview: each app has its own subdomain, see
services/preview_proxy.py).

Flow per request:
  reserve relay slot (semaphore per workspace+port, see below) →
  container running check → ensure relay (docker cp) →
  docker exec -i /tmp/relay {port} → upstream request (hop-by-hop off)
  → response pass-through (101: bidirectional pumping; otherwise body pump
  with Content-Length/chunked end detection).

Each request gets its own relay process (docker-exec, ~4
PIDs) — the semaphore limits the parallel relays per
(workspace, port) to _RELAY_MAX_CONCURRENT (pids protection, see there).
"""

import asyncio
import fcntl
import logging
import os
import re
import signal
import subprocess
import threading

from . import auth, config, docker_ops
from .preview_pipe import (HeadError, ResponseBody, build_error,
                           build_request_head, build_response_head,
                           filter_hop_by_hop, parse_request_head,
                           parse_response_head, pump_pair, read_head)
from .reaper import REGISTRY

logger = logging.getLogger("compute_agent")

# /ws-preview/{key}/preview/{port}{target} — target empty or "/…"
_ROUTE_RE = re.compile(
    r"^/ws-preview/(?P<key>[^/]+)/preview/(?P<port>\d{1,5})(?P<target>/\S*)?$")

_HEAD_TIMEOUT = 60.0  # response head of the target (incl. relay connect)
_REQ_BODY_TIMEOUT = 60.0   # client no longer delivers the request body
_PUMP_IDLE_TIMEOUT = 120.0  # no more data (upstream OR client) →
                            # end session + kill relay. Leak protection:
                            # a dead client/upstream without FIN/RST
                            # would otherwise hold the docker-exec per connection
                            # forever (→ pids limit of the container).

# Concurrency cap per (workspace, port): max. parallel relay processes.
# Background: 1 relay = its own Go process (~4 PIDs). Without a cap, a
# JupyterLab load burst (hundreds of asset requests) + TB auto-refresh +
# WS retry loops spawn hundreds of relays → the container's pids cgroup is exhausted
# → the relays themselves die on EAGAIN ("newosproc") → 502 → browser
# retries → EVEN more relays (feedback loop; observed: complete
# crash of TB + Jupyter + terminal blocked). With a cap: relay PIDs are
# bounded (12 × ~4 ≈ 48), surplus requests wait briefly in the
# queue instead of spawning a new relay process.
_RELAY_MAX_CONCURRENT = 12
_RELAY_WAIT_TIMEOUT = 30.0


async def _write_all(writer, data: bytes) -> None:
    writer.write(data)
    await writer.drain()


class _FdStreamReader:
    """Pipe fd via loop.add_reader (nonblocking, event loop thread).

    IMPORTANT: No `run_in_executor(None, os.read, …)` — every long-lived
    connection (SSE/WS preview) would block an executor thread
    forever. The default pool has only min(32, CPU+4)
    threads; a Jupyter UI load burst (~15 parallel relays) exhausts
    it completely → after that the WHOLE agent freezes (terminal input,
    new terminals, relay spawns — all executor-based).
    add_reader holds 0 threads per connection (same pattern as the
    PTY read in terminal.py).
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, fd: int) -> None:
        self._loop = loop
        self._fd = fd
        self._buf = bytearray()
        self._waker = asyncio.Event()
        self._done = False
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        loop.add_reader(fd, self._on_readable)

    def _on_readable(self) -> None:
        try:
            while True:
                chunk = os.read(self._fd, 65536)
                if not chunk:
                    self._done = True
                    self._waker.set()
                    return
                self._buf.extend(chunk)
        except (BlockingIOError, InterruptedError):
            pass  # no (more) data → it was the callback
        except OSError:
            self._done = True
            self._waker.set()
            return
        if self._buf:
            self._waker.set()

    async def read(self, n: int) -> bytes:
        """Up to n bytes; b'' = EOF (pipe closed)."""
        while not self._buf:
            if self._done:
                return b""
            self._waker.clear()
            await self._waker.wait()
        n = min(n, len(self._buf))
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def close(self) -> None:
        try:
            self._loop.remove_reader(self._fd)
        except Exception:
            pass


class PreviewServer:
    """Raw TCP server for the preview tunnel (single instance: `server`)."""

    def __init__(self) -> None:
        self._servers: list[asyncio.Server] = []
        self._relay_slots: dict[tuple[str, int], asyncio.Semaphore] = {}

    def _relay_sem(self, key: str, port: int) -> asyncio.Semaphore:
        sem = self._relay_slots.get((key, port))
        if sem is None:
            sem = asyncio.Semaphore(_RELAY_MAX_CONCURRENT)
            self._relay_slots[(key, port)] = sem
        return sem

    async def start(self) -> None:
        self._servers = [
            await asyncio.start_server(self._handle, config.HOST, config.PORT),
            await asyncio.start_server(self._handle, "0.0.0.0", config.PREVIEW_PORT),
        ]
        logger.info("Agent front on %s:%s (API → 127.0.0.1:%s + preview), "
                    "legacy preview port %s", config.HOST, config.PORT,
                    config.API_INTERNAL_PORT, config.PREVIEW_PORT)

    async def stop(self) -> None:
        for srv in self._servers:
            srv.close()
            await srv.wait_closed()
        self._servers = []

    # ── Connection ────────────────────────────────────────────────

    async def _handle(self, reader, writer) -> None:
        try:
            await self._handle_conn(reader, writer)
        except Exception:
            logger.debug("Preview connection error", exc_info=True)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _pass_to_api(reader, writer, first: bytes) -> None:
        """Not a preview request → raw pass-through to the API (uvicorn).
        The whole connection stays with the API (keep-alive, WebSocket
        upgrades for the terminal, streaming) — no idle timeout, the API
        and the client end it."""
        try:
            a_reader, a_writer = await asyncio.wait_for(asyncio.open_connection(
                "127.0.0.1", config.API_INTERNAL_PORT), timeout=5)
        except (OSError, asyncio.TimeoutError):
            await _write_all(writer, build_error(502))
            return
        try:
            await _write_all(a_writer, first)

            async def w_api(data: bytes) -> None:
                await _write_all(a_writer, data)

            async def w_client(data: bytes) -> None:
                await _write_all(writer, data)

            await pump_pair(lambda: reader.read(65536), w_api,
                            lambda: a_reader.read(65536), w_client)
        finally:
            try:
                a_writer.close()
                await a_writer.wait_closed()
            except Exception:
                pass

    async def _handle_conn(self, reader, writer) -> None:
        loop = asyncio.get_running_loop()
        try:
            head_b, leftover = await asyncio.wait_for(
                read_head(reader), timeout=_HEAD_TIMEOUT)
        except (HeadError, asyncio.TimeoutError):
            # Idle/closed client (e.g. pooled keep-alive connection that
            # never sent a request) → close silently: an unsolicited 400
            # could be read as the answer to its next request.
            return
        try:
            method, target, headers = parse_request_head(head_b)
        except HeadError:
            await _write_all(writer, build_error(400))
            return

        m = _ROUTE_RE.match(target.split("?", 1)[0])
        if not m:
            await self._pass_to_api(reader, writer, head_b + leftover)
            return
        key = m.group("key")
        port = int(m.group("port"))
        rest = m.group("target") or "/"
        if "?" in target:
            rest += "?" + target.split("?", 1)[1]

        try:
            docker_ops.key_parts(key)
        except docker_ops.DockerError:
            await _write_all(writer, build_error(404))
            return
        token = dict(headers).get(b"x-agent-token", b"").decode("latin-1")
        try:
            payload = auth.verify_token_raw(token)
        except ValueError:
            await _write_all(writer, build_error(401))
            return
        if payload.get("op") not in ("*", f"ws:{key}"):
            await _write_all(writer, build_error(403))
            return

        hdrs = dict(headers)
        if b"transfer-encoding" in hdrs:  # chunked uploads → 411
            await _write_all(writer, build_error(411))
            return
        try:
            content_length = int(hdrs.get(b"content-length", b"0") or 0)
        except ValueError:
            await _write_all(writer, build_error(400))
            return

        # reserve relay slot (see _RELAY_MAX_CONCURRENT) — without a slot
        # no relay process is spawned (pids protection).
        sem = self._relay_sem(key, port)
        try:
            await asyncio.wait_for(
                sem.acquire(), timeout=_RELAY_WAIT_TIMEOUT)
        except asyncio.TimeoutError:
            await _write_all(writer, build_error(
                503, "Zu viele parallele Preview-Verbindungen"))
            return

        # container + relay (sync docker CLI → executor)
        try:
            proc = await loop.run_in_executor(
                None, self._spawn_relay, key, port)
        except docker_ops.DockerError as e:
            sem.release()
            await _write_all(writer, build_error(e.status))
            return
        if proc is None:
            sem.release()
            await _write_all(writer, build_error(409))
            return

        out = None
        try:
            err_buf = bytearray()

            def _drain_err() -> None:
                # stderr drain (pipe would otherwise fill up → relay blocks)
                try:
                    while True:
                        chunk = os.read(proc.stderr.fileno(), 65536)
                        if not chunk:
                            break
                        if len(err_buf) < 16384:
                            err_buf.extend(chunk[:16384 - len(err_buf)])
                except Exception:
                    pass
            threading.Thread(target=_drain_err, daemon=True).start()

            # relay STDOUT via add_reader (0 executor threads per
            # connection, see _FdStreamReader). Create before sending the
            # request: early response bytes are safely held in the kernel pipe
            # buffer.
            out = _FdStreamReader(loop, proc.stdout.fileno())

            # upstream request to the relay (→ target in the container).
            # IMPORTANT: flush — Popen.stdin is a BufferedWriter;
            # without a flush the (small) head would stay in the buffer and the
            # relay would never see the request (→ head timeout/504).
            async def _send_to_relay(data: bytes) -> None:
                def _write_flush() -> None:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                await loop.run_in_executor(None, _write_flush)

            # upstream: app path directly — the apps run on /
            # (subdomain preview; there is no base path anymore).
            _, upgrade_wanted, _ = filter_hop_by_hop(headers)
            up_head = build_request_head(method, rest, headers)
            await _send_to_relay(up_head)
            if leftover:
                take = min(len(leftover), content_length)
                if take:
                    await _send_to_relay(leftover[:take])
                    content_length -= take
            while content_length > 0:
                try:
                    chunk = await asyncio.wait_for(
                        reader.read(min(65536, content_length)),
                        timeout=_REQ_BODY_TIMEOUT)
                except asyncio.TimeoutError:
                    break  # client no longer delivers → best effort
                if not chunk:
                    break  # client finished early → best effort
                await _send_to_relay(chunk)
                content_length -= len(chunk)

            if not upgrade_wanted:
                # request fully forwarded → EOF to the relay
                # (→ half-close towards the target). This lets the relay
                # exit immediately once the target closes the connection
                # — the session doesn't wait until the 120 s
                # idle timeout for a relay EOF that without stdin EOF
                # would never come.
                def _close_stdin() -> None:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                await loop.run_in_executor(None, _close_stdin)

            # response head from the relay (target connect error → EOF → 502)
            head_buf = bytearray()
            try:
                while b"\r\n\r\n" not in head_buf:
                    chunk = await asyncio.wait_for(
                        out.read(65536), timeout=_HEAD_TIMEOUT)
                    if not chunk:
                        err_text = err_buf.decode(errors="replace").strip()
                        logger.warning("Preview %s port %s without head: %s",
                                       key, port, err_text[:300])
                        await _write_all(writer, build_error(
                            502, err_text or "Ziel-Server nicht erreichbar"))
                        return
                    head_buf.extend(chunk)
                    # The limit applies to the ANSWER HEAD — but a single read
                    # can deliver up to 64 KB HEAD+BODY (local
                    # pipes often deliver large responses in one piece).
                    # 128 KB = 2× max read, so that only a truly huge
                    # head (e.g. 100 KB cookies) is aborted.
                    if len(head_buf) > 131072:
                        await _write_all(writer, build_error(502))
                        return
            except asyncio.TimeoutError:
                await _write_all(writer, build_error(504))
                return
            end = head_buf.index(b"\r\n\r\n") + 4
            try:
                status, resp_headers = parse_response_head(bytes(head_buf[:end]))
            except HeadError:
                await _write_all(writer, build_error(502))
                return
            leftover = bytes(head_buf[end:])
            await _write_all(writer, build_response_head(status, resp_headers))

            if status == 101:
                # upgrade (WebSocket etc.): leftover may already contain frame
                # bytes → pass those on first, then pump.
                if leftover:
                    await _write_all(writer, leftover)

                async def _w_client(data: bytes) -> None:
                    await _write_all(writer, data)

                await pump_pair(
                    lambda: reader.read(65536), _send_to_relay,
                    lambda: out.read(65536), _w_client,
                    idle_timeout=_PUMP_IDLE_TIMEOUT)
            else:
                body = ResponseBody(status, resp_headers,
                                    head_method=(method == "HEAD"))
                eod = False
                if leftover:
                    await _write_all(writer, leftover)
                    eod = body.feed(leftover)

                async def _pump_step() -> bool:
                    """One 64 KB step (relay read + client write);
                    True = EOD/EOF."""
                    nonlocal eod
                    chunk = await out.read(65536)
                    if not chunk:
                        return True
                    await _write_all(writer, chunk)
                    eod = body.feed(chunk)
                    return eod

                while not eod:
                    try:
                        eod = await asyncio.wait_for(
                            _pump_step(), timeout=_PUMP_IDLE_TIMEOUT)
                    except asyncio.TimeoutError:
                        # dead-silent client/upstream (no FIN) → end session,
                        # otherwise the relay hangs forever.
                        logger.warning(
                            "Preview %s port %s: idle timeout (%.0f s) — "
                            "ending relay session", key, port,
                            _PUMP_IDLE_TIMEOUT)
                        break
        finally:
            # end relay session (new process per request — see plan)
            sem.release()
            if out is not None:
                out.close()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except Exception:
                    pass

    # ── Relay spawn (sync, runs in the executor) ─────────────────────

    def _spawn_relay(self, key: str, port: int) -> subprocess.Popen | None:
        """Check container + ensure relay + start exec."""
        REGISTRY.touch(key)
        if docker_ops.container_state(key) != "running":
            docker_ops._ensure_running(key)  # missing → DockerError(409)
        docker_ops.ensure_relay(key)
        try:
            # GOMAXPROCS=1: Go runtime per relay from ~5 to ~2 threads
            # (reduces pids pressure during load bursts; relay is I/O-,
            # not CPU-bound → no performance loss).
            return subprocess.Popen(
                ["docker", "exec", "-i", "-e", "GOMAXPROCS=1",
                 docker_ops.container_name(key),
                 "/tmp/relay", str(port)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            raise docker_ops.DockerError(
                f"Relay-Start fehlgeschlagen: {e}", 500) from e


server = PreviewServer()
