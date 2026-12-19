"""
Kurs-Lebenszyklus: Freigabe/Selbst-Beitritt, Austritt, Archivierung.

- Freigabe: `Course.enroll_open` (+ optional `enroll_until`, `max_participants`).
- Austritt: löscht nur die `UserCourse`-Zeile und merkt sich den Austritt in
  `CourseDeparture`. Lern-/Übungsdaten (Abgaben, Feedback, Drafts, …) hängen an
  user_id und bleiben unangetastet → Wiederbeitritt stellt alles wieder her.
  Ehemalige dürfen jederzeit wieder beitreten (auch ohne Freigabe / wenn voll).
- Archivierung: `Course.archived_at <= jetzt` → keine Beitritte, keine Abgaben.

Plan: docs/LLM-plans/course-lifecycle.md
"""

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func
from sqlmodel import Session, select

from database.models import Course, CourseDeparture, CourseRole, GlobalUserRole, User, UserCourse
from services.i18n import tr


def is_archived(course: Course) -> bool:
    return course.archived_at is not None and course.archived_at <= datetime.now()


def enroll_deadline_passed(course: Course) -> bool:
    return course.enroll_until is not None and course.enroll_until <= datetime.now()


def can_enroll(course: Course) -> bool:
    """Kurs ist für den Selbst-Beitritt freigegeben (Kapazität separat prüfen)."""
    return bool(course.enroll_open) and not is_archived(course) and not enroll_deadline_passed(course)


def student_count(session: Session, course_id: int) -> int:
    return session.exec(
        select(func.count()).select_from(UserCourse)
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course == CourseRole.STUDENT)
    ).one()


def is_full(session: Session, course: Course) -> bool:
    return course.max_participants is not None and student_count(session, course.id) >= course.max_participants


def membership(session: Session, user_id: int, course_id: int) -> UserCourse | None:
    return session.exec(
        select(UserCourse).where(UserCourse.user_id == user_id).where(UserCourse.course_id == course_id)
    ).first()


def departure(session: Session, user_id: int, course_id: int) -> CourseDeparture | None:
    return session.exec(
        select(CourseDeparture)
        .where(CourseDeparture.user_id == user_id)
        .where(CourseDeparture.course_id == course_id)
    ).first()


def clear_departure(session: Session, user_id: int, course_id: int) -> None:
    """Austritts-Eintrag entfernen (bei Wiederbeitritt / Hinzufügen durch Prof). Ohne Commit."""
    dep = departure(session, user_id, course_id)
    if dep:
        session.delete(dep)


def can_preview(session: Session, user: User, course: Course) -> bool:
    """Nicht-Mitglied darf die Kurs-Vorschau (Info-Tab) sehen."""
    if course.deleted_at is not None or is_archived(course):
        return False
    return can_enroll(course) or departure(session, user.id, course.id) is not None


def read_access(session: Session, user: User | None, course_id: int) -> bool:
    """Lesezugriff auf freigegebene Inhalte (Info/Skript/Folien).

    False = Mitglied/Admin (normaler Zugriff), True = Vorschau (Nicht-Mitglied,
    darf den Kurs entdecken: wie Studi, aber ohne Aufgaben/Schreibrechte).
    Sonst 401/403."""
    if user is None:
        raise HTTPException(401, tr("Not authenticated. Please log in."))
    if user.role == GlobalUserRole.ADMIN or membership(session, user.id, course_id):
        return False
    course = session.get(Course, course_id)
    if course and can_preview(session, user, course):
        return True
    raise HTTPException(403, tr("You are not a member of this course."))


def is_preview(session: Session, user: User | None, course_id: int) -> bool:
    """Wie read_access, aber ohne Exception (False = Mitglied ODER kein Zugriff)."""
    try:
        return read_access(session, user, course_id)
    except HTTPException:
        return False


def enroll(session: Session, user: User, course: Course, *, via_invite: bool = False,
           role: CourseRole = CourseRole.STUDENT) -> UserCourse:
    """Beitreten (default STUDENT; andere Rollen nur per Einladungslink).
    Einladungslinks umgehen Freigabe + Kapazität, Ehemalige (Austritts-Eintrag)
    ebenfalls. Archivierte Kurse: nie."""
    existing = membership(session, user.id, course.id)
    if existing:
        return existing
    if course.deleted_at is not None:
        raise HTTPException(404, tr("Course not found."))
    if is_archived(course):
        raise HTTPException(409, tr("This course is archived – joining is no longer possible."))

    dep = departure(session, user.id, course.id)
    privileged = via_invite or dep is not None
    if not privileged and not can_enroll(course):
        raise HTTPException(403, tr("This course is not open for enrollment."))

    m = UserCourse(
        user_id=user.id, course_id=course.id, role_in_course=role if via_invite else CourseRole.STUDENT,
        annotation=dep.annotation if dep else None,
    )
    session.add(m)
    if dep:
        session.delete(dep)
    session.flush()
    # Kapazität NACH dem Insert prüfen: SQLite serialisiert Schreiber, ein
    # gleichzeitiger Beitritt ist hier also schon sichtbar → kein Überbuchen.
    if not privileged and course.max_participants is not None \
            and student_count(session, course.id) > course.max_participants:
        session.rollback()
        raise HTTPException(409, tr("Sorry, this course is fully booked."))
    session.commit()
    session.refresh(m)
    _sync_mcp(session, user.id)
    return m


def leave(session: Session, user: User, course: Course) -> None:
    """Eigener Austritt (nur STUDENT). Löscht ausschließlich die Mitgliedschaft."""
    m = membership(session, user.id, course.id)
    if not m:
        raise HTTPException(404, tr("You are not a member of this course."))
    if m.role_in_course != CourseRole.STUDENT:
        raise HTTPException(400, tr("Tutors and lecturers cannot leave the course themselves."))
    dep = departure(session, user.id, course.id) or CourseDeparture(user_id=user.id, course_id=course.id)
    dep.left_at = datetime.now()
    dep.annotation = m.annotation
    session.add(dep)
    session.delete(m)
    session.commit()
    _sync_mcp(session, user.id)


def assert_not_archived(course: Course | None) -> None:
    """Guard für Abgabe-/Workspace-Endpunkte."""
    if course is not None and is_archived(course):
        raise HTTPException(403, tr("This course is archived – submissions are no longer possible."))


def _sync_mcp(session: Session, user_id: int) -> None:
    from services import mcp_token_service  # lazy: vermeidet Import-Zyklen
    mcp_token_service.sync_user_access(session, user_id)
