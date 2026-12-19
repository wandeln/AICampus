"""
Notifications (in-app bell in the top bar):

- GET  /api/notifications           → unread notifications + unread counter
- GET  /api/notifications/stream    → SSE live stream (M2): one event per new
                                       notification; the
                                       frontend reloads list/badge from it
- POST /api/notifications/read-all  → mark all as read
- POST /api/notifications/{id}/read → mark a single one as read

"Read" is soft: read_at is set and the entries stay in the
DB (history/statistics), but the API list only shows unread ones.
"""

import asyncio
import json
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import update
from sqlmodel import Field, Session, SQLModel, func, select

from api.forum import advance_channel_read_state, latest_message_id
from database.base import get_session
from database.models import Notification, User
from services import notifications
from services.auth_service import get_current_user
from services.i18n import tr
from services.timeutil import utc_iso

router = APIRouter(prefix="/api/notifications", tags=["Benachrichtigungen"])


def _item_dict(n: Notification) -> dict:
    return {
        "id": n.id,
        "type": n.type,
        "title": n.title,
        "body": n.body,
        "link": n.link,
        "course_id": n.course_id,
        "created_at": utc_iso(n.created_at),
    }


def _get_owned(session: Session, user: User, notification_id: int) -> Notification:
    """Load notification and make sure it belongs to the user."""
    n = session.get(Notification, notification_id)
    if not n or n.user_id != user.id:
        raise HTTPException(404, tr("Notification not found."))
    return n


@router.get("")
async def list_notifications(
    limit: int = Query(30, ge=1, le=100, description="Anzahl der letzten Einträge"),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Unread notifications of the user (newest first) + counter.

    Read entries (read_at set) stay in the DB but are
    no longer listed.
    """
    items = session.exec(
        select(Notification)
        .where(Notification.user_id == user.id)
        .where(Notification.read_at.is_(None))
        .order_by(Notification.id.desc())  # type: ignore[union-attr]
        .limit(limit)
    ).all()
    unread = session.exec(
        select(func.count())  # type: ignore[call-overload]
        .select_from(Notification)
        .where(Notification.user_id == user.id)
        .where(Notification.read_at.is_(None))
    ).one()
    return {"unread_count": unread, "items": [_item_dict(n) for n in items]}


@router.get("/stream")
async def notification_stream(
    request: Request,
    last_event_id: str = "",
    user: User = Depends(get_current_user),
):
    """SSE live stream of the bell (M2): one event per new notification.

    The event only serves as a trigger for the client — list/badge are then
    freshly loaded via GET /api/notifications (read status always current).
    Every 30 s without an event a keep-alive comment, so that proxies/connections
    are not dropped. On disconnect FastAPI aborts the generator
    (GeneratorExit) → finally unregisters the queue again.

    Reconnect (header Last-Event-ID or ?last_event_id=): redeliver missed events
    from the replay buffer; gap unknown → event "resync"
    (pages silently reload their content completely).
    """
    q = notifications.subscribe(user.id)
    last = request.headers.get("last-event-id") or last_event_id
    replay = notifications.replay_since(user.id, last) if last else []

    async def gen():
        try:
            sent = 0
            if replay is None:
                yield f"id: {notifications.current_event_id()}\nevent: resync\ndata: {{}}\n\n"
            else:
                for seq, payload in replay:
                    sent = seq
                    yield f"id: {notifications.event_id(seq)}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                if not last:  # Start ID so that a later reconnect can redeliver
                    yield f"id: {notifications.current_event_id()}\nevent: hello\ndata: {{}}\n\n"
            while True:
                try:
                    seq, payload = await asyncio.wait_for(q.get(), timeout=30)
                    if seq <= sent:
                        continue  # already sent via replay
                    yield f"id: {notifications.event_id(seq)}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            notifications.unsubscribe(user.id, q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx & co. must not buffer the stream, otherwise
            # events would arrive only in batches (irrelevant directly without a proxy)
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/read-all")
async def mark_all_notifications_read(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Mark all unread notifications of the user as read.

    Side effect (forum): forum_message notifications of a channel
    mark the channel as read up to the last message — the red
    dots on the forum tab and channels disappear with the bell.
    """
    forum_channels = {
        (n.course_id, n.channel_id)
        for n in session.exec(
            select(Notification.course_id, Notification.channel_id)
            .where(Notification.user_id == user.id)
            .where(Notification.type == "forum_message")
            .where(Notification.read_at.is_(None))
            .where(Notification.channel_id.is_not(None))
        ).all()
    }
    result = session.exec(
        update(Notification)
        .where(Notification.user_id == user.id)
        .where(Notification.read_at.is_(None))
        .values(read_at=datetime.now())
    )
    for course_id, channel_id in forum_channels:
        advance_channel_read_state(
            session, user.id, channel_id, latest_message_id(session, course_id, channel_id)
        )
    session.commit()
    if result.rowcount:  # update other open tabs immediately (instead of waiting for the poll)
        notifications.notify_read(user.id)  # type: ignore[arg-type]
    return {"ok": True}


class ReadTypeRequest(SQLModel):
    type: str = Field(max_length=50)
    course_id: Optional[int] = None


@router.post("/read-type")
async def mark_notifications_read_by_type(
    data: ReadTypeRequest,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Mark notifications of one type (optionally per course) as read.

    Auto-read hook for frontend flows whose "viewed contents" have no
    own endpoint (e.g. the script questions dialog): whoever opens the
    dialog sees the answers → the bell may be empty.
    """
    stmt = (
        update(Notification)
        .where(Notification.user_id == user.id)
        .where(Notification.type == data.type)
        .where(Notification.read_at.is_(None))
    )
    if data.course_id is not None:
        stmt = stmt.where(Notification.course_id == data.course_id)
    result = session.exec(stmt.values(read_at=datetime.now()))
    session.commit()
    if result.rowcount:  # update other open tabs immediately
        notifications.notify_read(user.id)  # type: ignore[arg-type]
    return {"ok": True}


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Mark a single notification as read."""
    n = _get_owned(session, user, notification_id)
    if n.read_at is None:
        n.read_at = datetime.now()
        session.add(n)
        session.commit()
        notifications.notify_read(user.id)  # type: ignore[arg-type]  # update other tabs immediately
    return {"ok": True}
