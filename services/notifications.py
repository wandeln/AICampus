"""
Notification service: creates the in-app notifications (bell) +
live push to the recipient's open SSE streams (in-memory queues).

Every open stream connector (GET /api/notifications/stream, M2)
owns a queue; _push() feeds every new notification into
all of the recipient's queues. In-memory: queues do not survive a
reload/restart — frontend polling is the fallback.

The notify_* functions are defensive: a notification failure
must never break the main path (forum post, reply, grading).
"""

import asyncio
import itertools
import json
import logging
import re
import threading
import time
from collections import deque
from typing import Any, Callable, Iterable, Optional

from sqlmodel import Session, select

from config import PUSH_APP_URL, VAPID_PRIVATE_KEY, push_enabled
from database.base import engine
from database.models import Course, CourseMedia, CourseRole, DmChatMember, ForumChannelMute, GlobalUserRole, Notification, PushSubscription, Task, User, UserCourse
from database.soft_delete import SOFT_DELETE_BYPASS
from services import i18n
from services.timeutil import utc_iso

logger = logging.getLogger(__name__)

# user_id → active queues (one per open SSE connection)
_queues: dict[int, set[asyncio.Queue]] = {}

# Replay buffer: mobile browsers freeze background tabs and the SSE
# connection drops. On reconnect EventSource sends the last seen
# ID (Last-Event-ID) → missed events are redelivered.
# IDs = "{boot}-{seq}" (boot: process start → after a restart the gap
# is unknown → "resync"). Per user the latest events (count + age limited).
_BOOT = str(int(time.time()))
_REPLAY_MAX = 300
_REPLAY_SECONDS = 3600
_seq = itertools.count(1)
_last_seq = 0
_replay: dict[int, deque] = {}       # user_id → deque[(seq, ts, payload)]
_replay_lost: dict[int, int] = {}    # user_id → highest discarded seq
_replay_lock = threading.Lock()


# ─── Live-Registry (SSE stream /api/notifications/stream) ───────────


def subscribe(user_id: int) -> asyncio.Queue:
    """Registers a queue for live pushes (return value = subscribe to the queue)."""
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _queues.setdefault(user_id, set()).add(q)
    return q


def unsubscribe(user_id: int, q: asyncio.Queue) -> None:
    """Removes a queue (connection closed)."""
    qs = _queues.get(user_id)
    if qs:
        qs.discard(q)
        if not qs:
            _queues.pop(user_id, None)


def event_id(seq: int) -> str:
    return f"{_BOOT}-{seq}"


def current_event_id() -> str:
    return event_id(_last_seq)


def _prune(user_id: int, buf: deque, now: float) -> None:
    while buf and (len(buf) > _REPLAY_MAX or buf[0][1] < now - _REPLAY_SECONDS):
        _replay_lost[user_id] = buf.popleft()[0]


def replay_since(user_id: int, last_event_id: str) -> Optional[list[tuple[int, dict]]]:
    """Missed events since last_event_id → [(seq, payload)];
    None = gap not covered (restart/too old) → client must resync."""
    boot, _, seq = (last_event_id or "").partition("-")
    if boot != _BOOT or not seq.isdigit():
        return None
    since = int(seq)
    with _replay_lock:
        buf = _replay.get(user_id)
        if buf:
            _prune(user_id, buf, time.time())
        if _replay_lost.get(user_id, 0) > since:
            return None
        return [(s, p) for s, _, p in (buf or ()) if s > since]


def _push(user_id: int, payload: dict[str, Any]) -> None:
    global _last_seq
    now = time.time()
    with _replay_lock:
        seq = next(_seq)
        _last_seq = seq
        buf = _replay.setdefault(user_id, deque())
        buf.append((seq, now, payload))
        _prune(user_id, buf, now)
    for q in list(_queues.get(user_id, ())):
        try:
            q.put_nowait((seq, payload))
        except asyncio.QueueFull:
            logger.warning("[Notifications] Queue full (user %s) — event dropped.", user_id)


