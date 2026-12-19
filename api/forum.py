"""
Course forum: chat in channels per course.

All course roles (student/tutor/PROF) can read and write in all channels.
All members may create channels; rename/delete only
the creator or tutor/PROF. Delete messages: own ones for everyone,
any for tutor/PROF.

Channels:
- GET    /courses/{course_id}/forum/channels
- POST   /courses/{course_id}/forum/channels
- PATCH  /courses/{course_id}/forum/channels/{channel_id}
- DELETE /courses/{course_id}/forum/channels/{channel_id}

Messages (in the channel):
- GET    /courses/{course_id}/forum/channels/{channel_id}/messages
         - ?after_id=N: only messages newer than N (for polling)
- POST   /courses/{course_id}/forum/channels/{channel_id}/messages
- DELETE /courses/{course_id}/forum/channels/{channel_id}/messages/{message_id}

Emoji reactions (messenger style, toggle):
- POST   /courses/{course_id}/forum/channels/{channel_id}/messages/{message_id}/reactions
         - Body {emoji}: set/remove own reaction, returns new list
- GET    /courses/{course_id}/forum/channels/{channel_id}/messages/{message_id}/reactions

Read status (for unread counter):
- POST   /courses/{course_id}/forum/channels/{channel_id}/read
         - ?up_to_id=N: mark channel as read up to message N

Mute (personal, no more bell notifications from the channel):
- POST   /courses/{course_id}/forum/channels/{channel_id}/mute
- DELETE /courses/{course_id}/forum/channels/{channel_id}/mute
"""

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text, update
from sqlmodel import Session, func, select

from database.base import get_session
from database.models import (
    CourseRole,
    ForumChannel,
    ForumChannelCreate,
    ForumChannelMute,
    ForumChannelReadState,
    ForumChannelUpdate,
    ForumMessage,
    ForumMessageCreate,
    GlobalUserRole,
    MessageReactionToggle,
    Notification,
    User,
    UserCourse,
)
from services import media_service, notifications, reactions
from services.auth_service import require_course_access
from services.i18n import tr
from services.timeutil import campus_date, utc_iso

router = APIRouter(prefix="/api", tags=["Forum"])

# The forum is open to all course members (student/tutor/PROF) + admins.
_ALL_COURSE_ROLES = (CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)

FORUM_PAGE_SIZE = 200

DEFAULT_CHANNEL_NAME = "Allgemein"


def _role_in_course(session: Session, user: User, course_id: int) -> Optional[str]:
    """Role of the user in the course (as a string) or None if no membership."""
    uc = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if uc:
        return uc.role_in_course.value
    return "ADMIN" if user.role == GlobalUserRole.ADMIN else None


def _is_staff(session: Session, user: User, course_id: int) -> bool:
    """Admin (global) or tutor/PROF in the course."""
    if user.role == GlobalUserRole.ADMIN:
        return True
    return _role_in_course(session, user, course_id) in (
        CourseRole.PROF.value,
        CourseRole.TUTOR.value,
    )


def _get_channel(session: Session, course_id: int, channel_id: int) -> ForumChannel:
    """Load channel in the course or 404."""
    ch = session.exec(
        select(ForumChannel)
        .where(ForumChannel.id == channel_id)
        .where(ForumChannel.course_id == course_id)
    ).first()
    if not ch:
        raise HTTPException(404, tr("Channel not found."))
    return ch


def _channel_dict(
    ch: ForumChannel,
    last_message_at: Optional[datetime],
    can_manage: bool,
    unread_count: int = 0,
    muted: bool = False,
) -> dict[str, Any]:
    """Channel as API/template dict (incl. last message + permissions)."""
    return {
        "id": ch.id,
        "name": ch.name,
        "description": ch.description,
        "can_manage": can_manage,
        "muted": muted,
        "last_message_at": utc_iso(last_message_at),
        "last_message_label": campus_date(last_message_at),  # Datum in Campus-Zone
        "unread_count": unread_count,
    }


