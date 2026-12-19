"""
Kurs-Mitglieder-Management für PROFs und Admins.

Eine PROF kann Mitglieder ihres Kurses hinzufügen, Rollen ändern
(inkl. PROF-Verleihung) oder entfernen. Ein globaler Administrator
hat die gleichen Rechte.

Diese Endpunkte sind unter /api/courses/{course_id}/members erreichbar.
"""

from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session, select

from database.base import get_session
from database.models import (
    Course,
    CourseInvite,
    CourseMedia,
    CourseRole,
    GlobalUserRole,
    User,
    UserCourse,
)
from services import course_service, enrollment_service, mcp_token_service
from services.auth_service import can_create_courses, get_current_user
from services.i18n import tr
from services.timeutil import utc_iso

router = APIRouter(prefix="/api", tags=["Kurs-Mitglieder (PROF/Admin)"])


# ─── Eigene Dependency: PROF oder global Admin ──────────────────
# require_course_access(CourseRole.PROF) würde zwar Admins durchlassen,
# setzt aber voraus, dass der User auch in der UserCourse-Tabelle steht.
# Ein Admin kann theoretisch jeden Kurs verwalten, auch ohne Membership.

def require_prof_or_admin():
    """Prüft: User ist PROF im Kurs ODER global Admin. Gibt (User, course_id, ist_admin) zurück."""
    async def course_check(
        request: Request,
        user: User = Depends(get_current_user),
        session: Session = Depends(get_session),
    ):
        course_id = request.path_params.get("course_id")
        if course_id is None:
            raise HTTPException(
                status_code=400,
                detail=tr("No course_id found in the path."),
            )
        course_id = int(course_id)

        is_admin = user.role == GlobalUserRole.ADMIN

        # Global-Admin: darf alles
        if is_admin:
            return user, course_id, True

        #ansonsten: muss PROF im Kurs sein
        membership = session.exec(
            select(UserCourse)
            .where(UserCourse.user_id == user.id)
            .where(UserCourse.course_id == course_id)
        ).first()

        if not membership:
            raise HTTPException(
                status_code=403,
                detail=tr("You are not a member of this course."),
            )
        if membership.role_in_course != CourseRole.PROF:
            raise HTTPException(
                status_code=403,
                detail=tr("Access denied. Your role in the course: {role}", role=membership.role_in_course.value),
            )

        return user, course_id, False

    return course_check


