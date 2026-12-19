"""
Deck room for live notes (WebSocket): connections, presence, broadcast.

One in-memory room per deck (single-process Uvicorn → permissible, like the
SSE queues in notifications.py; NEVER run with several workers).
Each connection has its own send queue + writer task so that a slow
client neither blocks others nor changes the message order.

Students receive notes (ops) and laser only once the deck is released with notes
(``room.shared``). Presence (following) goes to everyone — but only from
lecturers who are "live" (``Conn.live``, set by the lecturer via popup/key V,
ephemeral).

See docs/LLM-plans/slide-annotations-live-share.md.
"""

import asyncio
import json
import logging
import time
from typing import Optional

from fastapi import WebSocket

logger = logging.getLogger(__name__)

QUEUE_MAX = 1000
LASER_DROP_ABOVE = 50     # drop laser messages when the queue is this full
PING_SECONDS = 25         # keeps proxy idle timeouts open


class Conn:
    _next_id = 0

    def __init__(self, ws: WebSocket, user_id: int, name: str, tutor: bool, guest: bool = False,
                 invited: bool = False):
        Conn._next_id += 1
        self.id = Conn._next_id
        self.ws = ws
        self.user_id = user_id
        self.name = name
        self.tutor = tutor
        self.guest = guest                   # guest with invite link (no account, read-only)
        self.viewer = guest or invited       # counts as viewer (guest or student via invite link)
        self.q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self.pres: Optional[dict] = None     # {slide, f, mode, board, active, ts}
        self.live = False                    # lecturer is released for following/laser
        self.live_at = 0.0                   # live since when (guests automatically follow the first one)
        self.dead = False
        self.writer: Optional[asyncio.Task] = None
        self._win = {}                       # rate limit: kind → (window start, count)

    def allow(self, kind: str, per_sec: int) -> bool:
        now = time.monotonic()
        start, n = self._win.get(kind, (now, 0))
        if now - start >= 1:
            start, n = now, 0
        self._win[kind] = (start, n + 1)
        return n < per_sec


class Room:
    def __init__(self, deck_id: int, shared: bool):
        self.deck_id = deck_id
        self.shared = shared
        self.conns: set[Conn] = set()
        self.lock = asyncio.Lock()           # serializes ops per deck (order + rev)
        self.seqs: dict[str, int] = {}       # cs → last processed seq (dedup on reconnect)
        self.redo: dict = {}                 # shared redo buffer per line (ephemeral)

    def visible_to(self, c: Conn, force: bool = False) -> bool:
        return force or c.tutor or self.shared   # guests like students


_rooms: dict[int, Room] = {}
_loop: Optional[asyncio.AbstractEventLoop] = None   # event loop of the WS connections (for calls from worker threads)


def get_room(deck_id: int, shared: bool) -> Room:
    room = _rooms.get(deck_id)
    if room is None:
        room = _rooms[deck_id] = Room(deck_id, shared)
    return room


def room_if_exists(deck_id: int) -> Optional[Room]:
    return _rooms.get(deck_id)


# ─── Sending ─────────────────────────────────────────────────────────

def enqueue(c: Conn, msg: dict) -> None:
    """Non-blocking into the connection's queue. Full → close the connection
    (the client reconnects and reloads the slide)."""
    if c.dead:
        return
    if msg.get("type") == "laser" and c.q.qsize() > LASER_DROP_ABOVE:
        return
    try:
        c.q.put_nowait(json.dumps(msg, separators=(",", ":")))
    except asyncio.QueueFull:
        logger.warning("[SlideLive] Queue full (user %s) — closing connection.", c.user_id)
        c.dead = True
        asyncio.create_task(_close(c))


async def _close(c: Conn, code: int = 1013) -> None:
    c.dead = True
    try:
        await c.ws.close(code=code)
    except Exception:
        pass


