"""
AICampus MCP server (Streamable HTTP, stateless) — read + write tools.

Mounted under /mcp (main.py). Auth: bearer token per request —
either a PAT (`aic_…`, see services/mcp_token_service.py) or OAuth
(authorization code flow, see api/mcp_oauth.py); on every tool call
token, course allowlist, course membership and role are checked live.

Design: flat, without "entered course" state — all course tools take
`course_id` as a parameter (see docs/LLM-plans/mcp-integration.md).

Privacy (deliberate tool whitelist, no generic read tools):
- Role STUDENT: only `is_visible=True` content; tasks without
  sample solution and without MC correctness flags (mc_service.student_view)
- Write tools (create_chapter / create_slide_deck / create_task /
  reorder_content / edit_content / edit_applet / create_applet / edit_image / edit_task / version tools /
  create_event / edit_event / delete_event / import_gallery_item (+ staff/admin);
  edit_course prof only):
  only tutor/prof +
  write access for the course (McpTokenCourse/McpOAuthGrantCourse.access,
  Settings → MCP or consent — applies to admins too). Versioning:
  new element → initial version "Created"; every MCP edit → version
  "MCP Edit" (new state) — the previous state is kept in the version
  before it (undo: list_versions + restore_version)
- Never reachable: submissions, feedback, points, members, forum,
  hint dialogs, internal LLM summaries, settings
"""

import asyncio
import base64
import contextvars
import functools
import io
import ipaddress
import json
import logging
import re
import socket
import zipfile
from datetime import UTC, datetime, timedelta, timezone
from typing import Optional, Union
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.types import Image
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import TextContent, ToolAnnotations
from sqlmodel import Session, col, func, select

from api.mcp_oauth import AICampusAuthProvider
from config import CAMPUS_TIMEZONE, PUBLIC_DOMAIN, UPLOAD_MAX_FILE_BYTES
from database.base import engine
from database.models import (
    ContentVersion,
    CourseEvent,
    Course,
    CourseMaterial,
    CourseMedia,
    CourseReference,
    CourseRole,
    GlobalUserRole,
    MaterialType,
    McpClientContext,
    McpOAuthGrantCourse,
    McpToken,
    McpTokenCourse,
    ScriptSection,
    Task,
    TaskType,
    User,
    UserCourse,
)
from prompts.applet_prompt import APPLET_MEDIAPIPE_DOC, APPLET_TASK_MODE_DOC
from prompts.markdown_manual import (
    SCRIPT_CONTENT_EDITS_SPEC,
    SCRIPT_MARKDOWN_MANUAL,
    SLIDES_CONTENT_EDITS_SPEC,
    SLIDES_MARKDOWN_MANUAL,
)
from services import ai_token, ai_workspace, analytics, username_service
from services import calendar_service
from services import bibtex as bib
from services import mcp_oauth_service
from services import mcp_token_service
from services import notifications as notify
from services import course_service, gallery_service, image_service, media_service, upload_service, version_service
from services import applet_task_service
from services.auth_service import can_create_courses, set_current_user_id
from services.compute_client import ComputeAgentError
from services import i18n
from services.i18n import tr
from services.content_edits import ContentEditError, _resolve_span, apply_content_edits
from services.mc_service import McValidationError, mc_total_points, parse_mc_data, student_view, tutor_view
from services.media_service import sync_media_usages
from services.settings_resolver import get_effective_llm_config
from services.slides_service import SlideError, apply_slide_edits, parse_slides
from services.timeutil import deadline_from_local, deadline_iso, find_zone
from services.workspace_presets import validate_workspace_generation
from services.workspace_service import (
    MAX_FILE_BYTES as WS_MAX_FILE_BYTES,
    apply_workspace_changes,
    effective_file_access,
    environment_context,
    file_disk_path,
    resync_tasks_using_spec,
    task_build_status,
    task_workspace_dir,
    workspace_service,
)
from prompts.workspace_task_prompt import workspace_manual_text

logger = logging.getLogger(__name__)

_MCP_NOOP_VERSION_NOTE = "No new version created: content unchanged."


# ─── Versioning ──────────────────────────────────────────────────
def _mcp_version_note(
    session: Session, user: User, entity_type: str, entity_id: int, label: Optional[str] = None
) -> dict:
    """Create a version from the current state after an MCP edit —
    name: optional version_label, otherwise "MCP Edit". But only if
    something actually changed. → result fields {"version_id", "note"}
    (version_id None = nothing changed; the AI chat offers "undo" with it)."""
    name = (label or "").strip()[:200] or "MCP Edit"
    v = version_service.snapshot_current(
        session, user, entity_type, entity_id, name=name, skip_if_same_as_latest=True)
    if not v:
        return {"version_id": None, "note": _MCP_NOOP_VERSION_NOTE}
    return {"version_id": v["id"], "note": (
        f"Created automatically: version \"{name}\" (new state). Previous state = "
        "the version before it (undo: list_versions + restore_version)."
    )}


def _secure_old_state(session: Session, user: User, entity_type: str, entity_id: int) -> None:
    """Before an MCP edit: save the current state as a version if none matches
    it (old elements, changes without a version) — otherwise "undo" would go too far back."""
    version_service.snapshot_current(session, user, entity_type, entity_id, skip_if_same_as_latest=True)


ROLE_LABELS = {
    CourseRole.PROF: "Professor",
    CourseRole.TUTOR: "Tutor",
    CourseRole.STUDENT: "Student",
}


class McpToolError(ToolError):
    """Tool error with a message for the LLM client (instead of a generic 500).

    Subclass of ToolError so the message reaches the model
    (other exceptions only reach the client as "Error executing tool …").
    """


# ─── Auth / helpers ───────────────────────────────────────────────

def _bearer_token(ctx: Context) -> Optional[str]:
    """Bearer header → raw token (PAT `aic_…` OR OAuth `aio_…`)."""
    headers = ctx.headers or {}
    value = headers.get("authorization") or headers.get("Authorization")
    if not value:
        return None
    parts = value.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def _auth(
    ctx: Context,
    session: Session,
    course_id: Optional[int],
    write: bool = False,
    tool_name: Optional[str] = None,
):
    """Check token + (if course_id) allowlist + membership + role.

    Returns (user, token, role). With course_id=None (list_courses) the
    role does not matter (STUDENT) and is not checked. Global admin counts as
    PROF (like require_course_access) — the token allowlist still applies.

    Token types: PAT (`aic_…`) and OAuth (consent flow). Per-course access
    ('read'/'write') comes from McpTokenCourse or McpOAuthGrantCourse
    (Settings → MCP); write additionally requires the tutor/prof role.
    """
    raw = _bearer_token(ctx)
    if not raw:
        raise McpToolError(
            "Not authenticated. Expected a header "
            f"'Authorization: Bearer aic_…' (create a token at {_MCP_SETTINGS_URL})."
        )
    if raw.startswith("aic_"):
        token = mcp_token_service.verify_token(session, raw)
        if not token:
            raise McpToolError("Token is invalid, unknown or expired.")
    elif raw.startswith(ai_token.PREFIX):  # AICampus AI chat (internal)
        token = ai_token.verify_token(session, raw, ctx.headers or {})
        if not token:
            raise McpToolError("Token is invalid, unknown or expired.")
    else:
        token = mcp_oauth_service.lookup_access(session, raw)
        if not token:
            raise McpToolError("Token is invalid, unknown or expired.")
    user = session.get(User, token.user_id)
    if not user:
        raise McpToolError("The token owner no longer exists.")
    set_current_user_id(user.id)
    logger.info("[MCP] tool=%s user=%s course=%s write=%s",
                tool_name or "?", user.username, course_id, write)
    _MCP_CALL.set({
        "user_id": user.id,
        "course_id": course_id,
        "tool_name": tool_name or "unknown",
        "is_write": write,
        "ai": isinstance(token, ai_token.AiToken),
        "client": (
            token.name
            if isinstance(token, (McpToken, ai_token.AiToken))
            else mcp_oauth_service.client_name(session, token.client_id)
        ),
    })
    if course_id is None:
        return user, token, CourseRole.STUDENT
    return user, token, _course_role(session, user, token, course_id, write)


def _course_role(session: Session, user: User, token, course_id: int, write: bool = False) -> CourseRole:
    """Token allowlist + membership → role in the course, otherwise McpToolError."""
    access = _token_access(session, token)
    if session.get(Course, course_id) is None:
        raise McpToolError(
            f"Course {course_id} does not exist (any more). Use list_courses to "
            "see your available courses."
        )

    ai_chat = isinstance(token, ai_token.AiToken)  # access follows the role, no MCP settings
    if course_id not in access:
        if ai_chat:
            raise McpToolError("The user is not a member of this course.")
        raise McpToolError(
            f"Course {course_id} is not enabled for this AI client. "
            "TELL THE USER (with this link): enable the course for this AI agent at "
            f"{_MCP_SETTINGS_URL} (Settings → MCP), then retry."
        )

    if write and access[course_id] != "write":
        if ai_chat:
            raise McpToolError("The user has no permission to edit this course: this requires "
                               "the role tutor or professor in the course.")
        raise McpToolError(
            "This tool requires write access — not granted to this AI client in "
            "this course. TELL THE USER (with this link): grant write access for "
            f"this AI agent at {_MCP_SETTINGS_URL} (Settings → MCP; requires the "
            "tutor/prof role in the course), then retry."
        )

    if user.role == GlobalUserRole.ADMIN:
        return CourseRole.PROF

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership:
        raise McpToolError("You are no longer a member of this course.")
    role = membership.role_in_course
    if write and role not in (CourseRole.PROF, CourseRole.TUTOR):
        raise McpToolError(
            "This tool requires the role tutor or professor "
            "(students only have read access)."
        )
    return role


def _token_access(session: Session, token) -> dict[int, str]:
    """{course_id: 'read'|'write'} of the token (PAT or OAuth)."""
    if isinstance(token, McpToken):
        return {tc.course_id: tc.access for tc in token.courses}
    if isinstance(token, ai_token.AiToken):
        return ai_token.course_access(session, token.user_id)
    return mcp_oauth_service.grant_access(session, token.user_id, token.client_id)


def _is_tutor(role: CourseRole) -> bool:
    return role in (CourseRole.PROF, CourseRole.TUTOR)


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


def _snippet(text: str, query: str, width: int = 200) -> str:
    """~400 characters around the first match (for search results)."""
    text = text or ""
    idx = text.lower().find(query.lower())
    if idx < 0:
        return text[: width * 2]
    start = max(0, idx - width)
    end = min(len(text), idx + len(query) + width)
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")


def _resolve(session: Session, model, course_id: int, ref: Union[int, str], label: str):
    """ref = ID (int) or exact title (case-insensitive)."""
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        obj = session.get(model, int(ref))
        if not obj or obj.course_id != course_id:
            raise McpToolError(f"{label} with ID {ref} not found in this course.")
        return obj
    rows = session.exec(
        select(model)
        .where(model.course_id == course_id)
        .where(func.lower(model.title) == ref.strip().lower())
    ).all()
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise McpToolError(
            f"{label} '{ref}' not found. Use course_overview for the list of IDs."
        )
    names = "; ".join(f"{r.title} (ID {r.id})" for r in rows)
    raise McpToolError(f"Title '{ref}' is ambiguous: {names}. Please call by ID.")


def _resolve_media(session: Session, course_id: int, ref: Union[int, str], label: str) -> CourseMedia:
    """Like _resolve, but additionally accepts the media URL from the
    Markdown (/media/55/<hash>.png, also absolute) or the file name."""
    if isinstance(ref, str) and not ref.strip().isdigit():
        name = ref.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if "." in name:
            m = session.exec(
                select(CourseMedia)
                .where(CourseMedia.course_id == course_id)
                .where(col(CourseMedia.file_path).endswith("/" + name))
            ).first()
            if m:
                return m
    try:
        return _resolve(session, CourseMedia, course_id, ref, label)
    except McpToolError as e:
        raise McpToolError(
            f"{e} Search media: list_media(course_id, query=…) — "
            "do not guess IDs; ref may also be the media URL (/media/…/<file>)."
        ) from None


def _ref_match(text: str, query: str) -> bool:
    return query.lower() in (text or "").lower()


# ─── Server + tools ───────────────────────────────────────────────

# Base URL for deep links in the tool answers (see instructions below)
_MCP_BASE = f"https://{PUBLIC_DOMAIN}" if PUBLIC_DOMAIN else "https://aicampus.example.com"
# Course enablement / write permissions for tokens & OAuth clients
_MCP_SETTINGS_URL = f"{_MCP_BASE}/settings#mcp"
_NO_COURSE_CREATION = ("The user has no permission to create courses, neither here nor on the website. "
                       "If they want a new course, tell them to contact an admin or staff member of AICampus "
                       "(German: Admin oder Mitarbeiter (Staff)).")

# Server instructions: sent via initialize to clients that display them
# (Claude Desktop & co.); for clients without instructions support (ChatGPT)
# the aicampus_mcp_instructions tool returns the same text.
_MCP_INSTRUCTIONS = (
        "AICampus course content: lecture scripts, slides (slide decks), "
        "exercise tasks, reference library, images and interactive applets. All "
        "course tools need a course_id: call list_courses() first "
        "to find your courses and your role. Then orient yourself "
        "with course_overview(course_id) or search_course(course_id, query) "
        "and read details with read_script_section / read_material / read_task "
        "/ read_applet / list_references / search_references / list_media "
        "(images + applets with a"
        " ready-made Markdown reference for embedding in script/slides; "
        "view image content: read_image).\n"
        "After every user input / prompt, FIRST call get_user_focus() to capture the user's current "
        "focus (open page, current chapter/slide, text selection). "
        "This is especially important when the user refers to something they are currently looking at (\"this\", \"this "
        "paragraph\", \"this slide\", \"shorten this\"), or when you are unsure "
        "what their instruction refers to — do not guess or search.\n"
        "The visible flag in course_overview ONLY concerns visibility "
        "for students: visible=false means 'not yet released to students'. "
        "As tutor/prof you can see and "
        "edit ALL content, regardless of the flag.\n"
        "As tutor/prof with the write switch you can create and "
        "edit content: create_chapter, create_slide_deck (new content is by"
        " default NOT visible to students — is_visible=True to "
        "release it), edit_content (targeted edits OR complete "
        "content replacement, plus title/summary/visibility), reorder_content "
        "(reorder chapters/decks/tasks/references), edit_applet (incl. "
        "format change html↔svg, title/description), create_applet "
        "(HTML/SVG applets) and create_image "
        "(images and videos (mp4/WebM) via data URL or public URL; "
        "SVG files are not rasterized but stored as an SVG applet, "
        "video files as a video medium; with `prompt` the image model of AICampus "
        "generates a picture), edit_image (existing images: change with a `prompt`, "
        "replace the file, title/description). The `prompt` of these two tools is the "
        "easy way to change a picture (remove the background, other colors/style, "
        "add/remove objects); pictures from your own image tools are welcome via `source`. "
        "Content Gallery (staff/admin only, applets/images/videos shared by teachers "
        "across courses): search_gallery / read_gallery_item, copy into a course "
        "with import_gallery_item (write) — before building an "
        "applet yourself, it is worth checking the gallery. "
        "As prof: edit_course changes the course title, short info, description "
        "(Markdown, also targeted via description_edits), teaser and course language "
        "(individual fields possible). "
        "Exercise tasks: "
        "create_task (type 'text', 'mc', 'upload', 'extern', 'applet' or 'workspace') and "
        "edit_task (existing tasks, incl. MC question replacement); workspace tasks "
        "(coding in a Docker container per student): rules via workspace_manual(), "
        "environments via list_workspace_environments, files via read_workspace_file, "
        "new/changed Docker environments via save_image_spec (prof/admin); "
        "upload tasks: set the template/sample solution file "
        "with set_upload_task_file (text, data: URL or URL) and read it "
        "with read_upload_task_file (tutor/prof). "
        "Course calendar: list_events (all; without course_id the events of all "
        "courses at once), create_event / edit_event / "
        "delete_event (tutor/prof; weekly series via repeat_until, "
        "group filter, colors). "
        "Reference library: create_reference / edit_reference (single) and "
        "import_bibtex (several at once from BibTeX) — citable with "
        "@cite:shannon1948 (key of the reference, WITHOUT brackets; list: list_references). "
        "All content (incl. task description/template/sample solution) in "
        "AICampus Markdown (markdown_manual); sample solutions ALWAYS with "
        "grading criteria (max. max_points points, only ones evident from the "
        "task description). Add cross-references where useful: "
        "@sec:/@eq:/@fig:/@code:/@box:/@tab:/@cite: as normal running text "
        "(ONLY labels that actually exist — read the content first, NEVER "
        "in backticks) as well as tasks from script/slides via @task:243 "
        "(task ID WITHOUT brackets; IDs: course_overview; on its OWN line — "
        "MC tasks interactive via @task_mc:243, applet tasks via @task_applet:243). "
        "People: @username (name, click → DM) or @profile:username (profile tile, own line); "
        "find people with a public profile (e.g. who offers a thesis): search_users / read_profile. "
        "Before EVERY edit, a version of the old state is "
        "created automatically — history: "
        "list_versions, undo: restore_version. Before you create"
        " or change content, call markdown_manual(kind) to learn the "
        "AICampus Markdown syntax (KaTeX, figures/labels, "
        "cross-references, slide directives, applets).\n"
        f"Access: if a course is missing in list_courses or a tool reports missing "
        f"course/write access, tell the user and give them the link {_MCP_SETTINGS_URL} "
        f"(Settings → MCP) to enable the course / write access for this AI agent. "
        f"If the course does not exist yet, admins/staff can create it with "
        f"create_course — ONLY after asking the user (avoid duplicates); all other "
        f"users have to contact an admin or staff member.\n"
        f"Links: When the user asks for a link to a course element, "
        f"construct the URL directly from the IDs returned by the tools "
        f"(base URL {_MCP_BASE}): "
        f"course /courses/{{course_id}}; exercise task /courses/{{course_id}}/tasks/{{task_id}}; "
        f"slide deck (view) /courses/{{course_id}}/slides/{{deck_id}}, "
        f"(presentation) /courses/{{course_id}}/slides/{{deck_id}}/present "
        f"(PDF variant: append ?print-pdf; single slide: append /present#/H/V, "
        f"H = 0-based slide number, V = fragment number within the slide (0 if none)); "
        f"script chapter /courses/{{course_id}}/script/{{section_id}}. "
        f"For individual elements in the script: append a fragment link to the base URL "
        f"/courses/{{course_id}}/script — "
        f"#chapter-{{section_id}} (chapter), #eq:{{label}} (equation), #fig:{{label}} "
        f"(figure), #code:{{label}}, #box:{{label}}, #tab:{{label}}, #sec:{{label}} "
        f"(section heading); the chapter expands automatically. You can see the labels "
        f"as markers like {{#eq:label}} in the content returned by read_script_section() "
        f"— only use labels that actually exist, "
        f"do not invent any. The links work "
        f"only for logged-in AICampus users with course membership — always take course_id "
        f"from list_courses()/course_overview(), do not guess."
)

server = MCPServer("AICampus", instructions=_MCP_INSTRUCTIONS)


# ─── Usage tracking (analytics dashboard) ──────────────────────────
# _MCP_CALL is set by _auth; the mcp_tool wrapper (replaces
# @server.tool()) logs the result of every call in mcp_events
# (see services/analytics.py: record_mcp_event / mcp_usage / mcp_recent).

_MCP_CALL: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "mcp_call", default=None
)


def _record_call(ok: bool, error: Optional[str] = None) -> None:
    info = _MCP_CALL.get()
    if not info:
        return  # e.g. auth errors without an identifiable user
    try:
        analytics.record_mcp_event(
            user_id=info["user_id"],
            course_id=info["course_id"],
            tool_name=info["tool_name"],
            client=info["client"],
            is_write=info["is_write"],
            ok=ok,
            error=error[:500] if error else None,
        )
    except Exception:
        logger.exception("[MCP] usage tracking failed")


_READ_PREFIXES = ("list_", "read_", "search_", "get_")
_READ_TOOLS = {"aicampus_mcp_instructions", "course_overview", "markdown_manual",
               "workspace_manual"}


def _tool_annotations(name: str) -> ToolAnnotations:
    """Hints for clients (e.g. Claude: ask vs. "Always allow").
    Without them, per MCP spec every tool counts as destructive. Edits are
    not destructive, since a version is created automatically beforehand."""
    if name in _READ_TOOLS or name.startswith(_READ_PREFIXES):
        return ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    return ToolAnnotations(readOnlyHint=False, destructiveHint=name.startswith("delete_"),
                           openWorldHint=False)


