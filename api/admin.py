"""
Admin endpoints: course management + user management + system settings.

Roles: administrator (global)
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from typing import Optional
from pydantic import BaseModel
from sqlmodel import Session, select

from config import COMPUTE_AGENT_KEY, COMPUTE_AGENT_URL, COMPUTE_AGENT_URL_EXPLICIT
from database.base import get_session
from database.soft_delete import SOFT_DELETE_BYPASS
from database.models import (
    Course,
    CourseCreate,
    CourseRole,
    CourseSettings,
    CourseSettingsUpdate,
    ForumChannel,
    GlobalSettings,
    GlobalSettingsUpdate,
    GlobalSettingsRead,
    GlobalUserRole,
    User,
    UserCourse,
)
from services import i18n
from services.i18n import tr
from services import course_service, mcp_token_service, user_service
from services.timeutil import utc_iso
from services.auth_service import hash_password, require_global_admin
from services.llm_service import get_llm_debug_entry, get_llm_debug_log
from services.llm_service import record_llm_debug_entry
from services.settings_resolver import get_effective_llm_config

router = APIRouter(prefix="/api/admin", tags=["Admin"])
logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════
# COURSES
# ═══════════════════════════════════════════════════════════════════

@router.get("/courses")
async def list_courses(
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin()),
):
    """List all courses."""
    courses = session.exec(select(Course)).all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "description": c.description,
            "short_info": c.short_info,
            "created_at": utc_iso(c.created_at),
            "member_count": len(c.course_members),
        }
        for c in courses
    ]


@router.post("/courses")
async def create_course(
    data: CourseCreate,
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin(allow_staff=True)),
):
    """Create a new course (ADMIN or STAFF; creator becomes PROF)."""
    course = Course(
        name=data.name,
        description=data.description,
        short_info=data.short_info,
        language=i18n.get_lang(),  # new course: creator's UI language (changeable in the course settings)
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(course)
    session.commit()
    session.refresh(course)
    
    # Automatically add creator as course member with PROF role
    membership = UserCourse(
        user_id=user.id,  # type: ignore[arg-type]
        course_id=course.id,  # type: ignore[arg-type]
        role_in_course=CourseRole.PROF,
    )
    session.add(membership)
    session.commit()

    # Create default forum channel
    session.add(
        ForumChannel(
            course_id=course.id,  # type: ignore[arg-type]
            name=tr("General", lang=course.language),
            created_by=user.id,  # type: ignore[arg-type]
        )
    )
    session.commit()

    return {
        "message": tr("Course '{name}' created.", name=course.name),
        "course": {
            "id": course.id,
            "name": course.name,
            "short_info": course.short_info,
        },
    }


class CourseDuplicateRequest(BaseModel):
    name: str
    description: str | None = None  # None = take over the description of the original
    short_info: str = ""


@router.post("/courses/{course_id}/duplicate")
async def duplicate_course(
    course_id: int,
    data: CourseDuplicateRequest,
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin()),
):
    """Duplicate course (content + media, without members/student data)."""
    source_course = session.get(Course, course_id)
    if not source_course:
        raise HTTPException(404, tr("Course not found."))

    result = course_service.duplicate_course_content(
        session, user, source_course, data.name,
        source_course.description if data.description is None else data.description, data.short_info
    )
    new_course = result["course"]
    return {
        "message": tr("Course '{name}' duplicated from '{source}'.", name=data.name, source=source_course.name),
        "course": {
            "id": new_course.id,
            "name": new_course.name,
            "short_info": new_course.short_info,
            "task_count": result["task_count"],
            "section_count": result["section_count"],
            "material_count": result["material_count"],
        },
    }


@router.delete("/courses/{course_id}")
async def delete_course(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin()),
):
    """Move course to the trash (reversible, no cascade).

    Restore: admin console (♻️) or via `POST .../restore`.
    Permanent deletion only via CLI purge (scripts/purge_trash.py).
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    course_name = course_service.soft_delete_course(session, course)
    return {"message": tr("Course '{name}' moved to the trash.", name=course_name)}