@router.post("/courses/{course_id}/members")
async def add_members_to_course(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    User zu einem Kurs hinzufügen (PROF oder Admin).

    Request:
        {
            "user_ids": [1, 2, 3],
            "role_in_course": "prof" | "tutor" | "student"
        }

    Jede PROF im Kurs darf alle Rollen vergeben.
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    body = await request.json()
    user_ids = body.get("user_ids", [])
    role_in_course_str = body.get("role_in_course", "STUDENT").upper()
    role_in_course = CourseRole(role_in_course_str)

    added = []
    for uid in user_ids:
        target_user = session.get(User, uid)
        if not target_user:
            continue

        # Prüfen, ob schon Mitglied
        existing = session.exec(
            select(UserCourse)
            .where(UserCourse.user_id == uid)
            .where(UserCourse.course_id == course_id)
        ).first()

        enrollment_service.clear_departure(session, uid, course_id)
        if existing:
            existing.role_in_course = role_in_course
            session.add(existing)
        else:
            membership = UserCourse(
                user_id=uid,
                course_id=course_id,
                role_in_course=role_in_course,
            )
            session.add(membership)

        added.append({"user_id": uid, "username": target_user.username})

    session.commit()
    for a in added:
        mcp_token_service.sync_user_access(session, a["user_id"])  # Rollen-Downgrade → MCP-Write runter

    return {
        "message": tr("{n} members added.", n=len(added)),
        "added": added,
    }


@router.get("/courses/{course_id}/members")
async def list_course_members(
    course_id: int,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Alle Mitglieder eines Kurses auflisten (PROF oder Admin)."""
    members = session.exec(
        select(UserCourse).where(UserCourse.course_id == course_id)
    ).all()

    return [
        {
            "id": m.id,
            "user_id": m.user_id,
            "username": m.user.username if m.user else "unknown",
            "name": m.user.name if m.user else "unknown",
            "role_in_course": m.role_in_course.value,
            "annotation": m.annotation,
        }
        for m in members
    ]


@router.delete("/courses/{course_id}/members/{user_id}")
async def remove_member_from_course(
    course_id: int,
    user_id: int,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Mitglied aus Kurs entfernen (PROF oder Admin)."""
    user, _, is_admin = auth_result
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user_id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(404, tr("Membership not found."))

    # Niemand kann sich selbst entfernen
    if user_id == user.id:
        raise HTTPException(400, tr("You cannot remove yourself."))

    session.delete(membership)
    session.commit()
    mcp_token_service.sync_user_access(session, user_id)  # MCP-Zugriff auf den Kurs entfernen
    return {"message": tr("Member removed.")}


@router.put("/courses/{course_id}/members/{user_id}/role")
async def update_member_role(
    course_id: int,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    Rolle eines Kursmitglieds ändern (PROF oder Admin).

    Request:
        {
            "role_in_course": "prof" | "tutor" | "student"
        }

    Jede PROF im Kurs darf alle Rollen vergeben.
    """
    body = await request.json()
    role_in_course_str = body.get("role_in_course", "").upper()
    role_in_course = CourseRole(role_in_course_str)

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user_id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(404, tr("Membership not found."))

    membership.role_in_course = role_in_course
    session.add(membership)
    session.commit()
    mcp_token_service.sync_user_access(session, user_id)  # Rollen-Downgrade → MCP-Write runter
    session.refresh(membership)

    return {
        "message": tr("Role changed."),
        "membership": {
            "user_id": membership.user_id,
            "username": membership.user.username if membership.user else "unknown",
            "role_in_course": membership.role_in_course.value,
        },
    }


@router.put("/courses/{course_id}/members/{user_id}/annotation")
async def update_member_annotation(
    course_id: int,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    Annotation (freier Text) eines Kursmitglieds setzen (PROF oder Admin).

    Request:
        {
            "annotation": "Übungsgruppe 2"   // leer/None löscht die Annotation
        }
    """
    body = await request.json()
    annotation = body.get("annotation")
    if isinstance(annotation, str):
        annotation = annotation.strip() or None
    else:
        annotation = None

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user_id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(404, tr("Membership not found."))

    membership.annotation = annotation
    session.add(membership)
    session.commit()

    return {
        "message": tr("Group updated."),
        "membership": {
            "user_id": membership.user_id,
            "username": membership.user.username if membership.user else "unknown",
            "annotation": membership.annotation,
        },
    }


@router.put("/courses/{course_id}/name")
async def update_course_name(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    Kurstitel, Beschreibung, Kurzbeschreibung und Teaser-Medium setzen
    (PROF oder Admin).

    Request:
        {
            "name": "Neuer Kurstitel",
            "description": "Neue Beschreibung",
            "short_info": "WS 2025/26",
            "teaser_media_id": 42,   # null = Teaser entfernen
        }
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    body = await request.json()
    user = auth_result[0]
    course_service.update_course_settings(
        session, user, course, {k: body[k] for k in course_service.COURSE_SETTING_FIELDS if k in body}
    )

    return {
        "message": tr("Course \"{name}\" updated.", name=course.name),
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
            "teaser_media_id": course.teaser_media_id,
            "language": course.language,
        },
    }


# ═══════════════════════════════════════════════════════════════
# KURS DUPLIZIEREN / LÖSCHEN
# ═══════════════════════════════════════════════════════════════

class CourseDuplicateRequest(BaseModel):
    name: str
    description: str | None = None  # None = Beschreibung des Originals übernehmen
    short_info: str = ""


@router.post("/courses/{course_id}/duplicate")
async def duplicate_course(
    course_id: int,
    data: CourseDuplicateRequest,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Kurs duplizieren — z. B. für das nächste Semester (PROF oder Admin).

    Kopiert die Kurs-Materialien (Skript, Slides, Aufgaben, Medien,
    Einstellungen) — aber keine Studierenden-Daten (Mitglieder, Einreichungen).
    """
    user, _, _ = auth_result
    if not can_create_courses(user):
        raise HTTPException(403, tr("Only lecturers (staff) and administrators may duplicate courses."))
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    result = course_service.duplicate_course_content(
        session, user, course, data.name,
        course.description if data.description is None else data.description, data.short_info
    )
    new_course = result["course"]
    return {
        "message": tr("Course \"{name}\" duplicated from \"{source}\".", name=data.name, source=course.name),
        "course": {
            "id": new_course.id,
            "name": new_course.name,
            "short_info": new_course.short_info,
            "task_count": result["task_count"],
            "section_count": result["section_count"],
            "material_count": result["material_count"],
            "media_count": result["media_count"],
        },
    }


class DeleteCourseRequest(BaseModel):
    confirm: str


@router.delete("/courses/{course_id}")
async def delete_course(
    course_id: int,
    data: DeleteCourseRequest,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Kurs in den Papierkorb legen (PROF oder Admin).

    Soft Delete: alle Inhalte bleiben erhalten und können (von Admins)
    wiederhergestellt werden. Bestätigung: exakt 'DELETE' eingeben.
    """
    if data.confirm.strip() != "DELETE":
        raise HTTPException(
            400, tr("Confirmation incomplete: type 'DELETE' to confirm.")
        )

    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    name = course_service.soft_delete_course(session, course)
    return {"message": tr("Course \"{name}\" moved to the trash.", name=name)}


# ═══════════════════════════════════════════════════════════════
# USER-SUCHE (damit PROF/Admin User finden kann, um sie hinzuzufügen)
# ═══════════════════════════════════════════════════════════════════

@router.get("/courses/{course_id}/search-users")
async def search_users_for_course(
    course_id: int,
    q: str = "",
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    User durchsuchen, die noch nicht im Kurs sind.

    Query-Parameter:
        q: Suchbegriff (wird gegen username, name und email gematcht)
    """
    # Aktive Mitglieder des Kurses sammeln
    members = session.exec(
        select(UserCourse).where(UserCourse.course_id == course_id)
    ).all()
    member_ids = {m.user_id for m in members}

    # Alle User durchsuchen
    all_users = session.exec(select(User)).all()

    if q:
        q_lower = q.lower()
        all_users = [
            u for u in all_users
            if q_lower in u.username.lower()
            or q_lower in u.name.lower()
            or q_lower in u.email.lower()
        ]

    # Nur User anzeigen, die noch nicht im Kurs sind
    results = [
        {
            "id": u.id,
            "username": u.username,
            "name": u.name,
            "email": u.email,
        }
        for u in all_users
        if u.id not in member_ids
    ]

    return {"users": results}


# ═══════════════════════════════════════════════════════════════════
# EINLADUNGSLINKS (CourseInvite)
# ═══════════════════════════════════════════════════════════════════

import secrets
from datetime import timedelta


@router.post("/courses/{course_id}/invites")
async def create_invite(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    Einladungslink für einen Kurs erstellen.

    Request:
        {
            "expires_days": 7,        // Gültigkeitsdauer in Tagen (default: 7)
            "max_uses": 10,          // Max. Nutzungen (optional, null = unbegrenzt)
            "role": "STUDENT"        // Beitritts-Rolle: STUDENT (default) / TUTOR / PROF
        }
    """
    user, _, _ = auth_result
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    body = await request.json()
    expires_days = body.get("expires_days", 7)
    max_uses = body.get("max_uses", None)
    try:
        role = CourseRole(body.get("role") or "STUDENT")
    except ValueError:
        raise HTTPException(400, tr("Invalid role."))

    token = secrets.token_urlsafe(20)
    expires_at = (
        datetime.now() + timedelta(days=expires_days)
        if expires_days > 0
        else None
    )

    invite = CourseInvite(
        course_id=course_id,
        token=token,
        expires_at=expires_at,
        max_uses=max_uses,
        role=role,
        created_by=user.id,
    )
    session.add(invite)
    session.commit()
    session.refresh(invite)

    return {
        "message": tr("Invite link created."),
        "invite": {
            "id": invite.id,
            "token": invite.token,
            "expires_at": utc_iso(invite.expires_at),
            "max_uses": invite.max_uses,
            "used_count": invite.used_count,
            "role": invite.role.value,
            "created_at": utc_iso(invite.created_at),
        },
    }


@router.get("/courses/{course_id}/invites")
async def list_invites(
    course_id: int,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Alle aktiven Einladungslinks eines Kurses auflisten."""
    invites = session.exec(
        select(CourseInvite)
        .where(CourseInvite.course_id == course_id)
    ).all()
    invites = list(reversed(invites))

    return [
        {
            "id": inv.id,
            "token": inv.token,
            "expires_at": utc_iso(inv.expires_at),
            "max_uses": inv.max_uses,
            "used_count": inv.used_count,
            "role": inv.role.value,
            "created_at": utc_iso(inv.created_at),
            "is_expired": inv.expires_at is not None and inv.expires_at < datetime.now(),
            "is_used_up": inv.max_uses is not None and inv.used_count >= inv.max_uses,
        }
        for inv in invites
    ]


@router.delete("/courses/{course_id}/invites/{invite_id}")
async def delete_invite(
    course_id: int,
    invite_id: int,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Einladungslink löschen."""
    invite = session.get(CourseInvite, invite_id)
    if not invite:
        raise HTTPException(404, tr("Invite link not found."))
    if invite.course_id != course_id:
        raise HTTPException(400, tr("Link does not belong to this course."))

    session.delete(invite)
    session.commit()
    return {"message": tr("Invite link deleted.")}

# ─── Kurs-Lebenszyklus: Freigabe, Beitritt, Austritt, Archivierung ──
# Logik: services/enrollment_service.py

def _parse_date(value, *, end_of_day: bool):
    """'YYYY-MM-DD' (oder ISO-Datetime) → datetime; leer/None → None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        raise HTTPException(400, tr("Invalid date."))
    if len(str(value)) == 10 and end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return dt


@router.put("/courses/{course_id}/enrollment")
async def update_enrollment(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Selbst-Beitritt konfigurieren (PROF/Admin).

    Request: {"enroll_open": bool, "enroll_until": "YYYY-MM-DD"|null, "max_participants": int|null}
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    body = await request.json()
    if "enroll_open" in body:
        course.enroll_open = bool(body["enroll_open"])
    if "enroll_until" in body:
        course.enroll_until = _parse_date(body["enroll_until"], end_of_day=True)
    if "max_participants" in body:
        mp = body["max_participants"]
        if mp in (None, ""):
            course.max_participants = None
        else:
            try:
                mp = int(mp)
            except (TypeError, ValueError):
                raise HTTPException(400, tr("Invalid number of participants."))
            if mp < 1:
                raise HTTPException(400, tr("The maximum number of participants must be at least 1."))
            course.max_participants = mp
    session.add(course)
    session.commit()
    return {"message": tr("Enrollment settings saved."), **_enrollment_info(session, course)}


@router.put("/courses/{course_id}/archive")
async def update_archive(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Archivierungsdatum setzen (PROF/Admin).

    Request: {"archived_at": "YYYY-MM-DD" | "now" | null}
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    body = await request.json()
    value = body.get("archived_at")
    course.archived_at = datetime.now() if value == "now" else _parse_date(value, end_of_day=False)
    session.add(course)
    session.commit()
    return {
        "message": tr("Archiving saved."),
        "archived_at": course.archived_at.isoformat() if course.archived_at else None,
        "is_archived": enrollment_service.is_archived(course),
    }


def _enrollment_info(session: Session, course: Course) -> dict:
    return {
        "enroll_open": course.enroll_open,
        "enroll_until": course.enroll_until.date().isoformat() if course.enroll_until else None,
        "max_participants": course.max_participants,
        "student_count": enrollment_service.student_count(session, course.id),
    }


@router.post("/courses/{course_id}/enroll")
async def enroll_self(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Selbst-Beitritt als STUDENT (freigegebener Kurs oder Ehemalige)."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    enrollment_service.enroll(session, user, course)
    return {"message": tr("You joined the course \"{name}\".", name=course.name)}


@router.delete("/courses/{course_id}/membership")
async def leave_course(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Eigener Austritt (nur STUDENT). Abgaben/Punkte bleiben gespeichert."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    enrollment_service.leave(session, user, course)
    return {"message": tr("You left the course \"{name}\".", name=course.name)}
