"""
Notification-Service: Anlage der in-App-Benachrichtigungen (Glocke) +
Live-Push an offene SSE-Streams des Empfängers (In-Memory-Queues).

Jeder offene Stream-Connector (GET /api/notifications/stream, M2)
besitzt eine Queue; _push() speist bei jeder neuen Benachrichtigung
alle Queues des Empfängers. In-Memory: Queues überleben keinen
Reload/Neustart — das Frontend-Polling ist der Fallback.

Die notify_*-Funktionen sind defensiv: Ein Fehler bei der Benachrichtigung
darf den Hauptpfad (Forum-Post, Antwort, Grading) niemals brechen.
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
from database.models import Course, CourseMedia, DmChatMember, ForumChannelMute, Notification, PushSubscription, Task, User, UserCourse
from database.soft_delete import SOFT_DELETE_BYPASS
from services import i18n
from services.timeutil import utc_iso

logger = logging.getLogger(__name__)

# user_id → aktive Queues (je offene SSE-Verbindung)
_queues: dict[int, set[asyncio.Queue]] = {}

# Replay-Puffer: Mobile Browser frieren Hintergrund-Tabs ein, die SSE-
# Verbindung reißt ab. Beim Reconnect schickt EventSource die zuletzt
# gesehene ID (Last-Event-ID) → verpasste Events werden nachgeliefert.
# IDs = "{boot}-{seq}" (boot: Prozess-Start → nach Neustart unbekannte
# Lücke → "resync"). Pro User die letzten Events (Anzahl + Alter begrenzt).
_BOOT = str(int(time.time()))
_REPLAY_MAX = 300
_REPLAY_SECONDS = 3600
_seq = itertools.count(1)
_last_seq = 0
_replay: dict[int, deque] = {}       # user_id → deque[(seq, ts, payload)]
_replay_lost: dict[int, int] = {}    # user_id → höchste verworfene seq
_replay_lock = threading.Lock()


# ─── Live-Registry (SSE-Stream /api/notifications/stream) ───────────


def subscribe(user_id: int) -> asyncio.Queue:
    """Registriert eine Queue für Live-Pushes (Rückgabe = Queue abonnieren)."""
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _queues.setdefault(user_id, set()).add(q)
    return q


def unsubscribe(user_id: int, q: asyncio.Queue) -> None:
    """Entfernt eine Queue (Verbindung geschlossen)."""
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
    """Verpasste Events seit last_event_id → [(seq, payload)];
    None = Lücke nicht abgedeckt (Neustart/zu alt) → Client muss resyncen."""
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
            logger.warning("[Notifications] Queue voll (User %s) — Event verworfen.", user_id)


def push_to_user(user_id: int, payload: dict[str, Any]) -> None:
    """Live-Event (SSE) nur an die offenen Streams eines Users."""
    try:
        _push(user_id, payload)
    except Exception:
        logger.exception("[Notifications] Live-Event (User %s) fehlgeschlagen.", user_id)


def notify_read(user_id: int) -> None:
    """Live-Event „gelesen" → Glocke (Badge/Liste) sofort neu laden.

    Wird nach Auto-Read (Forum-Polling) und manuellen Read-Endpoints
    aufgerufen, damit alle offenen Tabs des Users sofort updaten statt
    bis zum nächsten Poll zu warten. Das Frontend wertet den Payload
    nicht aus — er dient nur als Trigger für fetchNotifications().
    """
    try:
        _push(user_id, {"event": "read"})
    except Exception:
        logger.exception("[Notifications] Read-Event (User %s) fehlgeschlagen.", user_id)


def push_forum_message(session: Session, course_id: int, channel_id: int, message_id: int) -> None:
    """Live-Event (SSE): neue Forum-Nachricht → offene Chat-Seiten updaten.

    Ergänzt die Glocke-Benachrichtigung: alle Kurs-Mitglieder (inkl.
    Absender, dessen Fetch idempotent ist) bekommen das Event in ihren
    Streams. Die Forum-Seite lädt bei passendem channel_id sofort die
    neuen Nachrichten nach, statt auf den 4-s-Poll zu warten (der
    bleibt als Fallback). Payload ohne Inhalt — der Client holt sich
    die Nachricht über den normalen Poll-Fetch.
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
        logger.exception("[Notifications] Forum-Live-Event (Kurs %s, Kanal %s) fehlgeschlagen.", course_id, channel_id)


