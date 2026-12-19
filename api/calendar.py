"""
Kurs-Kalender (Info-Tab + Dashboard-Reiter + ICS-Abo).

  GET    /api/courses/{cid}/events?start=&end=        Instanzen im Zeitraum (Mitglieder + Kurs-Vorschau)
  POST   /api/courses/{cid}/events                    anlegen   (PROF/TUTOR)
  PUT    /api/courses/{cid}/events/{id}               ändern    (PROF/TUTOR, ganze Serie)
  DELETE /api/courses/{cid}/events/{id}[?occurrence=&scope=]  löschen (PROF/TUTOR; Serie: all|following|one)
  GET    /api/calendar/events?start=&end=[&courses=]  alle eigenen Kurse (Dashboard/Overlay)
  GET    /api/calendar/feed-token                     ICS-Token (wird bei Bedarf angelegt)
  POST   /api/calendar/feed-token                     ICS-Token neu generieren
  GET    /calendar/{token}.ics[?courses=1,2]          ICS-Feed (ohne Login)

Plan: docs/LLM-plans/course-calendar.md
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlmodel import Session

from database.base import get_session
from database.models import Course, CourseEvent, CourseRole, GlobalUserRole, User
from services import calendar_service as cal, enrollment_service
from services.auth_service import get_current_user, require_course_access
from services.i18n import tr

router = APIRouter(tags=["Kalender"])

_ANY = require_course_access(CourseRole.PROF, CourseRole.TUTOR, CourseRole.STUDENT)
_EDIT = require_course_access(CourseRole.PROF, CourseRole.TUTOR)


def _range(start: str, end: str):
    try:
        return cal.parse_dt(start), cal.parse_dt(end)
    except cal.CalendarError as e:
        raise HTTPException(400, str(e))


def _ids(raw: Optional[str]) -> Optional[list[int]]:
    if raw is None or raw.strip() in ("", "all"):
        return None
    try:
        return [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(400, tr("Invalid course list."))


def _event(session: Session, course_id: int, event_id: int) -> CourseEvent:
    ev = session.get(CourseEvent, event_id)
    if not ev or ev.course_id != course_id:
        raise HTTPException(404, tr("Event not found."))
    return ev


def _list(session: Session, user: User, ids, start: str, end: str):
    s, e = _range(start, end)
    try:
        return cal.list_events(session, user, ids, s, e)
    except cal.CalendarError as ex:
        raise HTTPException(400, str(ex))


@router.get("/api/courses/{course_id}/events")
async def list_course_events(
    course_id: int, start: str, end: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Mitglieder/Admins: wie gehabt. Nicht-Mitglieder mit Kurs-Vorschau
    (Kurs entdecken): alle Termine, damit passende Übungsgruppen erkennbar sind."""
    if course_id not in cal.memberships(session, user) and user.role != GlobalUserRole.ADMIN:
        course = session.get(Course, course_id)
        if not course or not enrollment_service.can_preview(session, user, course):
            raise HTTPException(403, tr("You are not a member of this course."))
        s, e = _range(start, end)
        try:
            return cal.list_events(session, user, [course_id], s, e, preview=True)
        except cal.CalendarError as ex:
            raise HTTPException(400, str(ex))
    return _list(session, user, [course_id], start, end)


@router.post("/api/courses/{course_id}/events")
async def create_event(
    course_id: int, request: Request,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    body = await request.json()
    try:
        ev = cal.create(session, uc[0], course_id, body, body.get("tz"))
    except cal.CalendarError as e:
        raise HTTPException(400, str(e))
    return cal.event_dict(ev)


@router.put("/api/courses/{course_id}/events/{event_id}")
async def update_event(
    course_id: int, event_id: int, request: Request,
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    ev = _event(session, course_id, event_id)
    body = await request.json()
    try:
        ev = cal.update(session, ev, body, body.get("tz"))
    except cal.CalendarError as e:
        session.rollback()
        raise HTTPException(400, str(e))
    return cal.event_dict(ev)


@router.delete("/api/courses/{course_id}/events/{event_id}")
async def delete_event(
    course_id: int, event_id: int, occurrence: int = 0, scope: str = "all",
    session: Session = Depends(get_session),
    uc: tuple[User, int] = Depends(_EDIT),
):
    """Serien: scope=all | following | one (bezogen auf ?occurrence=k)."""
    try:
        msg = cal.delete(session, _event(session, course_id, event_id), occurrence, scope)
    except cal.CalendarError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "message": msg}


@router.get("/api/calendar/events")
async def list_my_events(
    start: str, end: str, courses: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    ids = _ids(courses)
    if ids is None:
        ids = list(cal.memberships(session, user))
    return _list(session, user, ids, start, end)


@router.get("/api/calendar/feed-token")
async def get_feed_token(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    return {"token": cal.feed_token(session, user)}


@router.post("/api/calendar/feed-token")
async def regenerate_feed_token(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    return {"token": cal.feed_token(session, user, regenerate=True)}


@router.api_route("/calendar/{token}.ics", methods=["GET", "HEAD"])  # HEAD: manche Kalender-Clients prüfen vorab
async def ics_feed(
    token: str, request: Request, courses: Optional[str] = None,
    session: Session = Depends(get_session),
):
    user = cal.user_for_token(session, token)
    if not user:
        raise HTTPException(404, tr("Unknown calendar link."))
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    base = f"{proto if proto in ('http', 'https') else request.url.scheme}://{request.url.netloc}/"
    body = cal.ics_feed(session, user, _ids(courses), base)
    return Response(body, media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": 'inline; filename="aicampus.ics"'})