def push_to_user(user_id: int, payload: dict[str, Any]) -> None:
    """Live event (SSE) only to a user's open streams."""
    try:
        _push(user_id, payload)
    except Exception:
        logger.exception("[Notifications] Live event (user %s) failed.", user_id)


def push_image_specs_updated(session: Session, scope: str) -> None:
    """Live event (SSE): image specs changed → admins and lecturers (of the
    course, or all for scope "global") reload open lists (image-specs-ui.js)."""
    try:
        profs = select(UserCourse.user_id).where(UserCourse.role_in_course == CourseRole.PROF)
        if scope != "global":
            profs = profs.where(UserCourse.course_id == int(scope))
        admins = select(User.id).where(User.role == GlobalUserRole.ADMIN)
        for uid in {*session.exec(profs), *session.exec(admins)}:
            _push(uid, {"event": "image_specs_updated"})
    except Exception:
        logger.exception("[Notifications] Image spec live event (%s) failed.", scope)


def notify_read(user_id: int) -> None:
    """Live event "read" → reload the bell (badge/list) immediately.

    Called after auto-read (forum polling) and manual read endpoints
    so all of the user's open tabs update immediately instead of
    waiting for the next poll. The frontend ignores the payload
    — it only serves as a trigger for fetchNotifications().
    """
    try:
        _push(user_id, {"event": "read"})
    except Exception:
        logger.exception("[Notifications] Read event (user %s) failed.", user_id)


def push_forum_message(session: Session, course_id: int, channel_id: int, message_id: int) -> None:
    """Live event (SSE): new forum message → update open chat pages.

    Complements the bell notification: all course members (including the
    sender, whose fetch is idempotent) receive the event in their
    streams. The forum page immediately reloads new messages for a
    matching channel_id instead of waiting for the 4 s poll (which
    stays as a fallback). Payload without content — the client gets
    the message via the normal poll fetch.
    """
    try:
        payload = {
            "event": "forum_message",
            "course_id": course_id,
            "channel_id": channel_id,
            "message_id": message_id,
        }
        for uid in course_member_ids(session, course_id):
            _push(uid, payload)
    except Exception:
        logger.exception("[Notifications] Forum live event (course %s, channel %s) failed.", course_id, channel_id)


def push_dm_message(session: Session, chat_id: int, message_id: int) -> None:
    """Live event (SSE): new DM → update members' open DM panels.

    Like push_forum_message: all chat members (including the sender,
    whose fetch is idempotent) receive the event; payload without content.
    """
    try:
        payload = {"event": "dm_message", "chat_id": chat_id, "message_id": message_id}
        for uid in chat_member_ids(session, chat_id):
            _push(uid, payload)
    except Exception:
        logger.exception("[Notifications] DM live event (chat %s) failed.", chat_id)


def push_forum_reaction(session: Session, course_id: int, channel_id: int, message_id: int) -> None:
    """Live event (SSE): emoji reaction changed → update open forum pages.

    Like push_forum_message: all course members receive the event;
    payload without content — the page fetches the reactions via GET.
    """
    try:
        payload = {
            "event": "forum_reaction",
            "course_id": course_id,
            "channel_id": channel_id,
            "message_id": message_id,
        }
        for uid in course_member_ids(session, course_id):
            _push(uid, payload)
    except Exception:
        logger.exception("[Notifications] Forum reaction live event (course %s, channel %s) failed.", course_id, channel_id)


def push_dm_reaction(session: Session, chat_id: int, message_id: int) -> None:
    """Live event (SSE): emoji reaction changed → update open DM panels."""
    try:
        payload = {"event": "dm_reaction", "chat_id": chat_id, "message_id": message_id}
        for uid in chat_member_ids(session, chat_id):
            _push(uid, payload)
    except Exception:
        logger.exception("[Notifications] DM reaction live event (chat %s) failed.", chat_id)