def push_dm_message(session: Session, chat_id: int, message_id: int) -> None:
    """Live-Event (SSE): neue DM → offene DM-Panels der Mitglieder updaten.

    Wie push_forum_message: alle Chat-Mitglieder (inkl. Absender, dessen
    Fetch idempotent ist) bekommen das Event; Payload ohne Inhalt.
    """
    try:
        payload = {"event": "dm_message", "chat_id": chat_id, "message_id": message_id}
        for uid in chat_member_ids(session, chat_id):
            _push(uid, payload)
    except Exception:
        logger.exception("[Notifications] DM-Live-Event (Chat %s) fehlgeschlagen.", chat_id)


def push_forum_reaction(session: Session, course_id: int, channel_id: int, message_id: int) -> None:
    """Live-Event (SSE): Emoji-Reaktion geändert → offene Forum-Seiten updaten.

    Wie push_forum_message: alle Kurs-Mitglieder bekommen das Event;
    Payload ohne Inhalt — die Seite holt die Reaktionen per GET nach.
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
        logger.exception("[Notifications] Forum-Reaktions-Live-Event (Kurs %s, Kanal %s) fehlgeschlagen.", course_id, channel_id)


def push_dm_reaction(session: Session, chat_id: int, message_id: int) -> None:
    """Live-Event (SSE): Emoji-Reaktion geändert → offene DM-Panels updaten."""
    try:
        payload = {"event": "dm_reaction", "chat_id": chat_id, "message_id": message_id}
        for uid in chat_member_ids(session, chat_id):
            _push(uid, payload)
    except Exception:
        logger.exception("[Notifications] DM-Reaktions-Live-Event (Chat %s) fehlgeschlagen.", chat_id)


def push_dm_webpush(session: Session, chat_id: int, chat_title: str,
                    sender: User, content: str) -> None:
    """Browser-Web-Push für eine neue DM — bewusst OHNE Glocke-Eintrag.

    DMs werden in der Sprechblase angezeigt (Badge + Verlauf); ein
    Glocken-Zeiler wäre doppelt. Der Push weckt trotzdem andere
    Tabs/Browser. Kein "id" im Payload → der Service Worker markiert bei
    Klick nichts als gelesen (keine Zeile); der Link öffnet den Chat,
    dessen Ungelesen-Status das DM-Panel selbst aufräumt.
    """
    try:
        members = [uid for uid in chat_member_ids(session, chat_id) if uid != sender.id]
        if not members:
            return
        payload = {
            "title": f"{sender.name} · {chat_title}",
            "body": f"„{_truncate(content)}“",
            "url": f"/messages?chat={chat_id}",
            "tag": f"dm-{chat_id}",  # aufeinanderfolgende DMs ersetzen sich
        }
        for uid in members:
            _send_webpush_payload(uid, payload)
    except Exception:
        logger.exception("[Notifications] DM-Web-Push (Chat %s) fehlgeschlagen.", chat_id)


def push_content_updated(session: Session, course_id: int, entity_type: str, entity_id: int,
                         origin_type: str | None = None,
                         origin_media: str | None = None) -> None:
    """Live-Event (SSE): Kurs-Inhalt geändert → offene Seiten updaten.

    Alle Kurs-Mitglieder bekommen das Event in ihren Streams (wie
    push_forum_message). Payload ohne Inhalt — die Seite holt sich das
    Element über die normale API, d. h. Rechte bleiben enforced.

    Eingebettete Elemente (Applet/Bild/Video, @task:, @cite): zusätzlich je
    ein Event an genau die Inhalte, die sie einbetten (embedded=True,
    origin_type = Typ des Auslösers, origin_media = Dateiname für den
    Cache-Bust beim Re-Render). Nicht betroffene Seiten bleiben ruhig.
    origin_type ohne embedded: Art der Änderung ("reorder", "visibility").
    """
    try:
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
        logger.exception("[Notifications] Content-Live-Event (Kurs %s, %s %s) fehlgeschlagen.", course_id, entity_type, entity_id)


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
    if widget:  # @task_mc:/@task_applet:-Widget betroffen → Inhalt neu rendern (nicht nur Refmap)
        payload["widget"] = True
    for uid in course_member_ids(session, course_id):
        _push(uid, payload)
    if entity_type == "slide_deck":   # Gäste (Einladungslink) bekommen es über den Deck-WebSocket
        from services import slide_live
        slide_live.notify_content(entity_id, payload)


def _task_widget_pattern(task_ids: list[int]) -> "re.Pattern":
    ids = "|".join(str(int(i)) for i in task_ids)
    return re.compile(rf"@task_(?:mc|applet):(?:{ids})(?!\d)")


def _embedding_targets(session: Session, course_id: int, entity_type: str, entity_id: int
                       ) -> tuple[list[tuple[str, int]], str | None, set[tuple[str, int]]]:
    """Inhalte, die das geänderte Element einbetten (+ Medien-Dateiname,
    + die Teilmenge mit interaktivem @task_mc:/@task_applet:-Widget — dort
    zeigt sich JEDE Aufgabenänderung, nicht nur Titel/Punkte der Refmap)."""
    from services import media_service
    if entity_type == "task":       # @task:-Box / @task_mc:/@task_applet:-Widget
        pat = re.compile(rf"@task(?:_mc|_applet)?:{int(entity_id)}(?!\d)")
        widgets = set(media_service.referencing_entities(
            session, course_id, _task_widget_pattern([entity_id]), with_tasks=False))
        return media_service.referencing_entities(session, course_id, pat, with_tasks=False), None, widgets
    if entity_type == "reference":  # Zitations-Nummern hängen an der Reihenfolge → alle Inhalte mit @cite…
        return media_service.referencing_entities(session, course_id, "@cite", with_tasks=False), None, set()
    if entity_type in ("applet", "image", "media"):
        m = session.get(CourseMedia, entity_id, execution_options=SOFT_DELETE_BYPASS)
        fname = ((m.file_path if m else "") or "").rsplit("/", 1)[-1]
        if m and m.course_id == course_id and fname:
            targets = media_service.referencing_entities(session, course_id, fname)
            # Applet einer Applet-Aufgabe: auch Inhalte mit deren @task_applet:-Widget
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
    """API-/SSE-Format einer Benachrichtigung."""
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
    """Legt Benachrichtigungen für mehrere Empfänger an + Live-Push."""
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
    """Alle Kurs-Mitglieder (UserCourse-Zeilen) eines Kurses."""
    return list(
        session.exec(
            select(UserCourse.user_id).where(UserCourse.course_id == course_id)
        ).all()
    )


def chat_member_ids(session: Session, chat_id: int) -> list[int]:
    """Alle Mitglieder (DmChatMember-Zeilen) eines Chats."""
    return list(
        session.exec(
            select(DmChatMember.user_id).where(DmChatMember.chat_id == chat_id)
        ).all()
    )


# ─── Trigger (werden aus den jeweiligen API-Endpoints aufgerufen) ──


def notify_forum_message(
    session: Session,
    course_id: int,
    channel_id: int,
    channel_name: str,
    sender: User,
    content: str,
) -> None:
    """Neue Forum-Nachricht → alle Kurs-Mitglieder außer Absender und Gemuteten.

    Alle erhalten die Benachrichtigung — auch User, die den Kanal gerade
    in einem (Hintergrund-)Tab offen haben. Wer den Kanal tatsächlich
    aufruft, hat sie ja im Chat: Das Forum-Polling markiert die eigenen
    Benachrichtigungen des Kanals direkt als gelesen (api/forum.py,
    list_forum_messages). Präsenz-basiertes Unterdrücken hat sich als
    unzuverlässig erwiesen (gedrosselte Hintergrund-Tabs halten die
    Präsenz am Leben → gar keine Benachrichtigungen mehr).

    Ausnahme: User, die den Kanal gemutet haben (forum_channel_mutes),
    bekommen keine Benachrichtigung — Muten ist die Spam-Abmeldung.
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
        logger.exception("[Notifications] Forum-Nachricht (Kurs %s) fehlgeschlagen.", course_id)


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
    """Neue Antwort auf eine Skript-Frage (menschlich oder LLM) → der Fragesteller.

    ``responder_id=None`` = die KI („AICampus“). Der Deep-Link ``#sq:{id}``
    öffnet die Frage im Fragen-Dialog der Skript-Seite; Folien-Fragen
    (``deck_id``) öffnen die Präsentation mit ``?sq={id}``.
    """
    try:
        if responder_id is not None and responder_id == student_id:
            return  # Eigene Antwort: keine Benachrichtigung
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
        logger.exception("[Notifications] Skript-Frage-Antwort (Kurs %s) fehlgeschlagen.", course_id)