def mcp_tool(fn):
    """@server.tool() + usage logging (see _record_call) + annotations."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            result = await fn(*args, **kwargs)
        except Exception as e:
            # McpToolError = expected message; otherwise prepend the type (crash)
            msg = str(e) if isinstance(e, McpToolError) else f"{type(e).__name__}: {e}"
            _record_call(False, msg)
            raise
        _record_call(True)
        return result

    return server.tool(annotations=_tool_annotations(fn.__name__))(wrapper)
@mcp_tool
async def aicampus_mcp_instructions(ctx: Context) -> str:
    """AICampus MCP instructions — READ FIRST (once per session).

    Please read these instructions first if you don't already have access
    to the AICampus MCP server instructions (some clients, e.g. ChatGPT,
    do not pass them to the model). They contain important usage
    information for all AICampus tools: the expected workflow, how to
    navigate courses, and how to create links/URLs to course elements
    (tasks, slide decks, script chapters). Call it before using the
    other tools."""
    with Session(engine) as session:
        _auth(ctx, session, None, tool_name="aicampus_mcp_instructions")
    return _MCP_INSTRUCTIONS


@mcp_tool
async def list_courses(ctx: Context) -> str:
    """All courses enabled for this token (ID, name, short description, your role).

    Call this first to get the course_id for all other tools."""
    with Session(engine) as session:
        user, token, _ = _auth(ctx, session, None, tool_name="list_courses")
        access = _token_access(session, token)
        courses = []
        for cid in sorted(access):
            course = session.get(Course, cid)
            if not course:
                continue
            if user.role == GlobalUserRole.ADMIN:
                role = CourseRole.PROF
            else:
                m = session.exec(
                    select(UserCourse)
                    .where(UserCourse.user_id == user.id)
                    .where(UserCourse.course_id == course.id)
                ).first()
                if not m:
                    continue
                role = m.role_in_course
            courses.append({
                "course_id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "language": course.language,
                "role": ROLE_LABELS[role],
                "can_write": access[cid] == "write" and _is_tutor(role),
            })
        create = ("If the course does not exist at all: you can create it with "
                  "create_course — only after asking the user."
                  if can_create_courses(user) else _NO_COURSE_CREATION)
        return _json({
            "courses": courses,
            "can_use_gallery": gallery_service.can_use_gallery(session, user),
            "hint": (
                "These are all courses of the user. Editing (can_write) requires the "
                f"tutor/prof role in the course. {create}"
            ) if isinstance(token, ai_token.AiToken) else (
                "Use the course_id from this list for all other tools. If the "
                "course the user wants is missing, or write access is needed but "
                "can_write=false: TELL THE USER (with this link) to enable the course / "
                f"write access for this AI agent at {_MCP_SETTINGS_URL} (Settings → MCP; "
                "write access additionally requires the tutor/prof role in the course). "
                f"{create}"
            ),
        })


# ─── User focus (which page/selection does the user currently have open?) ──

_FOCUS_STALE_SECONDS = 600  # > 10 min → "no current page"


def _parse_focus_url(url: str):
    """/courses/{id}/… → (course_id, page, entity_type, entity_id) —
    page + entity come from the URL reported by the frontend."""
    m = re.fullmatch(r"/courses/(\d+)(?:/(.*))?", url or "")
    if not m:
        return None
    course_id = int(m.group(1))
    parts = [p for p in (m.group(2) or "").split("/") if p]
    if not parts:
        return course_id, "course", None, None
    if parts[0] == "script":
        return course_id, "script", None, None
    if parts[0] == "info":
        return course_id, "info", None, None
    if parts[0] == "slides":
        if len(parts) >= 2 and parts[1].isdigit():
            deck = int(parts[1])
            if len(parts) >= 3 and parts[2] == "present":
                return course_id, "slides_present", "slide_deck", deck
            return course_id, "slides", "slide_deck", deck
        return course_id, "slides", None, None
    if parts[0] == "tasks":
        if len(parts) >= 2 and parts[1].isdigit():
            return course_id, "task", "task", int(parts[1])
        return course_id, "tasks", None, None
    if parts[0] == "applets":
        if len(parts) >= 2 and parts[1].isdigit():
            return course_id, "applet", "applet", int(parts[1])
        return course_id, "applets", None, None
    return course_id, "other", None, None


def _focus_entity_title(session: Session, entity_type: Optional[str], entity_id: Optional[int]) -> Optional[str]:
    if not entity_id:
        return None
    model = {"slide_deck": CourseMaterial, "task": Task, "applet": CourseMedia}.get(entity_type or "")
    if not model:
        return None
    obj = session.get(model, entity_id)
    return getattr(obj, "title", None)


def _focus_hint(page: str, entity_id: Optional[int], section: Optional[dict], can_write: bool) -> str:
    if not can_write:
        return ("This token only has read access here — to edit, please ask "
                "the user for a client/token with write permission.")
    if page == "script" and section:
        return (f"Current chapter: \"{section['title']}\" (ID {section['id']}). "
                f"Edit: edit_content (type='script_section', ref={section['id']}, "
                "edits=[{\"op\": \"replace_span\", …}] for the selected passage, "
                "content for a rewrite) — selection/selection_context "
                "identifies the exact passage.")
    if page in ("slides", "slides_present") and entity_id:
        return (f"Edit: edit_content (type='slide_deck', ref={entity_id}, …) — "
                "slides are separated by '---'; selection or slide identify "
                "the passage.")
    if page == "info":
        return ("Info page (course description): read the current description via course_overview, "
                "change it with edit_course (professor only): description_edits="
                "[{\"op\": \"replace_span\", …}] for the selected passage, description "
                "for a rewrite — selection/selection_context identifies the "
                "passage (rendered text).")
    if page == "task" and entity_id:
        return f"Edit: edit_task (ref={entity_id})."
    if page == "applet" and entity_id:
        return f"View source: read_applet; edit: edit_applet (ref={entity_id})."
    return "Details: course_overview / read_… tools; editing: the write tools."



@mcp_tool
async def create_course(name: str, ctx: Context, short_info: str = "", description: str = "",
                        language: Optional[str] = None,
                        allow_duplicate_name: bool = False) -> str:
    """Creates a NEW, empty course (global admins and staff only). You become
    PROF of the course, and this AI client automatically gets WRITE access to
    it (no extra step in the settings).

    ONLY after explicit confirmation by the user: if a course is missing in
    list_courses, first ASK the user whether it should be created (it may just
    not be enabled for this AI client — then give them the settings link from
    list_courses instead). Call it ONCE; never retry blindly (duplicates).
    A course with the same name that you are already a member of is rejected
    unless allow_duplicate_name=true (also only after asking the user).

    - name: course title; short_info: max. 50 characters (e.g. "WS 2026/27")
    - description: course description (AICampus Markdown, markdown_manual)
    - language: course language code (e.g. "de", "en"; default: user language)"""
    with Session(engine) as session:
        user, token, _ = _auth(ctx, session, None, write=True, tool_name="create_course")
        if not can_create_courses(user):
            raise McpToolError(_NO_COURSE_CREATION)
        name = (name or "").strip()
        if not name:
            raise McpToolError("name must not be empty.")
        if len(short_info or "") > 50:
            raise McpToolError("short_info: max. 50 characters.")
        lang = None
        if language:
            lang = i18n.normalize(language)
            if not lang:
                raise McpToolError(f"Unsupported language: {language!r}.")
        if not allow_duplicate_name:
            dup = session.exec(
                select(Course).join(UserCourse, UserCourse.course_id == Course.id)
                .where(UserCourse.user_id == user.id)
                .where(func.lower(Course.name) == name.lower())).first()
            if dup:
                raise McpToolError(
                    f"You already have a course named {dup.name!r} (course_id {dup.id}). "
                    "Ask the user whether to use it (it may need to be enabled for this "
                    f"AI client at {_MCP_SETTINGS_URL}) or to really create a second one "
                    "(then allow_duplicate_name=true).")
        course = course_service.create_course(
            session, user, name, description=description or "",
            short_info=short_info or "", language=lang)
        # this AI client gets write access to the new course
        if isinstance(token, McpToken):
            session.add(McpTokenCourse(token_id=token.id, course_id=course.id, access="write"))
        elif not isinstance(token, ai_token.AiToken):  # AI chat: access follows the role
            session.add(McpOAuthGrantCourse(user_id=user.id, client_id=token.client_id,
                                            course_id=course.id, access="write"))
        session.commit()
        return _json({
            "course_id": course.id, "name": course.name, "short_info": course.short_info,
            "language": course.language, "role": ROLE_LABELS[CourseRole.PROF],
            "can_write": True,
            "url": f"{_MCP_BASE}/courses/{course.id}",
            "note": "Course created (empty; you are PROF). This AI client has write "
                    "access to it — use course_id for all other tools.",
        })

def focus_info(session: Session, user: User, token, row: McpClientContext) -> dict:
    """UI state (page, chapter/slide, selection) → description for the LLM.
    Also used by the AI chat, which sends the state with every message."""
    parsed = _parse_focus_url(row.url)
    if not parsed:
        return {"focus": None,
                "note": f"The user is on a page from which the course cannot be derived ({row.url}). "
                        "Please ask the user which course they mean."}
    course_id, page, entity_type, entity_id = parsed
    course = session.get(Course, course_id)
    course_name = course.name if course else f"Course {course_id}"
    # Access check: same path as all other course tools.
    try:
        role = _course_role(session, user, token, course_id)
    except McpToolError as e:
        reason = str(e)
        note = (f"The user currently has open: {course_name} – page \"{page}\" — but "
                f"this token has no access there. Reason: {reason}")
        return {
            "focus": page,
            "course_id": course_id,
            "course": course_name,
            "access": "denied",
            "note": note,
        }
    can_write = _token_access(session, token).get(course_id) == "write" and _is_tutor(role)
    result = {
        "focus": page,
        "course_id": course_id,
        "course": course_name,
        "role": ROLE_LABELS[role],
        "can_write": can_write,
    }
    if entity_type:
        result["entity"] = {
            "type": entity_type,
            "id": entity_id,
            "title": _focus_entity_title(session, entity_type, entity_id),
        }
    section = None
    if page == "script" and row.section_id:
        s = session.get(ScriptSection, row.section_id)
        if s and s.course_id == course_id:
            section = {"id": s.id, "title": s.title}
            result["section"] = section
    if page in ("slides", "slides_present") and (row.slide_index is not None or row.slide_text):
        slide: dict = {}
        if row.slide_index is not None:
            slide["index"] = row.slide_index
        if row.slide_count:
            slide["count"] = row.slide_count
        if row.slide_text:
            slide["text"] = row.slide_text
        result["slide"] = slide
    if row.selection:
        result["selection"] = row.selection
        if row.selection_context:
            result["selection_context"] = row.selection_context
            if row.selection_offset is not None:
                result["selection_offset"] = row.selection_offset
    result["hint"] = _focus_hint(page, entity_id, section, can_write)
    return result


@mcp_tool
async def get_user_focus(ctx: Context) -> str:
    """What is the user currently looking at in AICampus?

    If you are not sure what the user's instruction refers to —
    especially when they refer to what they are currently
    seeing/opening/have just done ("this here", "this paragraph", "this slide",
    "please shorten this", "please elaborate this a bit", "the part with X") —
    always call this tool FIRST instead of guessing or searching: it
    returns the open page (info/script/slides/task/applet), the current
    chapter (script) or the current slide (slides incl. presentation mode)
    and — if the user has selected text — the selection incl.
    surrounding context. Then edit: edit_content / edit_applet / edit_task
    (ref comes from this return value)."""
    with Session(engine) as session:
        user, token, _ = _auth(ctx, session, None, tool_name="get_user_focus")
        row = session.get(McpClientContext, user.id)
        if not row:
            return _json({"focus": None,
                          "note": "The user currently has no AICampus page open (or has not reported one yet). "
                                  "Please ask the user to open the page and select text if needed."})
        age = (datetime.now() - row.updated_at).total_seconds()
        if age > _FOCUS_STALE_SECONDS:
            return _json({"focus": None,
                          "note": f"No current state (last reported {int(age // 60)} min ago — "
                                  "browser possibly closed). Please ask the user to open the page "
                                  "and select text if needed."})
        result = focus_info(session, user, token, row)
        (_MCP_CALL.get() or {})["course_id"] = result.get("course_id")  # usage statistics
        return _json({**result, "updated_seconds_ago": int(age)})


# ─── Profiles (own + public ones) ───────────────────────────────────────────

def _may_read_profile(u: User, me: User) -> bool:
    return u.profile_public or u.id == me.id


def _profile_dict(u: User, me: User, text: str) -> dict:
    return {"username": u.username, "name": u.name, "url": f"{_MCP_BASE}/u/{quote(u.username)}",
            **({"is_current_user": True, "is_public": u.profile_public} if u.id == me.id else {}),
            "profile": text}


@mcp_tool
async def read_profile(ctx: Context, username: str = "") -> str:
    """Name and profile description (Markdown) of a user with a public profile;
    without username: the current user's own profile."""
    with Session(engine) as session:
        me, _token, _ = _auth(ctx, session, None, tool_name="read_profile")
        u = username_service.find_user_by_username(session, username.strip().lstrip("@")) if username.strip() else me
        if not u or not _may_read_profile(u, me):
            raise McpToolError("User not found or profile not public (search_users finds usernames).")
        return _json(_profile_dict(u, me, u.profile or ""))


@mcp_tool
async def edit_profile(ctx: Context, edits: Optional[list[dict]] = None,
                       profile: Optional[str] = None) -> str:
    """Edits the current user's OWN profile description (Markdown with LaTeX). If the
    profile is public (is_public in read_profile), everyone on the internet can read it — only
    call this when the user asked for it. Read it first with read_profile. Every change is
    versioned. Only the user can make the profile public or private (Settings → Profile).

    Specify exactly ONE of:
    - edits: targeted edits (preferred for existing text) — "heading" = existing
      heading, verbatim; failed edits are reported as warnings, the others are applied:
        {"op": "replace_section", "heading": "## Theses", "content": "…"}
        {"op": "insert_after", "heading": "## Theses", "content": "…"}
        {"op": "delete_section", "heading": "## Old"}
        {"op": "replace_span", "old": "…", "new": "…"}   ("old" must occur uniquely)
    - profile: COMPLETE new text (replacement; "" = clear)"""
    if bool(edits) == (profile is not None):
        raise McpToolError("Specify exactly one of 'edits' (targeted) or 'profile' (complete replacement).")
    with Session(engine) as session:
        me, _token, _ = _auth(ctx, session, None, write=True, tool_name="edit_profile")
        warnings = None
        if edits:
            try:
                profile, _applied, warnings = apply_content_edits(
                    (me.profile or "").replace("\r\n", "\n"), edits)
            except ContentEditError as e:
                raise McpToolError(str(e))
        text = profile.strip()
        if len(text) > 50_000:
            raise McpToolError("The profile is too long (max. 50000 characters).")
        _secure_old_state(session, me, "profile", me.id)
        me.profile = text or None
        session.add(me)
        session.commit()
        version_id = _mcp_version_note(session, me, "profile", me.id)["version_id"]
        return _json({"title": me.name, "url": f"{_MCP_BASE}/u/{quote(me.username)}",
                      "version_id": version_id,
                      "note": 'The user can undo this in the chat or via "Versions" in their profile settings.'
                              if version_id else _MCP_NOOP_VERSION_NOTE,
                      "warnings": warnings, "profile": text})


@mcp_tool
async def search_users(ctx: Context, query: str = "") -> str:
    """Find people with a public profile by name, username or the content of their profile
    (research interests, offered theses, hobbies, groups …), e.g. to suggest contacts.

    query: a few distinctive keywords, not a sentence; users matching more
    keywords come first (parts of words match too). Profiles are written in
    different languages: include synonyms and translations, e.g. "computer
    graphics grafik thesis bachelorarbeit". Without query: all users who wrote a
    profile. Judge yourself from the text whether a person really fits."""
    with Session(engine) as session:
        me, _token, _ = _auth(ctx, session, None, tool_name="search_users")
        words = {w for w in re.split(r"[\s,;]+", query.lower()) if len(w) > 1}
        found = []
        for u in session.exec(select(User).order_by(User.name)).all():
            if not _may_read_profile(u, me):
                continue
            text = f"{u.name} {u.username} {u.profile or ''}".lower()
            hits = [w for w in words if w in text]
            if hits or (not query.strip() and u.profile):
                found.append((len(hits), u, hits))
        found.sort(key=lambda f: -f[0])  # stable: then by name
        users = []
        for _n, u, hits in found[:20]:
            text = u.profile or ""
            if len(text) > 1500:
                in_text = [w for w in hits if w in text.lower()]
                text = "\n…\n".join(_snippet(text, w, 300) for w in in_text[:3]) or text[:1000] + "…"
            users.append(_profile_dict(u, me, text))
        return _json({"total": len(found), "users": users,
                      "hint": "Long profiles are shortened: read_profile(username) returns the full text. "
                              "Only people who made their profile public can be found."})


@mcp_tool
async def course_overview(course_id: int, ctx: Context) -> str:
    """Course overview without content: basic course data (title, short info, description,
    teaser), script chapters, slide decks, tasks, number of references.

    For students only released content; for tutor/prof ALL entries
    plus visible flag (visible=false = not yet released to students
    — still readable and editable for you as tutor/prof)."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="course_overview")
        course = session.get(Course, course_id)
        if not course:
            raise McpToolError(f"Course {course_id} not found (see list_courses).")
        tutor = _is_tutor(role)

        sections = session.exec(
            select(ScriptSection)
            .where(ScriptSection.course_id == course_id)
            .order_by(ScriptSection.display_order.asc())  # type: ignore[attr-defined]
        ).all()
        section_list = []
        for i, s in enumerate(sections, start=1):
            if not tutor and not s.is_visible:
                continue
            entry = {"id": s.id, "title": s.title}
            if tutor:
                entry["visible"] = s.is_visible
            section_list.append(entry)

        materials = session.exec(
            select(CourseMaterial)
            .where(CourseMaterial.course_id == course_id)
            .order_by(CourseMaterial.display_order.asc())  # type: ignore[attr-defined]
        ).all()
        deck_list = []
        for m in materials:
            if not tutor and not m.is_visible:
                continue
            entry = {
                "id": m.id,
                "title": m.title,
                "type": "slides" if m.material_type == MaterialType.SLIDES else "script (legacy)",
            }
            if tutor:
                entry["visible"] = m.is_visible
            deck_list.append(entry)

        tasks = session.exec(
            select(Task)
            .where(Task.course_id == course_id)
            .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
        ).all()
        task_list = []
        for t in tasks:
            if not tutor and not t.is_visible:
                continue
            entry = {"id": t.id, "title": t.title, "type": t.task_type.value}
            if tutor:
                entry["visible"] = t.is_visible
            task_list.append(entry)

        ref_count = session.exec(
            select(func.count(CourseReference.id)).where(
                CourseReference.course_id == course_id
            )
        ).one()

        teaser = session.get(CourseMedia, course.teaser_media_id) if course.teaser_media_id else None
        out = {
            "course": {
                "course_id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "language": course.language,
                "description": course.description,  # Markdown (info tab)
                "teaser_media_id": teaser.id if teaser and not teaser.deleted_at else None,
            },
            "script_sections": section_list,
            "slide_decks_and_scripts": deck_list,
            "tasks": task_list,
            "reference_count": ref_count,
            "hint": (
                "Details: read_script_section / read_material / read_task; "
                "full-text search: search_course; references: list_references / "
                "search_references; media (images/videos/applets) for "
                "embedding: list_media."
            ),
        }
        if tutor:
            out["hint"] += (
                " visible=false only means: not yet released to students;"
                " you can read/edit the content normally."
                " Tasks: read_task (incl. sample solution); create/edit:"
                " create_task (type 'text'/'mc') / edit_task."
            )
            if role == CourseRole.PROF:
                out["hint"] += " Basic course data (title/short info/description/teaser): edit_course."
            out["applets"] = [
                {"id": m.id, "title": m.title}
                for m in session.exec(
                    select(CourseMedia)
                    .where(CourseMedia.course_id == course_id)
                    .where(CourseMedia.media_type == "applet")
                    .order_by(CourseMedia.created_at.asc())  # type: ignore[arg-type]
                ).all()
            ]
        return _json(out)


@mcp_tool
async def search_course(ctx: Context, course_id: int, query: str, limit: int = 10) -> str:
    """Full-text search (keyword) across script chapters, slides/scripts, task descriptions
    and references. Returns location + snippet around the match for each hit.

    For students only released content; sample solutions are NOT searched."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="search_course")
        if not (query or "").strip():
            raise McpToolError("Empty search query.")
        course = session.get(Course, course_id)
        if not course:
            raise McpToolError(f"Course {course_id} not found (see list_courses).")
        tutor = _is_tutor(role)
        lim = max(1, min(int(limit), 25))

        hits = []

        sections = session.exec(
            select(ScriptSection).where(ScriptSection.course_id == course_id)
        ).all()
        for s in sorted(sections, key=lambda x: x.display_order):
            if not tutor and not s.is_visible:
                continue
            text = f"{s.title}\n{s.content}"
            if _ref_match(text, query):
                hits.append({
                    "location": "script_section",
                    "id": s.id,
                    "title": s.title,
                    "snippet": _snippet(text, query),
                    "read_with": "read_script_section",
                })

        materials = session.exec(
            select(CourseMaterial).where(CourseMaterial.course_id == course_id)
        ).all()
        for m in sorted(materials, key=lambda x: x.display_order):
            if not tutor and not m.is_visible:
                continue
            text = f"{m.title}\n{m.content}"
            if _ref_match(text, query):
                hits.append({
                    "location": "material",
                    "id": m.id,
                    "title": m.title,
                    "type": "slides" if m.material_type == MaterialType.SLIDES else "script (legacy)",
                    "snippet": _snippet(text, query),
                    "read_with": "read_material",
                })

        tasks = session.exec(select(Task).where(Task.course_id == course_id)).all()
        for t in sorted(tasks, key=lambda x: x.display_order):
            if not tutor and not t.is_visible:
                continue
            text = f"{t.title}\n{t.description}"
            if _ref_match(text, query):
                hits.append({
                    "location": "task",
                    "id": t.id,
                    "title": t.title,
                    "type": t.task_type.value,
                    "snippet": _snippet(text, query),
                    "read_with": "read_task",
                })

        refs = session.exec(
            select(CourseReference).where(CourseReference.course_id == course_id)
        ).all()
        for r in sorted(refs, key=lambda x: x.display_order):
            authors = ", ".join(r.authors or [])
            text = f"{r.key} {authors} {r.title} {r.venue} {r.description}"
            if _ref_match(text, query):
                hits.append({
                    "location": "reference",
                    "key": r.key,
                    "title": r.title,
                    "snippet": _snippet(r.description or r.title, query),
                    "read_with": "search_references",
                })

        total = len(hits)
        return _json({
            "course": course.name,
            "query": query,
            "total_hits": total,
            "hits": hits[:lim],
            "hint": "Increase limit or refine the search term if needed." if total > lim else None,
        })


