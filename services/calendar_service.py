"""
Kurs-Kalender: Termine lesen (inkl. wöchentlicher Wiederholung), anlegen,
ändern, löschen + ICS-Feed. Plan: docs/LLM-plans/course-calendar.md

Konventionen:
- DB: naive UTC. Wiederholungen werden in der Campus-Zone expandiert
  (gleiche Wall-Clock-Uhrzeit über Sommer-/Winterzeit hinweg).
- Ganztägig: Mitternacht Campus-Zone, Ende exklusiv.
- Gruppenfilter: Semantik wie Annotations-Filter der Punkteübersicht
  (multi_keyword_matches); Tutor/Prof/Admin sehen alle Termine.
"""

import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

import config
from database.models import (
    CalendarFeedToken, Course, CourseEvent, CourseRole, GlobalUserRole, User, UserCourse,
)
from services import notifications
from services.i18n import tr
from services.task_filter import multi_keyword_matches
from services.timeutil import utc_iso

COLORS = ("blue", "green", "orange", "red", "purple", "teal", "pink", "gray")
MAX_OCCURRENCES = 200  # Sicherheitsgrenze je Serie
MAX_RANGE_DAYS = 800   # max. Abfragezeitraum


class CalendarError(ValueError):
    """Ungültige Eingabe (→ 400 / McpToolError)."""


def _tz() -> ZoneInfo:
    return ZoneInfo(config.CAMPUS_TIMEZONE)


def _to_local(dt: datetime) -> datetime:
    """naive UTC → naive Campus-Wall-Clock."""
    return dt.replace(tzinfo=timezone.utc).astimezone(_tz()).replace(tzinfo=None)


def _to_utc(local: datetime) -> datetime:
    """naive Campus-Wall-Clock → naive UTC."""
    return local.replace(tzinfo=_tz()).astimezone(timezone.utc).replace(tzinfo=None)