@router.post("/courses/{course_id}/restore")
async def restore_course(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin()),
):
    """Restore a soft-deleted course (content was retained)."""
    course = session.get(
        Course, course_id, execution_options=SOFT_DELETE_BYPASS
    )
    if not course:
        raise HTTPException(404, tr("Course not found."))
    if course.deleted_at is None:
        return {"message": tr("Course '{name}' is not deleted.", name=course.name)}
    course_service.restore_course(session, course)
    return {"message": tr("Course '{name}' restored.", name=course.name)}


# ═══════════════════════════════════════════════════════════════════
# USER MANAGEMENT
# ═══════════════════════════════════════════════════════════════════

@router.get("/users")
async def list_users(
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin()),
):
    """List all users."""
    users = session.exec(select(User)).all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "name": u.name,
            "email": u.email,
            "role": u.role.value,
        }
        for u in users
    ]


@router.post("/users")
async def create_user(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(require_global_admin()),
):
    """Create a new user (admin only). Always GlobalUserRole.USER."""
    body = await request.json()
    
    username = body.get("username", "").strip()
    email = body.get("email", "").strip()
    name = body.get("name", "").strip()
    password = body.get("password", "")
    
    if not all([username, email, name]):
        raise HTTPException(400, tr("Username, email and name required."))
    
    # Existence check
    from services.username_service import username_error, username_taken
    if err := username_error(username):
        raise HTTPException(400, err)
    if username_taken(session, username):
        raise HTTPException(400, tr("Username '{name}' already exists.", name=username))
    
    pw_hash = hash_password(password) if password else None
    
    new_user = User(
        username=username,
        email=email,
        name=name,
        role=GlobalUserRole.USER,
        password_hash=pw_hash,
    )
    
    session.add(new_user)
    session.commit()
    session.refresh(new_user)
    
    return {
        "message": tr("User '{name}' created.", name=username),
        "user": {
            "id": new_user.id,
            "username": new_user.username,
            "name": new_user.name,
            "role": new_user.role.value,
        },
    }


@router.put("/users/{user_id}")
async def update_user(
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Update user data (name, email, password, global role)."""
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(404, tr("User not found."))
    
    body = await request.json()
    
    if "name" in body:
        user.name = body["name"]
    if "email" in body:
        user.email = body["email"]
    if "role" in body:
        # Allow change of the global role (USER / STAFF / ADMIN)
        try:
            user.role = GlobalUserRole(str(body["role"]).upper())
        except ValueError:
            raise HTTPException(400, tr("Invalid role (allowed: USER, STAFF, ADMIN)."))
    if "password" in body and body["password"]:
        user.password_hash = hash_password(body["password"])
    
    session.add(user)
    session.commit()
    mcp_token_service.sync_user_access(session, user.id)  # Admin revoked → lower MCP write
    session.refresh(user)
    
    return {
        "message": tr("User '{name}' updated.", name=user.username),
        "user": {
            "id": user.id,
            "username": user.username,
            "name": user.name,
            "email": user.email,
            "role": user.role.value,
        },
    }


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Move user to the trash: anonymized + personal data hard
    deleted (Art. 17). Own courses and created course content remain with the
    institute. Restore: admin console (♻️) — username/name/
    email must then be re-entered via the edit dialog.
    """
    if user_id == current_user.id:
        raise HTTPException(400, tr("You cannot delete yourself."))

    user = session.get(User, user_id)
    if not user:
        raise HTTPException(404, tr("User not found."))

    username = user_service.soft_delete_user(session, user)
    return {"message": tr("User '{name}' deleted (anonymized, personal data removed).", name=username)}


@router.post("/users/{user_id}/restore")
async def restore_user(
    user_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Restore a soft-deleted user (anchor row stays anonymized;
    re-enter username/name/email via the edit dialog)."""
    user = session.get(User, user_id, execution_options=SOFT_DELETE_BYPASS)
    if not user:
        raise HTTPException(404, tr("User not found."))
    if user.deleted_at is None:
        return {"message": tr("User '{name}' is not deleted.", name=user.username)}
    user_service.restore_user(session, user)
    return {"message": tr("User (ID {id}) restored — please enter username/name/email in the edit dialog.", id=user.id)}


# ═══════════════════════════════════════════════════════════════════
# COURSE MEMBERS (admin)
# ═══════════════════════════════════════════════════════════════════

@router.post("/courses/{course_id}/members")
async def add_members_to_course(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """
    Add users to a course (admin only).
    
    Request:
        {
            "user_ids": [1, 2, 3],
            "role_in_course": "prof" | "tutor" | "student"
        }
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    
    body = await request.json()
    user_ids = body.get("user_ids", [])
    role_in_course = CourseRole(body.get("role_in_course", "STUDENT").upper())
    
    added = []
    for uid in user_ids:
        user = session.get(User, uid)
        if not user:
            continue
        
        # Check whether already a member
        existing = session.exec(
            select(UserCourse)
            .where(UserCourse.user_id == uid)
            .where(UserCourse.course_id == course_id)
        ).first()
        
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
        
        added.append({"user_id": uid, "username": user.username})
    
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
    current_user: User = Depends(require_global_admin()),
):
    """List all members of a course."""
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
        }
        for m in members
    ]