@mcp_tool
async def read_script_section(course_id: int, ref: Union[int, str], ctx: Context) -> str:
    """Complete script chapter (Markdown). ref = chapter ID or exact title."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="read_script_section")
        section = _resolve(session, ScriptSection, course_id, ref, "Script chapter")
        if not _is_tutor(role) and not section.is_visible:
            raise McpToolError("Chapter not found or not yet released.")
        return _json({
            "id": section.id,
            "course_id": course_id,
            "title": section.title,
            "content": section.content,
        })


@mcp_tool
async def read_material(course_id: int, ref: Union[int, str], ctx: Context) -> str:
    """Slide deck or (legacy) script as Markdown. ref = ID or exact title.

    Slides are separated by `---`."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="read_material")
        material = _resolve(session, CourseMaterial, course_id, ref, "Material")
        if not _is_tutor(role) and not material.is_visible:
            raise McpToolError("Material not found or not yet released.")
        return _json({
            "id": material.id,
            "course_id": course_id,
            "title": material.title,
            "type": "slides" if material.material_type == MaterialType.SLIDES else "script (legacy)",
            "content": material.content,
        })


@mcp_tool
async def read_task(course_id: int, ref: Union[int, str], ctx: Context) -> str:
    """Exercise task incl. task description. ref = task ID or exact title.

    For students only released tasks WITHOUT sample solution and without
    MC correctness markers; complete for tutor/prof."""
    with Session(engine) as session:
        user, _token, role = _auth(ctx, session, course_id, tool_name="read_task")
        task = _resolve(session, Task, course_id, ref, "Task")
        tutor = _is_tutor(role)
        if not tutor and not task.is_visible:
            raise McpToolError("Task not found or not yet released.")
        out = {
            "id": task.id,
            "course_id": course_id,
            "title": task.title,
            "type": task.task_type.value,
            "max_points": task.max_points,
            "deadline": deadline_iso(task.deadline),
            "description": task.description,
        }
        if not tutor:  # next to the task text — works better than the tool description alone
            out["tutoring_note"] = (
                "The user is a student in this course and should solve this exercise "
                "themselves. Be a Socratic tutor: ask guiding questions, give targeted "
                "hints, explain concepts, give feedback on their own attempts — but do "
                "NOT hand over the finished solution or the correct MC answers.")
            if task.hints_enabled:
                out["tutoring_note"] += (
                    " When they ask for help with solving it, also point them to the AI hints on "
                    f"the task page ({_MCP_BASE}/courses/{course_id}/tasks/{task.id}): these know the "
                    "sample solution and their own work and can therefore help better.")
        if task.text_template:
            out["text_template"] = task.text_template
        if task.task_type.value == "upload":
            # Template: everyone sees the file name (students can download the
            # file in the web UI); sample solution tutor only.
            if task.upload_template:
                out["upload_template"] = task.upload_template
            if tutor and task.upload_solution_file:
                out["upload_solution_file"] = task.upload_solution_file
            if tutor:
                out["hint"] = (
                    "Read file content: read_upload_task_file(course_id, task_id, kind)"
                )
        if task.task_type.value == "applet":
            out["applet_src"] = task.applet_src
        if task.task_type.value == "workspace" and tutor:
            out["workspace"] = _workspace_info(session, task)
            out["hint"] = ("Read file content: read_workspace_file(course_id, task_id, path); "
                           "rules: workspace_manual()")
        if tutor and task.model_solution:
            out["model_solution"] = task.model_solution
        if task.task_type.value == "mc" and task.mc_data:
            try:
                data = parse_mc_data(task.mc_data)
                out["mc_questions"] = (
                    tutor_view(data)
                    if tutor
                    else student_view(data, task_id=task.id, user_id=user.id)
                )
            except McValidationError:
                pass
        return _json(out)


_WS_ENV_FIELDS = ("workspace_timeout", "workspace_cpu", "workspace_memory",
                  "workspace_disk_quota", "workspace_internet", "workspace_main_file")


def _workspace_info(session: Session, task: Task) -> dict:
    """Workspace details of a task for read_task (tutor view)."""
    fm = workspace_service.folder_map(session, task)
    names = {a["url"]: a["name"] for a in workspace_service.get_agents(session, task.course_id)}
    try:
        sync = json.loads(task.workspace_assets_status or "{}")
    except ValueError:
        sync = {}
    return {
        "workspace_image": task.workspace_image,
        "workspace_engines": workspace_service.task_engine_names(task) or [],
        "env": {k: getattr(task, k) for k in _WS_ENV_FIELDS},
        "folders": {k: v for k, v in fm.items() if v},  # only restricted folders
        "files": [
            {"path": f.path, "size": f.size,
             "access": effective_file_access(f.path, f.access, fm),
             **({"binary": True} if f.is_binary else {})}
            for f in workspace_service.task_files(session, task)
        ],
        "ready": workspace_service.validate_task_ready(session, task) or "ok",
        "sync": {names.get(k, k): v for k, v in sync.items()},
        # live from the engines: image/init build state incl. error log
        "build": task_build_status(session, task),
    }


def _workspace_task(session: Session, course_id: int, ref: Union[int, str]) -> Task:
    task = _resolve(session, Task, course_id, ref, "Task")
    if task.task_type.value != "workspace":
        raise McpToolError("Not a workspace task.")
    return task


async def _workspace_changes(**params) -> dict:
    """Validate the workspace parameters of create_task/edit_task (only the
    passed ones) — validated. Files with
    "url" (https:// or data: URL) are downloaded → "data" (bytes)."""
    files = params.get("files")
    urls: dict[int, str] = {}
    if isinstance(files, list):
        stub = []
        for f in files:
            if isinstance(f, dict) and "url" in f:
                if "content" in f or "edits" in f:
                    raise McpToolError(f"'{f.get('path')}': exactly one of content / edits / url.")
                urls[len(stub)] = str(f.get("url") or "").strip()
                f = {"path": f.get("path"), "content": "",
                     **({"access": f["access"]} if f.get("access") is not None else {})}
            stub.append(f)
        params["files"] = stub
    data = {k: v for k, v in params.items() if v is not None}
    if not data:
        return {}
    try:
        cleaned = validate_workspace_generation(data)
    except ValueError as e:
        raise McpToolError(str(e))
    for i, src in urls.items():
        entry = cleaned["files"][i]
        if src.startswith("data:"):
            raw = _decode_data_url(src)
        elif src.startswith("workspace:"):
            raw = await _ai_workspace_file(src)
        elif src.startswith(("http://", "https://")):
            raw = await _fetch_file_bytes(src, WS_MAX_FILE_BYTES, timeout=60.0)
        else:
            raise McpToolError(f"'{entry['path']}': url must be https:// or a data: URL.")
        if len(raw) > WS_MAX_FILE_BYTES:
            raise McpToolError(f"'{entry['path']}': file too large "
                               f"(max. {WS_MAX_FILE_BYTES // (1024 * 1024)} MB).")
        entry.pop("content")
        entry["data"] = raw
    return cleaned


def _check_workspace_names(session: Session, course_id: int, ws: dict) -> None:
    """Image spec / engine names must exist (checked BEFORE writing)."""
    from services import image_spec_service
    name = ws.get("workspace_image")
    if name and image_spec_service.resolve_spec(session, course_id, name) is None:
        raise McpToolError(f"Image spec '{name}' does not exist "
                           "(list: list_workspace_environments).")
    known = {a["name"] for a in workspace_service.get_agents(session, course_id)}
    missing = [n for n in ws.get("workspace_engines") or [] if n not in known]
    if missing:
        raise McpToolError(f"Unknown compute engine(s): {', '.join(missing)} "
                           "(list: list_workspace_environments).")


def _ws_summary(res: dict) -> dict:
    return {k: res[k] for k in ("written", "edited", "deleted", "reclassified", "warnings")
            if res.get(k)}


@mcp_tool
async def workspace_manual(ctx: Context) -> str:
    """Rules for workspace tasks (code runs in a Docker container per
    student): file/access model (✏️ editable / 🔒 readonly / 👤 hidden),
    system scripts (run.sh, test.sh, .init.sh, .test_private.sh,
    .solution/ …), environment fields, preview apps / Linux desktop,
    dataset catalog. Call BEFORE create_task(type="workspace") or editing
    workspace files."""
    with Session(engine) as session:
        _auth(ctx, session, None, tool_name="workspace_manual")
    return workspace_manual_text()