def push_dm_webpush(session: Session, chat_id: int, chat_title: str,
                    sender: User, content: str) -> None:
    """Browser web push for a new DM — deliberately WITHOUT a bell entry.

    DMs are shown in the speech bubble (badge + history); a bell
    entry would be redundant. The push still wakes other
    tabs/browsers. No "id" in the payload → on click the service worker
    marks nothing as read (no row); the link opens the chat,
    whose unread state the DM panel cleans up itself.
    """
    try:
        members = [uid for uid in chat_member_ids(session, chat_id) if uid != sender.id]
        if not members:
            return
        payload = {
            "title": f"{sender.name} · {chat_title}",
            "body": f"„{_truncate(content)}“",
            "url": f"/messages?chat={chat_id}",
            "tag": f"dm-{chat_id}",  # consecutive DMs replace each other
        }
        for uid in members:
            _send_webpush_payload(uid, payload)
    except Exception:
        logger.exception("[Notifications] DM web push (chat %s) failed.", chat_id)


def push_content_updated(session: Session, course_id: int, entity_type: str, entity_id: int,
                         origin_type: str | None = None,
                         origin_media: str | None = None) -> None:
    """Live event (SSE): course content changed → update open pages.

    All course members receive the event in their streams (like
    push_forum_message). Payload without content — the page fetches the
    element via the normal API, i.e. permissions stay enforced.

    Embedded elements (applet/image/video, @task:, @cite): additionally one
    event per content item that embeds them (embedded=True,
    origin_type = type of the trigger, origin_media = file name for the
    cache bust on re-render). Unaffected pages stay quiet.
    origin_type without embedded: kind of change ("reorder", "visibility").
    """
    try:
        origin_media = origin_media or _media_file(session, entity_type, entity_id)
        _push_content(session, course_id, entity_type, entity_id, origin_type, origin_media)
        if origin_type == "reorder":
            return
        targets, fname, widgets = _embedding_targets(session, course_id, entity_type, entity_id)
        via = "applet" if entity_type == "applet" else (
            "media" if entity_type in ("image", "media") else entity_type)
        for t, i in targets:
            _push_content(session, course_id, t, i, via, fname, embedded=True,
                          widget=(t, i) in widgets)
    except Exception:
        logger.exception("[Notifications] Content live event (course %s, %s %s) failed.", course_id, entity_type, entity_id)


def _push_content(session: Session, course_id: int, entity_type: str, entity_id: int,
                  origin_type: str | None, origin_media: str | None, embedded: bool = False,
                  widget: bool = False) -> None:
    payload: dict[str, Any] = {
        "event": "content_updated",
        "course_id": course_id,
        "entity_type": entity_type,
        "entity_id": entity_id,
    }
    if origin_type:
        payload["origin_type"] = origin_type
    if origin_media:
        payload["origin_media"] = origin_media
    if embedded:
        payload["embedded"] = True
    if widget:  # @task_mc:/@task_applet: widget affected → re-render content (not just the refmap)
        payload["widget"] = True
    if entity_type == "course":  # course settings → open pages switch content labels live
        from services import i18n
        payload["course_lang"] = i18n.course_language(course_id)
        # header (all course pages) updates name/short info directly from the event
        # (only course members receive it — they see both anyway)
        course = session.get(Course, course_id)
        if course is not None:
            payload["course_name"] = course.name
            payload["course_short_info"] = course.short_info or ""
    for uid in course_member_ids(session, course_id):
        _push(uid, payload)
    if entity_type == "slide_deck":   # guests (invite link) get it via the deck WebSocket
        from services import slide_live
        slide_live.notify_content(entity_id, payload)


def _media_file(session: Session, entity_type: str, entity_id: int) -> str | None:
    """File name of a medium (also deleted ones), otherwise None."""
    if entity_type not in ("applet", "image", "media"):
        return None
    m = session.get(CourseMedia, entity_id, execution_options=SOFT_DELETE_BYPASS)
    return ((m.file_path if m else "") or "").rsplit("/", 1)[-1] or None


