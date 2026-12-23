"""
Raw HTTP primitives for the preview proxies (agent + backend).

Browser ⇄ backend proxy (ASGI, backend main port) ⇄ agent proxy
         (TCP :8701) ⇄ docker-exec relay (pipes) ⇄ target server in the
         container

The agent proxy tunnels raw HTTP/1.1 (incl. 101 WS upgrade) through
a TCP connection: Uvicorn/ASGI cannot pass on an HTTP→WS upgrade
(WS requests are converted into the ASGI WebSocket flow), so it runs as a
raw asyncio server. The backend proxy, on the other hand, is an ASGI bridge
on the backend main port (same-origin → no mixed content behind an
HTTPS reverse proxy) with its own RFC 6455 frame codec for the agent
bar (see preview_proxy.py).
Shared: head parsing, hop-by-hop filter, error responses and
bidirectional pumping.
"""

import asyncio


class HeadError(Exception):
    """Head incomplete, too large or broken."""


# IMPORTANT: bytes! Header names are bytes everywhere (see parse_*_head) —
# a str frozenset would never match and let hop-by-hop headers (incl.
# connection) through unfiltered (→ duplicate connection headers,
# upgrade detection dead, app keeps connection open → relay leaks).
HOP_BY_HOP = frozenset({
    b"connection", b"keep-alive", b"proxy-authenticate",
    b"proxy-authorization", b"te", b"trailer", b"transfer-encoding",
    b"upgrade",
})


def parse_request_head(head: bytes) -> tuple[str, str, list[tuple[bytes, bytes]]]:
    """Request head → (method, target, headers). Target = path+query (raw,
    percent-encoding is preserved). Header names lowercase, values stripped."""
    try:
        line, _, rest = head.partition(b"\r\n")
        parts = line.decode("latin-1").split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/"):
            raise ValueError
        method, target = parts[0], parts[1]
    except Exception:
        raise HeadError("Ungültiger Request-Head") from None
    headers: list[tuple[bytes, bytes]] = []
    for line in rest.split(b"\r\n"):
        if not line:
            continue
        name, sep, value = line.partition(b":")
        if not sep:
            continue
        headers.append((name.strip().lower(), value.strip()))
    return method.upper(), target, headers