@mcp_tool
async def list_workspace_environments(course_id: int, ctx: Context) -> str:
    """Work environments for workspace tasks (tutor/prof): compute engines
    (online, GPUs, image specs already built there), the image specs
    (name, scope, Dockerfile; course specs override global ones with the same
    name) and the environment fields (env) with defaults/ranges.
    Choose workspace_image (spec name) + workspace_engines (engine names):
    prefer an engine on which the spec is already built (starts at once,
    saves build time/disk) — otherwise it is built automatically when the
    task is saved (a few minutes). New/changed specs: save_image_spec."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id,
                                    tool_name="list_workspace_environments")
        if not _is_tutor(role):
            raise McpToolError("Only for tutors/profs of the course.")
        engines, specs = environment_context(session, course_id)
        return _json({
            "engines": [{"name": a["name"], "online": bool(a.get("healthy")),
                         "gpu_count": len(a.get("gpus") or []),
                         "gpu": a.get("gpu_info") or None,
                         "built_specs": [x["name"] for x in a.get("installed_specs") or []],
                         **({"failed_specs": a["failed_specs"]} if a.get("failed_specs") else {})}
                        for a in engines],
            "image_specs": [{"name": x["name"], "scope": x.get("scope"),
                             "base": x.get("base") or None,
                             "dockerfile": x.get("dockerfile")} for x in specs],
            "env_fields": {
                "workspace_timeout": "seconds per run/grading, 1–7200 (default 900)",
                "workspace_cpu": "CPU cores, 0.1–32 (default 2)",
                "workspace_memory": "RAM in GB, e.g. 4 (default 4)",
                "workspace_disk_quota": "student volume limit in GB (default 1; 0/null = no limit)",
                "workspace_internet": "internet at runtime, bool (default false; "
                                      "internal networks are always blocked)",
                "workspace_main_file": "relative path of the main file (editor)",
            },
        })


@mcp_tool
async def save_image_spec(course_id: int, name: str, dockerfile: str, ctx: Context,
                          scope: str = "course") -> str:
    """Creates or updates an image spec (Docker work environment for workspace
    tasks). Same name = edit (the Dockerfile is replaced). Prefer existing specs
    (list_workspace_environments) — specs are FEW shared base environments;
    task-specific packages/datasets belong in the task's .init.sh.

    scope = "course" (default; prof of the course or global admin — a course
    spec overrides a global spec with the same name in this course) or
    "global" (global admins only; applies to all courses).
    name: slug [a-z0-9-_]. Dockerfile rules: first instruction FROM with a
    PUBLIC base image; no COPY/ADD (empty build context); packages via
    RUN pip install --no-cache-dir … / RUN apt-get update && apt-get install
    -y --no-install-recommends … && rm -rf /var/lib/apt/lists/*; end with
    WORKDIR /workspace. Images with their own ENTRYPOINT (e.g. linuxserver
    webtop: desktop on port 3000) are started with it.
    The image is built automatically on the engines of the tasks that use it
    (now for existing tasks with this spec, otherwise when a task is saved);
    the build has internet but no access to internal networks."""
    with Session(engine) as session:
        user, _token, role = _auth(ctx, session, course_id, write=True,
                                   tool_name="save_image_spec")
        from services import image_spec_service
        if scope == "global":
            if user.role != GlobalUserRole.ADMIN:
                raise McpToolError("Global image specs: global admins only.")
            sc = "global"
        elif scope == "course":
            if role != CourseRole.PROF and user.role != GlobalUserRole.ADMIN:
                raise McpToolError("Course image specs: profs of the course (or admins) only.")
            sc = str(course_id)
        else:
            raise McpToolError('scope must be "course" or "global".')
        existed = any(x["scope"] == sc and x["name"] == name.strip()
                      for x in image_spec_service.list_specs(session, course_id))
        try:
            row = image_spec_service.save_spec(session, sc, name, dockerfile,
                                               created_by=user.id)
        except image_spec_service.ImageSpecError as e:
            raise McpToolError(str(e))
        n = resync_tasks_using_spec(session, row.scope, row.name)
        info = image_spec_service.spec_info(row)
        return _json({
            "name": row.name, "scope": "global" if sc == "global" else "course",
            "base": info.get("base"), "updated": existed,
            "note": (f"Spec {'updated' if existed else 'created'}. "
                     + (f"Rebuild started for {n} task(s) using it." if n
                        else "It is built when a workspace task using it is saved.")
                     + " Build status/errors: read_task → workspace.build or "
                       "list_workspace_environments → failed_specs."),
        })


@mcp_tool
async def read_workspace_file(course_id: int, ref: Union[int, str], path: str,
                              ctx: Context) -> str:
    """Content of a file of a workspace task (tutor/prof; all access classes
    incl. 👤 hidden). ref = task ID or exact title; path = relative path
    from read_task → workspace.files. Text files only (max. 200 KB shown)."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="read_workspace_file")
        if not _is_tutor(role):
            raise McpToolError("Only for tutors/profs of the course.")
        task = _workspace_task(session, course_id, ref)
        p = str(path or "").replace("\\", "/").lstrip("/")
        row = workspace_service.get_task_file(session, task, p)
        if row is None:
            raise McpToolError(f"File '{p}' not found (list: read_task → workspace.files).")
        if row.is_binary:
            raise McpToolError(f"'{p}' is a binary file ({row.size} bytes) — not readable via MCP.")
        fp = file_disk_path(task.id, p)
        if not fp.resolve().is_relative_to(task_workspace_dir(task.id).resolve()):
            raise McpToolError("Invalid path.")
        try:
            raw = fp.read_bytes()
        except OSError:
            raise McpToolError(f"File '{p}' missing on disk.")
        try:
            text = raw[:200_000].decode("utf-8")
        except UnicodeDecodeError:
            raise McpToolError(f"'{p}' is not a UTF-8 text file.")
        if len(raw) > 200_000:
            text += f"\n… (truncated, {len(raw)} bytes in total)"
        return text


@mcp_tool
async def search_references(course_id: int, query: str, ctx: Context) -> str:
    """Search the reference library (key, title, authors, venue, description).

    Returns citation + short description per hit. Complete list:
    list_references."""
    with Session(engine) as session:
        _user, _token, _role = _auth(ctx, session, course_id, tool_name="search_references")
        if not (query or "").strip():
            raise McpToolError("Empty search query.")
        course = session.get(Course, course_id)
        if not course:
            raise McpToolError(f"Course {course_id} not found (see list_courses).")
        refs = session.exec(
            select(CourseReference).where(CourseReference.course_id == course_id)
        ).all()
        hits = []
        for r in sorted(refs, key=lambda x: x.display_order):
            authors = ", ".join(r.authors or [])
            haystack = f"{r.key} {authors} {r.title} {r.venue} {r.detail} {r.description}"
            if not _ref_match(haystack, query):
                continue
            citation = f"{authors} ({r.year}): {r.title}."
            if r.venue:
                citation += f" {r.venue}."
            hits.append({
                "key": r.key,
                "citation": citation,
                "description": r.description,
                "url": r.url or None,
                "doi": r.doi or None,
            })
        return _json({
            "course": course.name,
            "query": query,
            "hits": hits,
            "hint": "Cite in course Markdown with @cite:shannon1948 (key without brackets)." if hits else None,
        })


# ─── Reference tools (reference library, citation via @cite:{key}) ──

_REF_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")  # = api/references.py


def _ref_dict(r: CourseReference) -> dict:
    return {
        "id": r.id,
        "key": r.key,
        "entry_type": r.entry_type,
        "authors": r.authors or [],
        "title": r.title or "",
        "year": r.year or "",
        "venue": r.venue or "",
        "detail": r.detail or "",
        "address": r.address or "",
        "doi": r.doi or "",
        "url": r.url or "",
        "note": r.note or "",
        "description": r.description or "",
        "citation": bib.format_entry(
            r.authors or [], r.title or "", r.year or "",
            r.venue or "", r.detail or "", r.doi or "", r.url or "",
        ),
        "cite_as": f"@cite:{r.key}",
    }


def _next_ref_order(session: Session, course_id: int) -> int:
    m = session.exec(
        select(func.max(CourseReference.display_order))
        .where(CourseReference.course_id == course_id)
    ).one()
    return (m or 0) + 1


def _resolve_reference(session: Session, course_id: int, ref: Union[int, str]) -> CourseReference:
    """ref = ID (int) or exact reference key (case-insensitive)."""
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        r = session.get(CourseReference, int(ref))
        if not r or r.course_id != course_id:
            raise McpToolError(
                f"Reference with ID {ref} not found in this course "
                "(list: list_references)."
            )
        return r
    rows = session.exec(
        select(CourseReference)
        .where(CourseReference.course_id == course_id)
        .where(func.lower(CourseReference.key) == (ref or "").strip().lower())
    ).all()
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise McpToolError(
            f"Reference with key '{ref}' not found (list: list_references)."
        )
    names = "; ".join(f"{r.key} (ID {r.id})" for r in rows)
    raise McpToolError(f"Key '{ref}' is ambiguous: {names}. Please call by ID.")


def _set_ref_fields(
    ref: CourseReference,
    *,
    key: Optional[str] = None,
    title: Optional[str] = None,
    authors: Optional[Union[list, str]] = None,
    entry_type: Optional[str] = None,
    year: Optional[str] = None,
    venue: Optional[str] = None,
    detail: Optional[str] = None,
    address: Optional[str] = None,
    doi: Optional[str] = None,
    url: Optional[str] = None,
    note: Optional[str] = None,
    description: Optional[str] = None,
) -> None:
    """Sets the given reference fields (None = untouched, '' = clear);
    trimming/lengths as in api/references.py."""
    if key is not None:
        ref.key = key.strip()
    if entry_type is not None:
        ref.entry_type = (entry_type or "misc").strip()[:50] or "misc"
    if authors is not None:
        if isinstance(authors, str):
            ref.authors = bib.split_authors(authors)
        else:
            ref.authors = [str(a).strip() for a in authors if str(a).strip()]
    if title is not None:
        ref.title = title.strip()[:500]
    if year is not None:
        ref.year = year.strip()[:10]
    if venue is not None:
        ref.venue = venue.strip()[:300]
    if detail is not None:
        ref.detail = detail.strip()[:200]
    if address is not None:
        ref.address = address.strip()[:200]
    if doi is not None:
        ref.doi = doi.strip()[:200]
    if url is not None:
        ref.url = url.strip()[:500]
    if note is not None:
        ref.note = note.strip()[:500]
    if description is not None:
        ref.description = description.strip()


@mcp_tool
async def list_references(course_id: int, ctx: Context) -> str:
    """All references (reference library) of the course in citation order.

    key = BibTeX key — cite in course Markdown with @cite:shannon1948
    (key without brackets; variants @citet:/@citep: — details: markdown_manual). description =
    content/key points of the reference (important for correct citation). Create:
    create_reference / import_bibtex; search: search_references."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="list_references")
        course = session.get(Course, course_id)
        if not course:
            raise McpToolError(f"Course {course_id} not found (see list_courses).")
        refs = session.exec(
            select(CourseReference).where(CourseReference.course_id == course_id)
        ).all()
        refs.sort(key=lambda r: (r.display_order, r.id))
        hint = None
        if refs:
            hint = "Cite in course Markdown with @cite:shannon1948 (key without brackets)."
            if _is_tutor(role):
                hint += " Create: create_reference / import_bibtex; change: edit_reference."
        return _json({
            "course": course.name,
            "references": [_ref_dict(r) for r in refs],
            "hint": hint,
        })


@mcp_tool
async def create_reference(
    course_id: int,
    key: str,
    title: str,
    ctx: Context,
    authors: Optional[Union[list, str]] = None,
    entry_type: str = "misc",
    year: Optional[str] = None,
    venue: Optional[str] = None,
    detail: Optional[str] = None,
    address: Optional[str] = None,
    doi: Optional[str] = None,
    url: Optional[str] = None,
    note: Optional[str] = None,
    description: Optional[str] = None,
    version_label: Optional[str] = None,
) -> str:
    """Creates a new reference in the course reference library (write).

    key = BibTeX key (required; only letters, digits, '_' and '-',
    e.g. 'smith2021deep'), unique per course — afterwards citable with @cite:smith2021deep
    (key without brackets) in script/slides/tasks. Several references at once:
    import_bibtex (raw BibTeX). authors: list of names OR string with
    ' and ' as separator (BibTeX convention, e.g. 'Smith, J. and Doe, A.').
    entry_type: article/book/inproceedings/… (default 'misc').
    venue: journal / conference / publisher. detail: volume(issue), pages,
    edition. description (recommended): 1–2 sentences on the content of the reference —
    script/tasks use it to cite the reference correctly.
    The new reference gets the next citation number. version_label:
    optional short label for the initial version (default "Created")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_reference")
        k = (key or "").strip()
        if not _REF_KEY_RE.fullmatch(k):
            raise McpToolError(
                "Invalid reference key (allowed: letters, digits, '_' and '-')."
            )
        if not (title or "").strip():
            raise McpToolError("The title must not be empty.")
        clash = session.exec(
            select(CourseReference)
            .where(CourseReference.course_id == course_id)
            .where(func.lower(CourseReference.key) == k.lower())
        ).first()
        if clash:
            raise McpToolError(
                f"The key '{k}' already exists in this course "
                "(list: list_references — change: edit_reference)."
            )
        ref = CourseReference(
            course_id=course_id,
            created_by=user.id,  # type: ignore[arg-type]
            display_order=_next_ref_order(session, course_id),
        )
        _set_ref_fields(ref, key=k, title=title, authors=authors, entry_type=entry_type,
                        year=year, venue=venue, detail=detail, address=address,
                        doi=doi, url=url, note=note, description=description)
        session.add(ref)
        session.commit()
        session.refresh(ref)
        version_service.mark_created(session, user, "reference", int(ref.id), name=version_label)
        return _json(_ref_dict(ref) | {
            "note": (
                f"Reference created (citation number {ref.display_order + 1}). "
                f"Cite with @cite:{ref.key}."
            ),
        })


@mcp_tool
async def edit_reference(
    course_id: int,
    ref: Union[int, str],
    ctx: Context,
    key: Optional[str] = None,
    title: Optional[str] = None,
    authors: Optional[Union[list, str]] = None,
    entry_type: Optional[str] = None,
    year: Optional[str] = None,
    venue: Optional[str] = None,
    detail: Optional[str] = None,
    address: Optional[str] = None,
    doi: Optional[str] = None,
    url: Optional[str] = None,
    note: Optional[str] = None,
    description: Optional[str] = None,
    version_label: Optional[str] = None,
) -> str:
    """Edits an existing reference (write). ref = reference key
    (e.g. 'smith2021deep') or ID (list: list_references).

    All parameters optional — only the given fields are changed
    ('' = clear field). CAUTION: key is the citation key — changing the
    key breaks @cite: references in script/slides
    until the content is adjusted. description = content/key points of the
    reference (important so that script/tasks cite it correctly).

    After the edit, the version "MCP Edit" (new state) is created
    automatically — the previous state is the version before it
    (undo: list_versions + restore_version). version_label: optional
    short label for the created version (e.g. "DOI fixed");
    default "MCP Edit"."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="edit_reference")
        existing = _resolve_reference(session, course_id, ref)
        params = dict(key=key, title=title, authors=authors, entry_type=entry_type,
                      year=year, venue=venue, detail=detail, address=address,
                      doi=doi, url=url, note=note, description=description)
        if all(v is None for v in params.values()):
            raise McpToolError(
                "Nothing to change: specify at least one field (key, title, authors, "
                "entry_type, year, venue, detail, address, doi, url, note, description)."
            )
        _secure_old_state(session, user, "reference", int(existing.id))
        if key is not None:
            k = key.strip()
            if not _REF_KEY_RE.fullmatch(k):
                raise McpToolError(
                    "Invalid reference key (allowed: letters, digits, '_' and '-')."
                )
            if k.lower() != existing.key.lower():
                clash = session.exec(
                    select(CourseReference)
                    .where(CourseReference.course_id == course_id)
                    .where(func.lower(CourseReference.key) == k.lower())
                ).first()
                if clash and clash.id != existing.id:
                    raise McpToolError(f"The key '{k}' already exists in this course.")
        if title is not None and not title.strip():
            raise McpToolError("The title must not be empty.")
        changed = [f for f, v in params.items() if v is not None]
        _set_ref_fields(existing, **params)
        session.add(existing)
        session.commit()
        session.refresh(existing)
        version_note = _mcp_version_note(session, user, "reference", int(existing.id), version_label)
        return _json(_ref_dict(existing) | {
            "changed": changed,
            **version_note,
        })


@mcp_tool
async def import_bibtex(course_id: int, bibtex: str, ctx: Context,
                        version_label: Optional[str] = None) -> str:
    """Imports several references at once from raw BibTeX (write).

    bibtex = BibTeX text with one or more @ entries (e.g.
    '@article{smith2021deep, author = {Smith, J.}, title = {…}, …}').
    Existing keys are skipped (NOT overwritten). description
    (content/key points) stays empty — add it afterwards via edit_reference
    if needed. Single reference: create_reference. version_label: optional
    short label for the initial version of all newly created references
    (default "Created")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="import_bibtex")
        entries = bib.parse_bibtex(bibtex or "")
        if not entries:
            raise McpToolError(
                "No BibTeX entries recognized (expected: @article{key, …} or similar)."
            )
        existing_keys = {
            (r.key or "").lower()
            for r in session.exec(
                select(CourseReference).where(CourseReference.course_id == course_id)
            ).all()
        }
        order = _next_ref_order(session, course_id)
        imported, skipped, errors, created_refs = [], [], [], []
        for e in entries:
            k = e["key"]
            if not _REF_KEY_RE.fullmatch(k):
                errors.append(
                    f"'{k}': invalid key (allowed: letters, digits, '_' and '-')"
                )
                continue
            if k.lower() in existing_keys:
                skipped.append(k)
                continue
            ref = CourseReference(
                course_id=course_id,
                created_by=user.id,  # type: ignore[arg-type]
                key=k,
                display_order=order,
                **bib.entry_to_reference(e),
            )
            session.add(ref)
            existing_keys.add(k.lower())
            imported.append(k)
            created_refs.append(ref)
            order += 1
        session.commit()
        for r in created_refs:
            version_service.mark_created(session, user, "reference", int(r.id), name=version_label)
        return _json({
            "imported": imported,
            "skipped": skipped,
            "errors": errors,
            "note": (
                "New references are citable via @cite: (key without brackets, e.g. "
                "@cite:smith2021deep); description (content) is missing — add it via "
                "edit_reference if needed."
            ),
        })


@mcp_tool
async def list_media(
    course_id: int,
    ctx: Context,
    kind: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    limit: int = 50,
) -> str:
    """All media (images + videos + applets) of the course — with a READY-MADE
    Markdown reference for embedding in script/slides:

        ![<title>](<url>)   (applets additionally: {height=X} / {zoom=X})

    kind (optional): "image" (images only) | "applet" (applets only);
    omitted = everything. query (optional): substring search in title,
    description and file name (case-insensitive). offset/limit: paging
    (max. 200 per call; "total" = number of hits). description =
    short description of what the medium shows. View image content: read_image
    (also accepts the URL from the script). New image: create_image; change: edit_image.
    Syntax/embedding rules: markdown_manual("script"|"slides")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, tool_name="list_media")
        course = session.get(Course, course_id)
        if not course:
            raise McpToolError(f"Course {course_id} not found (see list_courses).")
        if kind not in (None, "image", "applet"):
            raise McpToolError("kind must be 'image', 'applet' or omitted.")
        rows = session.exec(
            select(CourseMedia).where(CourseMedia.course_id == course_id)
        ).all()
        rows = [m for m in rows if kind is None or m.media_type == kind]
        if query and query.strip():
            q = query.strip()
            rows = [
                m for m in rows
                if _ref_match(m.title, q) or _ref_match(m.llm_description, q)
                or _ref_match(m.file_path, q)
            ]
        # Images first, then applets, each in creation order.
        rows.sort(key=lambda m: (m.media_type != "image", m.created_at))
        lim = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        entries = []
        for m in rows[off:off + lim]:
            url = media_service.media_url(m)
            entries.append({
                "id": m.id,
                "title": m.title,
                "type": m.media_type,
                "reference": f"![{m.title}]({url})",
                "description": m.llm_description or "",
                "size_kb": round(m.file_size / 1024, 1),
            })
        return _json({
            "course": course.name,
            "media": entries,
            "total": len(rows),
            "offset": off,
            "more": (
                f"More hits: offset={off + lim}" if off + lim < len(rows) else None
            ),
            "hint": (
                "To embed, copy the 'reference' value into the content "
                "(size/zoom: {height=X} / {zoom=X} after it). View image: "
                "read_image. Embedding rules: markdown_manual. "
                if entries else ""
            ) + _MEDIA_SOURCES_HINT + (
                _GALLERY_HINT if gallery_service.can_use_gallery(session, user) else ""
            ),
        })


_MEDIA_SOURCES_HINT = (
    "Nothing suitable? New media: create_image (image/video/SVG via data URL "
    "or public URL, e.g. Wikimedia Commons, or generated from a prompt) or create_applet "
    "(build an interactive HTML/SVG applet yourself)."
)
_GALLERY_HINT = (
    " Before that, search_gallery is worth a look: applets/images/videos "
    "shared by teachers, copy them with import_gallery_item."
)


# ─── Content Gallery (staff/admin only) ─────────────────────

def _gallery_user(ctx: Context, session: Session, tool_name: str,
                  course_id: Optional[int] = None, write: bool = False) -> User:
    user, _token, _role = _auth(ctx, session, course_id, write=write, tool_name=tool_name)
    if not gallery_service.can_use_gallery(session, user):
        raise McpToolError("The Content Gallery is only available to teachers (staff/admin).")
    return user


def _gallery_item(session: Session, item_id: int):
    try:
        return gallery_service.get_active(session, int(item_id))
    except HTTPException:
        raise McpToolError(f"Gallery item {item_id} not found (see search_gallery).")


@mcp_tool
async def search_gallery(
    ctx: Context,
    query: str = "",
    kind: Optional[str] = None,
    sort: str = "popular",
    offset: int = 0,
    limit: int = 20,
) -> str:
    """Searches the Content Gallery: applets, images and videos (CC0) shared
    by teachers across courses — staff/admin only.

    query: keywords; EVERY word must occur in title, description, source course
    or name of the sharing person (substring, AND-combined) —
    so use few, short keywords and try variants/synonyms if needed
    (also in German); empty = everything. kind: "applet" | "image" |
    "video" | omitted. sort: "popular" (👍) | "imports" (most often
    copied) | "newest" | "updated". offset/limit: paging (max. 50).

    View: read_gallery_item. Copy into a course: import_gallery_item
    (do NOT embed gallery URLs directly in the course — copy first)."""
    with Session(engine) as session:
        user = _gallery_user(ctx, session, "search_gallery")
        if kind not in (None, *gallery_service.MEDIA_TYPES):
            raise McpToolError("kind must be 'applet', 'image', 'video' or omitted.")
        off = max(0, int(offset))
        lim = max(1, min(int(limit), 50))
        res = gallery_service.list_items(session, user, query, kind, sort, off, lim)
        items = [{
            "id": i["id"],
            "title": i["title"],
            "type": i["media_type"],
            "description": i["description"] or "",
            "authors": [c["name"] for c in i["credits"] if c],
            "source_course": (i["source_course"] or {}).get("name"),
            "variant_of": (i["parent"] or {}).get("title"),
            "likes": i["like_count"],
            "imported_in_courses": i["import_count"],
            "version": i["version"],
            "updated_at": i["updated_at"],
        } for i in res["items"]]
        return _json({
            "items": items,
            "total": res["total"],
            "offset": off,
            "more": f"More hits: offset={off + lim}" if res["has_more"] else None,
            "hint": (
                "View: read_gallery_item(item_id); copy: "
                "import_gallery_item(course_id, item_id)."
                if items else
                "No hits — try other/shorter keywords. " + _MEDIA_SOURCES_HINT
            ),
        })


@mcp_tool
async def read_gallery_item(item_id: int, ctx: Context) -> list[TextContent | Image]:
    """Shows a gallery medium (item_id from search_gallery) to check before
    copying whether it fits: applets → HTML/SVG source,
    images → the image itself, videos → metadata only. Staff/admin only."""
    with Session(engine) as session:
        user = _gallery_user(ctx, session, "read_gallery_item")
        item = _gallery_item(session, item_id)
        meta = gallery_service.serialize(session, [item], user)[0]
        info = {
            "id": item.id,
            "title": item.title,
            "type": item.media_type,
            "description": item.description or "",
            "authors": [c["name"] for c in meta["credits"] if c],
            "source_course": (meta["source_course"] or {}).get("name"),
            "likes": meta["like_count"],
            "imported_in_courses": meta["import_count"],
            "version": item.version,
            "size_kb": round(item.file_size / 1024, 1),
            "hint": "Copy into a course: import_gallery_item(course_id, item_id).",
        }
        path = gallery_service.gallery_path(item)
        if not path.is_file():
            raise McpToolError("Gallery file is missing (item broken).")
        if item.media_type == "applet":
            info["format"] = media_service.applet_format_of(item.file_path)
            info["source"] = path.read_text(encoding="utf-8")
        out: list[TextContent | Image] = [TextContent(type="text", text=_json(info))]
        if item.media_type == "image" and path.stat().st_size <= MAX_IMAGE_READ_BYTES:
            out.append(Image(data=path.read_bytes(), format=item.mime_type.split("/", 1)[1]))
        return out


@mcp_tool
async def import_gallery_item(course_id: int, item_id: int, ctx: Context) -> str:
    """Copies a gallery medium (item_id from search_gallery) into the
    course's media library (tutor/prof with write access; staff/admin
    only). If an identical file already exists there, it is
    reused (created=false). Returns the ready-made Markdown reference
    for embedding in script/slides (e.g. via edit_content)."""
    with Session(engine) as session:
        user = _gallery_user(ctx, session, "import_gallery_item", course_id=course_id, write=True)
        item = _gallery_item(session, item_id)
        try:
            media, created = gallery_service.import_item(session, user, item, course_id)
        except HTTPException as e:
            raise McpToolError(str(e.detail))
        return _json({
            "media_id": media.id,
            "title": media.title,
            "type": media.media_type,
            "created": created,
            "reference": f"![{media.title}]({media_service.media_url(media)})",
            "hint": (
                "To embed, copy the 'reference' value into script/slides "
                "(edit_content; size/zoom: {height=X} / {zoom=X}). "
                "Adapt: edit_applet (the copy now belongs to the course)."
            ),
        })


# ─── Image tools ────────────────────────────────────────────

MAX_IMAGE_READ_BYTES = 2 * 1024 * 1024  # cap for read_image (base64 block)

_DATA_URL_RE = re.compile(r"^data:[\w/+.-]+;base64,([A-Za-z0-9+/=]+)\Z")
_IMAGE_MAGIC: list[tuple[bytes, str, str]] = [
    (b"\x89PNG\r\n\x1a\n", ".png", "png"),
    (b"\xff\xd8\xff", ".jpg", "jpeg"),
    (b"GIF87a", ".gif", "gif"),
    (b"GIF89a", ".gif", "gif"),
]


def _detect_image(data: bytes) -> tuple[str, str]:
    """Detects the image format via magic bytes → (extension, format).

    The extension alone is NOT trusted (upload/URL may disguise the
    true file type)."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "webp"
    for magic, ext, fmt in _IMAGE_MAGIC:
        if data.startswith(magic):
            return ext, fmt
    raise McpToolError("Invalid image format. Allowed: PNG, JPEG, WebP, GIF.")


def _decode_data_url(source: str) -> bytes:
    """'data:<mime>;base64, …' → bytes."""
    m = _DATA_URL_RE.match(source.strip())
    if not m:
        raise McpToolError("source must be a data URL (data:image/png;base64,…).")
    try:
        return base64.b64decode(m.group(1))
    except ValueError:
        raise McpToolError("Invalid base64 in the data URL.")


async def _ai_workspace_file(src: str) -> bytes:
    """'workspace:<path>' → file from the user's AI workspace. Only for the AI
    chat (prompts/ai_assistant_prompt.py): files need not pass through the model."""
    call = _MCP_CALL.get() or {}
    if not call.get("ai"):
        raise McpToolError("workspace: files are only available in the AICampus AI chat.")
    path = src.removeprefix("workspace:").strip().removeprefix("/workspace/")

    def read() -> bytes:
        with Session(engine) as session:
            return ai_workspace.with_files(session, call["user_id"],
                                           lambda client, key: client.read_file(key, quote(path)))
    try:
        return await asyncio.to_thread(read)
    except ComputeAgentError as e:
        raise McpToolError(f"'{path}' could not be read from the AI workspace: {e}")


# Wikimedia file URLs (path /wikipedia/<lang>/… or /wikimedia/<project>/…):
# LLMs often guess the hash paths and thumbnail widths wrong (→ 404/400),
# so the file is resolved BY NAME via the MediaWiki API (canonical
# URL; large images come back as a thumbnail with an allowed width, SVGs
# as the ORIGINAL vector source — the thumburl would be a rasterized PNG).
_WIKIMEDIA_PROJECTS = {
    "commons", "meta", "species", "wikibooks", "wikinews",
    "wikiquote", "wikisource", "wikiversity", "wikidata",
}
_WM_DOWNLOAD_HOSTS = ("upload.wikimedia.org", "thumb.wikimedia.org")

# User-Agent for image downloads: many hosts (e.g. Wikimedia) block
# standard client user agents (python-httpx/…) with 403.
_UA_IMAGE_DOWNLOAD = (
    f"AICampus/1.0 (+https://{PUBLIC_DOMAIN})" if PUBLIC_DOMAIN else "AICampus/1.0"
)


def _wikimedia_file_ref(url: httpx.URL) -> Optional[tuple[str, str]]:
    """(api_host, filename) for Wikimedia file URLs, otherwise None.

    Paths: /wikipedia/<lang>/[thumb/]<x>/<y>/<name>[/Wpx-…] or
           /wikimedia/<project>/… (commons, meta, …)."""
    if url.host not in _WM_DOWNLOAD_HOSTS:
        return None
    parts = [p for p in url.path.split("/") if p]
    if len(parts) < 5 or parts[0] not in ("wikipedia", "wikimedia"):
        return None
    wiki = parts[1].lower()
    if wiki in _WIKIMEDIA_PROJECTS:
        api_host = f"{wiki}.wikimedia.org"
    elif parts[0] == "wikipedia":
        api_host = f"{wiki}.wikipedia.org"
    else:
        return None
    # Original file name: for thumbnails the segment BEFORE "<Wpx-…",
    # otherwise the last path segment.
    if parts[2] == "thumb" and len(parts) >= 7:
        name = parts[5]
    else:
        name = parts[-1]
    return api_host, unquote(name)


async def _resolve_wikimedia_url(client: httpx.AsyncClient, api_host: str, filename: str) -> httpx.URL:
    """Resolve the canonical (thumbnail) URL of a file via the MediaWiki API."""
    resp = await client.get(
        f"https://{api_host}/w/api.php",
        params={
            "action": "query",
            "titles": f"File:{filename}",
            "prop": "imageinfo",
            "iiprop": "url|mime",
            "iiurlwidth": "1600",
            "format": "json",
        },
    )
    if resp.status_code != 200:
        raise McpToolError(f"MediaWiki API ({api_host}) error (HTTP {resp.status_code}).")
    try:
        data = resp.json()
    except ValueError:
        raise McpToolError(f"MediaWiki API ({api_host}): invalid response.")
    pages = data.get("query", {}).get("pages") or {}
    page = next(iter(pages.values()), {})
    info = (page.get("imageinfo") or [{}])[0]
    # SVG: original vector source (the thumburl would be a rasterized PNG);
    # videos: original file (the thumburl would only be a JPEG frame).
    wm_mime = info.get("mime") or ""
    if wm_mime == "image/svg+xml" or wm_mime.startswith("video/"):
        target = info.get("url")
    else:
        target = info.get("thumburl") or info.get("url")
    if not target:
        raise McpToolError(
            f"File 'File:{filename}' does not exist on {api_host} — check the file name."
        )
    parsed = httpx.URL(target)
    if parsed.host not in _WM_DOWNLOAD_HOSTS:
        raise McpToolError("Unexpected URL from the MediaWiki API (rejected).")
    return parsed


async def _download_image_bytes(client: httpx.AsyncClient, url: httpx.URL, max_bytes: int) -> bytes:
    """Streaming download with size limit (no redirects)."""
    chunks: list[bytes] = []
    total = 0
    async with client.stream("GET", url) as resp:
        if resp.status_code >= 300:
            extra = " (redirects are not followed)" if resp.status_code < 400 else ""
            raise McpToolError(f"Download failed (HTTP {resp.status_code}){extra}.")
        async for chunk in resp.aiter_bytes(64 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise McpToolError(f"File too large (max. {max_bytes // (1024 * 1024)} MB).")
            chunks.append(chunk)
    return b"".join(chunks)


async def _fetch_file_bytes(url_str: str, max_bytes: int, timeout: float = 20.0) -> bytes:
    """Downloads a file from a public http(s) URL.

    Security: no redirects, no local/internal target addresses
    (SSRF protection via DNS resolution before the download)."""
    url = httpx.URL(url_str.strip())
    if url.scheme not in ("http", "https") or not url.host:
        raise McpToolError("The URL must be http(s).")
    try:
        infos = socket.getaddrinfo(url.host, None)
    except (socket.gaierror, OSError):
        raise McpToolError(f"Hostname '{url.host}' could not be resolved.")
    for _fam, _ty, _pr, _cn, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
            raise McpToolError("Downloading from local/internal addresses is not allowed.")
    try:
        async with httpx.AsyncClient(
            follow_redirects=False,
            timeout=timeout,
            headers={"User-Agent": _UA_IMAGE_DOWNLOAD},
        ) as client:
            return await _download_image_bytes(client, url, max_bytes)
    except McpToolError:
        raise
    except (httpx.HTTPError, OSError):
        raise McpToolError("Download failed (network error).")


async def _fetch_image_bytes(url_str: str, max_bytes: int = media_service.MAX_UPLOAD_BYTES,
                             timeout: float = 20.0) -> bytes:
    """Downloads a file (image/video) from a public http(s) URL.

    Security: no redirects, no local/internal target addresses
    (SSRF protection via DNS resolution before the download).
    User-Agent: many hosts (e.g. Wikimedia) block standard client user agents
    (python-httpx/…) with 403 — hence our own descriptive UA.
    Wikimedia URLs are resolved by file name via the MediaWiki API
    (see _wikimedia_file_ref)."""
    url = httpx.URL(url_str.strip())
    if url.scheme not in ("http", "https") or not url.host:
        raise McpToolError("source must be an http(s) URL.")
    try:
        infos = socket.getaddrinfo(url.host, None)
    except (socket.gaierror, OSError):
        raise McpToolError(f"Hostname '{url.host}' could not be resolved.")
    for _fam, _ty, _pr, _cn, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
            raise McpToolError("Downloading from local/internal addresses is not allowed.")
    try:
        async with httpx.AsyncClient(
            follow_redirects=False,
            timeout=timeout,
            headers={"User-Agent": _UA_IMAGE_DOWNLOAD},
        ) as client:
            wm = _wikimedia_file_ref(url)
            if wm:
                url = await _resolve_wikimedia_url(client, *wm)
            return await _download_image_bytes(client, url, max_bytes)
    except McpToolError:
        raise
    except (httpx.HTTPError, OSError):
        raise McpToolError("Download failed (network error).")


@mcp_tool
async def read_image(course_id: int, ref: Union[int, str], ctx: Context) -> list[TextContent | Image]:
    """Shows an image medium of the course (the IMAGE itself + metadata).

    ref = medium ID (from list_media), exact title or the media URL from
    the script/slides (/media/<course_id>/<file>). Unknown ID?
    → list_media(course_id, kind="image", query=…). Returns the image
    for viewing/understanding plus metadata (title, description and the
    ready-made Markdown reference for embedding in script/slides)."""
    with Session(engine) as session:
        _user, _token, _role = _auth(ctx, session, course_id, tool_name="read_image")
        media = _resolve_media(session, course_id, ref, "Image")
        if media.media_type != "image":
            raise McpToolError(f"Medium '{media.title}' is not an image (for applets: read_applet).")
        path = media_service.resolve_media_path(course_id, media.file_path.rsplit("/", 1)[-1])
        if not path:
            raise McpToolError("Image file is missing (element broken).")
        size = path.stat().st_size
        if size > MAX_IMAGE_READ_BYTES:
            raise McpToolError(
                f"Image too large to display ({size // 1024} KB > {MAX_IMAGE_READ_BYTES // 1024} KB) — "
                "list_media returns the metadata."
            )
        meta = (
            f"Medium {media.id}: {media.title}\n"
            f"Type: {media.mime_type} ({size // 1024} KB)"
            + (f"\nDescription: {media.llm_description}" if media.llm_description else "")
            + f"\nMarkdown reference: ![{media.title}]({media_service.media_url(media)})"
        )
        return [
            TextContent(type="text", text=meta),
            # not media.mime_type: may differ from the content after an edit/restore
            Image(data=(data := path.read_bytes()), format=_detect_image(data)[1]),
        ]


# ─── Markdown manual + write tools (tutor/prof) ────────────

APPLET_MANUAL = """\
Applets = SELF-CONTAINED HTML or SVG documents that are embedded in the course Markdown
like images:

    ![Title](/media/<course_id>/<file>)   (e.g. ![](…/course_3/ab12.html)
                                          or ![](…/course_3/ab12.svg))

Control the size directly after the snippet: {height=X} = max height in pixels
(HTML and SVG; caps the applet's desired height, see below), {zoom=X} =
zoom factor of the applet content (HTML only).

Format "html" — interactive applet, runs in a sandboxed iframe
(allow-scripts only):
- COMPLETE HTML DOCUMENT: <!DOCTYPE html> … </html>, ALL CSS in one
  <style> block in the <head>, ALL JS in <script> blocks in the <body>.
  No ES modules (no type="module"), no import maps.
- ONLY vanilla JS, canvas, SVG, CSS plus the LOCALLY mirrored libs (NO CDN):
  - Chart.js:  <script src="/static/vendor/chart.umd.js"></script>
  - Plotly:    <script src="/static/vendor/plotly.min.js"></script>
  - Three.js:  <script src="/static/vendor/three.min.js"></script> and
               <script src="/static/vendor/three.OrbitControls.js"></script>
  - KaTeX:     <link rel="stylesheet" href="/static/vendor/katex/katex.min.css"></link> and
               <script src="/static/vendor/katex/katex.min.js"></script>
  - MediaPipe: face/hand/pose/object recognition, see MEDIAPIPE below
- No other external resources (no further CDN links, no
  fetch/XHR, no images from URLs). With Plotly no mapbox/map traces.
- NO localStorage/sessionStorage/cookies. To persist state per user:
  await AICampus.loadState() → Promise(state|null) at startup,
  AICampus.saveState(state) on changes (JSON, ≤ 200 KB, batched).
  Handle unknown/older states tolerantly.
- Mathematical formulas: KaTeX (katex.renderToString("…", {displayMode: true})),
  never display raw LaTeX source.

Design (HTML applets are embedded frameless with a transparent background):
- SPACE-SAVING: no cards/large padding at the root (≤ 8 px), the main
  visualization area extends to the edges; controls as a compact
  overlay or narrow bar (1–2 rows), no large control areas.
- Compact typography (12–14 px); responsive 100 % width (ResizeObserver
  or resize listener, NO fixed pixel sizes for the root layout).
- PREVIEW TILE (~300x150 px): the platform also shows EVERY applet as a
  small tile (same HTML, no flag — only recognizable by the small container,
  e.g. height < 200 px; NOT clickable there → the initial
  state without click/start button must already show something meaningful). The full functionality/
  description does not need to be visible there (controls/texts may be dropped entirely),
  but the core message should come across visually (visualization
  visible, not covered by controls, no empty area). Recommendation: no
  border/rounded corners around the visualization in the tile (the tile
  already has its own frame) — in the normal view they are fine.
- NARROW WINDOWS (phone, ~360 px width, normal height — full functionality
  stays reachable): no horizontal scrolling, no
  overlapping/cut-off controls (wrap the control bar,
  react to the container width). If it gets too tight, make less important
  controls/info toggleable behind a small toggle (icon see below)
  instead of squeezing everything; the visualization has priority.
- The initial size can be 0×0: only draw/animate once width and
  height are > 0 (otherwise retry in the next frame or via ResizeObserver).
- HEIGHT (important): specify the desired height in the <head>:
  <meta name="aicampus-height" content="450">  (px, typically 300–500).
  The iframe gets this height if there is room — otherwise (e.g. {height=X}
  on slides) less. The layout must fill the ACTUAL iframe height:
  html, body { height: 100%; margin: 0 }, root as a flex column (height:
  100%), control bars flex: none, visualization (canvas/SVG/chart/3D)
  flex: 1; min-height: 0, size via ResizeObserver from the container.
  NO 100vh/vh, NO window.innerHeight for the layout, NO fixed pixel
  height of the visualization. Only pure text/form applets may be
  content-driven (height: auto) without the meta tag. Scrollbars only as a last
  resort if the content does not fit despite adjustments.
- CAMERA/MICROPHONE (only if the idea really needs it, e.g. live
  image processing, spectrum): declare in the <head>
  <meta name="aicampus-permissions" content="camera microphone"> (only what is
  needed) — without the tag the platform blocks getUserMedia. Request the stream ONLY after
  a click on a start button (never on load), offer a stop button,
  show errors/denial in a friendly way. Process everything locally in the browser:
  network is then only allowed to the own server and to
  cdn.jsdelivr.net/unpkg.com/cdnjs; NO Web Speech API
  (SpeechRecognition sends audio to Google).
- MAXIMIZE (OPTIONAL — only if a large view adds real value,
  e.g. detailed visualizations, 3D, simulations with many
  controls; for simple/small applets or static sketches
  do NOT add a button): the
  platform provides window.AICampus — AICampus.toggleExpanded() or
  AICampus.setExpanded(true|false) lays the applet over the whole
  browser window and back (Esc works too). Offer a small icon button
  — default: ALWAYS in the top right corner (keep that space free) —, only if window.AICampus && AICampus.canExpand;
  state: AICampus.expanded or the window event "aicampus-expanded"
  (e.detail.expanded). The layout adapts via ResizeObserver.
- Icon suggestion for a consistent design (inline SVG, viewBox="0 0 24 24", fill="none", stroke="currentColor", stroke-width="2", stroke-linecap="round"; button approx. 28 px, semi-transparent light background): maximize <path d="M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M16 21h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/>, minimize <path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M16 21v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3"/>, show/hide controls "⋮" <circle cx="12" cy="5" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="12" cy="19" r="1"/> (left of the maximize button), navigation (e.g. switching between views/chapters/levels of the applet) "☰" <path d="M4 6h16M4 12h16M4 18h16"/>. Deviations are allowed if it suits the applet better.
- Textbook quality: precise labels, legends, sensible defaults,
  smooth interaction (sliders, buttons, hover tooltips; Three.js: OrbitControls).
- Important elements get their own background so the script/slide
  background does not shine through distractingly.
- requestAnimationFrame for animations (no busy loops); Chart.js:
  maintainAspectRatio: false, Plotly: {responsive: true}.

""" + APPLET_MEDIAPIPE_DOC + "\n" + APPLET_TASK_MODE_DOC + """
Use as an exercise task: create_task(type="applet", applet_src="/media/<course_id>/<file>.html#level=1", max_points=…); in the script/on slides it is then gradable via @task_applet:ID (own line) instead of a plain applet image.

Format "svg" — static OR animated vector graphic, renders as <img>
(NO JavaScript, no interaction — only SMIL/CSS animation):
- A PURE <svg> element as root (NO HTML document), with
  xmlns="http://www.w3.org/2000/svg" and viewBox (e.g. viewBox="0 0 800 600");
  omit width/height (size via aspect ratio, responsive).
- NO <script>, NO event handlers (onclick="…"), NO <foreignObject>,
  NO iframe/object/embed, NO external references (no http(s) URLs,
  no data:text/… in href/src).
- Animation: SMIL (<animate>, <animateTransform>, <set>) or CSS
  @keyframes in a <style> block INSIDE the SVG.
- Formulas as <text>/<tspan> (no LaTeX rendering — simplified as text with
  Unicode symbols, e.g. H(X) = −Σ p(x)·log₂ p(x)).
- Does the figure need interaction (sliders, buttons, …)? Then choose format "html"
  instead of "svg".

Targeted changes to EXISTING applets: "media_edits" — list of
edit objects {"op": "replace_span", "old": "…", "new": "…"}, where "old" must occur exactly
once in the existing code (see tool edit_applet).

Format change (html↔svg): edit_applet with "format" — the file is
renamed and all Markdown references are repaired. The code must be converted in the same
call: supply "media" with the converted code in the NEW
format (e.g. as faithful a conversion HTML → SVG as possible).
"""


def _apply_html_edits(html: str, edits: object) -> str:
    """Targeted edits to applet code (HTML/SVG) — only replace_span with
a uniquely occurring anchor (analogous to services/content_edits.py)."""
    if not isinstance(edits, list) or not edits:
        raise McpToolError("'media_edits' must be a (non-empty) list of edit objects.")
    spans: list[tuple[int, int, str]] = []
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict) or str(edit.get("op") or "").strip() != "replace_span":
            raise McpToolError(f"Edit {i + 1} invalid: only \"op\": \"replace_span\" is supported.")
        try:
            s, e = _resolve_span(html, str(edit.get("old") or ""))
        except ContentEditError as err:
            raise McpToolError(str(err))
        spans.append((s, e, str(edit.get("new") or "")))
    for a in range(len(spans)):
        for b in range(a + 1, len(spans)):
            a1, a2, _ = spans[a]
            b1, b2, _ = spans[b]
            if a1 == a2 or b1 == b2:
                p = a1 if a1 == a2 else b1
                lo, hi = (b1, b2) if a1 == a2 else (a1, a2)
                if lo < p < hi:
                    raise McpToolError(f"Edit {a + 1} overlaps with edit {b + 1}.")
            elif a1 < b2 and b1 < a2:
                raise McpToolError(f"Edit {a + 1} overlaps with edit {b + 1}.")
    spans.sort(key=lambda sp: (sp[0], sp[1]))
    parts: list[str] = []
    pos = 0
    for s, e, repl in spans:
        parts.append(html[pos:s])
        parts.append(repl)
        pos = e
    parts.append(html[pos:])
    return "".join(parts)


def _resolve_editable(session: Session, course_id: int, ref: Union[int, str], type: str):
    """Resolve type + ref → element (incl. type check)."""
    if type == "script_section":
        return _resolve(session, ScriptSection, course_id, ref, "Script chapter")
    if type == "slide_deck":
        m = _resolve(session, CourseMaterial, course_id, ref, "Slide deck")
        if m.material_type != MaterialType.SLIDES:
            raise McpToolError("This material is not a slide deck (MCP edits: slide decks only).")
        return m
    if type == "applet":
        m = _resolve_media(session, course_id, ref, "Applet")
        if m.media_type != "applet":
            raise McpToolError("This medium is not an applet.")
        return m
    if type == "image":
        m = _resolve_media(session, course_id, ref, "Image")
        if m.media_type != "image":
            raise McpToolError("This medium is not an image.")
        return m
    if type == "task":
        return _resolve(session, Task, course_id, ref, "Task")
    if type == "reference":
        return _resolve_reference(session, course_id, ref)
    if type == "course":  # ref is ignored (the course is given by course_id)
        return session.get(Course, course_id)
    raise McpToolError(
        "type must be 'script_section', 'slide_deck', 'applet', 'image', 'task', "
        "'reference' or 'course'."
    )


@mcp_tool
async def markdown_manual(ctx: Context, kind: str = "script") -> str:
    """AICampus formatting for course content — call BEFORE creating/editing
    script, slide, applet or task content.

    kind: "script" (script chapters; ALSO APPLIES TO TASK TEXT: task/
    template/sample solution) | "slides" (slide decks) | "applet" (applets:
    HTML/SVG)."""
    with Session(engine) as session:
        _auth(ctx, session, None, tool_name="markdown_manual")
        if kind == "slides":
            return SLIDES_MARKDOWN_MANUAL + "\n\nTargeted edits (\"content_edits\"):\n" + SLIDES_CONTENT_EDITS_SPEC
        if kind == "applet":
            return APPLET_MANUAL
        if kind != "script":
            raise McpToolError("kind must be 'script', 'slides' or 'applet'.")
        return SCRIPT_MARKDOWN_MANUAL + "\n\nTargeted edits (\"content_edits\"):\n" + SCRIPT_CONTENT_EDITS_SPEC


@mcp_tool
async def read_applet(course_id: int, ref: Union[int, str], ctx: Context) -> str:
    """Applet source (HTML or SVG; "format" says which). ref = applet ID
    or exact title (list: course_overview → applets).

    Tutor/prof only: applet sources are aimed at course staff.
    Embedding in course Markdown see markdown_manual("applet")."""
    with Session(engine) as session:
        _user, _token, role = _auth(ctx, session, course_id, tool_name="read_applet")
        if not _is_tutor(role):
            raise McpToolError("Applet sources are only readable with the role tutor or professor.")
        media = _resolve_media(session, course_id, ref, "Applet")
        if media.media_type != "applet":
            raise McpToolError(f"Medium '{media.title}' is not an applet.")
        path = media_service.MEDIA_DIR / media.file_path
        if not path.is_file():
            raise McpToolError("Applet file is missing (element broken).")
        return _json({
            "id": media.id,
            "course_id": course_id,
            "title": media.title,
            "llm_description": media.llm_description or "",
            "url": media_service.media_url(media),
            "format": media_service.applet_format_of(media.file_path),
            "media": path.read_text(encoding="utf-8"),
        })


@mcp_tool
async def edit_content(
    course_id: int,
    type: str,
    ref: Union[int, str],
    ctx: Context,
    edits: Optional[list[dict]] = None,
    content: Optional[str] = None,
    title: Optional[str] = None,
    summary: Optional[str] = None,
    is_visible: Optional[bool] = None,
    version_label: Optional[str] = None,
) -> str:
    """Edits a script chapter (type="script_section") or slide deck
    (type="slide_deck"). ref = ID or exact title (list: course_overview).
    Read the content first with read_script_section / read_material; syntax of
    the new content: markdown_manual("script"|"slides"). New/changed
    cross-references: ONLY labels/IDs that actually exist (@fig:/@eq:/
    @sec:/…, tasks: @task:243 = ID without brackets) — from the content read
    or course_overview.

    Specify exactly ONE content change:
    - edits: targeted edits (applied independently; failed
      edits are reported as warnings)
    - content: COMPLETE new content (replacement; large revisions)
    … or ONLY title/summary/is_visible if only metadata should be changed.

    title: new title (optional). summary: new summary (optional;
    "" empty string = reset). This internal LLM summary is
    NOT visible to students (useful for: consistency between chapters).
    is_visible: make visible to students (True) / hide (False).

    After the edit, the version "MCP Edit" (new state) is created
    automatically — the previous state is the version before it
    (undo: list_versions + restore_version). version_label: optional
    short label for the created version (e.g. "Equation 3 fixed");
    default "MCP Edit".

    Edits (script_section) — "heading" = EXISTING heading, verbatim
    (headings carry NO numbers in the source — they are prepended
    automatically when rendering):
    - {"op": "replace_section", "heading": "### Example", "content": "…"}
    - {"op": "insert_after", "heading": "## Basics", "content": "…"}
    - {"op": "delete_section", "heading": "### Old example"}
    - {"op": "replace_span", "old": "…", "new": "…"}

    Edits (slide_deck) — "slide" = slide number (1st slide = 1):
    - {"op": "replace_slide", "slide": 3, "content": "…"}
    - {"op": "insert_slide_after", "slide": 3, "content": "…"}   (0 = as first slide)
    - {"op": "delete_slide", "slide": 4}
    - {"op": "replace_span", "old": "…", "new": "…"}   (within ONE slide,
      "old" must not contain a separator "---"/"--")
    """
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="edit_content")
        if type not in ("script_section", "slide_deck"):
            raise McpToolError("type must be 'script_section' or 'slide_deck'.")
        full_rewrite = bool(content)  # ("" = not given, see docstring)
        partial = isinstance(edits, list) and bool(edits)
        if full_rewrite and partial:
            raise McpToolError(
                "Specify exactly ONE content change: 'edits' (targeted) "
                "OR 'content' (complete replacement) — or ONLY title/summary/is_visible."
            )
        if title is None and summary is None and is_visible is None and not (full_rewrite or partial):
            raise McpToolError("Nothing to change: specify 'edits', 'content', 'title', 'summary' or 'is_visible'.")
        if title is not None and not title.strip():
            raise McpToolError("The title must not be empty.")
        if type == "script_section":
            section = _resolve(session, ScriptSection, course_id, ref, "Script chapter")
            _secure_old_state(session, user, "script_section", int(section.id))
            warnings = None
            if full_rewrite:
                new_content, applied = content, None
            elif partial:
                try:
                    new_content, applied, warnings = apply_content_edits(section.content or "", edits)
                except ContentEditError as e:
                    raise McpToolError(str(e))
            else:  # metadata only
                new_content, applied = section.content or "", 0
            if full_rewrite or partial:
                section.content = new_content
            if title is not None:
                section.title = title.strip()
            if summary is not None:
                section.summary = summary
            vis_changed = is_visible is not None and section.is_visible != bool(is_visible)
            if is_visible is not None:
                section.is_visible = bool(is_visible)
            section.updated_at = datetime.now(timezone.utc)
            session.add(section)
            session.commit()
            sync_media_usages(session, course_id)
            version_note = _mcp_version_note(session, user, "script_section", int(section.id), version_label)
            if vis_changed and not version_note["version_id"]:  # visibility not versioned → send live event ourselves
                notify.push_content_updated(session, course_id, "script_section", int(section.id))
            return _json({
                "id": section.id,
                "title": section.title,
                "visible": section.is_visible,
                "changed": (
                    "complete content replacement" if full_rewrite
                    else f"{applied} edit(s) applied" if partial
                    else "metadata only changed"
                ),
                **version_note,
                "warnings": warnings,
                "content": section.content,
            })
        material = _resolve(session, CourseMaterial, course_id, ref, "Slide deck")
        if material.material_type != MaterialType.SLIDES:
            raise McpToolError("This material is not a slide deck (MCP edits: slide decks only).")
        _secure_old_state(session, user, "slide_deck", int(material.id))
        try:
            if full_rewrite:
                new_content = content
                parse_slides(new_content)
            elif partial:
                new_content = apply_slide_edits(material.content or "", edits)
                parse_slides(new_content)
            else:  # metadata only
                new_content = None
        except SlideError as e:
            raise McpToolError(f"Not a valid slide deck: {e}")
        if new_content is not None:
            material.content = new_content
        if title is not None:
            material.title = title.strip()
        if summary is not None:
            material.summary = summary
        vis_changed = is_visible is not None and material.is_visible != bool(is_visible)
        if is_visible is not None:
            material.is_visible = bool(is_visible)
        material.updated_at = datetime.now(timezone.utc)
        session.add(material)
        session.commit()
        sync_media_usages(session, course_id)
        version_note = _mcp_version_note(session, user, "slide_deck", int(material.id), version_label)
        if vis_changed and not version_note["version_id"]:  # visibility not versioned → send live event ourselves
            notify.push_content_updated(session, course_id, "slide_deck", int(material.id))
        return _json({
            "id": material.id,
            "title": material.title,
            "visible": material.is_visible,
            "changed": (
                "complete content replacement" if full_rewrite
                else f"{len(edits)} edit(s) applied" if partial
                else "metadata only changed"
            ),
            **version_note,
            "content": material.content,
        })


@mcp_tool
async def edit_applet(
    course_id: int,
    ref: Union[int, str],
    ctx: Context,
    media: Optional[str] = None,
    media_edits: Optional[list[dict]] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    format: Optional[str] = None,
    version_label: Optional[str] = None,
) -> str:
    """Changes code, format, title or description of an existing applet.
    ref = applet ID or exact title (read the source first with read_applet).

    Code: specify exactly ONE (or omit if only format/metadata):
    - media: complete new code (larger revisions)
    - media_edits: targeted edits, only {"op": "replace_span", "old": "…",
      "new": "…"} — "old" must occur EXACTLY ONCE in the existing code
      (short, unique snippets)

    format: "html" OR "svg" — format change (file rename with the same
    UUID + repair of all Markdown references). The code stays
    UNCONVERTED unless converted in the same call: supply "media" with the
    code in the NEW format (recommended, e.g. as faithful a
    conversion as possible). Without converted code the applet is temporarily
    invalid — the next valid code replacement in the new format repairs it.

    title: new applet title (optional). description: new short description
    of what the applet shows (optional; "" = reset).

    After the edit, the version "MCP Edit" (new state) is created
    automatically — the previous state is the version before it
    (undo: list_versions + restore_version). version_label: optional
    short label for the created version (e.g. "Slider for learning rate");
    default "MCP Edit". Syntax rules: markdown_manual("applet")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="edit_applet")
        full_media = bool(media)
        media_partial = isinstance(media_edits, list) and bool(media_edits)
        if full_media and media_partial:
            raise McpToolError("Specify exactly one: 'media' (complete replacement) OR 'media_edits' (targeted edits).")
        if format is not None and format not in ("html", "svg"):
            raise McpToolError("'format' must be 'html' or 'svg'.")
        if title is None and description is None and format is None and not (full_media or media_partial):
            raise McpToolError("Nothing to change: specify 'media', 'media_edits', 'title', 'description' or 'format'.")
        if title is not None and not title.strip():
            raise McpToolError("The title must not be empty.")
        applet = _resolve_media(session, course_id, ref, "Applet")
        if applet.media_type != "applet":
            raise McpToolError(f"Medium '{applet.title}' is not an applet.")
        _secure_old_state(session, user, "applet", int(applet.id))
        parts = []
        if format is not None and format != media_service.applet_format_of(applet.file_path):
            # Format change FIRST (file is renamed), then possibly content.
            # Safety snapshot beforehand (rollback via version history) —
            # like the studio endpoint; without skip, since a pure change
            # would otherwise leave no trace (snapshot would be identical).
            version_service.snapshot_current(
                session, user, "applet", int(applet.id), name=tr("Format change → {format}", format=format))
            media_service.switch_applet_format(session, course_id, applet, format)
            parts.append(f"Format changed to '{format}' (file renamed, references repaired)")
        path = media_service.MEDIA_DIR / applet.file_path
        if not path.is_file():
            raise McpToolError("Applet file is missing (element broken).")
        old_content = path.read_text(encoding="utf-8")
        if full_media:
            new_content = media
        elif media_partial:
            new_content = _apply_html_edits(old_content, media_edits)
        else:
            new_content = None
        if new_content is not None:
            try:
                rel_path, mime, size = media_service.replace_applet(applet.file_path, new_content)
            except HTTPException as e:
                raise McpToolError(str(e.detail))
            applet.file_path = rel_path
            applet.mime_type = mime
            applet.file_size = size
            parts.append(
                f"{len(media_edits)} edit(s) applied" if media_partial
                else "code completely replaced"
            )
        if title is not None:
            applet.title = title.strip()
        if description is not None:
            applet.llm_description = description.strip() or None
        if title is not None or description is not None:
            parts.append("Metadata: " + "/".join(
                n for n, v in (("title", title), ("description", description)) if v is not None))
        if not parts:
            parts.append("nothing changed")
        session.add(applet)
        session.commit()
        sync_media_usages(session, course_id)
        version_note = _mcp_version_note(session, user, "applet", int(applet.id), version_label)
        return _json({
            "id": applet.id,
            "title": applet.title,
            "url": media_service.media_url(applet),
            "format": media_service.applet_format_of(applet.file_path),
            "changed": "; ".join(parts),
            **({"hint": "The Markdown reference in the course content still points to the applet (path unchanged) — after a title change, adjust the alt text of the reference via edit_content if needed."} if title is not None else {}),
            **version_note,
        })


@mcp_tool
async def create_applet(
    course_id: int,
    title: str,
    media: str,
    ctx: Context,
    description: Optional[str] = None,
    format: Optional[str] = "html",
    version_label: Optional[str] = None,
) -> str:
    """Creates a new applet (HTML or SVG) in the course.

    media = complete self-contained code (rules: markdown_manual("applet")).
    format = "html" (default) OR "svg". description = 2–4 sentences on what the
    applet shows (optional). The return value contains the ready-made
    Markdown reference for embedding in script/slides:
    ![<title>](/media/<course_id>/<file>). version_label: optional short
    label for the initial version (default "Created")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_applet")
        if not (title or "").strip():
            raise McpToolError("The title must not be empty.")
        fmt = (format or "html").strip().lower()
        if fmt not in ("html", "svg"):
            raise McpToolError("'format' must be 'html' or 'svg'.")
        try:
            rel_path, mime, size = media_service.save_applet(course_id, media or "", fmt)
        except HTTPException as e:
            raise McpToolError(str(e.detail))
        applet = CourseMedia(
            course_id=course_id,
            title=title.strip(),
            file_path=rel_path,
            media_type="applet",
            mime_type=mime,
            file_size=size,
            llm_description=(description or "").strip() or None,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(applet)
        session.commit()
        session.refresh(applet)
        sync_media_usages(session, course_id)
        version_service.mark_created(session, user, "applet", int(applet.id), name=version_label)
        return _json({
            "id": applet.id,
            "title": applet.title,
            "url": media_service.media_url(applet),
            "format": fmt,
            "markdown_reference": f"![{applet.title}]({media_service.media_url(applet)})",
            "note": "Create the applet AND embed it in the course: insert the Markdown reference into a script chapter or slide deck via edit_content (syntax: markdown_manual).",
        })


def _create_svg_applet(
    session: Session, user, course_id: int, title: str, data: bytes,
    description: Optional[str], label: Optional[str] = None,
) -> str:
    """SVG input in create_image → SVG applet (vector, not rasterized)."""
    try:
        rel_path, mime, size = media_service.save_svg_upload(course_id, data)
    except HTTPException as e:
        raise McpToolError(str(e.detail))
    applet = CourseMedia(
        course_id=course_id,
        title=title.strip(),
        file_path=rel_path,
        media_type="applet",
        mime_type=mime,
        file_size=size,
        llm_description=(description or "").strip() or None,
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(applet)
    session.commit()
    session.refresh(applet)
    sync_media_usages(session, course_id)
    version_service.mark_created(session, user, "applet", int(applet.id), name=label)
    return _json({
        "id": applet.id,
        "title": applet.title,
        "url": media_service.media_url(applet),
        "format": "svg",
        "markdown_reference": f"![{applet.title}]({media_service.media_url(applet)})",
        "note": "SVG file stored as an SVG applet (vector, not rasterized). "
                "Embed: insert the Markdown reference into script/slides via edit_content "
                "(syntax: markdown_manual). Conversion to "
                "interactive HTML: edit_applet (format='html').",
    })


def _video_ext(data: bytes) -> Optional[str]:
    """Detect the video format via magic bytes → extension, otherwise None.

    mp4: bytes 4–8 = b"ftyp" (after the 4-byte size header);
    webm/Matroska: EBML header (the first 4 bytes)."""
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return ".mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    return None


def _create_video(
    session: Session, user, course_id: int, title: str, data: bytes,
    description: Optional[str], ext: str,
) -> str:
    """Video input in create_image → video medium (media_type='video')."""
    try:
        rel_path, mime, size = media_service.save_video_upload(
            course_id, f"video{ext}", io.BytesIO(data), len(data)
        )
    except HTTPException as e:
        raise McpToolError(str(e.detail))
    media = CourseMedia(
        course_id=course_id,
        title=title.strip(),
        file_path=rel_path,
        media_type="video",
        mime_type=mime,
        file_size=size,
        llm_description=(description or "").strip() or None,
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(media)
    session.commit()
    session.refresh(media)
    sync_media_usages(session, course_id)
    notify.push_content_updated(session, course_id, "media", int(media.id))
    return _json({
        "id": media.id,
        "title": media.title,
        "url": media_service.media_url(media),
        "format": ext.lstrip("."),
        "markdown_reference": f"![{media.title}]({media_service.media_url(media)})",
        "note": "Create the video AND embed it in the course: insert the Markdown reference "
                "into a script chapter or slide deck via edit_content "
                "(syntax: markdown_manual). Control the height: {.height=<px>}.",
    })


async def _image_source(course_id: int, src: str, max_bytes: int = media_service.MAX_UPLOAD_BYTES) -> bytes:
    """source of create_image/edit_image → bytes (course access already checked)."""
    if src.lower().startswith("data:"):
        data = _decode_data_url(src)
    elif src.startswith("workspace:"):
        data = await _ai_workspace_file(src)
    elif src.removeprefix(_MCP_BASE).startswith("/media/"):
        with Session(engine) as session:
            media = _resolve_editable(session, course_id, src, "image")
            path = media_service.MEDIA_DIR / media.file_path
        if not path.is_file():
            raise McpToolError("Image file is missing (element broken).")
        data = path.read_bytes()
    else:
        data = await _fetch_image_bytes(src, max_bytes=max_bytes, timeout=120.0)
    if not data:
        raise McpToolError("Empty file.")
    return data


def _check_image_size(data: bytes) -> None:
    if len(data) > media_service.MAX_UPLOAD_BYTES:
        raise McpToolError(f"Image too large (max. {media_service.MAX_UPLOAD_BYTES // (1024 * 1024)} MB).")


async def _run_image_model(config: dict, prompt: str, size: Optional[str], base: Optional[bytes]) -> bytes:
    """Generate a picture or change `base` → PNG bytes. Call WITHOUT an open DB session (slow)."""
    if size and size not in image_service.ALLOWED_IMAGE_SIZES:
        raise McpToolError(f"size must be one of: {', '.join(sorted(image_service.ALLOWED_IMAGE_SIZES))}.")
    if base is None:
        result = await image_service.generate_image(
            prompt, size=size or image_service.DEFAULT_IMAGE_SIZE, config=config)
    else:
        _detect_image(base)
        try:
            png = image_service.reencode(base, ".png", max_px=image_service.MAX_EDIT_INPUT_PX)
        except ValueError as e:
            raise McpToolError(str(e))
        result = await image_service.edit_image(
            prompt, (png, "image/png"), size=size or image_service.closest_size(png), config=config)
    if not result.get("success"):
        raise McpToolError(f"Image model: {result.get('error')}")
    return result["data"]["png_bytes"]


def _picture_result(text: str, data: Optional[bytes]) -> list[TextContent | Image]:
    """Tool result; a picture of the image model is shown to the client (small preview)."""
    out: list[TextContent | Image] = [TextContent(type="text", text=text)]
    if data:
        if image_service.is_transparent(data):
            out.append(TextContent(type="text", text="The background is transparent (white in this preview)."))
        out.append(Image(data=image_service.reencode(data, ".jpg", max_px=1024), format="jpeg"))
    return out


@mcp_tool
async def create_image(
    course_id: int,
    title: str,
    ctx: Context,
    source: Optional[str] = None,
    prompt: Optional[str] = None,
    description: Optional[str] = None,
    size: Optional[str] = None,
    version_label: Optional[str] = None,
) -> list[TextContent | Image]:
    """Creates a new image OR video medium in the course: from a file (source),
    generated by the image model (prompt) or both: the image model changes the
    file (e.g. remove the background). Change an existing course image: edit_image.

    Images: PNG/JPEG/WebP/GIF, max. 5 MB. Videos: mp4/WebM, max. 500 MB —
    are detected and stored as a video medium (not an image; embedding
    like images, height via {.height=<px>}).

    source = data URL (data:image/png;base64,…) for small files OR a
    public http(s) URL that the server downloads (no redirects, no
    local/internal addresses). description = 2–4 sentences on what the medium shows
    (optional). The return value contains the ready-made Markdown reference for
    embedding in script/slides: ![<title>](/media/<course_id>/<file>).

    SVG (data URL or URL): is NOT rasterized but stored as an editable
    SVG applet (media format "svg"). Conversion to interactive
    HTML: edit_applet (format='html').

    Wikimedia URLs (upload.wikimedia.org / thumb.wikimedia.org): the file
    is resolved AUTOMATICALLY by file name via the MediaWiki API — the
    file name in the URL must be correct, hash path and thumbnail width may be
    inaccurate/invalid (the server fetches the correct URL).
    prompt = description of a picture for the image model of AICampus (instead of
    source): illustrations, photos, cover pictures — describe subject, style and
    background in detail. For diagrams, plots, formulas and labelled figures use
    create_applet (exact, editable). prompt + source: source is the template and
    prompt the desired change (source may then also be an image of this course:
    /media/<course_id>/<file>). size (only with prompt): 1024x1024 | 1024x768 |
    768x1024 | 1536x864 (16:9, e.g. slides) | 864x1536 (9:16) | 768x768 | 512x512. Takes up to a few minutes; the picture is
    returned — check it, correct it with edit_image and make sure that
    title/description match.
    Images generated in the chat itself (e.g. DALL·E) are usually too large for
    the data URL variant — then only use the URL variant if a
    public download URL is available; otherwise upload the image in the
    course web UI. version_label: optional short label for the
    initial version — applies ONLY to SVG input (SVG applet); raster images
    and videos have no version history (default "Created")."""
    src, prompt = (source or "").strip(), (prompt or "").strip()
    with Session(engine) as session:
        _auth(ctx, session, course_id, write=True, tool_name="create_image")
        config = dict(get_effective_llm_config(session, course_id))
    if not (title or "").strip():
        raise McpToolError("The title must not be empty.")
    if not src and not prompt:
        raise McpToolError("Specify source (data URL or http(s) URL) and/or prompt (image model).")
    data = await _image_source(
        course_id, src, media_service.MAX_UPLOAD_BYTES if prompt else media_service.MAX_VIDEO_BYTES,
    ) if src else None
    if prompt:
        data = await _run_image_model(config, prompt, size, data)

    with Session(engine) as session:
        # check again: the image model may have taken minutes
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_image")
        vext = _video_ext(data)
        if vext:
            return _picture_result(_create_video(session, user, course_id, title, data, description, vext), None)
        _check_image_size(data)
        try:
            ext, _fmt = _detect_image(data)
        except McpToolError:
            # Not a raster format → try SVG (sanitize_svg validates strictly
            # and rejects anything non-SVG with a clear error message).
            return _picture_result(
                _create_svg_applet(session, user, course_id, title, data, description, version_label), None)
        try:
            rel_path, mime, n_bytes = media_service.save_upload(course_id, f"img{ext}", data)
        except HTTPException as e:
            raise McpToolError(str(e.detail))
        media = CourseMedia(
            course_id=course_id,
            title=title.strip(),
            file_path=rel_path,
            media_type="image",
            mime_type=mime,
            file_size=n_bytes,
            llm_description=(description or "").strip() or None,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(media)
        session.commit()
        session.refresh(media)
        sync_media_usages(session, course_id)
        notify.push_content_updated(session, course_id, "media", int(media.id))
        return _picture_result(_json({
            "id": media.id,
            "title": media.title,
            "url": media_service.media_url(media),
            "markdown_reference": f"![{media.title}]({media_service.media_url(media)})",
            "note": "Create the image AND embed it in the course: insert the Markdown reference into a script chapter or slide deck via edit_content (syntax: markdown_manual).",
        }), data if prompt else None)


@mcp_tool
async def edit_image(
    course_id: int,
    ref: Union[int, str],
    ctx: Context,
    prompt: Optional[str] = None,
    source: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    size: Optional[str] = None,
    version_label: Optional[str] = None,
) -> list[TextContent | Image]:
    """Changes an existing image medium of the course: picture, title, description.
    With `prompt`, an image model retouches or changes the picture within seconds
    (remove the background / make it transparent, white background, other colors
    or style, add/remove objects …). If you have your own image model, you can
    also use that and pass the result as `source`.

    The URL stays the same: all places that embed it show the
    new picture. To keep the original, use create_image with source + prompt.

    ref = medium ID (list_media), exact title or media URL.
    prompt: the image model of AICampus changes the current picture as described
    (e.g. "remove the background, make it transparent, keep everything else"). source: replaces the
    picture by this file (same sources as create_image; images only, max. 5 MB).
    Both: source is the template for the prompt. size (only with prompt): as in
    create_image, default = similar aspect ratio.
    title / description: new values (description "" = clear). If the picture
    changes, make sure that both still match — the result shows the picture.

    A version of the new state is created automatically (undo: list_versions +
    restore_version with type="image"); version_label: optional short label."""
    src, prompt = (source or "").strip(), (prompt or "").strip()
    if not src and not prompt and title is None and description is None:
        raise McpToolError("Nothing to change: specify 'prompt', 'source', 'title' or 'description'.")
    if title is not None and not title.strip():
        raise McpToolError("The title must not be empty.")
    with Session(engine) as session:
        _auth(ctx, session, course_id, write=True, tool_name="edit_image")
        media = _resolve_editable(session, course_id, ref, "image")
        media_id, path = int(media.id), media_service.MEDIA_DIR / media.file_path
        config = dict(get_effective_llm_config(session, course_id))
    if not path.is_file():
        raise McpToolError("Image file is missing (element broken).")
    data = await _image_source(course_id, src) if src else None
    if prompt:
        data = await _run_image_model(config, prompt, size, data or path.read_bytes())
    if data:
        ext = _detect_image(data)[0]
        _check_image_size(data)

    with Session(engine) as session:
        # check again: the image model may have taken minutes
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="edit_image")
        media = _resolve_editable(session, course_id, media_id, "image")
        _secure_old_state(session, user, "image", media_id)
        if data:
            try:
                media.file_path, media.mime_type, media.file_size = media_service.replace_file(
                    media.file_path, f"image{ext}", data)  # path stays, MIME type of the new data
            except HTTPException as e:
                raise McpToolError(str(e.detail))
        if title is not None:
            media.title = title.strip()
        if description is not None:
            media.llm_description = description.strip() or None
        session.add(media)
        session.commit()
        version_note = _mcp_version_note(session, user, "image", media_id, version_label)
        return _picture_result(_json({
            "id": media.id,
            "title": media.title,
            "description": media.llm_description or "",
            "url": media_service.media_url(media),
            "markdown_reference": f"![{media.title}]({media_service.media_url(media)})",
            **version_note,
        }), data if prompt else None)


@mcp_tool
async def create_chapter(
    course_id: int,
    title: str,
    ctx: Context,
    content: str = "",
    summary: Optional[str] = None,
    is_visible: bool = False,
    version_label: Optional[str] = None,
) -> str:
    """Creates a new script chapter at the END of the course script.

    content = chapter content in AICampus Markdown syntax
    (markdown_manual("script")). Add cross-references where useful:
    @sec:/@eq:/@fig:/… to existing labels (read them first, e.g. via
    read_script_section) and matching exercise tasks via @task:243
    or MC/applet tasks interactively via @task_mc:243 / @task_applet:243 (each on its own line;
    task ID without brackets; IDs: course_overview). summary = summary
    (optional, internal —
    NOT visible to students). is_visible = visible to students
    (default: False = draft; only set to True once the content is finished).
    version_label: optional short label for the initial version
    (default "Created")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_chapter")
        if not (title or "").strip():
            raise McpToolError("The title must not be empty.")
        max_order = session.exec(
            select(func.max(ScriptSection.display_order))
            .where(ScriptSection.course_id == course_id)
        ).one()
        section = ScriptSection(
            course_id=course_id,
            title=title.strip(),
            content=content or "",
            is_visible=bool(is_visible),
            display_order=(max_order or 0) + 1,
            summary=(summary or "").strip(),
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(section)
        session.commit()
        session.refresh(section)
        sync_media_usages(session, course_id)
        version_service.mark_created(session, user, "script_section", int(section.id), name=version_label)
        return _json({
            "id": section.id,
            "title": section.title,
            "display_order": section.display_order,
            "visible": section.is_visible,
            "note": (
                "Chapter created at the end of the script. "
                + ("Visible to students." if section.is_visible
                   else "NOT yet visible to students (draft) — release it in the course web UI once finished.")
            ),
        })


@mcp_tool
async def create_slide_deck(
    course_id: int,
    title: str,
    ctx: Context,
    content: str = "",
    summary: Optional[str] = None,
    is_visible: bool = False,
    version_label: Optional[str] = None,
) -> str:
    """Creates a new slide deck at the END of the course's deck list.

    content = slides as Markdown, slides separated by a line of their own
    "---" (syntax: markdown_manual("slides")); the content is strictly
    validated. Add cross-references where useful: @sec:/@eq:/@fig:/… to
    the script (existing labels) and matching exercise tasks via
    @task:243 or MC/applet tasks interactively via @task_mc:243 / @task_applet:243 (each on its own
    line; task ID without brackets; IDs: course_overview). summary /
    is_visible as in
    create_chapter. version_label: optional short label for the
    initial version (default "Created")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_slide_deck")
        if not (title or "").strip():
            raise McpToolError("The title must not be empty.")
        try:
            parse_slides(content or "")
        except SlideError as e:
            raise McpToolError(f"Not a valid slide deck: {e}")
        max_order = session.exec(
            select(func.max(CourseMaterial.display_order))
            .where(CourseMaterial.course_id == course_id)
        ).one()
        material = CourseMaterial(
            course_id=course_id,
            title=title.strip(),
            material_type=MaterialType.SLIDES,
            content=content or "",
            is_visible=bool(is_visible),
            display_order=(max_order or 0) + 1,
            summary=(summary or "").strip(),
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(material)
        session.commit()
        session.refresh(material)
        sync_media_usages(session, course_id)
        version_service.mark_created(session, user, "slide_deck", int(material.id), name=version_label)
        return _json({
            "id": material.id,
            "title": material.title,
            "display_order": material.display_order,
            "visible": material.is_visible,
            "note": (
                "Slide deck created. "
                + ("Visible to students." if material.is_visible
                   else "NOT yet visible to students (draft) — release it in the course web UI once finished.")
            ),
        })


@mcp_tool
async def reorder_content(
    course_id: int,
    type: str,
    order: list[int],
    ctx: Context,
) -> str:
    """Reorders script chapters (type="script_section"), slide decks
    ("slide_deck"), exercise tasks ("task") or references ("reference")
    of a course (write).

    order = IDs in the desired new order (IDs: course_overview /
    list_references). The list must contain ALL elements of this type in the course exactly
    once (trashed elements do not count). CAUTION references: the
    citation numbers = position in the order, so reordering changes
    the numbers of all references. No versions are created (only
    the order changes, no content). Open pages update silently."""
    models = {
        "script_section": (ScriptSection, "chapters"),
        "slide_deck": (CourseMaterial, "slide decks"),
        "task": (Task, "tasks"),
        "reference": (CourseReference, "references"),
    }
    if type not in models:
        raise McpToolError(f"type must be one of {', '.join(models)}.")
    with Session(engine) as session:
        _auth(ctx, session, course_id, write=True, tool_name="reorder_content")
        model, label = models[type]
        stmt = select(model).where(model.course_id == course_id)  # type: ignore[attr-defined]
        if type == "slide_deck":
            stmt = stmt.where(CourseMaterial.material_type == MaterialType.SLIDES)
        items = {i.id: i for i in session.exec(stmt).all()}
        if len(order) != len(set(order)):
            raise McpToolError("order contains duplicate IDs.")
        unknown = [i for i in order if i not in items]
        missing = [i for i in items if i not in order]
        if unknown or missing:
            raise McpToolError(
                f"order must contain exactly all {label} of the course. "
                f"Unknown IDs: {unknown or '–'}; missing IDs: {missing or '–'}."
            )
        for idx, item_id in enumerate(order):
            items[item_id].display_order = idx
            session.add(items[item_id])
        session.commit()
        if order:
            # Quiet live update: open pages fetch the new order
            # (origin_type="reorder"); for references the numbers change too.
            notify.push_content_updated(session, course_id, type, order[0], origin_type="reorder")
        return _json({"type": type, "order": order, "note": f"Order of {label} updated."})


def _validate_deadline(deadline: Optional[str]) -> None:
    if not deadline:
        return
    try:
        datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    except ValueError:
        raise McpToolError(
            f"deadline is not a valid ISO date ('2025-02-15T23:59'): {deadline!r}"
        )


def _normalize_deadline_mcp(deadline: Optional[str]) -> Optional[str]:
    """Deadline → ISO UTC (Z). Without a zone marker the campus zone
    (Europe/Berlin) applies — the agent supplies local wall-clock times."""
    if not deadline:
        return None
    try:
        return deadline_from_local(deadline)
    except (ValueError, KeyError):
        raise McpToolError(f"deadline cannot be interpreted: {deadline!r}")


def _mc_data_from_questions(existing: Optional[str], questions: list[dict]) -> dict:
    """Question list → validated mc_data dict. penalty_enabled is taken from the
    existing mc_data (new task → False)."""
    penalty = False
    if existing:
        try:
            penalty = bool(json.loads(existing).get("penalty_enabled", False))
        except (json.JSONDecodeError, TypeError):
            pass
    try:
        return parse_mc_data(json.dumps(
            {"penalty_enabled": penalty, "questions": questions}, ensure_ascii=False
        ))
    except McValidationError as e:
        raise McpToolError(f"Invalid multiple-choice questions: {e}")


@mcp_tool
async def create_task(
    course_id: int,
    type: str,
    title: str,
    description: str,
    ctx: Context,
    model_solution: Optional[str] = None,
    max_points: Optional[int] = None,
    max_attempts: Optional[int] = None,
    deadline: Optional[str] = None,
    text_template: Optional[str] = None,
    mc_questions: Optional[list[dict]] = None,
    applet_src: Optional[str] = None,
    files: Optional[list[dict]] = None,
    folders: Optional[dict] = None,
    env: Optional[dict] = None,
    workspace_image: Optional[str] = None,
    workspace_engines: Optional[list[str]] = None,
    is_visible: bool = False,
    version_label: Optional[str] = None,
) -> str:
    """Creates a new exercise task at the END of the course's task list.

    type = "text" (classic task, submission as text), "mc" (multiple
    choice with immediate feedback), "upload" (submission as file/zip —
    set the template and sample solution file afterwards with set_upload_task_file)
    or "extern" (graded outside the system, e.g. talk
    or grade transfer — students submit NOTHING; grading
    is done by the tutor/prof in the course web UI) or "applet" (an
    interactive HTML applet grades by itself and submits via
    AICampus.submit({points, feedback}) — create the applet beforehand with
    create_applet, task mode see markdown_manual("applet");
    keep the task description as SHORT as possible, the applet itself self-explanatory)
    or "workspace" (coding task: students work in their own Docker
    container with files + shell scripts; graded via test scripts + LLM —
    READ workspace_manual() FIRST and pick workspace_image/workspace_engines
    via list_workspace_environments).

    description / text_template / model_solution: AICampus Markdown as
    in the script (details: markdown_manual("script")) — **bold**, lists,
    $math$, $$formula$$, tables, ```mermaid``` graphs, media from
    list_media. Cross-references to script/references as NORMAL RUNNING TEXT
    (never in backticks): @fig:/@eq:/@code:/@box:/@tab:/@sec:/@cite: — ONLY
    labels/keys that actually exist in the course (read them first, e.g. via
    read_script_section); do NOT create new
    fig/eq/code/box/tab labels in the task itself.
    model_solution: ALWAYS incl. grading criteria (max. max_points
    points; only points that are evident from the task description);
    visible to students only after submission.
    text_template (type="text" only): answer scaffold for the students
    (cloze text, table, …) — only if a scaffold makes sense; the
    sample solution shows the completely filled-in template. With
    type="upload", model_solution serves as the grading criteria text;
    the actual sample solution is a FILE (set_upload_task_file,
    kind="solution").
    applet_src (type="applet" only, required): URL of the HTML applet from
    list_media/create_applet, optionally with parameters as a hash, e.g.
    "/media/3/ab12.html#level=2" (in the applet: AICampus.params.level) —
    this way one applet can be reused for several tasks/levels.
    The applet supplies the points (0…max_points). model_solution optional (e.g.
    solution path/strategy).
    max_points: required for type="text"/"upload"/"extern"/"applet"; for type="mc"
    it is derived from the sum of the question points (a given value is
    ignored).
    mc_questions (type="mc" only, required): list of questions in the format
    {"question": str, "points": int ≥ 0, "multi_select": bool (default false),
     "options": [{"text": str, "correct": bool, "feedback": str (optional),
                  "feedback_wrong": str (optional, for multi_select)}]}
    Rules: at least 2 options per question; multi_select=false → exactly ONE
    correct option; multi_select=true → at least 1 correct AND at least 1
    wrong; at least 1 point in total.
    files / folders / env / workspace_image / workspace_engines
    (type="workspace" only; format + conventions: workspace_manual()):
    files = [{"path": "main.py", "content": "...", "access": null|"readonly"|"hidden"}]
    (max. 20 per call); binary/other files (images, small datasets, PDFs):
    {"path": …, "url": "https://…" or "data:…;base64,…"} instead of "content"
    (max. 50 MB per file; large public datasets better via .init.sh), folders = {"data": "readonly", ".solution": "hidden"},
    env = {"workspace_timeout": s, "workspace_cpu": n, "workspace_memory": GB,
    "workspace_disk_quota": GB, "workspace_internet": bool, "workspace_main_file": path},
    workspace_image = image spec name, workspace_engines = [engine name] (both required).
    max_attempts: max. number of attempts (optional, omitted =
    unlimited). deadline: "2025-02-15T23:59" (optional; without time zone
    = campus zone Europe/Berlin, stored internally in UTC).
    is_visible: visible to students (default: False = draft — only set to True
    once the task is finished). version_label: optional short
    label for the initial version (default "Created")."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_task")
        if type not in ("text", "mc", "upload", "extern", "applet", "workspace"):
            raise McpToolError(
                "type must be 'text', 'mc', 'upload', 'extern', 'applet' or 'workspace'.")
        ws = await _workspace_changes(files=files, folders=folders, env=env,
                                workspace_image=workspace_image,
                                workspace_engines=workspace_engines)
        if type == "workspace":
            if not ws.get("workspace_image") or not ws.get("workspace_engines"):
                raise McpToolError(
                    "type='workspace' requires workspace_image and workspace_engines "
                    "(choose via list_workspace_environments).")
            # check names BEFORE creating the task (no half-created task)
            _check_workspace_names(session, course_id, ws)
        elif ws:
            raise McpToolError(
                "files/folders/env/workspace_image/workspace_engines are only allowed "
                "for type='workspace'.")
        if not (title or "").strip():
            raise McpToolError("The title must not be empty.")
        if not (description or "").strip():
            raise McpToolError("The task description (description) must not be empty.")
        _validate_deadline(deadline)
        if max_attempts is not None and max_attempts < 1:
            raise McpToolError("max_attempts must be ≥ 1 (omitted = unlimited).")
        if max_points is not None and max_points < 0:
            raise McpToolError("max_points must be ≥ 0.")
        mc_data = None
        if type == "mc":
            if text_template is not None:
                raise McpToolError("text_template is only allowed for type='text'.")
            if not (isinstance(mc_questions, list) and mc_questions):
                raise McpToolError("type='mc' requires mc_questions (list of at least one question).")
            mc_data = _mc_data_from_questions(None, mc_questions)
        else:
            if mc_questions is not None:
                raise McpToolError("mc_questions is only allowed for type='mc'.")
            if type in ("upload", "extern", "applet", "workspace") and text_template is not None:
                raise McpToolError("text_template is only allowed for type='text'.")
            if max_points is None:
                raise McpToolError(f"type='{type}' requires max_points.")
        if type == "applet":
            if not (applet_src or "").strip():
                raise McpToolError("type='applet' requires applet_src (e.g. /media/3/<file>.html#level=1).")
            try:
                applet_src = applet_task_service.normalize_applet_src(session, course_id, applet_src)
            except applet_task_service.AppletTaskError as e:
                raise McpToolError(str(e))
        elif applet_src is not None:
            raise McpToolError("applet_src is only allowed for type='applet'.")
        max_order = session.exec(
            select(func.max(Task.display_order)).where(Task.course_id == course_id)
        ).one()
        task = Task(
            course_id=course_id,
            title=title.strip(),
            task_type=TaskType(type),
            description=description.strip(),
            model_solution=(model_solution or "").strip() or None,
            max_points=mc_total_points(mc_data) if mc_data else max_points,
            max_attempts=max_attempts,
            deadline=_normalize_deadline_mcp(deadline),
            text_template=((text_template or "").strip() or None) if type == "text" else None,
            applet_src=applet_src if type == "applet" else None,
            is_visible=bool(is_visible),
            display_order=(max_order or 0) + 1,
            created_by=user.id,  # type: ignore[arg-type]
        )
        if mc_data:
            task.mc_data = json.dumps(mc_data, ensure_ascii=False)
        session.add(task)
        session.commit()
        session.refresh(task)
        sync_media_usages(session, course_id)
        ws_result: dict = {}
        if type == "workspace":
            # stale-dir protection (task ID reuse) — like the web UI
            import shutil
            shutil.rmtree(task_workspace_dir(task.id), ignore_errors=True)
            try:
                ws_result = apply_workspace_changes(session, task, ws, strict=True)
                workspace_service.ensure_system_stubs(session, task)
            except ValueError as e:
                raise McpToolError(
                    f"Task {task.id} created, but the workspace setup failed: {e} — "
                    "fix it with edit_task.")
        version_service.mark_created(session, user, "task", int(task.id), name=version_label)
        return _json({
            "id": task.id,
            "title": task.title,
            "type": task.task_type.value,
            "max_points": task.max_points,
            "display_order": task.display_order,
            "visible": task.is_visible,
            "note": (
                "Task created at the end of the task list. "
                + ("Visible to students." if task.is_visible
                   else "NOT yet visible to students (draft) — release it in the course web UI once finished.")
                + (" Set the template and sample solution file with set_upload_task_file."
                   if task.task_type.value == "upload" else "")
                + (" Graded externally: tutor/prof assigns points + feedback in the course web UI (no submission, no LLM grading)."
                   if task.task_type.value == "extern" else "")
                + (" The applet grades by itself (AICampus.submit({points, feedback}))."
                   if task.task_type.value == "applet" else "")
                + (" Workspace: files saved; sync + init build run in the background "
                   "(status: read_task → workspace.sync). Test the sample solution in the "
                   "web UI (🧪 Test sample solution)."
                   if type == "workspace" else "")
            ),
            **({"workspace": _ws_summary(ws_result)} if ws_result else {}),
        })


@mcp_tool
async def edit_task(
    course_id: int,
    ref: Union[int, str],
    ctx: Context,
    title: Optional[str] = None,
    description: Optional[str] = None,
    model_solution: Optional[str] = None,
    max_points: Optional[int] = None,
    max_attempts: Optional[int] = None,
    deadline: Optional[str] = None,
    hints_enabled: Optional[bool] = None,
    is_visible: Optional[bool] = None,
    text_template: Optional[str] = None,
    mc_questions: Optional[list[dict]] = None,
    applet_src: Optional[str] = None,
    files: Optional[list[dict]] = None,
    delete_files: Optional[list[str]] = None,
    folders: Optional[dict] = None,
    env: Optional[dict] = None,
    workspace_image: Optional[str] = None,
    workspace_engines: Optional[list[str]] = None,
    version_label: Optional[str] = None,
) -> str:
    """Edits an existing exercise task. ref = task ID or
    exact title (list: course_overview); read the task first with read_task.
    The task type can NOT be changed. Same
    content rules as create_task (AICampus Markdown, sample solution with
    grading criteria, cross-references only with labels that actually
    exist).

    All parameters optional — only the given fields are changed:
    - title / description: new value
    - model_solution: new sample solution ("" = remove)
    - max_points: only for text tasks; for MC tasks it is derived from the
      sum of the question points (→ specify mc_questions)
    - max_attempts / hints_enabled / is_visible: new value
    - deadline: new ISO date ("" = remove; without time zone = campus zone Europe/Berlin)
    - text_template: only for text tasks ("" = remove)
    - mc_questions: only for MC tasks — COMPLETE replacement of the questions
      (format as in create_task)
    - applet_src: only for applet tasks — applet URL incl. optional
      #parameter hash (e.g. "/media/3/ab12.html#level=3")
    - files / delete_files / folders / env / workspace_image / workspace_engines:
      only for workspace tasks (rules: workspace_manual()). files: ONLY new or
      changed files — full text via "content", a download via "url"
      (https:// or data: URL, e.g. binary files), or local changes via
      "edits": [{"op": "replace_span", "old": "...", "new": "..."}]
      (read the file first: read_workspace_file). delete_files: list of paths;
      a trailing "/" ("data/") deletes the whole folder incl. contents.
      Access classes: per file "access": "readonly" | "hidden" | "edit"
      ("edit" = remove the file's own class → editable unless a parent folder
      is stricter); an entry with ONLY path + access changes the class of an
      existing file without touching its content. folders: {path:
      "readonly"|"hidden"|"edit"} ("edit" = remove the folder's class).
      The strictest class of file + parent folders wins; system scripts
      (run.sh/test.sh 🔒, .init.sh/.test_private.sh/… 👤) are fixed.
      env: only the keys to change.

    After the edit, the version "MCP Edit" (new state) is created
    automatically — the previous state is the version before it
    (undo: list_versions + restore_version). version_label: optional
    short label for the created version (e.g. "Question 2 added");
    default "MCP Edit"."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="edit_task")
        task = _resolve(session, Task, course_id, ref, "Task")
        params = (
            title, description, model_solution, max_points, max_attempts,
            deadline, hints_enabled, is_visible, text_template, mc_questions, applet_src,
            files, delete_files, folders, env, workspace_image, workspace_engines,
        )
        if all(p is None for p in params):
            raise McpToolError(
                "Nothing to change: specify at least one field (title, description, "
                "model_solution, max_points, max_attempts, deadline, hints_enabled, "
                "is_visible, text_template, mc_questions, applet_src, files, delete_files, "
                "folders, env, workspace_image, workspace_engines)."
            )
        _secure_old_state(session, user, "task", int(task.id))
        _validate_deadline(deadline)
        if max_attempts is not None and max_attempts < 1:
            raise McpToolError("max_attempts must be ≥ 1 (omitted = unlimited).")
        if max_points is not None and max_points < 0:
            raise McpToolError("max_points must be ≥ 0.")
        if title is not None and not title.strip():
            raise McpToolError("The title must not be empty.")
        if description is not None and not description.strip():
            raise McpToolError("The task description must not be empty.")
        ttype = task.task_type
        if text_template is not None and ttype != TaskType.TEXT:
            raise McpToolError("text_template is only allowed for text tasks.")
        if mc_questions is not None and ttype != TaskType.MC:
            raise McpToolError("mc_questions is only allowed for MC tasks.")
        if applet_src is not None and ttype != TaskType.APPLET:
            raise McpToolError("applet_src is only allowed for applet tasks.")
        ws = await _workspace_changes(files=files, delete_files=delete_files, folders=folders,
                                env=env, workspace_image=workspace_image,
                                workspace_engines=workspace_engines)
        if ws and ttype != TaskType.WORKSPACE:
            raise McpToolError(
                "files/delete_files/folders/env/workspace_image/workspace_engines are only "
                "allowed for workspace tasks.")
        if ws:
            _check_workspace_names(session, course_id, ws)
        if max_points is not None and ttype == TaskType.MC:
            raise McpToolError(
                "For MC tasks, max_points is derived from the sum of the question points "
                "— specify mc_questions instead of max_points."
            )
        changed: list[str] = []
        if title is not None:
            task.title = title.strip()
            changed.append("title")
        if description is not None:
            task.description = description.strip()
            changed.append("description")
        if model_solution is not None:
            task.model_solution = model_solution.strip() or None
            changed.append("model_solution")
        if max_points is not None:
            task.max_points = max_points
            changed.append("max_points")
        if max_attempts is not None:
            task.max_attempts = max_attempts
            changed.append("max_attempts")
        if deadline is not None:
            task.deadline = _normalize_deadline_mcp(deadline)
            changed.append("deadline")
        if hints_enabled is not None:
            task.hints_enabled = bool(hints_enabled)
            changed.append("hints_enabled")
        if is_visible is not None:
            task.is_visible = bool(is_visible)
            changed.append("is_visible")
        if text_template is not None:
            task.text_template = text_template.strip() or None
            changed.append("text_template")
        if mc_questions is not None:
            if not (isinstance(mc_questions, list) and mc_questions):
                raise McpToolError("mc_questions must be a list of at least one question.")
            mc_data = _mc_data_from_questions(task.mc_data, mc_questions)
            task.mc_data = json.dumps(mc_data, ensure_ascii=False)
            task.max_points = mc_total_points(mc_data)
            changed.append("mc_questions")
        if applet_src is not None:
            try:
                task.applet_src = applet_task_service.normalize_applet_src(session, course_id, applet_src)
            except applet_task_service.AppletTaskError as e:
                raise McpToolError(str(e))
            if not task.applet_src:
                raise McpToolError("applet_src must not be empty for applet tasks.")
            changed.append("applet_src")
        ws_result: dict = {}
        if ws:
            try:
                ws_result = apply_workspace_changes(session, task, ws, strict=True)
            except ValueError as e:
                raise McpToolError(str(e))
            changed += [k for k in ws if k not in ("files", "delete_files")]
            changed += ["files"] if (ws_result["written"] or ws_result["edited"]
                                     or ws_result["reclassified"]) else []
            changed += ["delete_files"] if ws_result["deleted"] else []
        task.updated_at = datetime.now(timezone.utc)
        session.add(task)
        session.commit()
        session.refresh(task)
        sync_media_usages(session, course_id)
        version_note = _mcp_version_note(session, user, "task", int(task.id), version_label)
        return _json({
            "id": task.id,
            "title": task.title,
            "type": task.task_type.value,
            "max_points": task.max_points,
            "changed": changed,
            **({"workspace": _ws_summary(ws_result)} if _ws_summary(ws_result) else {}),
            **version_note,
        })


@mcp_tool
async def set_upload_task_file(
    course_id: int,
    task_id: int,
    kind: str,
    filename: str,
    source: str,
    ctx: Context,
) -> str:
    """Sets the file of an upload task: template (kind="template",
    downloadable by students to work on) or sample solution
    (kind="solution", only relevant for LLM grading). REPLACES an
    existing file — there is no deletion (setting again =
    overwriting).

    source: the file as TEXT (code/text/Markdown — simply the content)
    OR a data: URL (base64, for binary files and zips) OR a
    public http(s) URL. Max. 200 MB.

    task_id: the upload task (read_task shows the existing file names
    for type="upload"; list: course_overview)."""
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="set_upload_task_file")
        task = _resolve(session, Task, course_id, task_id, "Task")
        if task.task_type.value != "upload":
            raise McpToolError("This is not an upload task (type must be 'upload').")
        if kind not in ("template", "solution"):
            raise McpToolError('kind must be "template" or "solution".')
        try:
            safe_name = upload_service.safe_filename(filename)
        except ValueError:
            raise McpToolError("filename: invalid file name (base name only, without paths).")
        src = (source or "").strip()
        if not src:
            raise McpToolError("source must not be empty.")
        if src.startswith("data:"):
            data = _decode_data_url(src)
        elif src.startswith("workspace:"):
            data = await _ai_workspace_file(src)
        elif src.startswith(("http://", "https://")):
            data = await _fetch_file_bytes(src, UPLOAD_MAX_FILE_BYTES)
        else:
            data = src.encode("utf-8")
        if len(data) > UPLOAD_MAX_FILE_BYTES:
            raise McpToolError(f"File too large (max. {UPLOAD_MAX_FILE_BYTES // (1024 * 1024)} MB).")
        field = "upload_template" if kind == "template" else "upload_solution_file"
        old = getattr(task, field)
        upload_service.save_task_file(int(task.id), safe_name, data)
        if old and old != safe_name:
            upload_service.remove_task_file(int(task.id), old)
        setattr(task, field, safe_name)
        task.updated_at = datetime.now(timezone.utc)
        session.add(task)
        session.commit()
        session.refresh(task)
        # The file may have changed with the same file name →
        # deliberately WITHOUT skip_if_same_as_latest (the field snapshot alone
        # would report a no-op).
        version_service.snapshot_current(
            session, user, "task", int(task.id), name="MCP Edit")
        return _json({
            "id": task.id,
            "kind": kind,
            "filename": safe_name,
            "size": len(data),
            "note": (
                'Created automatically: version "MCP Edit" (new state). Previous '
                "state = the version before it (undo: list_versions + restore_version)."
            ),
        })


@mcp_tool
async def read_upload_task_file(
    course_id: int,
    task_id: int,
    kind: str,
    ctx: Context,
    path: Optional[str] = None,
) -> str:
    """Reads the template (kind="template") or sample solution file
    (kind="solution") of an upload task (content as text, truncated).

    For ZIP files: without path = file list in the archive; with path = content
    of a file from the archive (paths from the list). Tutor/prof only."""
    with Session(engine) as session:
        user, _token, role = _auth(ctx, session, course_id, tool_name="read_upload_task_file")
        if not _is_tutor(role):
            raise McpToolError(
                "Tutor/prof only (students see the template file in the web UI).")
        task = _resolve(session, Task, course_id, task_id, "Task")
        if task.task_type.value != "upload":
            raise McpToolError("This is not an upload task (type must be 'upload').")
        if kind not in ("template", "solution"):
            raise McpToolError('kind must be "template" or "solution".')
        name = task.upload_template if kind == "template" else task.upload_solution_file
        p = upload_service.task_upload_file(int(task.id), name)
        if not p:
            raise McpToolError(
                f"No {kind} file for this task (set it: set_upload_task_file).")
        truncated = False
        if upload_service.is_zip_file(p):
            if not path:
                files = upload_service.list_upload_files(p)
                return _json({
                    "file": name,
                    "type": "zip",
                    "files": [{"path": f["path"], "size": f["size"]} for f in files],
                    "hint": "Read content: path = path from the list.",
                })
            try:
                data = upload_service.read_upload_file(p, path)
            except (ValueError, OSError, zipfile.BadZipFile):
                raise McpToolError(
                    f"File '{path}' not in the archive (list: call without path).")
        else:
            if path:
                raise McpToolError("path is only relevant for ZIP files.")
            data = p.read_bytes()
            if len(data) > 2_000_000:
                data = data[:2_000_000]
                truncated = True
        if b"\x00" in data[:1024]:
            return _json({
                "file": name,
                "path": path,
                "binary": True,
                "note": f"Binary file ({len(data)} bytes) — content not readable as text.",
            })
        text = data.decode("utf-8", errors="replace")
        if len(text) > 100_000:
            text = text[:100_000] + "\n… (truncated) …"
            truncated = True
        return _json({"file": name, "path": path, "truncated": truncated, "content": text})


def _require_prof_for_course_type(type: str, role: CourseRole) -> None:
    if type == "course" and role != CourseRole.PROF:
        raise McpToolError("Only professors may edit course settings (type='course').")


@mcp_tool
async def edit_course(
    course_id: int,
    ctx: Context,
    name: Optional[str] = None,
    short_info: Optional[str] = None,
    description: Optional[str] = None,
    description_edits: Optional[list[dict]] = None,
    teaser_media_id: Optional[int] = None,
    language: Optional[str] = None,
    version_label: Optional[str] = None,
) -> str:
    """Changes the basic course data (professor only). ONLY the
    given fields are changed; all others remain unchanged.

    - name: course title (not empty)
    - short_info: short info (max. 50 characters, e.g. "WS 2025/26"; "" = clear)
    - description: course description in the info tab, AICampus Markdown
      (markdown_manual; "" = clear). To change it, first read the current value
      from course_overview.
    - description_edits: TARGETED edits to the description (instead of
      complete replacement; not together with description) — same ops as
      edit_content (script_section), "heading" = existing heading,
      verbatim:
        {"op": "replace_section", "heading": "## Goals", "content": "…"}
        {"op": "insert_after", "heading": "## Goals", "content": "…"}
        {"op": "delete_section", "heading": "## Old"}
        {"op": "replace_span", "old": "…", "new": "…"}   (easiest for most
        changes; "old" must occur uniquely)
      Failed edits are reported as warnings, the others are
      applied.
    - teaser_media_id: medium ID from list_media (image/video/applet) as
      course teaser; 0 = remove teaser
    - language: course language code (e.g. "en", "de") — language of content
      labels (Fig./Abb., box titles, …) and of AI answers in this course.
      Does NOT translate existing content.

    Before the first change, the initial state is saved as a version;
    after the edit, the version "MCP Edit" (new state) is created
    (undo: list_versions(type="course") + restore_version).
    version_label: optional short label for this version
    (e.g. "Description revised"); default "MCP Edit"."""
    with Session(engine) as session:
        user, _token, role = _auth(ctx, session, course_id, write=True, tool_name="edit_course")
        _require_prof_for_course_type("course", role)
        fields: dict = {}
        if name is not None:
            fields["name"] = name
        if short_info is not None:
            fields["short_info"] = short_info
        course = session.get(Course, course_id)
        warnings = None
        if description is not None:
            if description_edits:
                raise McpToolError("Specify either 'description' (replacement) OR 'description_edits', not both.")
            fields["description"] = description
        elif description_edits:
            try:
                fields["description"], _applied, warnings = apply_content_edits(
                    course.description or "", description_edits)
            except ContentEditError as e:
                raise McpToolError(str(e))
        if teaser_media_id is not None:
            fields["teaser_media_id"] = teaser_media_id or None  # 0 = remove
        if language is not None:
            fields["language"] = language.strip().lower()
        if not fields:
            raise McpToolError(
                "Nothing to change: specify 'name', 'short_info', 'description', "
                "'description_edits', 'teaser_media_id' or 'language'."
            )
        label = (version_label or "").strip()[:200] or "MCP Edit"
        try:
            version = course_service.update_course_settings(session, user, course, fields, label)
        except HTTPException as e:
            raise McpToolError(str(e.detail))
        return _json({
            "course": {
                "course_id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "description": course.description,
                "teaser_media_id": course.teaser_media_id,
            },
            "changed": sorted(fields),
            "warnings": warnings,
            "note": (
                f"Created automatically: version \"{version}\" (new state). Previous state = "
                "the version before it (undo: list_versions + restore_version)."
                if version else _MCP_NOOP_VERSION_NOTE
            ),
        })


@mcp_tool
async def list_versions(
    course_id: int,
    type: str,
    ref: Union[int, str],
    ctx: Context,
) -> str:
    """Version history of a script chapter, slide deck, applet, image,
    task or reference.

    type = "script_section" | "slide_deck" | "applet" | "image" | "task" | "reference"
    | "course" (for reference: ref = reference key or ID; for course = course
    settings (prof only): ref is ignored; otherwise: ID or exact title).
    New element → version "Created"; every MCP edit → version "MCP Edit"
    (new state). To revert: restore the version BEFORE the edit via
    restore_version."""
    with Session(engine) as session:
        user, _token, role = _auth(ctx, session, course_id, write=True, tool_name="list_versions")
        _require_prof_for_course_type(type, role)
        entity = _resolve_editable(session, course_id, ref, type)
        versions = version_service.list_versions(session, user, type, int(entity.id))
        return _json({
            "id": entity.id,
            "title": getattr(entity, "title", None) or entity.name,
            "versions": versions,
            "hint": "Undo: restore_version(course_id, type, ref, version_id).",
        })


@mcp_tool
async def restore_version(
    course_id: int,
    type: str,
    ref: Union[int, str],
    version_id: int,
    ctx: Context,
) -> str:
    """Resets a script chapter, slide deck, applet, image, task, reference or
    the course settings (type="course") to an earlier version (version_id from list_versions; ref/type
    as in list_versions). The old state is applied and saved as a NEW
    version — nothing is lost, rolling back is possible again
    at any time."""
    with Session(engine) as session:
        user, _token, role = _auth(ctx, session, course_id, write=True, tool_name="restore_version")
        _require_prof_for_course_type(type, role)
        entity = _resolve_editable(session, course_id, ref, type)
        v = session.get(ContentVersion, version_id)
        if not v or v.entity_type != type or v.entity_id != entity.id:
            raise McpToolError(f"Version {version_id} does not belong to this element (see list_versions).")
        result = version_service.restore_version(session, user, version_id)
        return _json({
            "message": f"Element '{getattr(entity, 'title', None) or entity.name}' was reset to version {version_id}.",
            "new_version_id": result["id"],
            "note": "The restored state is now the current (newest) version.",
        })


# ─── Calendar (see docs/LLM-plans/course-calendar.md) ─────────────

def _cal_event(session: Session, course_id: int, event_id: int) -> CourseEvent:
    ev = session.get(CourseEvent, event_id)
    if not ev or ev.course_id != course_id:
        raise McpToolError(f"Event {event_id} not found (IDs: list_events).")
    return ev


def _event_zone(name: Optional[str]) -> ZoneInfo:
    try:
        return find_zone(name) if name else ZoneInfo(CAMPUS_TIMEZONE)
    except ValueError:
        raise McpToolError(f"Unknown timezone {name!r} (IANA name expected, e.g. 'Europe/Berlin').")


def _event_json(d: dict, zone: ZoneInfo, series: bool = True) -> dict:
    """calendar_service.event_dict → compact, times in the zone, no empty fields.
    series=False: without the data that is the same for the whole series."""
    def local(iso: str) -> str:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(zone).isoformat(timespec="minutes")

    # all-day = calendar days (end inclusive), never converted
    start, end = (d["start_date"], d["end_date"]) if d["all_day"] else (local(d["start"]), local(d["end"]))
    out = {"id": d["id"], "course_id": d["course_id"], "course_name": d.get("course_name"),
           "title": d["title"], "weekday": datetime.fromisoformat(start).strftime("%A"),
           "start": start, "end": end, "all_day": d["all_day"], "location": d["location"],
           "group_filter": d["group_filter"]}
    if d["repeat_until"]:
        out["occurrence"] = d["occurrence"]
    if series:
        out |= {"color": d["color"], "description": d["description"]}
        if d["repeat_until"]:
            out |= {"repeat_until": d["repeat_until"],
                    "series_start": d["series_start_date"] if d["all_day"] else local(d["series_start"])}
    return {k: v for k, v in out.items() if v is not None and v is not False}


@mcp_tool
async def list_events(ctx: Context, course_id: Optional[int] = None, start: Optional[str] = None,
                      end: Optional[str] = None, limit: int = 20,
                      timezone: Optional[str] = None) -> str:
    """Calendar events, sorted by time: by default the next 20 from now on, in ALL
    courses of the user with ONE call ("When is my next event?"). course_id:
    only this course.

    start / end: period [start, end) as ISO date/time (default: now, 180 days
    from start; for past events set start). limit: max. number of events
    (1–200); more=true in the result = there are further ones.
    timezone: IANA zone of the user (e.g. "America/New_York") for all times in
    the result and for start/end without an offset; pass it if you know it
    (default: Europe/Berlin). The result also contains the current time (now).

    all_day events: start/end are dates (end inclusive). Recurring events
    appear as individual instances (same id, occurrence = week index; edits
    affect the whole series); description, color and series data only at the
    first one. Students only see events for everyone or for their group."""
    zone = _event_zone(timezone)
    with Session(engine) as session:
        user, token, _role = _auth(ctx, session, course_id, tool_name="list_events")
        # own courses only: admins have access to all of them
        courses = [course_id] if course_id is not None else (
            _token_access(session, token).keys() & calendar_service.memberships(session, user).keys())
        now = datetime.now(UTC)
        try:
            s = calendar_service.parse_dt(start or now, zone.key)
            e = calendar_service.parse_dt(end, zone.key) if end else s + timedelta(days=180)
            events = calendar_service.list_events(session, user, courses, s, e)
        except calendar_service.CalendarError as ex:
            raise McpToolError(str(ex))
    limit = max(1, min(limit, 200))
    seen: set[int] = set()
    out = []
    for d in events[:limit]:
        out.append(_event_json(d, zone, series=d["id"] not in seen))
        seen.add(d["id"])
    return _json({
        "timezone": zone.key,
        "now": now.astimezone(zone).strftime("%A %Y-%m-%dT%H:%M%:z"),
        "events": out,
        "more": len(events) > limit,
    })


@mcp_tool
async def create_event(
    course_id: int, title: str, start: str, ctx: Context,
    end: Optional[str] = None, all_day: bool = False,
    repeat_until: Optional[str] = None, location: Optional[str] = None,
    group_filter: Optional[str] = None, color: Optional[str] = None,
    description: Optional[str] = None, timezone: Optional[str] = None,
) -> str:
    """Creates an event in the course calendar (write, tutor/prof). Without end:
    1 hour (or 1 day for all_day).
    Times: ISO, e.g. '2026-10-12T10:15'; without an offset in the zone `timezone`
    (IANA name, default Europe/Berlin); all-day (all_day=True): start/end as date
    'YYYY-MM-DD', end inclusive. repeat_until: weekly recurrence up to
    and including the date (no exceptions — model cancellations via separate series).
    group_filter: free text like the annotation filter of the points overview
    (e.g. 'Group 2'; empty = all students). color: blue (lecture),
    green (exercise), orange (lab), red (exam), gray (other),
    purple, teal, pink. description: Markdown."""
    zone = _event_zone(timezone)
    with Session(engine) as session:
        user, _token, _role = _auth(ctx, session, course_id, write=True, tool_name="create_event")
        data = {"title": title, "start": start, "end": end, "all_day": all_day,
                "repeat_until": repeat_until, "location": location,
                "group_filter": group_filter, "color": color, "description": description}
        try:
            ev = calendar_service.create(session, user, course_id, data, zone.key)
        except calendar_service.CalendarError as ex:
            raise McpToolError(str(ex))
        return _json({"timezone": zone.key, **_event_json(calendar_service.event_dict(ev), zone)})


@mcp_tool
async def edit_event(
    course_id: int, event_id: int, ctx: Context,
    title: Optional[str] = None, start: Optional[str] = None, end: Optional[str] = None,
    all_day: Optional[bool] = None, repeat_until: Optional[str] = None,
    location: Optional[str] = None, group_filter: Optional[str] = None,
    color: Optional[str] = None, description: Optional[str] = None,
    timezone: Optional[str] = None,
) -> str:
    """Changes an event or the whole series (write, tutor/prof). Only
    passed fields are changed (moving an event: pass start AND end); an empty string '' clears an optional
    field (e.g. repeat_until='' ends the recurrence, group_filter='' =
    for everyone). A single instance of a series can NOT be changed
    separately — instead use delete_event(scope='one', occurrence=k) and create the
    changed event via create_event as a single event. Caution:
    after scope='one' deletions a series consists of several entries
    (ids) — check in list_events and edit all parts if needed.
    Times: ISO, e.g. '2026-10-12T10:15'; without an offset in the zone `timezone`
    (IANA name, default Europe/Berlin); all-day (all_day=True): start/end as date
    'YYYY-MM-DD', end inclusive. repeat_until: weekly recurrence up to
    and including the date (no exceptions — model cancellations via separate series).
    group_filter: free text like the annotation filter of the points overview
    (e.g. 'Group 2'; empty = all students). color: blue (lecture),
    green (exercise), orange (lab), red (exam), gray (other),
    purple, teal, pink. description: Markdown."""
    zone = _event_zone(timezone)
    with Session(engine) as session:
        _auth(ctx, session, course_id, write=True, tool_name="edit_event")
        ev = _cal_event(session, course_id, event_id)
        args = {"title": title, "start": start, "end": end, "all_day": all_day,
                "repeat_until": repeat_until, "location": location,
                "group_filter": group_filter, "color": color, "description": description}
        data = {k: v for k, v in args.items() if v is not None}
        try:
            ev = calendar_service.update(session, ev, data, zone.key)
        except calendar_service.CalendarError as ex:
            session.rollback()
            raise McpToolError(str(ex))
        return _json({"timezone": zone.key, **_event_json(calendar_service.event_dict(ev), zone)})


@mcp_tool
async def delete_event(course_id: int, event_id: int, ctx: Context,
                       scope: str = "all", occurrence: int = 0) -> str:
    """Deletes an event (write, tutor/prof). For series: scope='all'
    (whole series, default), 'following' (instance `occurrence` and all
    following ones) or 'one' (only instance `occurrence`; for this the series is
    split into two series if needed → new id, see list_events). occurrence =
    week index from list_events."""
    with Session(engine) as session:
        _auth(ctx, session, course_id, write=True, tool_name="delete_event")
        ev = _cal_event(session, course_id, event_id)
        title = ev.title
        try:
            msg = calendar_service.delete(session, ev, occurrence, scope)
        except calendar_service.CalendarError as ex:
            raise McpToolError(str(ex))
        return _json({"event_id": event_id, "title": title, "result": msg})



# ─── Mount app (stateless Streamable HTTP + OAuth) ─────────────
#
# stateless_http: new session per request, no server-side state —
# fits the flat design (auth comes per request via header anyway).
# DNS rebinding protection is disabled: the actual security layer
# is TLS (nginx) + high-entropy bearer token; browser clients are
# not the target audience of this endpoint.
#
# Auth: OAuth 2.0 authorization code + PKCE (see api/mcp_oauth.py), PAT tokens
# remain usable in parallel via the bearer header.
# Low-level server instead of MCPServer, because the high-level class
# does not accept auth_server_provider and token_verifier together
# (ValueError) — both are needed here, because authorization and
# resource server run in the same app.
MCP_ISSUER = (
    f"https://{PUBLIC_DOMAIN}/mcp"
    if PUBLIC_DOMAIN
    else "http://127.0.0.1:8000/mcp"
)

provider = AICampusAuthProvider()
# RFC 9728: protected resource metadata belongs under the domain root
# (that is where the WWW-Authenticate header points). The sub-app additionally
# copies it under the /mcp prefix (wrong URL, harmless) — main.py attaches
# these routes at the root.
protected_resource_routes = create_protected_resource_routes(
    resource_url=f"{MCP_ISSUER}/",
    authorization_servers=[MCP_ISSUER],
)

# RFC 8414 authorization server metadata: main.py mirrors it via
# create_auth_routes(…) at the domain root (Claude discovery) — the options
# there must stay in sync with the AuthSettings below!

mcp_app_raw = server._lowlevel_server.streamable_http_app(
    streamable_http_path="/",
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    auth=AuthSettings(
        issuer_url=MCP_ISSUER,
        resource_server_url=f"{MCP_ISSUER}/",
        # Our tokens carry no resource claim; verification itself runs
        # via the DB lookups (ProviderTokenVerifier) → no check.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    ),
    token_verifier=ProviderTokenVerifier(provider),
    auth_server_provider=provider,
)


# ─── CORS for browser-based MCP clients (e.g. local LLM web UIs) ───
#
# The SDK only attaches CORS headers to the OAuth metadata/token endpoints, not
# to the Streamable HTTP endpoint itself — browser clients (cross-site origin
# + Authorization header) fail due to the missing preflight + ACAO header.
# Pure ASGI (no BaseHTTPMiddleware): streams SSE without buffering.
# ACAO "*" is safe: without a valid bearer token there is a 401, cookies
# play no role for this endpoint.
_CORS_ALLOW_HEADERS = (
    "authorization, content-type, accept, mcp-session-id, last-event-id, "
    "mcp-protocol-version"
)


def _with_cors(app):
    async def wrapped(scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "OPTIONS":
            async def send_with_cors(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers") or [])
                    headers.append((b"access-control-allow-origin", b"*"))
                    message = {**message, "headers": headers}
                await send(message)
            await app(scope, receive, send_with_cors)
            return
        # Allow requested headers 1:1 (echo) — this way MCP headers work too
        # that we do not need to know individually here.
        requested = next(
            (v.decode() for k, v in scope.get("headers", [])
             if k == b"access-control-request-headers"),
            _CORS_ALLOW_HEADERS,
        )
        await send({
            "type": "http.response.start",
            "status": 204,
            "headers": [
                (b"access-control-allow-origin", b"*"),
                (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
                (b"access-control-allow-headers", requested.encode()),
                (b"access-control-max-age", b"86400"),
            ],
        })
        await send({"type": "http.response.body", "body": b""})

    return wrapped


# mcp_app_raw stays referenced for main.py: the sub-app lifespan
# (session manager task group) must run via the bare SDK app.
mcp_app = _with_cors(mcp_app_raw)
