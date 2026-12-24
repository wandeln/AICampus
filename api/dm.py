"""
Messaging: platform-wide direct messages + group chats (cross-course).

Every logged-in user can chat with anyone. Group chats are managed
(rename, members) only by the creator; anyone can leave the chat.
No deletion of messages (deliberate, see docs/LLM-plans/messaging.md).

Architectural basis: course forum (polling ?after_id= + SSE trigger + read state
+ unread counter). Realtime via the existing notification stream
(event "dm_message", payload without content).

Chats:
- GET    /api/dm/chats               (own chats + unread + last message)
- POST   /api/dm/chats               (start 1:1 chat; an existing one is reused)
- POST   /api/dm/chats/group         (create group chat)
- PATCH  /api/dm/chats/{id}          (rename, creator only)
- POST   /api/dm/chats/{id}/members  (add member, creator only)
- DELETE /api/dm/chats/{id}/members/{user_id} (remove; yourself = leave)

Messages (in the chat):
- GET    /api/dm/chats/{id}/messages?after_id=N  (Polling)
- POST   /api/dm/chats/{id}/messages
- POST   /api/dm/chats/{id}/read?up_to_id=N

Emoji reactions (messenger style, toggle):
- POST   /api/dm/chats/{id}/messages/{message_id}/reactions  (Body {emoji})
- GET    /api/dm/chats/{id}/messages/{message_id}/reactions

User search (for "New chat"):
- GET    /api/users/search?q=
"""

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text, update
from sqlmodel import Session, func, select

from database.base import get_session
from database.models import (
    DmChat,
    DmChatCreate,
    DmChatMember,
    DmChatReadState,
    DmChatUpdate,
    DmGroupChatCreate,
    DmMessage,
    DmMessageCreate,
    MessageReactionToggle,
    Notification,
    User,
)
from services import media_service, notifications, reactions
from services.auth_service import get_current_user, get_optional_user
from services.username_service import find_user_by_username
from services.i18n import tr
from services.timeutil import campus_date, utc_iso

router = APIRouter(prefix="/api", tags=["Messages"])

DM_PAGE_SIZE = 200


# ─── Helpers ───────────────────────────────────────────────────────


def _get_chat_or_404(session: Session, chat_id: int) -> DmChat:
    chat = session.get(DmChat, chat_id)
    if not chat:
        raise HTTPException(404, tr("Chat not found."))
    return chat


def _require_membership(session: Session, chat: DmChat, viewer: User) -> None:
    if not session.exec(
        select(DmChatMember)
        .where(DmChatMember.chat_id == chat.id)
        .where(DmChatMember.user_id == viewer.id)
    ).first():
        raise HTTPException(404, tr("Chat not found."))


def chat_member_map(session: Session, chat_ids: list[int]) -> dict[int, list[int]]:
    """chat_id → [user_id, …] in one query (no N+1)."""
    if not chat_ids:
        return {}
    rows = session.exec(
        select(DmChatMember.chat_id, DmChatMember.user_id)
        .where(DmChatMember.chat_id.in_(chat_ids))  # type: ignore[attr-defined]
    ).all()
    out: dict[int, list[int]] = {}
    for chat_id, user_id in rows:
        out.setdefault(chat_id, []).append(user_id)
    return out


def _users_by_id(session: Session, user_ids: set[int]) -> dict[int, User]:
    if not user_ids:
        return {}
    return {
        u.id: u
        for u in session.exec(select(User).where(User.id.in_(user_ids))).all()  # type: ignore[attr-defined]
    }


def chat_title(session: Session, chat: DmChat, viewer: User,
               members: list[int], users: dict[int, User]) -> str:
    """Title from the viewer's perspective: group name or name of the counterpart."""
    if chat.name:
        return chat.name
    others = [u for u in (users.get(uid) for uid in members) if u and u.id != viewer.id]
    return others[0].name if others else "Chat"