def _message_dict(
    msg: ForumMessage,
    sender: Optional[User],
    role: str,
    can_delete: bool,
    reactions: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """A message as template/API JSON (incl. sender info + reactions)."""
    return {
        "id": msg.id,
        "channel_id": msg.channel_id,
        "content": msg.content,
        "created_at": utc_iso(msg.created_at),
        "user_id": msg.user_id,
        "username": sender.username if sender else "unknown",
        "name": sender.name if sender else "unknown",
        "role": role,
        "avatar": media_service.avatar_url(sender.avatar) if sender else None,
        "can_delete": can_delete,
        "reactions": reactions or [],
    }


def load_unread_counts(session: Session, course_id: int, user_id: int) -> dict[int, int]:
    """Unread messages per channel (one query for the whole course).

    Unread = messages with id > last read state of the user
    (forum_channel_read_state; without an entry → all are unread).
    """
    sql = """
        SELECT m.channel_id, COUNT(*) AS cnt
        FROM forum_messages AS m
        LEFT JOIN forum_channel_read_state AS rs
          ON rs.user_id = :user_id AND rs.channel_id = m.channel_id
        WHERE m.course_id = :course_id AND m.channel_id IS NOT NULL
          AND m.id > COALESCE(rs.last_read_message_id, 0)
        GROUP BY m.channel_id
    """
    rows = session.execute(
        text(sql).bindparams(user_id=user_id, course_id=course_id)
    ).all()
    return {ch_id: cnt for ch_id, cnt in rows}


def muted_channel_ids(session: Session, user_id: int) -> set[int]:
    """Channels the user has muted (forum_channel_mutes)."""
    return set(
        session.exec(
            select(ForumChannelMute.channel_id).where(ForumChannelMute.user_id == user_id)
        ).all()
    )


def load_channels_payload(
    session: Session,
    course_id: int,
    viewer: User,
    viewer_role: Optional[str],
) -> list[dict[str, Any]]:
    """All channels of the course (creation order) + last message + unread counter."""
    channels = session.exec(
        select(ForumChannel)
        .where(ForumChannel.course_id == course_id)
        .order_by(ForumChannel.id)  # type: ignore[call-overload]
    ).all()

    last_msgs = dict(
        session.exec(
            select(ForumMessage.channel_id, func.max(ForumMessage.created_at))
            .where(ForumMessage.course_id == course_id)
            .group_by(ForumMessage.channel_id)  # type: ignore[call-overload]
        ).all()
    )

    is_staff = viewer.role == GlobalUserRole.ADMIN or viewer_role in (
        CourseRole.PROF.value,
        CourseRole.TUTOR.value,
    )
    unread = load_unread_counts(session, course_id, viewer.id)
    muted = muted_channel_ids(session, viewer.id)
    return [
        _channel_dict(
            ch,
            last_msgs.get(ch.id),
            can_manage=is_staff or ch.created_by == viewer.id,
            # The unread counter stays visible even for muted channels (frontend
            # shows it in gray); only the bell + forum tab badge are unsubscribed.
            unread_count=unread.get(ch.id, 0),
            muted=ch.id in muted,
        )
        for ch in channels
    ]


def load_forum_payload(
    session: Session,
    course_id: int,
    channel_id: int,
    viewer: User,
    viewer_role: Optional[str],
    after_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Loads forum messages of a channel chronologically + sender info (no N+1).

    after_id: None → last FORUM_PAGE_SIZE messages (initial load),
              otherwise only messages with id > after_id (polling).
    """
    msgs = session.exec(
        select(ForumMessage)
        .where(ForumMessage.course_id == course_id)
        .where(ForumMessage.channel_id == channel_id)
        .order_by(ForumMessage.id.desc())  # type: ignore[attr-defined]
    ).all()
    msgs = list(reversed(msgs))  # chronological (oldest first)
    if after_id is not None:
        msgs = [m for m in msgs if m.id > after_id]
    else:
        msgs = msgs[-FORUM_PAGE_SIZE:]

    user_ids = {m.user_id for m in msgs}
    if not user_ids:
        return []

    users = {
        u.id: u
        for u in session.exec(select(User).where(User.id.in_(user_ids))).all()  # type: ignore[attr-defined]
    }
    roles = {
        uc.user_id: uc.role_in_course.value
        for uc in session.exec(
            select(UserCourse)
            .where(UserCourse.course_id == course_id)
            .where(UserCourse.user_id.in_(user_ids))  # type: ignore[attr-defined]
        ).all()
    }

    is_staff = viewer.role == GlobalUserRole.ADMIN or viewer_role in (CourseRole.PROF.value, CourseRole.TUTOR.value)
    msg_reactions = reactions.load_reactions(
        session, reactions.KIND_FORUM, [m.id for m in msgs], viewer.id
    )
    return [
        _message_dict(
            m,
            users.get(m.user_id),
            roles.get(m.user_id) or "STUDENT",
            can_delete=is_staff or m.user_id == viewer.id,
            reactions=msg_reactions.get(m.id),
        )
        for m in msgs
    ]


# ─── Channels ────────────────────────────────────────────────────────


@router.get("/courses/{course_id}/forum/channels")
async def list_forum_channels(
    course_id: int,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """All channels of the course (incl. last message per channel)."""
    viewer, _ = viewer_and_course
    role = _role_in_course(session, viewer, course_id)
    return load_channels_payload(session, course_id, viewer, role)


@router.post("/courses/{course_id}/forum/channels", status_code=201)
async def create_forum_channel(
    course_id: int,
    data: ForumChannelCreate,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Create a new forum channel (all course members may)."""
    viewer, _ = viewer_and_course
    name = data.name.strip()
    if not name:
        raise HTTPException(400, tr("Channel name must not be empty."))
    if len(name) > 100:
        raise HTTPException(400, tr("Channel name must not exceed 100 characters."))

    existing = session.exec(
        select(ForumChannel)
        .where(ForumChannel.course_id == course_id)
        .where(ForumChannel.name == name)
    ).first()
    if existing:
        raise HTTPException(409, tr("Channel \"{name}\" already exists.", name=name))

    ch = ForumChannel(
        course_id=course_id,
        name=name,
        description=data.description.strip(),
        created_by=viewer.id,  # type: ignore[arg-type]
    )
    session.add(ch)
    session.commit()
    session.refresh(ch)

    return _channel_dict(ch, None, can_manage=True)


@router.patch("/courses/{course_id}/forum/channels/{channel_id}")
async def update_forum_channel(
    course_id: int,
    channel_id: int,
    data: ForumChannelUpdate,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Rename channel/change description (creator or tutor/PROF)."""
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)

    is_staff = _is_staff(session, viewer, course_id)
    if not is_staff and ch.created_by != viewer.id:
        raise HTTPException(403, tr("Only the creator (or a tutor/lecturer) can rename the channel."))

    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise HTTPException(400, tr("Channel name must not be empty."))
        if name != ch.name:
            clash = session.exec(
                select(ForumChannel)
                .where(ForumChannel.course_id == course_id)
                .where(ForumChannel.name == name)
                .where(ForumChannel.id != channel_id)
            ).first()
            if clash:
                raise HTTPException(409, tr("Channel \"{name}\" already exists.", name=name))
        ch.name = name
    if data.description is not None:
        ch.description = data.description.strip()

    session.add(ch)
    session.commit()
    session.refresh(ch)

    return _channel_dict(ch, None, can_manage=True)


@router.delete("/courses/{course_id}/forum/channels/{channel_id}")
async def delete_forum_channel(
    course_id: int,
    channel_id: int,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Delete channel incl. all messages (creator or tutor/PROF)."""
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)

    is_staff = _is_staff(session, viewer, course_id)
    if not is_staff and ch.created_by != viewer.id:
        raise HTTPException(403, tr("Only the creator (or a tutor/lecturer) can delete the channel."))

    msg_count = session.exec(
        select(ForumMessage)
        .where(ForumMessage.course_id == course_id)
        .where(ForumMessage.channel_id == channel_id)
    ).all()
    for m in msg_count:
        session.delete(m)
    for read_state in session.exec(
        select(ForumChannelReadState).where(ForumChannelReadState.channel_id == channel_id)
    ).all():
        session.delete(read_state)
    for mute in session.exec(
        select(ForumChannelMute).where(ForumChannelMute.channel_id == channel_id)
    ).all():
        session.delete(mute)
    for note in session.exec(
        select(Notification).where(Notification.channel_id == channel_id)
    ).all():
        session.delete(note)
    reactions.delete_reactions_for_messages(
        session, reactions.KIND_FORUM, [m.id for m in msg_count]
    )
    session.delete(ch)
    session.commit()
    return {"message": tr("Channel \"{name}\" deleted.", name=ch.name)}


# ─── Messages (per channel) ───────────────────────────────────────


@router.get("/courses/{course_id}/forum/channels/{channel_id}/messages")
async def list_forum_messages(
    course_id: int,
    channel_id: int,
    after_id: Optional[int] = Query(None, ge=0, description="Nur Nachrichten neuer als diese ID (Polling)"),
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Forum messages of the channel (chronological, oldest first).

    Side effect (bell): the call marks the own unread
    forum_message notifications of this channel as read — whoever opens the
    channel sees the messages in the chat anyway (auto-read; also from
    throttled background tabs, then at most ~1 min later).
    """
    viewer, _ = viewer_and_course
    _get_channel(session, course_id, channel_id)
    role = _role_in_course(session, viewer, course_id)
    payload = load_forum_payload(session, course_id, channel_id, viewer, role, after_id)
    try:
        result = session.exec(
            update(Notification)
            .where(Notification.user_id == viewer.id)
            .where(Notification.type == "forum_message")
            .where(Notification.channel_id == channel_id)
            .where(Notification.read_at.is_(None))
            .values(read_at=datetime.now())
        )
        session.commit()
        if result.rowcount:  # Update the bell immediately (all tabs) instead of waiting for the poll
            notifications.notify_read(viewer.id)  # type: ignore[arg-type]
    except Exception:
        session.rollback()
    return payload


@router.post("/courses/{course_id}/forum/channels/{channel_id}/messages", status_code=201)
async def create_forum_message(
    course_id: int,
    channel_id: int,
    data: ForumMessageCreate,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Write a new forum message in the channel."""
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)
    content = data.content.strip()
    if not content:
        raise HTTPException(400, tr("Message must not be empty."))

    msg = ForumMessage(
        course_id=course_id,
        channel_id=ch.id,
        user_id=viewer.id,  # type: ignore[arg-type]
        content=content,
    )
    session.add(msg)
    session.commit()
    session.refresh(msg)

    # Bell: notify all other course members
    notifications.notify_forum_message(session, course_id, ch.id, ch.name, viewer, content)  # type: ignore[arg-type]
    # Live: update open forum pages immediately (instead of waiting for the 4 s poll)
    notifications.push_forum_message(session, course_id, ch.id, msg.id)  # type: ignore[arg-type]

    role = _role_in_course(session, viewer, course_id) or "STUDENT"
    return _message_dict(msg, viewer, role, can_delete=True)


def _get_message(session: Session, course_id: int, channel_id: int, message_id: int) -> ForumMessage:
    msg = session.exec(
        select(ForumMessage)
        .where(ForumMessage.id == message_id)
        .where(ForumMessage.course_id == course_id)
        .where(ForumMessage.channel_id == channel_id)
    ).first()
    if not msg:
        raise HTTPException(404, tr("Message not found."))
    return msg


@router.post("/courses/{course_id}/forum/channels/{channel_id}/messages/{message_id}/reactions")
async def toggle_forum_message_reaction(
    course_id: int,
    channel_id: int,
    message_id: int,
    data: MessageReactionToggle,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Set own emoji reaction on the message — or remove it if it
    already exists (toggle as in messengers). Returns the new reaction list."""
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)
    msg = _get_message(session, course_id, ch.id, message_id)
    emoji = data.emoji.strip()
    if not emoji:
        raise HTTPException(400, tr("Emoji must not be empty."))

    new_reactions = reactions.toggle_reaction(session, reactions.KIND_FORUM, msg.id, viewer.id, emoji)
    session.commit()
    notifications.push_forum_reaction(session, course_id, ch.id, msg.id)  # type: ignore[arg-type]
    return {"message_id": msg.id, "reactions": new_reactions}


@router.get("/courses/{course_id}/forum/channels/{channel_id}/messages/{message_id}/reactions")
async def get_forum_message_reactions(
    course_id: int,
    channel_id: int,
    message_id: int,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Current reactions of the message (e.g. after a live reaction event)."""
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)
    msg = _get_message(session, course_id, ch.id, message_id)
    all_reactions = reactions.load_reactions(session, reactions.KIND_FORUM, [msg.id], viewer.id)
    return {"message_id": msg.id, "reactions": all_reactions.get(msg.id, [])}


@router.delete("/courses/{course_id}/forum/channels/{channel_id}/messages/{message_id}")
async def delete_forum_message(
    course_id: int,
    channel_id: int,
    message_id: int,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Delete forum message (own; tutor/PROF may delete all)."""
    viewer, _ = viewer_and_course
    msg = _get_message(session, course_id, channel_id, message_id)

    is_staff = _is_staff(session, viewer, course_id)
    if not is_staff and msg.user_id != viewer.id:
        raise HTTPException(403, tr("You can only delete your own messages (or as tutor/lecturer)."))

    reactions.delete_reactions_for_messages(session, reactions.KIND_FORUM, [msg.id])
    session.delete(msg)
    session.commit()
    return {"message": tr("Message deleted.")}


@router.post("/courses/{course_id}/forum/channels/{channel_id}/read")
async def mark_forum_channel_read(
    course_id: int,
    channel_id: int,
    up_to_id: Optional[int] = Query(None, ge=1, description="Bis zu dieser Nachricht-ID gelesen"),
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Mark channel as read (state: last message seen by the user).

    The state only advances, never backwards (e.g. after message deletion).
    Without up_to_id: everything in the channel up to the last message as read.
    """
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)

    target = up_to_id
    if target is None:
        target = latest_message_id(session, course_id, ch.id)

    if target > 0:
        advance_channel_read_state(session, viewer.id, ch.id, target)
        session.commit()

    return {"ok": True}


def latest_message_id(session: Session, course_id: int, channel_id: int) -> int:
    """ID of the last message in the channel (0 if none)."""
    last = session.exec(
        select(func.max(ForumMessage.id))  # type: ignore[call-overload]
        .where(ForumMessage.course_id == course_id)
        .where(ForumMessage.channel_id == channel_id)
    ).one()
    return last or 0


def advance_channel_read_state(session: Session, user_id: int, channel_id: int, target: int) -> None:
    """Advance the read state of a channel (never backwards) up to ``target``.

    The commit stays with the caller. Used by the read endpoint and by the
    bell (read-all also marks affected channels as read).
    """
    if target <= 0:
        return
    rs = session.exec(
        select(ForumChannelReadState)
        .where(ForumChannelReadState.user_id == user_id)
        .where(ForumChannelReadState.channel_id == channel_id)
    ).first()
    if rs is None:
        session.add(
            ForumChannelReadState(
                user_id=user_id,  # type: ignore[arg-type]
                channel_id=channel_id,  # type: ignore[arg-type]
                last_read_message_id=target,
            )
        )
    elif rs.last_read_message_id < target:
        rs.last_read_message_id = target
        session.add(rs)


# ─── Mute (personal spam opt-out) ───────────────────────────


def _mute_state(session: Session, user_id: int, channel_id: int) -> Optional[ForumChannelMute]:
    return session.exec(
        select(ForumChannelMute)
        .where(ForumChannelMute.user_id == user_id)
        .where(ForumChannelMute.channel_id == channel_id)
    ).first()


@router.post("/courses/{course_id}/forum/channels/{channel_id}/mute")
async def mute_forum_channel(
    course_id: int,
    channel_id: int,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Mute channel for the own user (no more bell notifications).

    Personal setting — other users are not affected. Existing,
    unread forum_message notifications of the channel are marked as read
    so that the bell is clean immediately.
    """
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)
    if _mute_state(session, viewer.id, ch.id) is None:  # type: ignore[arg-type]
        session.add(
            ForumChannelMute(
                user_id=viewer.id,  # type: ignore[arg-type]
                channel_id=ch.id,  # type: ignore[arg-type]
            )
        )
    result = session.exec(
        update(Notification)
        .where(Notification.user_id == viewer.id)
        .where(Notification.type == "forum_message")
        .where(Notification.channel_id == ch.id)
        .where(Notification.read_at.is_(None))
        .values(read_at=datetime.now())
    )
    session.commit()
    if result.rowcount:  # Update the bell immediately (all tabs) instead of waiting for the poll
        notifications.notify_read(viewer.id)  # type: ignore[arg-type]
    return {"ok": True, "muted": True}


@router.delete("/courses/{course_id}/forum/channels/{channel_id}/mute")
async def unmute_forum_channel(
    course_id: int,
    channel_id: int,
    session: Session = Depends(get_session),
    viewer_and_course: tuple[User, int] = Depends(require_course_access(*_ALL_COURSE_ROLES)),
):
    """Unmute channel for the own user (notifications on again)."""
    viewer, _ = viewer_and_course
    ch = _get_channel(session, course_id, channel_id)
    state = _mute_state(session, viewer.id, ch.id)  # type: ignore[arg-type]
    if state is not None:
        session.delete(state)
        session.commit()
    return {"ok": True, "muted": False}