def _task_widget_pattern(task_ids: list[int]) -> "re.Pattern":
    ids = "|".join(str(int(i)) for i in task_ids)
    return re.compile(rf"@task_(?:mc|applet):(?:{ids})(?!\d)")


def _embedding_targets(session: Session, course_id: int, entity_type: str, entity_id: int
                       ) -> tuple[list[tuple[str, int]], str | None, set[tuple[str, int]]]:
    """Content items that embed the changed element (+ media file name,
    + the subset with an interactive @task_mc:/@task_applet: widget — there
    EVERY task change shows up, not just title/points of the refmap)."""
    from services import media_service
    if entity_type == "task":       # @task: box / @task_mc:/@task_applet: widget
        pat = re.compile(rf"@task(?:_mc|_applet)?:{int(entity_id)}(?!\d)")
        widgets = set(media_service.referencing_entities(
            session, course_id, _task_widget_pattern([entity_id]), with_tasks=False))
        return media_service.referencing_entities(session, course_id, pat, with_tasks=False), None, widgets
    if entity_type == "reference":  # citation numbers depend on the order → all content with @cite…
        return media_service.referencing_entities(session, course_id, "@cite", with_tasks=False), None, set()
    if entity_type in ("applet", "image", "media"):
        m = session.get(CourseMedia, entity_id, execution_options=SOFT_DELETE_BYPASS)
        fname = ((m.file_path if m else "") or "").rsplit("/", 1)[-1]
        if m and m.course_id == course_id and fname:
            targets = media_service.referencing_entities(session, course_id, fname)
            # applet of an applet task: also content with its @task_applet: widget
            task_ids = [int(t.id) for t in session.exec(select(Task).where(
                Task.course_id == course_id, Task.applet_src.contains(fname))).all()]  # type: ignore[union-attr]
            widgets: set[tuple[str, int]] = set()
            if task_ids:
                widgets = set(media_service.referencing_entities(
                    session, course_id, _task_widget_pattern(task_ids), with_tasks=False))
                targets += [w for w in widgets if w not in targets]
            return targets, fname, widgets
    return [], None, set()


# ─── Helpers ────────────────────────────────────────────────────────


def _payload(n: Notification) -> dict[str, Any]:
    """API/SSE format of a notification."""
    return {
        "id": n.id,
        "type": n.type,
        "title": n.title,
        "body": n.body,
        "link": n.link,
        "course_id": n.course_id,
        "chat_id": n.chat_id,
        "read": n.read_at is not None,
        "created_at": utc_iso(n.created_at),
    }


def _truncate(text: str, limit: int = 200) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _course_name(session: Session, course_id: Optional[int]) -> str:
    course = session.get(Course, course_id) if course_id else None
    return course.name if course else "AICampus"


def _msg(key: str, **kwargs) -> Callable[[str], str]:
    """Text in the recipient's UI language (evaluated per recipient in _create_many)."""
    return lambda lang: i18n.tr(key, lang=lang, **kwargs)


def _create_many(
    session: Session,
    user_ids: Iterable[int],
    type_: str,
    title: Callable[[str], str],
    body: Callable[[str], str],
    link: str,
    course_id: Optional[int] = None,
    channel_id: Optional[int] = None,
    chat_id: Optional[int] = None,
    actor_id: Optional[int] = None,
) -> None:
    """Creates notifications for several recipients + live push."""
    ids = sorted({int(uid) for uid in user_ids if uid})
    if not ids:
        return
    rows = []
    for uid in ids:
        lang = i18n.lang_of_user(uid)
        rows.append(Notification(
            user_id=uid,
            course_id=course_id,
            channel_id=channel_id,
            chat_id=chat_id,
            actor_id=actor_id,
            type=type_,
            title=title(lang)[:200],
            body=body(lang)[:500],
            link=link[:300],
        ))
    session.add_all(rows)
    session.commit()
    for n in rows:
        _push(n.user_id, _payload(n))
        _schedule_webpush(n.user_id, n)