def _chat_dict(
    session: Session,
    chat: DmChat,
    viewer: User,
    members: list[int],
    users: dict[int, User],
    last_msg: Optional[DmMessage],
    unread_count: int,
) -> dict[str, Any]:
    is_group = chat.name is not None
    other_id = next((uid for uid in members if uid != viewer.id), None)
    other = users.get(other_id) if other_id else None
    last_sender = users.get(last_msg.user_id) if last_msg else None
    return {
        "id": chat.id,
        "name": chat_title(session, chat, viewer, members, users),
        "is_group": is_group,
        "created_by": chat.created_by,
        "can_manage": chat.created_by == viewer.id,
        "member_count": len(members),
        "members": [
            {
                "id": uid,
                "username": u.username if u else tr("unknown"),
                "name": u.name if u else tr("unknown"),
                "avatar": media_service.avatar_url(u.avatar) if u else None,
            }
            for uid, u in ((uid, users.get(uid)) for uid in members)
        ],
        "other": {
            "id": other.id,
            "username": other.username,
            "name": other.name,
            "avatar": media_service.avatar_url(other.avatar) if other else None,
        } if other and not is_group else None,
        "last_message": (
            {
                "id": last_msg.id,
                "content": last_msg.content,
                "user_id": last_msg.user_id,
                "name": last_sender.name if last_sender else tr("unknown"),
                "created_at": utc_iso(last_msg.created_at),
                "label": campus_date(last_msg.created_at),
            }
            if last_msg
            else None
        ),
        "unread_count": unread_count,
    }


def load_unread_counts(session: Session, user_id: int) -> dict[int, int]:
    """Unread messages per chat (one query across all own chats).

    Own messages never count as unread (you sent them, after all) —
    otherwise the own send trigger (SSE) would briefly cause a red badge
    before the read-state commit.
    """
    sql = """
        SELECT m.chat_id, COUNT(*) AS cnt
        FROM dm_messages AS m
        LEFT JOIN dm_chat_read_state AS rs
          ON rs.user_id = :user_id AND rs.chat_id = m.chat_id
        WHERE m.user_id != :user_id AND m.id > COALESCE(rs.last_read_message_id, 0)
        GROUP BY m.chat_id
    """
    rows = session.execute(text(sql).bindparams(user_id=user_id)).all()
    return {chat_id: cnt for chat_id, cnt in rows}


def load_chats_payload(session: Session, viewer: User) -> list[dict[str, Any]]:
    """All chats of the user, most recently active first (no N+1)."""
    chats = session.exec(
        select(DmChat)
        .join(DmChatMember, DmChatMember.chat_id == DmChat.id)
        .where(DmChatMember.user_id == viewer.id)
    ).all()
    if not chats:
        return []

    chat_ids = [c.id for c in chats]  # type: ignore[misc]
    members = chat_member_map(session, chat_ids)

    # 1:1 chats without messages are invisible to both sides — the chat
    # "exists" only from the first message (otherwise the counterpart would get
    # an empty chat just from clicking in). Groups stay visible.
    last_ids = dict(
        session.execute(
            text("SELECT chat_id, MAX(id) AS mid FROM dm_messages GROUP BY chat_id")
        ).all()
    )
    chats = [
        c for c in chats
        if not (len(members.get(c.id, [])) == 2 and c.id not in last_ids)
    ]

    last_msgs = {}
    for cid in chat_ids:
        mid = last_ids.get(cid)
        if mid:
            m = session.get(DmMessage, mid)
            if m:
                last_msgs[cid] = m

    user_ids = {m.user_id for m in last_msgs.values()} | {
        uid for ids in members.values() for uid in ids
    }
    users = _users_by_id(session, user_ids)
    unread = load_unread_counts(session, viewer.id)

    def sort_key(chat: DmChat):
        last = last_msgs.get(chat.id)  # type: ignore[arg-type]
        return last.created_at if last else chat.created_at

    return [
        _chat_dict(session, c, viewer, members.get(c.id, []), users,
                   last_msgs.get(c.id), unread.get(c.id, 0))  # type: ignore[arg-type]
        for c in sorted(chats, key=sort_key, reverse=True)
    ]