@router.delete("/courses/{course_id}/members/{user_id}")
async def remove_member_from_course(
    course_id: int,
    user_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Remove member from course."""
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user_id)
        .where(UserCourse.course_id == course_id)
    ).first()
    
    if not membership:
        raise HTTPException(404, tr("Membership not found."))
    
    session.delete(membership)
    session.commit()
    mcp_token_service.sync_user_access(session, user_id)  # Remove MCP access to the course
    return {"message": tr("Member removed.")}


# ═══════════════════════════════════════════════════════════════════
# SYSTEM SETTINGS (global — admin dashboard)
# ═══════════════════════════════════════════════════════════════════

def _ensure_global_settings(session: Session) -> GlobalSettings:
    """Makes sure exactly one GlobalSettings row exists."""
    gs = session.exec(select(GlobalSettings)).first()
    if not gs:
        gs = GlobalSettings(id=1)
        session.add(gs)
        session.commit()
        session.refresh(gs)
    return gs


@router.get("/settings")
async def get_global_settings(
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Load global system settings (LLM config, LDAP, prompts)."""
    gs = _ensure_global_settings(session)
    return {
        "id": gs.id,
        "llm_api_url": gs.llm_api_url,
        "llm_model": gs.llm_model,
        "grading_prompt": gs.grading_prompt,
        # Public endpoint (non-sensitive tasks); API key is not returned
        "llm_api_url_public": gs.llm_api_url_public,
        "llm_model_public": gs.llm_model_public,
        # Image endpoint (create/edit images); API key is not returned
        "llm_image_api_url": gs.llm_image_api_url,
        "llm_image_model": gs.llm_image_model,
        "use_ldap": gs.use_ldap,
        "ldap_server": gs.ldap_server,
        "ldap_base_dn": gs.ldap_base_dn,
        "ldap_bind_dn": gs.ldap_bind_dn,
        "ldap_user_search": gs.ldap_user_search,
        # OIDC (secret is not returned, only whether it is set)
        "use_oidc": bool(gs.use_oidc),
        "oidc_discovery_url": gs.oidc_discovery_url,
        "oidc_client_id": gs.oidc_client_id,
        "oidc_secret_set": bool(gs.oidc_client_secret),
        "oidc_scopes": gs.oidc_scopes,
        "oidc_allowed_affiliations": gs.oidc_allowed_affiliations,
        "oidc_button_label": gs.oidc_button_label,
        # Compute/Workspace
        "compute_enabled": bool(gs.compute_enabled),
        "compute_agents": gs.compute_agents or "",
        "workspace_gpu_enabled": bool(gs.workspace_gpu_enabled),
        # .env/Compose declares a local agent → admin UI shows it
        # as a "local" row (relevant when the stored list is empty)
        "compute_env_default": (
            {"name": "local", "url": COMPUTE_AGENT_URL, "key": COMPUTE_AGENT_KEY}
            if COMPUTE_AGENT_URL_EXPLICIT else None
        ),
    }


@router.put("/settings")
async def update_global_settings(
    data: GlobalSettingsUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Update global system settings."""
    gs = _ensure_global_settings(session)

    # Only update non-None and non-empty values
    update_data = data.model_dump(exclude_none=True)
    # Exclude empty string for ldap_bindpw (keep existing password)
    update_data = {k: v for k, v in update_data.items()
                   if not (k in ("ldap_bind_pw", "oidc_client_secret") and v == "")}
    for key, value in update_data.items():
        setattr(gs, key, value)

    session.add(gs)
    session.commit()
    session.refresh(gs)

    return {
        "message": tr("Global settings updated."),
        "settings": {
            "id": gs.id,
            "use_ldap": gs.use_ldap,
            "llm_model": gs.llm_model,
            "llm_api_url_public": gs.llm_api_url_public,
            "llm_model_public": gs.llm_model_public,
            "llm_image_api_url": gs.llm_image_api_url,
            "llm_image_model": gs.llm_image_model,
            "ldap_server": gs.ldap_server,
            "ldap_base_dn": gs.ldap_base_dn,
            "ldap_bind_dn": gs.ldap_bind_dn,
        },
    }


# ═══════════════════════════════════════════════════════════════════
# COMPUTE (workspace tasks: feature flag, agent registry, status)
# ═══════════════════════════════════════════════════════════════════

class ComputeTestRequest(BaseModel):
    url: str
    key: Optional[str] = ""


@router.get("/compute/status")
async def compute_status(
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Entire compute status: feature flag, GPU, agents + health.

    The health cache (30 s) is deliberately used — for the explicit
    "Test connection" button there is POST /compute/test.
    """
    from services.workspace_service import workspace_service
    return workspace_service.status(session)


@router.get("/compute/sessions")
async def compute_sessions(
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Running workspace sessions per engine (course/task/student/image)."""
    from services.workspace_service import workspace_service
    return {"agents": workspace_service.engine_sessions(session)}


@router.post("/compute/test")
async def compute_test(
    data: ComputeTestRequest,
    current_user: User = Depends(require_global_admin()),
):
    """Test a single agent endpoint (no cache, fresh health query).

    Serves the admin console: both for the entered (not yet
    saved) registry values and for saved entries.
    """
    from services.compute_client import ComputeAgentError, ComputeClient

    url = (data.url or "").strip().rstrip("/")
    if not url.startswith("http://") and not url.startswith("https://"):
        return {"ok": False, "error": tr("URL must start with http://.")}
    client = ComputeClient(url=url, key=data.key or None)
    try:
        info = client.health(timeout=8.0)
        return {
            "ok": bool(info.get("docker")),
            "docker": bool(info.get("docker")),
            "gpu": bool(info.get("gpu")),
            "gpus": info.get("gpus") or [],
            "gpu_info": info.get("gpu_info") or "",
            "workspaces": info.get("workspaces"),
            "error": None if info.get("docker") else tr("Docker daemon not reachable"),
        }
    except ComputeAgentError as e:
        return {"ok": False, "docker": False, "gpu": False,
                "workspaces": None, "error": e.message}


# ═══════════════════════════════════════════════════════════════════
# COURSE SETTINGS (LLM, LDAP, prompts)
# ═══════════════════════════════════════════════════════════════════

@router.get("/courses/{course_id}/settings")
async def get_course_settings(
    course_id: int,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Load course settings with effective values (global + override)."""
    from services.settings_resolver import get_effective_llm_config, get_effective_ldap_config

    # Read only the course-specific override (for editability)
    cs = session.exec(
        select(CourseSettings).where(CourseSettings.course_id == course_id)
    ).first()

    # Compute effective values (with global + env fallback)
    llm_cfg = get_effective_llm_config(session, course_id)
    ldap_cfg = get_effective_ldap_config(session, course_id)

    return {
        # Course override (locally stored values)
        "course_settings": {
            "id": cs.id if cs else None,
            "course_id": cs.course_id if cs else course_id,
            "llm_api_url": cs.llm_api_url if cs else None,
            "llm_model": cs.llm_model if cs else None,
            "grading_prompt": cs.grading_prompt if cs else None,
            "use_ldap": cs.use_ldap if cs else False,
            "ldap_server": cs.ldap_server if cs else None,
            "ldap_base_dn": cs.ldap_base_dn if cs else None,
            "ldap_bind_dn": cs.ldap_bind_dn if cs else None,
            "ldap_user_search": cs.ldap_user_search if cs else None,
        },
        # Effective values (what is actually used)
        "effective": {
            "llm_api_url": llm_cfg["api_url"],
            "llm_model": llm_cfg["model"],
            "grading_prompt": llm_cfg["grading_prompt"],
            "use_ldap": ldap_cfg["use_ldap"],
            "ldap_server": ldap_cfg["ldap_server"],
            "ldap_base_dn": ldap_cfg["ldap_base_dn"],
            "ldap_bind_dn": ldap_cfg["ldap_bind_dn"],
            "ldap_user_search": ldap_cfg["ldap_user_search"],
            "llm_source": llm_cfg["source"],
        },
    }


@router.put("/courses/{course_id}/settings")
async def update_course_settings(
    course_id: int,
    data: CourseSettingsUpdate,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Update course settings."""
    settings = session.exec(
        select(CourseSettings).where(CourseSettings.course_id == course_id)
    ).first()
    
    if not settings:
        settings = CourseSettings(course_id=course_id)
    
    # Only update non-None and non-empty values
    update_data = data.model_dump(exclude_none=True)
    # Exclude empty string for ldap_bind_pw (keep existing password)
    update_data = {k: v for k, v in update_data.items() if not (k == "ldap_bind_pw" and v == "")}
    for key, value in update_data.items():
        setattr(settings, key, value)
    
    session.add(settings)
    session.commit()
    session.refresh(settings)
    
    return {
        "message": tr("Settings updated."), "settings": {
            "id": settings.id,
            "use_ldap": settings.use_ldap,
            "llm_model": settings.llm_model,
            "ldap_server": settings.ldap_server,
            "ldap_base_dn": settings.ldap_base_dn,
            "ldap_bind_dn": settings.ldap_bind_dn,
        }
    }


class LlmTestRequest(BaseModel):
    api_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


@router.post("/llm/test")
async def test_llm(
    data: LlmTestRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """
    Tests the LLM connection.
    Uses the entered URL/model or, if empty, the global configuration.
    Sends a simple test request and returns latency.
    """
    from time import monotonic
    from openai import AsyncOpenAI, APIConnectionError, APITimeoutError, AuthenticationError, BadRequestError

    # Resolve: request body > global_settings > config.py default
    cfg = get_effective_llm_config(session)
    api_url = data.api_url or cfg["api_url"]
    api_key = data.api_key or cfg["api_key"]
    model = data.model or cfg["model"]

    if not api_url or not model:
        return {"success": False, "error": tr("API URL and model are required.")}

    client = AsyncOpenAI(
        base_url=api_url,
        api_key=api_key,
        timeout=60,
    )

    test_prompt = "Reply only with: OK"
    test_error = None
    start = monotonic()
    try:
        # Thinking models (e.g. Qwen3) first spend many tokens on
        # internal thinking — 10 were not enough and returned content=None.
        # For the pure connection test we do not think at all:
        # chat_template_kwargs=enable_thinking:false -> answer in <1s instead of ~2s.
        test_messages = [{"role": "user", "content": test_prompt}]
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=test_messages,
                max_tokens=2048,
                temperature=0,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            )
        except BadRequestError:
            # Provider without vLLM support rejects chat_template_kwargs
            # (e.g. OpenAI) — retry without the thinking optimization.
            response = await client.chat.completions.create(
                model=model,
                messages=test_messages,
                max_tokens=2048,
                temperature=0,
            )
        latency_ms = int((monotonic() - start) * 1000)

        msg = response.choices[0].message if response.choices else None
        content = (msg.content or tr("(no answer)")).strip() if msg else tr("(no answer)")
        record_llm_debug_entry(
            label="ADMIN_LLM_TEST", model=model, url=api_url, is_public=False,
            system_prompt="", prompt=test_prompt,
            response=content, success=True, latency_ms=latency_ms, attempts=1,
        )
        return {
            "success": True,
            "latency_ms": latency_ms,
            "model": model,
            "response": content,
            "source": "global" if not data.api_url else "input",
        }
    except APIConnectionError as e:
        test_error = tr("No connection: {error}", error=e)
    except APITimeoutError:
        test_error = tr("Timeout (>{n}s).", n=60)
    except AuthenticationError as e:
        test_error = tr("Authentication failed: {error}", error=e)
    except Exception as e:
        test_error = tr("Error: {error}", error=e)
    finally:
        await client.close()

    if test_error is not None:
        record_llm_debug_entry(
            label="ADMIN_LLM_TEST", model=model, url=api_url, is_public=False,
            system_prompt="", prompt=test_prompt,
            response="", success=False, error=test_error, attempts=1,
        )
        return {"success": False, "error": test_error}


@router.post("/llm/test-image")
async def test_llm_image(
    data: LlmTestRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """
    Tests the image endpoint (create/edit images).
    Uses the entered URL/model or otherwise the global
    image configuration. Performs a real small generation (512×512)
    and returns latency.
    """
    from time import monotonic
    from openai import AsyncOpenAI, APIConnectionError, APITimeoutError, AuthenticationError, BadRequestError

    # Resolve: request body > global_settings > config.py default
    cfg = get_effective_llm_config(session)
    api_url = data.api_url or cfg["api_url_image"]
    api_key = data.api_key or cfg["api_key_image"]
    model = data.model or cfg["model_image"]

    if not api_url or not model:
        return {"success": False, "error": tr("API URL and model are required.")}

    client = AsyncOpenAI(
        base_url=api_url,
        api_key=api_key,
        timeout=120,
    )

    test_prompt = "a single red cube on a white background, minimal 3d render"
    test_error = None
    start = monotonic()
    try:
        response = await client.images.generate(
            model=model,
            prompt=test_prompt,
            n=1,
            size="512x512",
        )
        latency_ms = int((monotonic() - start) * 1000)
        items = getattr(response, "data", None) or []
        item = items[0] if items else None
        has_image = bool(item) and bool(
            getattr(item, "b64_json", None) or getattr(item, "url", None)
        )
        record_llm_debug_entry(
            label="ADMIN_LLM_TEST_IMAGE", model=model, url=api_url, is_public=False,
            system_prompt="", prompt=test_prompt,
            response="Bild erzeugt (512x512)" if has_image else "(keine Bilddaten)",
            success=has_image, latency_ms=latency_ms, attempts=1,
        )
        if not has_image:
            return {"success": False, "error": tr("Received a response without image data.")}
        return {
            "success": True,
            "latency_ms": latency_ms,
            "model": model,
            "size": "512x512",
            "source": "global" if not data.api_url else "input",
        }
    except APIConnectionError as e:
        test_error = tr("No connection: {error}", error=e)
    except APITimeoutError:
        test_error = tr("Timeout (>{n}s).", n=120)
    except AuthenticationError as e:
        test_error = tr("Authentication failed: {error}", error=e)
    except BadRequestError as e:
        test_error = tr("Request rejected (possibly wrong model/endpoint): {error}", error=e)
    except Exception as e:
        test_error = tr("Error: {error}", error=e)
    finally:
        await client.close()

    if test_error is not None:
        record_llm_debug_entry(
            label="ADMIN_LLM_TEST_IMAGE", model=model, url=api_url, is_public=False,
            system_prompt="", prompt=test_prompt,
            response="", success=False, error=test_error, attempts=1,
        )
        return {"success": False, "error": test_error}


@router.get("/llm-debug-log")
async def llm_debug_log(
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    user_id: Optional[int] = Query(None),
    current_user: User = Depends(require_global_admin()),
):
    """LLM debug log (paginated, newest first) — list view ONLY metadata.

    Full texts (system prompt/prompt/response/thinking) are only delivered by
    GET /llm-debug-log/{entry_id} (lazy loading in the UI).
    Retention: last 7 days, hard limits on entries and size.
    """
    return get_llm_debug_log(offset=offset, limit=limit, user_id=user_id)


@router.get("/llm-debug-log/{entry_id}")
async def llm_debug_entry_detail(
    entry_id: int,
    current_user: User = Depends(require_global_admin()),
):
    """Complete LLM debug log entry (with full texts) — lazy loading on expand."""
    entry = get_llm_debug_entry(entry_id)
    if entry is None:
        raise HTTPException(404, tr("Entry not found (possibly older than 7 days or purged)."))
    return entry


class OidcTestRequest(BaseModel):
    discovery_url: Optional[str] = None


@router.post("/oidc/test")
async def test_oidc(
    data: OidcTestRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """Checks the discovery URL (provider metadata retrievable + complete)."""
    from services import oidc_service
    url = (data.discovery_url or "").strip() or oidc_service.get_config(session).get("discovery_url", "")
    if not url:
        return {"success": False, "error": tr("Discovery URL is missing.")}
    try:
        meta = await oidc_service.discover(url, force=True)
    except Exception as e:
        return {"success": False, "error": str(e)}
    return {
        "success": True,
        "detail": f"Issuer: {meta['issuer']}",
        "scopes": meta.get("scopes_supported") or [],
        "claims": meta.get("claims_supported") or [],
    }


class LdapTestRequest(BaseModel):
    ldap_server: Optional[str] = None
    ldap_base_dn: Optional[str] = None
    ldap_bind_dn: Optional[str] = None
    ldap_bind_pw: Optional[str] = None


@router.post("/ldap/test")
async def test_ldap(
    data: LdapTestRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_global_admin()),
):
    """
    Tests the LDAP connection with the entered settings.
    Uses global_settings as fallback if fields were not entered.
    Binds the service account and performs a test search.
    """
    from ldap3 import Server, Connection, SUBTREE, ALL
    from services.settings_resolver import get_effective_ldap_config

    # Resolve: request body > global_settings > config.py default
    ldap_cfg = get_effective_ldap_config(session)
    server = data.ldap_server or ldap_cfg["ldap_server"] or ""
    base_dn = data.ldap_base_dn or ldap_cfg["ldap_base_dn"] or ""
    bind_dn = data.ldap_bind_dn or ldap_cfg["ldap_bind_dn"] or ""
    bind_pw = data.ldap_bind_pw or ldap_cfg["ldap_bind_pw"] or ""

    if not server or not base_dn:
        return {"success": False, "error": tr("Server and base DN are required.")}

    try:
        ldap_server_obj = Server(server, get_info=ALL)
        if bind_dn and bind_pw:
            conn = Connection(ldap_server_obj, user=bind_dn, password=bind_pw, auto_bind=True)
        else:
            conn = Connection(ldap_server_obj, auto_bind=True)
    except Exception as e:
        return {"success": False, "error": tr("Bind failed: {error}", error=e)}

    try:
        # Test search: find only the first entry
        conn.search(base_dn, "(objectClass=*)", search_scope=SUBTREE, size_limit=1)
        entries = conn.entries
        count = len(entries)
        detail = tr("Bind successful. {n} entry(s) found in {base_dn}.", n=count, base_dn=base_dn)
        if entries and count > 0:
            detail += " " + tr("First: {dn}", dn=entries[0].entry_dn)
    except Exception as e:
        detail = tr("Search failed: {error}", error=e)
    finally:
        conn.unbind()

    return {"success": True, "detail": detail}