def course_member_ids(session: Session, course_id: int) -> list[int]:
    """All course members (UserCourse rows) of a course."""
    return list(
        session.exec(
            select(UserCourse.user_id).where(UserCourse.course_id == course_id)
        ).all()
    )


def chat_member_ids(session: Session, chat_id: int) -> list[int]:
    """All members (DmChatMember rows) of a chat."""
    return list(
        session.exec(
            select(DmChatMember.user_id).where(DmChatMember.chat_id == chat_id)
        ).all()
    )


# ─── Triggers (called from the respective API endpoints) ──


def notify_forum_message(
    session: Session,
    course_id: int,
    channel_id: int,
    channel_name: str,
    sender: User,
    content: str,
) -> None:
    """New forum message → all course members except sender and muted users.

    Everyone gets the notification — including users who currently have the
    channel open in a (background) tab. Whoever actually opens the channel
    sees it in the chat anyway: forum polling marks their own
    notifications of the channel as read right away (api/forum.py,
    list_forum_messages). Presence-based suppression proved
    unreliable (throttled background tabs keep the presence
    alive → no notifications at all).

    Exception: users who muted the channel (forum_channel_mutes)
    get no notification — muting is the spam opt-out.
    """
    try:
        muted = set(
            session.exec(
                select(ForumChannelMute.user_id).where(ForumChannelMute.channel_id == channel_id)
            ).all()
        )
        members = [uid for uid in course_member_ids(session, course_id) if uid != sender.id and uid not in muted]
        if not members:
            return
        course_name = _course_name(session, course_id)
        _create_many(
            session,
            members,
            type_="forum_message",
            title=_msg("{name} posted in the forum", name=sender.name),
            body=_msg("{course} · {channel}: \"{text}\"", course=course_name, channel=channel_name, text=_truncate(content)),
            link=f"/courses/{course_id}/forum?channel={channel_id}",
            course_id=course_id,
            channel_id=channel_id,
            actor_id=sender.id,
        )
    except Exception:
        session.rollback()
        logger.exception("[Notifications] Forum message (course %s) failed.", course_id)


def notify_script_question_answer(
    session: Session,
    course_id: int,
    student_id: int,
    question: str,
    responder_name: str,
    question_id: Optional[int] = None,
    responder_id: Optional[int] = None,
    deck_id: Optional[int] = None,
) -> None:
    """New reply to a script question (human or LLM) → the asker.

    ``responder_id=None`` = the AI ("AICampus"). The deep link ``#sq:{id}``
    opens the question in the script page's questions dialog; slide questions
    (``deck_id``) open the presentation with ``?sq={id}``.
    """
    try:
        if responder_id is not None and responder_id == student_id:
            return  # Own reply: no notification
        course_name = _course_name(session, course_id)
        if deck_id:
            link = f"/courses/{course_id}/slides/{deck_id}/present" + (f"?sq={question_id}" if question_id else "")
        else:
            link = (
                f"/courses/{course_id}/script#sq:{question_id}" if question_id
                else f"/courses/{course_id}/script"
            )
        _create_many(
            session,
            [student_id],
            type_="script_question_answer",
            title=_msg("{name} answered your question", name=responder_name),
            body=_msg("{course} — \"{text}\"", course=course_name, text=_truncate(question, 120)),
            link=link,
            course_id=course_id,
            actor_id=responder_id,
        )
    except Exception:
        session.rollback()
        logger.exception("[Notifications] Script question reply (course %s) failed.", course_id)


# ─── Web Push (M3): Browser push via FCM (pywebpush) ─────────