async def writer(c: Conn) -> None:
    """Sends the connection's queue in order; ping when idle."""
    try:
        while True:
            try:
                data = await asyncio.wait_for(c.q.get(), timeout=PING_SECONDS)
            except asyncio.TimeoutError:
                data = '{"type":"ping"}'
            await asyncio.wait_for(c.ws.send_text(data), timeout=5)
    except Exception:
        c.dead = True


def broadcast(room: Room, msg: dict, exclude: Optional[Conn] = None, force: bool = False) -> None:
    for c in list(room.conns):
        if c is exclude or not room.visible_to(c, force):
            continue
        enqueue(c, msg)


# ─── Presence ───────────────────────────────────────────────────────

def presence_list(room: Room) -> list[dict]:
    """Active, live-released tutors (visible tab) with current position; per user
    the latest entry (several tabs of the same user → one dropdown entry)."""
    best: dict[int, Conn] = {}
    for c in room.conns:
        if not c.tutor or not c.live or not c.pres or not c.pres.get("active"):
            continue
        cur = best.get(c.user_id)
        if cur is None or c.pres["ts"] > cur.pres["ts"]:
            best[c.user_id] = c
    since: dict[int, float] = {}
    for c in room.conns:
        if c.tutor and c.live:
            since[c.user_id] = min(since.get(c.user_id, c.live_at), c.live_at)
    out = []
    for c in best.values():
        p = c.pres
        out.append({"cid": c.id, "uid": c.user_id, "name": c.name, "slide": p["slide"], "f": p["f"],
                    "mode": p["mode"], "board": p["board"], "ts": p["ts"], "since": since[c.user_id]})
    out.sort(key=lambda e: -e["ts"])
    return out


def push_presence(room: Room) -> None:
    broadcast(room, {"type": "presence", "tutors": presence_list(room)}, force=True)


# ─── Guests (invite link) ─────────────────────────────────────────

def guest_count(room: Room) -> int:
    return sum(1 for c in room.conns if c.viewer)


def push_guests(room: Room) -> None:
    """Viewer count to the lecturers (popup of key I)."""
    msg = {"type": "guests", "n": guest_count(room)}
    for c in list(room.conns):
        if c.tutor:
            enqueue(c, msg)


def notify_content(deck_id: int, payload: dict) -> None:
    """Deck content changed (from any thread): guests have no notification stream
    → signal via their deck WebSocket (without content; they reload via their normal access)."""
    room, loop = _rooms.get(deck_id), _loop
    if room is None or loop is None:
        return
    msg = {"type": "content", **{k: v for k, v in payload.items() if k in ("origin_media", "origin_type", "embedded")}}

    def send() -> None:
        for c in list(room.conns):
            if c.guest:
                enqueue(c, msg)
    loop.call_soon_threadsafe(send)


def close_guests(room: Room) -> None:
    """Link deleted/renewed or deck hidden: disconnect guests (client shows a notice)."""
    for c in list(room.conns):
        if c.guest:
            asyncio.create_task(_close(c, 4403))


# ─── Join / Leave ───────────────────────────────────────────────────

def join(room: Room, c: Conn) -> None:
    global _loop
    _loop = asyncio.get_running_loop()
    room.conns.add(c)
    c.writer = asyncio.create_task(writer(c))
    enqueue(c, {"type": "hello", "shared": room.shared, "tutor": c.tutor,
                "uid": c.user_id, "cid": c.id, "guest": c.guest})
    enqueue(c, {"type": "presence", "tutors": presence_list(room)})
    if c.viewer:
        push_guests(room)
    elif c.tutor:
        enqueue(c, {"type": "guests", "n": guest_count(room)})


def leave(room: Room, c: Conn) -> None:
    room.conns.discard(c)
    c.dead = True
    if c.writer:
        c.writer.cancel()
    if c.tutor and c.live:
        push_presence(room)
    if c.viewer:
        push_guests(room)
    if not room.conns:
        _rooms.pop(room.deck_id, None)