def _chat_dict_for(session: Session, chat: DmChat, viewer: User) -> dict[str, Any]:
    """Single chat dict with fresh member, last-msg and unread data."""
    members = notifications.chat_member_ids(session, chat.id)
    users = _users_by_id(session, set(members))
    last_id = latest_message_id(session, chat.id)
    last = session.get(DmMessage, last_id) if last_id else None
    unread = load_unread_counts(session, viewer.id).get(chat.id, 0)  # type: ignore[arg-type]
    return _chat_dict(session, chat, viewer, members, users, last, unread)


def _find_one_on_one(session: Session, a_id: int, b_id: int) -> Optional[DmChat]:
    """Find an existing 1:1 chat between two users (otherwise None)."""
    row = session.execute(
        text(
            """
            SELECT c.id FROM dm_chats AS c
            JOIN dm_chat_members AS ma ON ma.chat_id = c.id AND ma.user_id = :a
            JOIN dm_chat_members AS mb ON mb.chat_id = c.id AND mb.user_id = :b
            WHERE c.name IS NULL
            """
        ).bindparams(a=a_id, b=b_id)
    ).first()
    if not row:
        return None
    chat = session.get(DmChat, row[0])
    if chat and len(notifications.chat_member_ids(session, chat.id)) == 2:
        return chat
    return None


def _ensure_member(session: Session, chat: DmChat, user_id: int) -> None:
    if not session.exec(
        select(DmChatMember)
        .where(DmChatMember.chat_id == chat.id)
        .where(DmChatMember.user_id == user_id)
    ).first():
        session.add(DmChatMember(chat_id=chat.id, user_id=user_id))  # type: ignore[arg-type]


def _delete_chat(session: Session, chat: DmChat) -> None:
    """Delete chat incl. messages, reactions, read states + DM notifications."""
    msgs = session.exec(select(DmMessage).where(DmMessage.chat_id == chat.id)).all()
    reactions.delete_reactions_for_messages(session, reactions.KIND_DM, [m.id for m in msgs])
    for m in msgs:
        session.delete(m)
    for rs in session.exec(select(DmChatReadState).where(DmChatReadState.chat_id == chat.id)).all():
        session.delete(rs)
    for note in session.exec(select(Notification).where(Notification.chat_id == chat.id)).all():
        session.delete(note)
    for mem in session.exec(select(DmChatMember).where(DmChatMember.chat_id == chat.id)).all():
        session.delete(mem)
    session.delete(chat)