def parse_dt(value, tz_name: Optional[str] = None) -> datetime:
    """ISO-String (mit Zone oder lokale Wall-Clock in tz_name/Campus-Zone) → naive UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            raise CalendarError(tr("Invalid date/time: {value} (expected ISO, e.g. 2026-12-08T10:15).", value=repr(value)))
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(tz_name) if tz_name else _tz())
        except Exception:
            dt = dt.replace(tzinfo=_tz())
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def parse_date(value) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise CalendarError(tr("Invalid date: {value} (expected YYYY-MM-DD).", value=repr(value)))


# ─── Rollen / Sichtbarkeit ───────────────────────────────────────────

def memberships(session: Session, user: User) -> dict[int, UserCourse]:
    """{course_id: UserCourse} der (nicht gelöschten) Kurse des Users."""
    rows = session.exec(
        select(UserCourse, Course).join(Course, Course.id == UserCourse.course_id)
        .where(UserCourse.user_id == user.id)
    ).all()
    return {uc.course_id: uc for uc, _c in rows}


def can_edit(user: User, membership: Optional[UserCourse]) -> bool:
    if user.role == GlobalUserRole.ADMIN:
        return True
    return bool(membership and membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR))


def visible_for(event: CourseEvent, user: User, membership: Optional[UserCourse]) -> bool:
    if not event.group_filter or can_edit(user, membership):
        return True
    return multi_keyword_matches(membership.annotation if membership else None, event.group_filter)


def course_groups(session: Session, course_id: int) -> list[str]:
    """Vorhandene Annotationen (Übungsgruppen) der Studis — Vorschläge im Editor."""
    rows = session.exec(
        select(UserCourse.annotation).where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
        .where(UserCourse.annotation.is_not(None))  # type: ignore[union-attr]
    ).all()
    return sorted({a.strip() for a in rows if a and a.strip()}, key=str.casefold)


# ─── Expansion ───────────────────────────────────────────────────────

def occurrences(ev: CourseEvent, start: datetime, end: datetime) -> list[tuple[int, datetime, datetime]]:
    """Instanzen [(index, start_utc, end_utc)] im Fenster [start, end) (naive UTC)."""
    if not ev.repeat_until:
        return [(0, ev.start_at, ev.end_at)] if ev.start_at < end and ev.end_at > start else []
    ls, le = _to_local(ev.start_at), _to_local(ev.end_at)
    dur = le - ls
    out = []
    for k in range(MAX_OCCURRENCES):
        s_local = ls + timedelta(weeks=k)
        if s_local.date() > ev.repeat_until:
            break
        s, e = _to_utc(s_local), _to_utc(s_local + dur)
        if s >= end:
            break
        if e > start:
            out.append((k, s, e))
    return out


def _local_date(dt: datetime) -> str:
    return _to_local(dt).date().isoformat()


def event_dict(ev: CourseEvent, k: int = 0, s: Optional[datetime] = None,
               e: Optional[datetime] = None, course_name: Optional[str] = None) -> dict:
    s = s or ev.start_at
    e = e or ev.end_at
    d = {
        "id": ev.id,
        "occurrence": k,
        "course_id": ev.course_id,
        "title": ev.title,
        "start": utc_iso(s),
        "end": utc_iso(e),
        "all_day": ev.all_day,
        "location": ev.location,
        "group_filter": ev.group_filter,
        "color": ev.color,
        "description": ev.description,
        "repeat_until": ev.repeat_until.isoformat() if ev.repeat_until else None,
        # Serien-Anfang (für den Editor)
        "series_start": utc_iso(ev.start_at),
        "series_end": utc_iso(ev.end_at),
    }
    if ev.all_day:
        # Kalendertage in der Campus-Zone (Ende inklusiv) — unabhängig von der Browser-Zone
        d["start_date"] = _local_date(s)
        d["end_date"] = (_to_local(e).date() - timedelta(days=1)).isoformat()
        d["series_start_date"] = _local_date(ev.start_at)
        d["series_end_date"] = (_to_local(ev.end_at).date() - timedelta(days=1)).isoformat()
    if course_name is not None:
        d["course_name"] = course_name
    return d


def list_events(session: Session, user: User, course_ids: Iterable[int],
                start: datetime, end: datetime, preview: bool = False) -> list[dict]:
    """Sichtbare Termin-Instanzen der Kurse im Fenster [start, end) (naive UTC).

    Kurse ohne Mitgliedschaft werden nur für Admins geliefert — oder mit
    preview=True (Kurs-Vorschau, Zugriff vom Aufrufer geprüft): dann alle Termine."""
    if end <= start:
        raise CalendarError(tr("The end of the range must be after the start."))
    if (end - start).days > MAX_RANGE_DAYS:
        raise CalendarError(tr("Range too large (max. {n} days).", n=MAX_RANGE_DAYS))
    mships = memberships(session, user)
    is_admin = user.role == GlobalUserRole.ADMIN
    ids = [cid for cid in set(course_ids) if cid in mships or is_admin or preview]
    if not ids:
        return []
    courses = {c.id: c.name for c in session.exec(select(Course).where(Course.id.in_(ids))).all()}  # type: ignore[union-attr]
    rows = session.exec(
        select(CourseEvent).where(CourseEvent.course_id.in_(list(courses)))  # type: ignore[attr-defined]
        .where(CourseEvent.start_at < end)
    ).all()
    out = []
    for ev in rows:
        if not preview and not visible_for(ev, user, mships.get(ev.course_id)):
            continue
        for k, s, e in occurrences(ev, start, end):
            out.append(event_dict(ev, k, s, e, courses.get(ev.course_id)))
    out.sort(key=lambda d: (d["start"], d["title"]))
    return out


def has_visible_events(session: Session, user: User, course_id: int, preview: bool = False) -> bool:
    mship = memberships(session, user).get(course_id)
    rows = session.exec(select(CourseEvent).where(CourseEvent.course_id == course_id)).all()
    return any(preview or visible_for(ev, user, mship) for ev in rows)


# ─── Schreiben ───────────────────────────────────────────────────────

def _changed(session: Session, course_id: int, event_id: int) -> None:
    """Live-Update (SSE): offene Kalender laden still nach (static/js/calendar.js)."""
    notifications.push_content_updated(session, course_id, "calendar", event_id or 0)


_FIELDS = ("title", "start", "end", "all_day", "repeat_until", "location",
           "group_filter", "color", "description")


def _opt_str(v, maxlen: int) -> Optional[str]:
    v = (str(v).strip() if v is not None else "")
    return v[:maxlen] or None


def apply(ev: CourseEvent, data: dict, tz_name: Optional[str] = None) -> None:
    """Felder aus data (nur vorhandene Keys) übernehmen + validieren.

    Zeiten: start/end als ISO (lokal = tz_name bzw. Campus-Zone). Ganztägig:
    start/end als Datum (YYYY-MM-DD), end inklusiv (Default = start)."""
    if "title" in data:
        title = (data.get("title") or "").strip()
        if not title:
            raise CalendarError(tr("Title must not be empty."))
        ev.title = title[:200]
    for key, maxlen in (("location", 200), ("group_filter", 200), ("description", 5000)):
        if key in data:
            setattr(ev, key, _opt_str(data.get(key), maxlen))
    if "color" in data:
        c = _opt_str(data.get("color"), 20)
        if c and c not in COLORS:
            raise CalendarError(tr("Unknown color {color} (allowed: {allowed}).", color=repr(c), allowed=", ".join(COLORS)))
        ev.color = c
    if "repeat_until" in data:
        ru = data.get("repeat_until")
        ev.repeat_until = parse_date(ru) if ru else None
    if "all_day" in data:
        ev.all_day = bool(data.get("all_day"))

    if "start" in data or "end" in data or "all_day" in data:
        if ev.all_day:
            sd = parse_date(data["start"]) if data.get("start") else (
                _to_local(ev.start_at).date() if ev.start_at else None)
            if sd is None:
                raise CalendarError(tr("Start date is missing."))
            if data.get("end"):
                ed = parse_date(data["end"])
            elif "start" in data or not ev.end_at:
                ed = sd
            else:
                ed = _to_local(ev.end_at).date() - timedelta(days=1)
            if ed < sd:
                raise CalendarError(tr("The end must not be before the start."))
            ev.start_at = _to_utc(datetime.combine(sd, datetime.min.time()))
            ev.end_at = _to_utc(datetime.combine(ed + timedelta(days=1), datetime.min.time()))
        else:
            if data.get("start"):
                ev.start_at = parse_dt(data["start"], tz_name)
            if not ev.start_at:
                raise CalendarError(tr("Start is missing."))
            if data.get("end"):
                ev.end_at = parse_dt(data["end"], tz_name)
            elif not ev.end_at or "start" in data:
                ev.end_at = ev.end_at if ev.end_at and ev.end_at > ev.start_at else ev.start_at + timedelta(hours=1)
            if ev.end_at <= ev.start_at:
                raise CalendarError(tr("The end must be after the start."))
    if ev.repeat_until and ev.start_at and ev.repeat_until < _to_local(ev.start_at).date():
        raise CalendarError(tr("'Weekly until' is before the first event."))
    if ev.repeat_until and ev.start_at and ev.end_at and ev.end_at - ev.start_at > timedelta(days=7):
        raise CalendarError(tr("Recurring events may last at most 7 days."))


def create(session: Session, user: User, course_id: int, data: dict,
           tz_name: Optional[str] = None) -> CourseEvent:
    if not (data.get("title") or "").strip():
        raise CalendarError(tr("Title must not be empty."))
    if not data.get("start"):
        raise CalendarError(tr("Start is missing."))
    ev = CourseEvent(course_id=course_id, title="", start_at=None, end_at=None,  # type: ignore[arg-type]
                     created_by=user.id)
    apply(ev, {k: data[k] for k in _FIELDS if k in data} | {"all_day": bool(data.get("all_day"))}, tz_name)
    session.add(ev)
    session.commit()
    session.refresh(ev)
    _changed(session, course_id, ev.id)
    return ev


def update(session: Session, ev: CourseEvent, data: dict, tz_name: Optional[str] = None) -> CourseEvent:
    apply(ev, {k: data[k] for k in _FIELDS if k in data}, tz_name)
    ev.updated_at = datetime.now()
    session.add(ev)
    session.commit()
    session.refresh(ev)
    _changed(session, ev.course_id, ev.id)
    return ev


def delete(session: Session, ev: CourseEvent, occurrence: int = 0, scope: str = "all") -> str:
    course_id, event_id = ev.course_id, ev.id
    msg = _delete(session, ev, occurrence, scope)
    _changed(session, course_id, event_id)
    return msg


def _delete(session: Session, ev: CourseEvent, occurrence: int, scope: str) -> str:
    """Löschen. Serien: scope 'all' | 'following' (ab Instanz) | 'one' (nur Instanz).

    Ohne Ausnahme-Tabelle: 'following' kürzt repeat_until, 'one' teilt die
    Serie in zwei Zeilen (vor / nach der Instanz). Liefert eine kurze Meldung."""
    if scope not in ("all", "following", "one"):
        raise CalendarError(tr("scope must be 'all', 'following' or 'one'."))
    if not ev.repeat_until or scope == "all" or (scope == "following" and occurrence <= 0):
        session.delete(ev)
        session.commit()
        return tr("Event deleted.") if not ev.repeat_until else tr("Entire series deleted.")
    ls, le = _to_local(ev.start_at), _to_local(ev.end_at)
    dur = le - ls
    k = max(0, int(occurrence))
    if (ls + timedelta(weeks=k)).date() > ev.repeat_until:
        raise CalendarError(tr("Event instance {k} does not exist in this series.", k=k))

    def _norm(e: CourseEvent) -> None:  # Serie mit nur einem Termin → Einzeltermin
        if e.repeat_until and e.repeat_until <= _to_local(e.start_at).date():
            e.repeat_until = None

    last = (ls + timedelta(weeks=k - 1)).date() if k > 0 else None
    has_next = (ls + timedelta(weeks=k + 1)).date() <= ev.repeat_until
    if scope == "one" and has_next:
        if k == 0:  # erste Instanz: Serie beginnt eine Woche später
            ev.start_at = _to_utc(ls + timedelta(weeks=1))
            ev.end_at = _to_utc(ls + timedelta(weeks=1) + dur)
            _norm(ev)
            session.add(ev)
            session.commit()
            return tr("Event deleted (series continues).")
        rest = CourseEvent(**ev.model_dump(exclude={"id", "created_at", "updated_at"}))
        rest.start_at = _to_utc(ls + timedelta(weeks=k + 1))
        rest.end_at = _to_utc(ls + timedelta(weeks=k + 1) + dur)
        _norm(rest)
        session.add(rest)
    if last is None:  # 'one' auf einziger/letzter Instanz bei k=0
        session.delete(ev)
        session.commit()
        return tr("Event deleted.")
    ev.repeat_until = last
    ev.updated_at = datetime.now()
    _norm(ev)
    session.add(ev)
    session.commit()
    return tr("Event deleted.") if scope == "one" else tr("This and all following events deleted.")


# ─── ICS-Feed ────────────────────────────────────────────────────────

def feed_token(session: Session, user: User, regenerate: bool = False) -> str:
    row = session.exec(select(CalendarFeedToken).where(CalendarFeedToken.user_id == user.id)).first()
    if row and not regenerate:
        return row.token
    if not row:
        row = CalendarFeedToken(user_id=user.id, token="")  # type: ignore[arg-type]
    row.token = secrets.token_urlsafe(32)
    row.created_at = datetime.now()
    session.add(row)
    session.commit()
    return row.token


def user_for_token(session: Session, token: str) -> Optional[User]:
    row = session.exec(select(CalendarFeedToken).where(CalendarFeedToken.token == token)).first()
    return session.get(User, row.user_id) if row else None


def _ics_escape(s: str) -> str:
    return (s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _ics_fold(line: str) -> str:
    """Zeilen > 75 Oktette falten (RFC 5545)."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 74:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


