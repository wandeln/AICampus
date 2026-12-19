"""
Course member management for PROFs and admins.

A PROF can add members to their course, change roles
(incl. granting PROF) or remove them. A global administrator
has the same rights.

These endpoints are available under /api/courses/{course_id}/members.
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


# ─── Own dependency: PROF or global admin ──────────────────
# require_course_access(CourseRole.PROF) would let admins through,
# but requires that the user is also in the UserCourse table.
# An admin can theoretically manage any course, even without membership.

def require_prof_or_admin():
    """Checks: user is PROF in the course OR global admin. Returns (User, course_id, is_admin)."""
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

        #otherwise: must be PROF in the course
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
    Add users to a course (PROF or admin).

    Request:
        {
            "user_ids": [1, 2, 3],
            "role_in_course": "prof" | "tutor" | "student"
        }

    Every PROF in the course may assign all roles.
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

        # Check whether already a member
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
        mcp_token_service.sync_user_access(session, a["user_id"])  # Role downgrade → lower MCP write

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
    """List all members of a course (PROF or admin)."""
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
    """Remove member from course (PROF or admin)."""
    user, _, is_admin = auth_result
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user_id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(404, tr("Membership not found."))

    # Nobody can remove themselves
    if user_id == user.id:
        raise HTTPException(400, tr("You cannot remove yourself."))

    session.delete(membership)
    session.commit()
    mcp_token_service.sync_user_access(session, user_id)  # Remove MCP access to the course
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
    Change the role of a course member (PROF or admin).

    Request:
        {
            "role_in_course": "prof" | "tutor" | "student"
        }

    Every PROF in the course may assign all roles.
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
    mcp_token_service.sync_user_access(session, user_id)  # Role downgrade → lower MCP write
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
    Set annotation (free text) of a course member (PROF or admin).

    Request:
        {
            "annotation": "Exercise group 2"   // empty/None deletes the annotation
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
    Set course title, description, short description and teaser media
    (PROF or admin).

    Request:
        {
            "name": "New course title",
            "description": "New description",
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
# DUPLICATE / DELETE COURSE
# ═══════════════════════════════════════════════════════════════

class CourseDuplicateRequest(BaseModel):
    name: str
    description: str | None = None  # None = take over the description of the original
    short_info: str = ""


@router.post("/courses/{course_id}/duplicate")
async def duplicate_course(
    course_id: int,
    data: CourseDuplicateRequest,
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """Duplicate course — e.g. for the next semester (PROF or admin).

    Copies the course materials (script, slides, tasks, media,
    settings) — but no student data (members, submissions).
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
    """Move course to the trash (PROF or admin).

    Soft delete: all contents are retained and can be restored
    (by admins). Confirmation: enter exactly 'DELETE'.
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
# USER SEARCH (so PROF/admin can find users to add them)
# ═══════════════════════════════════════════════════════════════════

@router.get("/courses/{course_id}/search-users")
async def search_users_for_course(
    course_id: int,
    q: str = "",
    session: Session = Depends(get_session),
    auth_result: tuple = Depends(require_prof_or_admin()),
):
    """
    Search users who are not yet in the course.

    Query parameters:
        q: search term (matched against username, name and email)
    """
    # Collect active members of the course
    members = session.exec(
        select(UserCourse).where(UserCourse.course_id == course_id)
    ).all()
    member_ids = {m.user_id for m in members}

    # Search all users
    all_users = session.exec(select(User)).all()

    if q:
        q_lower = q.lower()
        all_users = [
            u for u in all_users
            if q_lower in u.username.lower()
            or q_lower in u.name.lower()
            or q_lower in u.email.lower()
        ]

    # Show only users who are not yet in the course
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
# INVITE LINKS (CourseInvite)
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
    Create an invite link for a course.

    Request:
        {
            "expires_days": 7,        // validity in days (default: 7)
            "max_uses": 10,          // max. uses (optional, null = unlimited)
            "role": "STUDENT"        // joining role: STUDENT (default) / TUTOR / PROF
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
    """List all active invite links of a course."""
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
    """Delete invite link."""
    invite = session.get(CourseInvite, invite_id)
    if not invite:
        raise HTTPException(404, tr("Invite link not found."))
    if invite.course_id != course_id:
        raise HTTPException(400, tr("Link does not belong to this course."))

    session.delete(invite)
    session.commit()
    return {"message": tr("Invite link deleted.")}

# ─── Course lifecycle: release, joining, leaving, archiving ──
# Logic: services/enrollment_service.py

def _parse_date(value, *, end_of_day: bool):
    """'YYYY-MM-DD' (or ISO datetime) → datetime; empty/None → None."""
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
    """Configure self-join (PROF/Admin).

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
    """Set archive date (PROF/Admin).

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
    """Self-join as STUDENT (released course or alumni)."""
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
    """Own leave (STUDENT only). Submissions/points remain stored."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    enrollment_service.leave(session, user, course)
    return {"message": tr("You left the course \"{name}\".", name=course.name)}