# ─── Web Push (M3): Browser-Push via FCM (pywebpush) ─────────


def _send_webpush_sync(user_id: int, payload: dict[str, Any]) -> None:
    """Benachrichtigung an alle gespeicherten Push-Subscriptions eines
    Users senden (blockiert → läuft immer im Thread-Pool).

    Defensiv wie der Rest des Moduls: Fehler dürfen den Hauptpfad nicht
    berühren. 404/410 vom Push-Service = Endpoint tot → Subscription
    wird entfernt (sonst würde jede Nachricht an sie verloren gehen).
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
                    # sub: kanonische URL OHNE trailing slash (py-vapid-Regex)
                    vapid_claims={"sub": PUSH_APP_URL},
                    ttl=300,  # 5 min: kurz offline darf nichts verloren gehen, mehr nicht
                )
            except WebPushException as e:
                status = e.response.status_code if e.response is not None else None
                if status in (404, 410):
                    with Session(engine) as session:
                        row = session.get(PushSubscription, sub.id)
                        if row:
                            session.delete(row)
                            session.commit()
                    logger.info("[Push] Subscription %s entfernt (Endpoint tot, HTTP %s).", sub.id, status)
                else:
                    logger.warning("[Push] Zustellung an Subscription %s fehlgeschlagen (HTTP %s).", sub.id, status)
    except Exception:
        logger.exception("[Push] Versand (User %s) fehlgeschlagen.", user_id)


def _send_webpush_payload(user_id: int, payload: dict[str, Any]) -> None:
    """Browser-Push mit fertigem Payload anlegen (nie blockierend).

    Im Event-Loop → Thread-Pool; ohne Loop (z. B. aus einem
    Hintergrund-Thread des Grading-Flows) → eigener Daemon-Thread.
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
    """Browser-Push für eine neue Benachrichtigungs-Zeile."""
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
    """LLM-Feedback nach Abgabe → der Student (Erfolg oder Fehler)."""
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
        logger.exception("[Notifications] LLM-Feedback (Kurs %s, Aufgabe %s) fehlgeschlagen.", course_id, task_id)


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
    """Manuelle Korrektur (angelegt oder bearbeitet) → der Student."""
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
        logger.exception("[Notifications] Manuelle Korrektur (Kurs %s, Aufgabe %s) fehlgeschlagen.", course_id, task_id)