def _message_dict(
    msg: DmMessage,
    sender: Optional[User],
    viewer: User,
    reactions_list: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    return {
        "id": msg.id,
        "chat_id": msg.chat_id,
        "content": msg.content,
        "created_at": utc_iso(msg.created_at),
        "user_id": msg.user_id,
        "username": sender.username if sender else tr("unknown"),
        "name": sender.name if sender else tr("unknown"),
        "avatar": media_service.avatar_url(sender.avatar) if sender else None,
        "is_self": msg.user_id == viewer.id,
        "reactions": reactions_list or [],
    }


def load_messages_payload(
    session: Session,
    chat: DmChat,
    viewer: User,
    after_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Messages of the chat chronologically + sender info (no N+1).

    after_id: None → last DM_PAGE_SIZE (initial load),
              otherwise only messages with id > after_id (polling).
    """
    msgs = session.exec(
        select(DmMessage)
        .where(DmMessage.chat_id == chat.id)
        .order_by(DmMessage.id.desc())  # type: ignore[attr-defined]
    ).all()
    msgs = list(reversed(msgs))
    if after_id is not None:
        msgs = [m for m in msgs if m.id > after_id]
    else:
        msgs = msgs[-DM_PAGE_SIZE:]

    users = _users_by_id(session, {m.user_id for m in msgs})
    msg_reactions = reactions.load_reactions(session, reactions.KIND_DM, [m.id for m in msgs], viewer.id)
    return [
        _message_dict(m, users.get(m.user_id), viewer, reactions_list=msg_reactions.get(m.id))
        for m in msgs
    ]


def latest_message_id(session: Session, chat_id: int) -> int:
    last = session.exec(
        select(func.max(DmMessage.id)).where(DmMessage.chat_id == chat_id)  # type: ignore[call-overload]
    ).one()
    return last or 0


def advance_read_state(session: Session, user_id: int, chat_id: int, target: int) -> None:
    """Advance the read state of a chat (never backwards). Commit by the caller."""
    if target <= 0:
        return
    rs = session.exec(
        select(DmChatReadState)
        .where(DmChatReadState.user_id == user_id)
        .where(DmChatReadState.chat_id == chat_id)
    ).first()
    if rs is None:
        session.add(
            DmChatReadState(
                chat_id=chat_id,  # type: ignore[arg-type]
                user_id=user_id,  # type: ignore[arg-type]
                last_read_message_id=target,
            )
        )
    elif rs.last_read_message_id < target:
        rs.last_read_message_id = target
        session.add(rs)


def _mark_chat_notifications_read(session: Session, viewer: User, chat_id: int) -> None:
    """Auto-read: mark own dm_message notifications of the chat as read.

    Whoever opens the chat sees the messages in the chat anyway (as in the forum).
    """
    try:
        result = session.exec(
            update(Notification)
            .where(Notification.user_id == viewer.id)
            .where(Notification.type == "dm_message")
            .where(Notification.chat_id == chat_id)
            .where(Notification.read_at.is_(None))
            .values(read_at=datetime.now())
        )
        session.commit()
        if result.rowcount:  # Update the bell immediately (all tabs) instead of waiting for the poll
            notifications.notify_read(viewer.id)  # type: ignore[arg-type]
    except Exception:
        session.rollback()


# ─── Chats ─────────────────────────────────────────────────────────


@router.get("/dm/chats")
async def list_dm_chats(
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """All own chats (most recently active first) + unread counter."""
    return load_chats_payload(session, viewer)


@router.post("/dm/chats", status_code=201)
async def start_one_on_one_chat(
    data: DmChatCreate,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Start a 1:1 chat with a user (an existing one is reused)."""
    if data.username:
        target = find_user_by_username(session, data.username)
    else:
        target = session.get(User, data.member_id) if data.member_id else None
    if not target:
        raise HTTPException(404, tr("User not found."))
    if target.id == viewer.id:
        raise HTTPException(400, tr("You cannot chat with yourself."))

    chat = _find_one_on_one(session, viewer.id, target.id)
    if chat is None:
        chat = DmChat(name=None, created_by=viewer.id)  # type: ignore[arg-type]
        session.add(chat)
        session.commit()
        session.refresh(chat)
        _ensure_member(session, chat, viewer.id)
        _ensure_member(session, chat, target.id)
        session.commit()

    return _chat_dict_for(session, chat, viewer)


@router.post("/dm/chats/group", status_code=201)
async def create_group_chat(
    data: DmGroupChatCreate,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Create group chat (creator automatically becomes a member)."""
    name = data.name.strip()
    if not name:
        raise HTTPException(400, tr("Group name must not be empty."))

    member_ids = sorted({int(uid) for uid in data.member_ids} | {viewer.id})
    if len(member_ids) < 2:
        raise HTTPException(400, tr("A group needs at least you and one other person."))
    users = _users_by_id(session, set(member_ids))
    missing = [uid for uid in member_ids if uid not in users]
    if missing:
        raise HTTPException(404, tr("One or more users do not exist."))

    chat = DmChat(name=name, created_by=viewer.id)  # type: ignore[arg-type]
    session.add(chat)
    session.commit()
    session.refresh(chat)
    for uid in member_ids:
        _ensure_member(session, chat, uid)
    session.commit()

    return _chat_dict_for(session, chat, viewer)


@router.patch("/dm/chats/{chat_id}")
async def rename_chat(
    chat_id: int,
    data: DmChatUpdate,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Rename chat (creator only, groups only)."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    if chat.name is None:
        raise HTTPException(400, tr("1:1 chats cannot be renamed."))
    if chat.created_by != viewer.id:
        raise HTTPException(403, tr("Only the creator can rename the chat."))

    if data.name is not None:
        name = data.name.strip()
        if not name:
            raise HTTPException(400, tr("Name must not be empty."))
        chat.name = name
    session.add(chat)
    session.commit()
    session.refresh(chat)
    return {"ok": True, "name": chat.name}


# ─── Members ────────────────────────────────────────────────────


@router.post("/dm/chats/{chat_id}/members")
async def add_chat_member(
    chat_id: int,
    body: dict[str, int],
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Add member (creator only)."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    if chat.created_by != viewer.id:
        raise HTTPException(403, tr("Only the creator can add members."))

    target = session.get(User, body.get("user_id") or 0)
    if not target:
        raise HTTPException(404, tr("User not found."))
    if target.id == viewer.id:
        raise HTTPException(400, tr("You are already a member."))

    existing = session.exec(
        select(DmChatMember)
        .where(DmChatMember.chat_id == chat.id)
        .where(DmChatMember.user_id == target.id)
    ).first()
    if existing:
        raise HTTPException(409, tr("User is already a member."))

    _ensure_member(session, chat, target.id)
    session.commit()
    return {"ok": True}


@router.delete("/dm/chats/{chat_id}/members/{user_id}")
async def remove_chat_member(
    chat_id: int,
    user_id: int,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Remove member (creator only); yourself = leave chat.

    1:1 chats (without a name) cannot be left. If the creator leaves a
    group that still has someone in it, the creator role passes
    to the oldest remaining member. If the member count drops
    to 0, the chat is deleted (messages and read states included).
    """
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    if chat.name is None:
        raise HTTPException(400, tr("1:1 chats cannot be left."))

    if user_id != viewer.id and chat.created_by != viewer.id:
        raise HTTPException(403, tr("Only the creator can remove members."))

    row = session.exec(
        select(DmChatMember)
        .where(DmChatMember.chat_id == chat.id)
        .where(DmChatMember.user_id == user_id)
    ).first()
    if not row:
        raise HTTPException(404, tr("User is not a member."))
    session.delete(row)

    remaining = [uid for uid in notifications.chat_member_ids(session, chat.id) if uid != user_id]
    if not remaining:
        _delete_chat(session, chat)
    elif chat.created_by == user_id:
        # Transfer creator role to the oldest remaining member
        earliest = session.exec(
            select(DmChatMember)
            .where(DmChatMember.chat_id == chat.id)
            .order_by(DmChatMember.joined_at, DmChatMember.id)  # type: ignore[arg-type]
        ).first()
        if earliest:
            chat.created_by = earliest.user_id  # type: ignore[arg-type]
    session.commit()
    return {"ok": True, "deleted": not remaining}


# ─── Messages (per chat) ────────────────────────────────────────


@router.get("/dm/chats/{chat_id}/messages")
async def list_dm_messages(
    chat_id: int,
    after_id: Optional[int] = Query(None, ge=0, description="Nur Nachrichten neuer als diese ID (Polling)"),
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Messages of the chat (chronological). Auto-read of the DM notifications."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    payload = load_messages_payload(session, chat, viewer, after_id)
    _mark_chat_notifications_read(session, viewer, chat.id)
    return payload


@router.post("/dm/chats/{chat_id}/messages", status_code=201)
async def create_dm_message(
    chat_id: int,
    data: DmMessageCreate,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Write a message into the chat."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    content = data.content.strip()
    if not content:
        raise HTTPException(400, tr("Message must not be empty."))

    msg = DmMessage(chat_id=chat.id, user_id=viewer.id, content=content)  # type: ignore[arg-type]
    session.add(msg)
    session.commit()
    session.refresh(msg)

    # Live: update open DM panels immediately (instead of waiting for the 4 s poll).
    # No bell entry: DMs live in the speech-bubble badge, a double notification
    # was just noise (decided 2026-11-06).
    notifications.push_dm_message(session, chat.id, msg.id)  # type: ignore[arg-type]

    # Browser web push (without bell): wakes other tabs/browsers of the
    # counterpart; the link opens exactly this chat.
    members = notifications.chat_member_ids(session, chat.id)
    users = _users_by_id(session, set(members))
    notifications.push_dm_webpush(session, chat.id, chat_title(session, chat, viewer, members, users), viewer, content)

    return _message_dict(msg, viewer, viewer)


def _get_dm_message(session: Session, chat: DmChat, message_id: int) -> DmMessage:
    msg = session.exec(
        select(DmMessage)
        .where(DmMessage.id == message_id)
        .where(DmMessage.chat_id == chat.id)
    ).first()
    if not msg:
        raise HTTPException(404, tr("Message not found."))
    return msg


@router.post("/dm/chats/{chat_id}/messages/{message_id}/reactions")
async def toggle_dm_message_reaction(
    chat_id: int,
    message_id: int,
    data: MessageReactionToggle,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Set own emoji reaction on the message — or remove it if it
    already exists (toggle as in messengers). Returns the new reaction list."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    msg = _get_dm_message(session, chat, message_id)
    emoji = data.emoji.strip()
    if not emoji:
        raise HTTPException(400, tr("Emoji must not be empty."))

    new_reactions = reactions.toggle_reaction(session, reactions.KIND_DM, msg.id, viewer.id, emoji)
    session.commit()
    notifications.push_dm_reaction(session, chat.id, msg.id)  # type: ignore[arg-type]
    return {"message_id": msg.id, "reactions": new_reactions}


@router.get("/dm/chats/{chat_id}/messages/{message_id}/reactions")
async def get_dm_message_reactions(
    chat_id: int,
    message_id: int,
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Current reactions of the message (e.g. after a live reaction event)."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)
    msg = _get_dm_message(session, chat, message_id)
    all_reactions = reactions.load_reactions(session, reactions.KIND_DM, [msg.id], viewer.id)
    return {"message_id": msg.id, "reactions": all_reactions.get(msg.id, [])}


@router.post("/dm/chats/{chat_id}/read")
async def mark_chat_read(
    chat_id: int,
    up_to_id: Optional[int] = Query(None, ge=1, description="Bis zu dieser Nachricht-ID gelesen"),
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Mark chat as read (state only advances, never backwards)."""
    chat = _get_chat_or_404(session, chat_id)
    _require_membership(session, chat, viewer)

    target = up_to_id if up_to_id is not None else latest_message_id(session, chat.id)
    if target > 0:
        advance_read_state(session, viewer.id, chat.id, target)
        session.commit()
    return {"ok": True}


# ─── User search (for "New chat") ─────────────────────────────────


@router.get("/users/lookup")
async def lookup_users(
    usernames: str = Query("", max_length=5000),
    session: Session = Depends(get_session),
    viewer: Optional[User] = Depends(get_optional_user),
):
    """Name + profile picture for usernames (Markdown references @username / @profile:username).

    Also for guests, but without user IDs and only public profiles. Key = requested
    username (exact search, otherwise case-insensitive); unknown/deleted ones are missing.
    `username` = stored spelling (logged-in users only), `self` = oneself.
    """
    names = list(dict.fromkeys(n for n in usernames.split(",") if n))[:50]
    users: dict[str, dict[str, Any]] = {}
    for n in names:
        u = find_user_by_username(session, n)
        if not u or not (viewer or u.profile_public):
            continue
        users[n] = {"name": u.name, "avatar": media_service.avatar_url(u.avatar)}
        if viewer:
            users[n].update(username=u.username, self=u.id == viewer.id)
    return {"users": users}


@router.get("/users/search")
async def search_users(
    q: str = Query("", max_length=100),
    session: Session = Depends(get_session),
    viewer: User = Depends(get_current_user),
):
    """Global user search (username/name/email) for new chats, max. 10 results."""
    users = session.exec(select(User)).all()
    if q:
        q_lower = q.lower()
        users = [
            u for u in users
            if q_lower in u.username.lower()
            or q_lower in u.name.lower()
            or q_lower in (u.email or "").lower()
        ]
    results = [
        {
            "id": u.id,
            "username": u.username,
            "name": u.name,
            "avatar": media_service.avatar_url(u.avatar),
        }
        for u in users
        if u.id != viewer.id
    ][:10]
    return {"users": results}