def ics_feed(session: Session, user: User, course_ids: Optional[list[int]], base_url: str) -> str:
    """ICS mit allen sichtbaren Instanzen (expandiert, UTC — robust ohne VTIMEZONE).

    course_ids=None → alle eigenen Kurse (dynamisch)."""
    ids = list(memberships(session, user))
    if course_ids is not None:
        ids = [c for c in ids if c in set(course_ids)]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    events = list_events(session, user, ids, now - timedelta(days=180), now + timedelta(days=550))
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    host = base_url.split("://")[-1].strip("/") or "aicampus"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//AICampus//Kalender//DE",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:AICampus",
             "X-PUBLISHED-TTL:PT1H", "REFRESH-INTERVAL;VALUE=DURATION:PT1H"]
    for d in events:
        lines += ["BEGIN:VEVENT", f"UID:event-{d['id']}-{d['occurrence']}@{host}", f"DTSTAMP:{stamp}"]
        if d["all_day"]:
            sd = date.fromisoformat(d["start_date"])
            ed = date.fromisoformat(d["end_date"]) + timedelta(days=1)
            lines += [f"DTSTART;VALUE=DATE:{sd:%Y%m%d}", f"DTEND;VALUE=DATE:{ed:%Y%m%d}"]
        else:
            fmt = lambda iso: iso.replace("-", "").replace(":", "")[:15] + "Z"  # noqa: E731
            lines += [f"DTSTART:{fmt(d['start'])}", f"DTEND:{fmt(d['end'])}"]
        lines.append("SUMMARY:" + _ics_escape(f"{d['title']} ({d['course_name']})"))
        if d["location"]:
            lines.append("LOCATION:" + _ics_escape(d["location"]))
        if d["description"]:
            lines.append("DESCRIPTION:" + _ics_escape(d["description"]))
        lines.append(f"URL:{base_url.rstrip('/')}/courses/{d['course_id']}/info")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(line) for line in lines) + "\r\n"