def parse_response_head(head: bytes) -> tuple[int, list[tuple[bytes, bytes]]]:
    """Response head → (status, headers)."""
    try:
        line, _, rest = head.partition(b"\r\n")
        parts = line.decode("latin-1").split(" ", 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/"):
            raise ValueError
        status = int(parts[1])
    except Exception:
        raise HeadError("Ungültiger Response-Head") from None
    headers: list[tuple[bytes, bytes]] = []
    for line in rest.split(b"\r\n"):
        if not line:
            continue
        name, sep, value = line.partition(b":")
        if not sep:
            continue
        headers.append((name.strip().lower(), value.strip()))
    return status, headers


def filter_hop_by_hop(headers):
    """Separate hop-by-hop headers.

    Returns (rest, upgrade_wanted, upgrade_value): `upgrade_wanted` is
    True if the connection header contained `upgrade` (then the
    upgrade is kept in the upstream request).
    """
    out: list[tuple[bytes, bytes]] = []
    upgrade_wanted = False
    upgrade_value = b""
    for name, value in headers:
        if name in HOP_BY_HOP:
            # IMPORTANT: bytes comparison (name comes from parse_*_head as bytes)
            if name == b"connection":
                tokens = [t.lower().strip() for t in value.split(b",")]
                upgrade_wanted = b"upgrade" in tokens
            elif name == b"upgrade" and value:
                upgrade_value = value
            continue
        out.append((name, value))
    return out, upgrade_wanted, upgrade_value


def build_request_head(method: str, target: str,
                       headers: list[tuple[bytes, bytes]],
                       extra: list[tuple[bytes, bytes]] | None = None) -> bytes:
    """Build upstream request head (hop-by-hop replaced by
    `connection: close` or `connection: upgrade`)."""
    rest, upgrade, upgrade_value = filter_hop_by_hop(headers)
    lines = [f"{method} {target} HTTP/1.1".encode("latin-1")]
    for name, value in rest:
        lines.append(name + b": " + value)
    for name, value in extra or []:
        lines.append(name + b": " + value)
    if upgrade:
        lines.append(b"upgrade: " + upgrade_value)
        lines.append(b"connection: upgrade")
    else:
        lines.append(b"connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n"


def build_response_head(status: int,
                        headers: list[tuple[bytes, bytes]]) -> bytes:
    """Response head for the peer: normalize connection header
    (101: keep upgrade; otherwise connection: close)."""
    lines = [f"HTTP/1.1 {status}".encode("latin-1")]
    for name, value in headers:
        if name in (b"connection", b"keep-alive"):
            continue
        lines.append(name + b": " + value)
    if status == 101:
        lines.append(b"connection: upgrade")
    else:
        lines.append(b"connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n"


def build_error(status: int, message: str = "") -> bytes:
    """Clear error response (head + body, connection: close)."""
    text = {
        400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
        404: "Not Found", 411: "Length Required", 413: "Payload Too Large",
        502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout",
    }.get(status, "Error")
    body = f"AICampus-Preview: {text}"
    if message:
        body += f" — {message[:300]}"
    body_b = body.encode("utf-8", "replace")
    return (
        f"HTTP/1.1 {status} {text}\r\n"
        "content-type: text/plain; charset=utf-8\r\n"
        f"content-length: {len(body_b)}\r\n"
        "connection: close\r\n\r\n"
    ).encode("latin-1") + body_b


async def read_head(reader, cap: int = 65536) -> tuple[bytes, bytes]:
    """Read TCP head until \r\n\r\n. Returns (head, leftover body bytes)."""
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = await reader.read(65536)
        if not chunk:
            raise HeadError("Verbindung vor Head-Ende geschlossen")
        buf.extend(chunk)
        if len(buf) > cap:
            raise HeadError("Head zu groß")
    end = buf.index(b"\r\n\r\n") + 4
    return bytes(buf[:end]), bytes(buf[end:])


async def _pump(read, write, timeout: float | None = None) -> None:
    """read() → bytes (b'' = EOF) until write(bytes); stops on
    EOF/error/idle timeout (peer dead silent without FIN/RST)."""
    while True:
        try:
            if timeout is not None:
                data = await asyncio.wait_for(read(), timeout)
            else:
                data = await read()
        except Exception:
            return
        if not data:
            return
        try:
            await write(data)
        except Exception:
            return


async def pump_pair(read_a, write_a, read_b, write_b,
                    idle_timeout: float | None = None) -> None:
    """Pump two directions in parallel; ends when one direction hits
    EOF/error/idle timeout (the other is then cancelled).

    read_x: async, returns bytes (b'' = EOF) · write_x: async(bytes).
    """
    t1 = asyncio.create_task(_pump(read_a, write_a, idle_timeout))
    t2 = asyncio.create_task(_pump(read_b, write_b, idle_timeout))
    await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    for t in (t1, t2):
        t.cancel()
    for t in (t1, t2):
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass  # cancellation is the normal end state


class _ChunkedFraming:
    """Detects the end of a chunked transfer.

    The bytes are passed through UNCHANGED (pass-through) — only
    the framing is counted here (size line, chunk data, CRLF,
    trailer up to the empty line).
    """

    def __init__(self) -> None:
        self.state = "SIZE"
        self.chunk = 0
        self.buf = b""

    def feed(self, data: bytes) -> bool:
        """Submit new bytes; True = transfer complete (EOD)."""
        self.buf += data
        while True:
            if self.state == "SIZE":
                idx = self.buf.find(b"\r\n")
                if idx < 0:
                    if len(self.buf) > 32:
                        raise HeadError("Chunk-Size defekt")
                    break
                line = self.buf[:idx].decode("latin-1")
                try:
                    self.chunk = int(line.split(";", 1)[0].strip() or "0", 16)
                except ValueError:
                    raise HeadError("Chunk-Size defekt") from None
                self.buf = self.buf[idx + 2:]
                self.state = "BODY" if self.chunk else "TRAIL"
            elif self.state == "BODY":
                n = min(self.chunk, len(self.buf))
                self.buf = self.buf[n:]  # bytes: slice-del not possible
                self.chunk -= n
                if self.chunk:
                    break  # chunk continues in the next read
                self.state = "BODYCRLF"
            elif self.state == "BODYCRLF":
                if len(self.buf) < 2:
                    break
                self.buf = self.buf[2:]
                self.state = "SIZE"
            else:  # TRAIL: trailers end with an empty line
                idx = self.buf.find(b"\r\n")
                if idx < 0:
                    if len(self.buf) > 8192:
                        raise HeadError("Chunk-Trailers zu groß")
                    break
                self.buf = self.buf[idx + 2:]
                return True
        return False


class ResponseBody:
    """Tracks the end of the response body (counting only, no decoding).

    Mode: none (no body) | length (Content-Length) | chunked
    (Transfer-Encoding) | close (body until pipe EOF).
    """

    NONE = "none"
    LENGTH = "length"
    CHUNKED = "chunked"
    CLOSE = "close"

    def __init__(self, status: int, headers: list[tuple[bytes, bytes]],
                 head_method: bool = False):
        self._chunked: _ChunkedFraming | None = None
        self._remaining = 0
        lower = {name: value for name, value in headers}
        te = lower.get(b"transfer-encoding", b"")
        if head_method or status in (204, 304):
            self.mode = self.NONE
        elif b"chunked" in te:
            self._chunked = _ChunkedFraming()
            self.mode = self.CHUNKED
        elif b"content-length" in lower:
            try:
                self._remaining = int(lower[b"content-length"])
            except ValueError:
                self._remaining = 0
            self.mode = self.NONE if self._remaining <= 0 else self.LENGTH
        else:
            self.mode = self.CLOSE

    def feed(self, data: bytes) -> bool:
        """Submit passed-through body bytes; True = EOD reached."""
        if not data:
            return False
        if self.mode == self.LENGTH:
            self._remaining -= len(data)
            return self._remaining <= 0
        if self.mode == self.CHUNKED:
            return self._chunked.feed(data)
        return False