def _send_webpush_sync(user_id: int, payload: dict[str, Any]) -> None:
    """Send a notification to all stored push subscriptions of a
    user (blocking → always runs in the thread pool).

    Defensive like the rest of the module: errors must not touch the
    main path. 404/410 from the push service = endpoint dead → subscription
    is removed (otherwise every message to it would be lost).
    """
    try:
        from pywebpush import WebPushException, webpush

        with Session(engine) as session:
            subs: list[PushSubscription] = list(
                session.exec(select(PushSubscription).where(PushSubscription.user_id == user_id)).all()
            )
        for sub in subs:
            try:
                webpush(
                    subscription_info={
                        "endpoint": sub.endpoint,
                        "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                    },
                    data=json.dumps(payload, ensure_ascii=False),
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    # sub: canonical URL WITHOUT trailing slash (py-vapid-Regex)
                    vapid_claims={"sub": PUSH_APP_URL},
                    ttl=300,  # 5 min: nothing may be lost while briefly offline, no more than that
                )
            except WebPushException as e:
                status = e.response.status_code if e.response is not None else None
                if status in (404, 410):
                    with Session(engine) as session:
                        row = session.get(PushSubscription, sub.id)
                        if row:
                            session.delete(row)
                            session.commit()
                    logger.info("[Push] Subscription %s removed (endpoint dead, HTTP %s).", sub.id, status)
                else:
                    logger.warning("[Push] Delivery to subscription %s failed (HTTP %s).", sub.id, status)
    except Exception:
        logger.exception("[Push] Send (user %s) failed.", user_id)


def _send_webpush_payload(user_id: int, payload: dict[str, Any]) -> None:
    """Create a browser push with a ready payload (never blocking).

    In the event loop → thread pool; without a loop (e.g. from a
    background thread of the grading flow) → own daemon thread.
    """
    if not push_enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        threading.Thread(target=_send_webpush_sync, args=(user_id, payload), daemon=True).start()
        return
    loop.run_in_executor(None, _send_webpush_sync, user_id, payload)


def _schedule_webpush(user_id: int, n: Notification) -> None:
    """Browser push for a new notification row."""
    _send_webpush_payload(user_id, {
        "title": n.title,
        "body": n.body,
        "url": n.link,
        "id": n.id,
        "tag": str(n.id),
    })


def notify_llm_feedback(
    session: Session,
    course_id: int,
    student_id: int,
    task_id: int,
    task_title: str,
    points: float,
    max_points: float,
    success: bool = True,
    error: str = "",
) -> None:
    """LLM feedback after submission → the student (success or error)."""
    try:
        course_name = _course_name(session, course_id)
        if success:
            title = _msg("Feedback ready: {task}", task=task_title)
            body = _msg("{course}: {points} / {max} points.", course=course_name, points=f"{points:g}", max=f"{max_points:g}")
        elif error:
            title = _msg("Feedback error: {task}", task=task_title)
            body = _msg("{course}: {error}", course=course_name, error=error)
        else:
            title = _msg("Feedback error: {task}", task=task_title)
            body = _msg("{course}: Grading failed.", course=course_name)
        _create_many(
            session,
            [student_id],
            type_="llm_feedback",
            title=title,
            body=body,
            link=f"/courses/{course_id}/tasks/{task_id}",
            course_id=course_id,
            actor_id=None,
        )
    except Exception:
        session.rollback()
        logger.exception("[Notifications] LLM feedback (course %s, task %s) failed.", course_id, task_id)


def notify_human_feedback(
    session: Session,
    course_id: int,
    student_id: int,
    task_id: int,
    task_title: str,
    points: float,
    max_points: float,
    giver_id: Optional[int],
    giver_name: str,
) -> None:
    """Manual grading (created or edited) → the student."""
    try:
        course_name = _course_name(session, course_id)
        title = _msg("Manual grading: {task}", task=task_title)
        body = _msg("{course}: {points} / {max} points · {giver}", course=course_name,
                    points=f"{points:g}", max=f"{max_points:g}", giver=giver_name)
        _create_many(
            session,
            [student_id],
            type_="human_feedback",
            title=title,
            body=body,
            link=f"/courses/{course_id}/tasks/{task_id}",
            course_id=course_id,
            actor_id=giver_id,
        )
    except Exception:
        session.rollback()
        logger.exception("[Notifications] Manual grading (course %s, task %s) failed.", course_id, task_id)
