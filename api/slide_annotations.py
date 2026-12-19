"""
Live notes for slide decks (pen, whiteboard, laser).

- WS  /ws/courses/{c}/slides/{d}/live          Deck room (tutors send, students read)
- GET /api/courses/{c}/slides/{d}/annotations        all notes (tutor; init)
- GET /api/courses/{c}/slides/{d}/annotations/slide  one slide (tutor; student only if released)
- GET /api/courses/{c}/slides/{d}/annotations/state  {shared}
- PUT /api/courses/{c}/slides/{d}/access             access level hidden|visible|notes (tutor)
- GET/POST/DELETE /api/courses/{c}/slides/{d}/invite  invite link (key I): read / create or
                                                     renew (old one invalid) / delete (tutor).
                                                     Guests have the rights of students (deck access level).

Persistence/reconciliation: services/slide_index_service.py, room: services/slide_live.py.
See docs/LLM-plans/slide-annotations-live-share.md.
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlmodel import Session, select

from database.base import engine, get_session
from database.models import (
    CourseMaterial, CourseRole, GlobalUserRole, MaterialType, User, UserCourse,
)
from services import enrollment_service
from services import slide_index_service as svc
from services import slide_invite_service as invites
from services import slide_live as live
from services.auth_service import decode_access_token, get_current_user, get_optional_user
from services.i18n import tr

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Slide-Notizen"])

MAX_MSG = 300_000
MAX_GUESTS = 300     # Guest connections per deck


def _access(session: Session, user: User, course_id: int, deck_id: int) -> tuple[CourseMaterial, bool]:
    """(Deck, is_tutor) — 403/404 wie slides_present_page."""
    deck = session.get(CourseMaterial, deck_id)
    if (not deck or deck.course_id != course_id or deck.material_type != MaterialType.SLIDES
            or deck.deleted_at is not None):
        raise HTTPException(404, tr("Slide deck not found."))
    enrollment_service.read_access(session, user, course_id)  # Member or preview (like a student)
    m = session.exec(select(UserCourse).where(
        UserCourse.user_id == user.id, UserCourse.course_id == course_id)).first()
    is_admin = user.role == GlobalUserRole.ADMIN
    is_tutor = is_admin or (m is not None and m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR))
    if not deck.is_visible and not is_tutor:
        raise HTTPException(404, tr("Slide deck not found."))
    return deck, is_tutor


# ─── REST ───────────────────────────────────────────────────────────

def _notes_access(request: Request, session: Session, user: Optional[User], course_id: int, deck_id: int):
    """(is_tutor, shared): guests like students (notes only if released)."""
    guest = invites.guest_for(request, session, user, course_id, deck_id)
    if guest:
        return False, svc.is_shared(session, deck_id)
    _deck, is_tutor = _access(session, user, course_id, deck_id)
    return is_tutor, svc.is_shared(session, deck_id)


@router.get("/api/courses/{course_id}/slides/{deck_id}/annotations")
def get_annotations(course_id: int, deck_id: int, request: Request, session: Session = Depends(get_session),
                    user: Optional[User] = Depends(get_optional_user)):
    is_tutor, shared = _notes_access(request, session, user, course_id, deck_id)
    if not is_tutor and not shared:     # Students (PDF export): only released notes
        raise HTTPException(403, tr("Notes are not released."))
    return {"shared": shared, "rows": svc.load_all(session, session.get(CourseMaterial, deck_id))}


@router.get("/api/courses/{course_id}/slides/{deck_id}/annotations/slide")
def get_annotations_slide(course_id: int, deck_id: int, uid: str, request: Request, session: Session = Depends(get_session),
                          user: Optional[User] = Depends(get_optional_user)):
    is_tutor, shared = _notes_access(request, session, user, course_id, deck_id)
    if not is_tutor and not shared:
        raise HTTPException(403, tr("Notes are not released."))
    if not svc.UID_RE.match(uid):
        raise HTTPException(400, tr("Invalid slide ID."))
    return {"rows": svc.load_slide(session, deck_id, uid)}


@router.get("/api/courses/{course_id}/slides/{deck_id}/annotations/state")
def get_annotation_state(course_id: int, deck_id: int, request: Request, session: Session = Depends(get_session),
                         user: Optional[User] = Depends(get_optional_user)):
    return {"shared": _notes_access(request, session, user, course_id, deck_id)[1]}


@router.put("/api/courses/{course_id}/slides/{deck_id}/access")
async def put_access(course_id: int, deck_id: int, body: dict, session: Session = Depends(get_session),
                     user: User = Depends(get_current_user)):
    """Access level of the deck: hidden | visible (visible without notes) | notes (with notes)."""
    deck, is_tutor = _access(session, user, course_id, deck_id)
    if not is_tutor:
        raise HTTPException(403, tr("Tutors only."))
    level = body.get("level")
    if level not in ("hidden", "visible", "notes"):
        raise HTTPException(400, tr("Invalid level."))
    deck.is_visible = level != "hidden"
    deck.updated_at = datetime.now(timezone.utc)
    session.add(deck)
    session.commit()
    shared = level == "notes"
    svc.set_shared(session, deck_id, shared, user.id)
    _apply_share(deck_id, shared)
    if level == "hidden" and (room := live.room_if_exists(deck_id)):
        live.close_guests(room)   # Guests may never get more than students
    return {"level": level}


def _apply_share(deck_id: int, shared: bool) -> None:
    room = live.room_if_exists(deck_id)
    if room is None:
        return
    room.shared = shared
    for c in list(room.conns):
        live.enqueue(c, {"type": "share", "shared": shared})   # Students + guests


# ─── Invite link (key I) ───────────────────────────────────────

def _invite_out(request: Request, session: Session, deck: CourseMaterial) -> dict:
    """url (None = no link), deck access level (applies to students AND guests), viewer count."""
    inv = invites.get(session, deck.id)
    scheme = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = scheme if scheme in ("http", "https") else request.url.scheme
    room = live.room_if_exists(deck.id)
    access = "hidden" if not deck.is_visible else ("notes" if svc.is_shared(session, deck.id) else "visible")
    return {"url": f"{scheme}://{request.url.netloc}/i/{inv.token}" if inv else None, "access": access,
            "guests": live.guest_count(room) if room else 0}


def _tutor_deck(session: Session, user: User, course_id: int, deck_id: int) -> CourseMaterial:
    deck, is_tutor = _access(session, user, course_id, deck_id)
    if not is_tutor:
        raise HTTPException(403, tr("Tutors only."))
    return deck


@router.get("/api/courses/{course_id}/slides/{deck_id}/invite")
def get_invite(course_id: int, deck_id: int, request: Request, session: Session = Depends(get_session),
               user: User = Depends(get_current_user)):
    return _invite_out(request, session, _tutor_deck(session, user, course_id, deck_id))


@router.post("/api/courses/{course_id}/slides/{deck_id}/invite")
async def create_invite(course_id: int, deck_id: int, request: Request, session: Session = Depends(get_session),
                        user: User = Depends(get_current_user)):
    """Create or renew link (old link immediately invalid, guests are disconnected)."""
    deck = _tutor_deck(session, user, course_id, deck_id)
    invites.create_or_regenerate(session, deck_id, user.id)
    if room := live.room_if_exists(deck_id):
        live.close_guests(room)
    return _invite_out(request, session, deck)


@router.delete("/api/courses/{course_id}/slides/{deck_id}/invite")
async def delete_invite(course_id: int, deck_id: int, request: Request, session: Session = Depends(get_session),
                        user: User = Depends(get_current_user)):
    deck = _tutor_deck(session, user, course_id, deck_id)
    invites.delete(session, deck_id)
    if room := live.room_if_exists(deck_id):
        live.close_guests(room)
    return _invite_out(request, session, deck)


# ─── WebSocket ──────────────────────────────────────────────────────

def _apply_sync(deck_id: int, op: dict, redo: dict, actor: int):
    with Session(engine) as s:
        result = svc.apply_op(s, deck_id, op, redo)
        if result and op.get("kind") in ("undo", "redo"):
            # Trigger + author of the group (sid prefix = user ID) → hint "undone by X"
            sid = result["sids"][0] if "sids" in result else result["events"][0].get("sid", "")
            author = int(sid.split("-")[0]) if sid.split("-")[0].isdigit() else None
            result["by"] = actor
            if author is not None and author != actor and (u := s.get(User, author)):
                result["author"] = u.name
        return result


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e7


@router.websocket("/ws/courses/{course_id}/slides/{deck_id}/live")
async def live_ws(ws: WebSocket, course_id: int, deck_id: int) -> None:
    token = ws.cookies.get("access_token", "")
    payload = decode_access_token(token) if token else None
    user_id = payload.get("sub") if payload else None
    guest = None
    try:
        with Session(engine) as session:
            user = session.get(User, user_id) if user_id else None
            if user is not None and (invites.is_member(session, user, course_id)
                                     or enrollment_service.is_preview(session, user, course_id)):
                _deck, is_tutor = _access(session, user, course_id, deck_id)
                shared, name = svc.is_shared(session, deck_id), user.name
            else:       # Guest with invite link (cookie)
                guest = invites.invite_from_cookie(session, ws.cookies, course_id, deck_id)
                if guest is None:
                    await ws.close(code=4401 if user is None else 4403)
                    return
                is_tutor, user_id, name, shared = False, 0, "Gast", svc.is_shared(session, deck_id)
    except HTTPException:
        await ws.close(code=4403)
        return

    await ws.accept()
    room = live.get_room(deck_id, shared)
    if guest and sum(1 for c in room.conns if c.guest) >= MAX_GUESTS:
        await ws.close(code=4429)
        return
    conn = live.Conn(ws, user_id, name, is_tutor, guest=bool(guest),
                     invited=not is_tutor and ws.query_params.get("invited") == "1")   # Student via invite link
    live.join(room, conn)
    try:
        while not conn.dead:
            text = await ws.receive_text()
            if len(text) > MAX_MSG:
                await ws.close(code=1009)
                break
            if not is_tutor:
                continue  # Students are read-only
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            if isinstance(msg, dict):
                await _handle(room, conn, msg)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.warning("[SlideLive] connection (deck %s) closed", deck_id, exc_info=True)
    finally:
        live.leave(room, conn)


async def _handle(room: live.Room, conn: live.Conn, msg: dict) -> None:
    t = msg.get("type")

    if t == "op":
        if not conn.allow("op", 60):
            return
        cs, seq = msg.get("cs"), msg.get("seq")
        if not (isinstance(cs, str) and len(cs) <= 40 and isinstance(seq, int)):
            return
        async with room.lock:
            if seq <= room.seqs.get(cs, 0):           # Retry after reconnect
                live.enqueue(conn, {"type": "ack", "seq": seq, "dup": True})
                return
            result = await asyncio.to_thread(_apply_sync, room.deck_id, msg, room.redo, conn.user_id)
            room.seqs[cs] = seq
            if len(room.seqs) > 500:
                room.seqs.pop(next(iter(room.seqs)))
            if result is None:
                live.enqueue(conn, {"type": "ack", "seq": seq, "err": True})
                return
            if msg.get("kind") in ("undo", "redo"):
                # shared history: result goes to ALL (including the trigger), the ack carries no rev
                live.enqueue(conn, {"type": "ack", "seq": seq})
                live.broadcast(room, {"type": "op", **result})
                return
            live.enqueue(conn, {"type": "ack", "seq": seq, "rev": result.get("rev")})
            live.broadcast(room, {"type": "op", **result}, exclude=conn)

    elif t == "laser":
        if not conn.live or not conn.allow("laser", 60):
            return
        slide = msg.get("slide")
        if not (isinstance(slide, str) and svc.UID_RE.match(slide)):
            return
        out = {"type": "laser", "cid": conn.id, "slide": slide, "on": bool(msg.get("on", True)),
               "pressed": bool(msg.get("pressed"))}
        if out["on"]:
            if not (_num(msg.get("x")) and _num(msg.get("y"))):
                return
            out["x"], out["y"] = msg["x"], msg["y"]
            pts = msg.get("pts")
            if isinstance(pts, list):
                out["pts"] = [[p[0], p[1]] for p in pts[:40]
                              if isinstance(p, list) and len(p) == 2 and _num(p[0]) and _num(p[1])]
        live.broadcast(room, out, exclude=conn)

    elif t == "view":
        if not conn.allow("view", 20):
            return
        slide, f, mode, board = msg.get("slide"), msg.get("f", -1), msg.get("mode", 0), msg.get("board", 0)
        if not (isinstance(slide, str) and svc.UID_RE.match(slide) and isinstance(f, int)
                and mode in (0, 1) and isinstance(board, int) and 0 <= board < 1000):
            return
        conn.pres = {"slide": slide, "f": f, "mode": mode, "board": board,
                     "active": bool(msg.get("active", True)), "ts": time.time()}
        if conn.live:
            live.push_presence(room)

    elif t == "live":
        if not conn.allow("live", 5):
            return
        # Lecturer makes themselves live-followable for students (and other lecturers) / no longer
        on = bool(msg.get("on"))
        if on and not conn.live:
            conn.live_at = time.time()
        conn.live = on
        live.push_presence(room)
