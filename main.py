"""
AICampus: FastAPI Application Entry Point

Start with:
    uvicorn main:app --reload --host 0.0.0.0 --port 8000

or:
    python -m uvicorn main:app --reload
"""

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Optional, Sequence
import mimetypes
mimetypes.add_type("font/woff2", ".woff2")  # python-slim does not know .woff2 (flag font, main.css)
import logging
import os
import re
import threading
from pathlib import Path
from urllib.parse import quote, urlencode

# Logging konfigurieren
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

import hashlib
import json

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateNotFound
from markupsafe import Markup
from sqlmodel import Session, select

from config import BASE_DIR, DEBUG, LLM_TIMEOUT, PREVIEW_BASE_DOMAIN, PUBLIC_DOMAIN, VAPID_PUBLIC_KEY, push_enabled
from database.base import create_db_and_tables, engine, get_session, migrate_schema
from database.soft_delete import SOFT_DELETE_BYPASS
from database.models import (
    Course,
    CourseDeparture,
    CourseFile,
    CourseInvite,
    CourseMaterial,
    SlideAnnotationShare,
    CourseMedia,
    GalleryItem,
    CourseRole,
    CourseSlidesTheme,
    FeedbackSource,
    ForumChannel,
    ForumMessage,
    GlobalUserRole,
    HintExchange,
    MaterialType,
    Notification,
    ScriptSection,
    Task,
    TaskDraft,
    TaskType,
    User,
    UserCourse,
    Submission,
)
from services.auth_service import can_create_courses, get_current_user, global_role_label, get_optional_user, hash_password, require_course_access
from services.grading_service import max_grading_seconds
from services import i18n
from services.i18n import tr
from services.auth_service import decode_access_token
from services import admin_warnings, ai_token, ai_workspace, analytics, gallery_service, media_service, preview_proxy, timeutil, notifications, username_service
from services.media_service import sync_media_usages
from services.task_release import solution_released
from services.mc_service import (
    McValidationError,
    parse_mc_data,
    student_view as _mc_student_view,
    tutor_view as _mc_tutor_view,
)
from services import image_spec_service
from services import slide_index_service, slide_invite_service
from services import upload_service
from services import applet_task_service
from services import calendar_service, enrollment_service
from services.task_filter import multi_keyword_matches, parse_type_filter
from services import trash_service
from services.workspace_service import workspace_service, prune_backup_loop
from services.slides_service import (
    ASPECT_LABELS,
    ASPECT_RATIOS,
    THEME_TEMPLATES,
    resolve_theme,
    slide_count,
)

from api import i18n as i18n_api
from api import admin, agent_api, ai as ai_api, ai_files, calendar as calendar_api, analytics as analytics_api, auth, course_files as course_files_api, course_members, course_search, course_transfer, dm, forum, gallery as gallery_api, html_export, image_specs, media as media_api, materials as materials_api, mcp_context, mcp_oauth, mcp_server as mcp_server_api, mcp_tokens, notifications as notifications_api, push as push_api, references, review_workspace, script as script_api, script_notes, script_questions, slide_annotations as slide_annotations_api, slides as slides_api, student, tutor, user_settings, versions as versions_api


def _calculate_percentile(my_score: float, other_scores: list[float]) -> int:
    if not other_scores:
        return 100
    below = sum(1 for s in other_scores if s < my_score)
    equal = sum(1 for s in other_scores if s == my_score)
    total = len(other_scores)
    return round((below + 0.5 * equal) / total * 100)


def _get_best_score(subs: Sequence[Submission]) -> float:
    if not subs:
        return 0.0
    latest_sub = subs[0]
    human_points = 0.0
    llm_points = 0.0
    override_exists = False
    for fb in latest_sub.feedback_list:
        if fb.source == FeedbackSource.HUMAN:
            human_points = max(human_points, fb.points_earned)
            override_exists = True
        else:
            llm_points = max(llm_points, fb.points_earned)
    return human_points if override_exists else llm_points


# ═══════════════════════════════════════════════════════════════════
# LIFESPAN: DB-Setup + Admin
# ═══════════════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    """App start: create DB tables + schema migration + admin user if the DB is empty."""
    # MCP sub-app: the Starlette mount does not run the sub-app's lifespan
    # (session manager task group) itself — start/stop it manually here. mcp_app_raw:
    # mcp_app is the CORS wrapper (see api/mcp_server.py), the bare SDK app
    # has to run here.
    async with mcp_server_api.mcp_app_raw.router.lifespan_context(
        mcp_server_api.mcp_app_raw
    ):
        create_db_and_tables()
        migrate_schema()
        migrate_script_sections()
        migrate_forum_channels()
        analytics.prune_old()  # Page-View-Bereinigung (24 Monate)
        # Daily retention periods (page views, trash after 90 days)
        from services.retention import retention_loop
        threading.Thread(target=retention_loop, daemon=True).start()
        # Sleep backup retention (30 days after last activity)
        threading.Thread(target=prune_backup_loop, daemon=True).start()

        # Create admin user if the DB is empty
        with Session(engine) as session:
            admin_exists = session.exec(
                select(User).where(User.username == "admin")
            ).first()

            if not admin_exists:
                _create_admin(session)

            # Kuratierte globale Image-Specs (idempotent)
            image_spec_service.seed_global_specs(session)

        yield


def _create_admin(session: Session):
    """Creates an admin user (admin / admin) for fresh installations."""
    admin = User(
        username="admin",
        email="admin@tutor-system.local",
        name="Administrator",
        role=GlobalUserRole.ADMIN,
        password_hash=hash_password("admin"),
    )
    session.add(admin)
    session.commit()
    logger.info("Admin user 'admin' created (password: admin). Please change it!")


def migrate_script_sections():
    """Migration: old single script material → script chapters.

    The script has since consisted of several Markdown chapters (ScriptSection).
    Idempotent: a no-op without remaining script materials.
    """
    with Session(engine) as session:
        script_materials = session.exec(
            select(CourseMaterial).where(CourseMaterial.material_type == MaterialType.SCRIPT)
        ).all()
        for mat in script_materials:
            existing = session.exec(
                select(ScriptSection).where(ScriptSection.course_id == mat.course_id)
            ).first()
            if existing is None:
                session.add(
                    ScriptSection(
                        course_id=mat.course_id,
                        title=mat.title,
                        content=mat.content or "",
                        is_visible=mat.is_visible,
                        display_order=0,
                        created_by=mat.created_by,
                    )
                )
                session.commit()
            session.delete(mat)
            session.commit()
            media_service.sync_media_usages(session, mat.course_id)
            logger.info(f"Skript-Material '{mat.title}' (Kurs {mat.course_id}) in Kapitel umgewandelt.")


def migrate_forum_channels():
    """Migration: forum channels for data from before channels were introduced.

    Messages without a channel are assigned to a default channel 'Allgemein'
    (created if needed). Idempotent: a no-op without channel-less messages;
    deliberately deleted channels are NOT re-created.
    """
    with Session(engine) as session:
        orphans_by_course: dict[int, list[ForumMessage]] = {}
        for m in session.exec(
            select(ForumMessage).where(ForumMessage.channel_id == None)
        ).all():
            orphans_by_course.setdefault(m.course_id, []).append(m)

        for course_id, orphans in orphans_by_course.items():
            course = session.get(Course, course_id)
            if course is None:
                continue
            ch = session.exec(
                select(ForumChannel).where(ForumChannel.course_id == course_id)
            ).first()
            if ch is None:
                ch = ForumChannel(
                    course_id=course_id,  # type: ignore[arg-type]
                    name=tr("General", lang=course.language),
                    created_by=course.created_by,
                )
                session.add(ch)
                session.commit()
                session.refresh(ch)
            for m in orphans:
                m.channel_id = ch.id
            session.commit()
            logger.info(
                f"{len(orphans)} forum messages (course {course_id}) assigned to the default channel 'Allgemein'."
            )


# ═══════════════════════════════════════════════════════════════════
# APP


app = FastAPI(
    title="AICampus",
    description="AI-gestütztes Tutoring-System für Übungsaufgaben an Universitäten",
    version="0.1.0",
    lifespan=lifespan,
    # API docs (complete schema) public only in debug mode
    docs_url="/docs" if DEBUG else None,
    redoc_url="/redoc" if DEBUG else None,
    openapi_url="/openapi.json" if DEBUG else None,
)

# Templates + Static
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _css_string(value: object) -> Markup:
    """String as a CSS string for `content:` (e.g. @page margin boxes).
    Escape only what CSS requires — non-ASCII stays raw UTF-8 (JSON's
    \\uXXXX, as produced by tojson, is NOT a valid CSS escape; 6-digit
    hex escapes in Chromium accidentally swallow following
    whitespace)."""
    s = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return Markup(f'"{s}"')


templates.env.filters["css_string"] = _css_string
i18n.install_jinja(templates.env)

# ── Static asset caching (Tornado-style) ─────────────────────
# At startup, hash every file in static/ and build a lookup map.
# `asset("css/main.css")` → "/static/css/main.css?v=a1b2c3d4"
# Changing the file content changes the hash → browser fetches fresh.
# Dev mode (AICAMPUS_DEV=1, live code via compose.dev.yml): ?v= comes
# from the file mtime instead of the startup map → every save produces
# a new URL without the app having to restart.

_static_hashes: dict[str, str] = {}
_dev_mode = os.environ.get("AICAMPUS_DEV") == "1"

if (BASE_DIR / "static").exists():
    for root, _dirs, files in os.walk(BASE_DIR / "static"):
        for fname in files:
            fpath = Path(root) / fname
            rel = fpath.relative_to(BASE_DIR / "static")
            h = hashlib.sha256(fpath.read_bytes()).hexdigest()[:8]
            _static_hashes[str(rel).replace("\\", "/")] = h

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


def _asset(path: str) -> str:
    """Tornado-style static_url: append content hash as ?v= query param."""
    key = path.lstrip("/")
    if _dev_mode:
        fpath = BASE_DIR / "static" / key
        if fpath.is_file():
            return f"/static/{key}?v={fpath.stat().st_mtime_ns}"
        return f"/static/{key}"
    v = _static_hashes.get(key)
    if v:
        return f"/static/{key}?v={v}"
    return f"/static/{key}"


templates.env.globals["asset"] = _asset

# Time helper for templates: [data-ts] is converted client-side to local
# time (see base.html); deadlines are normalized (…Z).
templates.env.globals["utc_iso"] = timeutil.utc_iso
templates.env.globals["deadline_iso"] = timeutil.deadline_iso
templates.env.globals["deadline_expired"] = timeutil.deadline_expired

# Web Push (M3): status + public VAPID key for the frontend
# ("Enable push" button in the bell menu + SW registration).
# Evaluating at import is fine: uvicorn restarts on every reload.
templates.env.globals["push_config"] = {
    "enabled": push_enabled(),
    "public_key": VAPID_PUBLIC_KEY if push_enabled() else "",
}


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    """Service worker (M3: Web Push). Must be served at /: only then
    does the SW scope cover the whole app and push/click work everywhere."""
    return FileResponse(BASE_DIR / "static/sw.js", media_type="application/javascript")


def _public_base_url(request: Request) -> str:
    """Public base URL (canonical, og:url, sitemap reference).

    Behind nginx the request arrives with X-Forwarded-Proto — take the scheme
    from it (request.url.scheme would report 'http' here).
    """
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = proto if proto in ("http", "https") else request.url.scheme
    return f"{scheme}://{request.url.netloc}/"


templates.env.globals["public_base_url"] = _public_base_url


_COURSE_PATH_RE = re.compile(r"^/(?:api/(?:student/)?)?courses/(\d+)(?:/|$)")
_TASK_PATH_RE = re.compile(r"^/api/(?:student/)?tasks/(\d+)(?:/|$)")
_QUESTION_PATH_RE = re.compile(r"^/api/script-questions/(\d+)(?:/|$)")


def _request_course_lang(path: str) -> str | None:
    """Course language from the URL (content labels, LLM output language)."""
    if m := _COURSE_PATH_RE.match(path):
        return i18n.course_language(int(m.group(1)))
    if m := _TASK_PATH_RE.match(path):
        return i18n.course_language_of("task", int(m.group(1)))
    if m := _QUESTION_PATH_RE.match(path):
        return i18n.course_language_of("question", int(m.group(1)))
    return None


@app.middleware("http")
async def _ui_language(request: Request, call_next):
    """UI language of the request (services/i18n.py): logged-in users →
    users.ui_language; visitors → `lang` cookie; else browser language."""
    detected = i18n.normalize(request.cookies.get(i18n.LANG_COOKIE)) \
        or i18n.from_accept_language(request.headers.get("accept-language"))
    token = request.cookies.get("access_token")
    payload = decode_access_token(token) if token else None
    uid = payload.get("sub") if payload else None
    i18n.set_lang(i18n.user_lang(uid, detected) if isinstance(uid, int) else detected)
    i18n.set_course_lang(_request_course_lang(request.url.path))
    return await call_next(request)


@app.middleware("http")
async def _no_store_for_html(request: Request, call_next):
    """Never cache HTML pages (not even heuristically).

    The pages carry their JS inline — an old version cached by the browser
    would stay broken until a manual hard reload
    (Cache-Control: no-store makes that obsolete).
    """
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    if "text/html" in ctype and not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def _sliding_session(request: Request, call_next):
    """Sliding session: real activity (page view or writing
    request) extends the login (token renewal max. 1×/h, see
    auth_service.refreshed_token). GET polling deliberately does NOT count —
    a forgotten tab on a pool PC expires after 8 h of inactivity."""
    response = await call_next(request)
    token = request.cookies.get("access_token")
    active = request.method not in ("GET", "HEAD", "OPTIONS") or "text/html" in request.headers.get("accept", "")
    if token and active and response.status_code < 400 and not any(
        c.startswith("access_token=") for c in response.headers.getlist("set-cookie")
    ):
        from services.auth_service import refreshed_token, set_auth_cookie
        new_token = refreshed_token(token)
        if new_token:
            set_auth_cookie(response, new_token)
    return response


@app.middleware("http")
async def _noindex_api_docs(request: Request, call_next):
    """Protect Swagger/ReDoc/OpenAPI from indexing.

    The API docs are publicly reachable; X-Robots-Tag complements the
    Disallow rules in robots.txt (both together are more robust)."""
    response = await call_next(request)
    if request.url.path in ("/docs", "/redoc", "/openapi.json"):
        response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.middleware("http")
async def _cors_for_static_fonts(request: Request, call_next):
    """CORS for static fonts (woff2/woff/ttf/otf).

    Sandboxed applets (opaque origin "null") may load @font-face fonts only with
    Access-Control-Allow-Origin — the only CORS-protected resource type
    applets need (scripts/CSS are not affected). Hence limited to
    font paths only; authenticated responses (e.g. /media/) remain
    untouched.
    """
    response = await call_next(request)
    if request.url.path.startswith("/static/") and re.search(
        r"\.(?:woff2?|ttf|otf)$", request.url.path, re.IGNORECASE
    ):
        response.headers["Access-Control-Allow-Origin"] = "*"
    return response


@app.middleware("http")
async def _page_view_tracking(request: Request, call_next):
    """Usage tracking (in-house): who opened which page when.

    Fills the page_views table for HTML pages of logged-in users
    (filter/classification: services/analytics.py). MUST be registered before
    PreviewSubdomainMiddleware so that the preview proxy stays the
    outermost layer (see services/preview_proxy.py).
    """
    response = await call_next(request)
    try:
        analytics.maybe_track_page_view(request, response)
    except Exception:
        logger.exception("Analytics-Tracking fehlgeschlagen")
    return response


# Security headers (security scan 12/2026). Deliberately in the app instead of
# nginx: preview subdomains bypass PreviewSubdomainMiddleware and
# do NOT get the headers (Jupyter & co. run in an iframe of the main domain).
_SECURITY_HEADERS = {
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Permitted-Cross-Domain-Policies": "none",
    # Camera/microphone is opened by the host page (relay for applets) → self
    "Permissions-Policy": "camera=(self), microphone=(self), geolocation=(), payment=(), "
                          "usb=(), serial=(), bluetooth=(), midi=()",
}
# Base CSP: pages carry their JS inline ('unsafe-inline'), htmx hx-on needs
# 'unsafe-eval'; course content embeds arbitrary https images/iframes.
_PAGE_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob: https://cdn.jsdelivr.net "
    "https://unpkg.com https://cdnjs.cloudflare.com; "
    "style-src 'self' 'unsafe-inline' https:; "
    "img-src 'self' data: blob: https:; media-src 'self' data: blob: https:; "
    "font-src 'self' data: https:; connect-src 'self' https: wss: data: blob:; "
    "frame-src 'self' https: blob: data:; worker-src 'self' blob:; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
)
# Deliberately NO form-action: the MCP OAuth consent (form POST) redirects
# to the client's callback (Claude/ChatGPT, also localhost/custom scheme) —
# Chrome applies form-action to this redirect as well.
# To test a stricter CSP: "Content-Security-Policy-Report-Only".
_PAGE_CSP_HEADER = "Content-Security-Policy"
# Embedded content (sandboxed applets, demo applets, preview in path mode):
# no frame ban and no page CSP.
_EMBEDDED_PREFIXES = ("/media/", "/gallery/media/", "/static/", "/preview/")


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    # Sandboxed applets (origin "null") may load the models
    if request.url.path.startswith("/static/vendor/mediapipe/"):
        response.headers["Access-Control-Allow-Origin"] = "*"
    if "text/html" in response.headers.get("content-type", "") \
            and not request.url.path.startswith(_EMBEDDED_PREFIXES):
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault(_PAGE_CSP_HEADER, _PAGE_CSP)
    return response


# Preview subdomains (raw ASGI middleware for HTTP + WebSocket) —
# MUST be added after the @app.middleware("http") calls so that it is the
# outermost (first running) layer (see services/preview_proxy.py).
app.add_middleware(preview_proxy.PreviewSubdomainMiddleware)


# API-Routes
app.include_router(auth.router)
app.include_router(agent_api.router)  # /api/agent/… (Agent-Callbacks, HMAC)
app.include_router(user_settings.router)
app.include_router(i18n_api.router)  # /api/ui-language, /i18n/<lang>.js
app.include_router(admin.router)
app.include_router(analytics_api.router)
app.include_router(analytics_api.course_router)
app.include_router(image_specs.router)
app.include_router(tutor.router)
app.include_router(course_members.router)
app.include_router(course_search.router)  # /api/courses/{id}/search (Info-Tab-Suche)
app.include_router(calendar_api.router)  # /api/courses/{id}/events, /api/calendar/…, /calendar/{token}.ics
app.include_router(course_files_api.router)  # /api/courses/{id}/files/… (Zusatzmaterialien, Info-Tab)
app.include_router(course_transfer.router)  # /api/courses/{id}/transfer/… (Export/Import)
app.include_router(html_export.router)  # /api/courses/{id}/html-export (HTML-ZIP-Export)
app.include_router(student.router)
app.include_router(review_workspace.router)  # /api/review/… (Review-Workspace)
app.include_router(media_api.router)
app.include_router(gallery_api.router)  # /api/gallery/… (Content Gallery)
app.include_router(materials_api.router)
app.include_router(references.router)
app.include_router(slides_api.router)
app.include_router(slide_annotations_api.router)
app.include_router(script_api.router)
app.include_router(forum.router)
app.include_router(dm.router)  # /api/dm/… (Direktnachrichten + Gruppenchats)
app.include_router(script_questions.router)
app.include_router(script_notes.router)
app.include_router(notifications_api.router)  # /api/notifications/… (in-App-Glocke)
app.include_router(push_api.router)  # /api/push/… (M3: Browser-Push-Subscriptions)
app.include_router(versions_api.router)  # /api/versions/… (Versions-History + Autosave)
app.include_router(ai_api.router)  # /api/ai/… (KI-Assistent: LLM-Proxy)
app.include_router(ai_files.router)  # /api/ai/workspace/… (files of the AI workspace)
app.include_router(mcp_tokens.router)  # /api/mcp-tokens/… (MCP-Token verwalten)
app.include_router(mcp_oauth.router)  # /api/mcp-oauth/… (MCP-OAuth-Grants verwalten)
app.include_router(mcp_context.router)  # /api/mcp/client-context (UI state for get_user_focus)
app.include_router(preview_proxy.router)  # /preview/{task}/{port}/… (same-origin)

# MCP consent page: route must be matched BEFORE the mount
# (Starlette route order — otherwise the mount swallows /mcp/oauth/authorize).
app.include_router(mcp_oauth.consent_router)

# MCP server (streamable HTTP) — bearer token auth (PAT + OAuth), see api/mcp_server.py
# Claude (claude.ai) tries POST /mcp (without trailing slash) — the mount would
# 307-redirect to /mcp/, which Claude does not follow reliably. The route must
# come BEFORE the mount (Starlette: first match). Class instance instead of function:
# Starlette treats only functions/methods as request-response endpoint,
# everything else as ASGI app (double wrapping → TypeError).
from starlette.routing import Route
from pydantic import AnyHttpUrl
from mcp.server.auth.routes import create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

# Create OAuth endpoints (RFC 8414/6749) once: mirror at the domain root
# (Claude strips the /mcp path from the issuer URL and tries root-level
# URLs; a 404 on .../register was the reason "Register automatically"
# failed) and as aliases UNDER the /mcp prefix: ChatGPT
# tries <mcp_url>/.well-known/openid-configuration - the routes must be
# BEFORE the mount, otherwise the sub-app swallows the path (404).
# Same provider -> same clients.
_mcp_auth_routes = create_auth_routes(
    mcp_server_api.provider,
    AnyHttpUrl(mcp_server_api.MCP_ISSUER),
    client_registration_options=ClientRegistrationOptions(enabled=True),
    revocation_options=RevocationOptions(enabled=True),
)
_mcp_metadata = next(
    _r for _r in _mcp_auth_routes if _r.path == "/.well-known/oauth-authorization-server"
)

class _MCPAppNoSlash:
    async def __call__(self, scope, receive, send):
        scope = {**scope, "path": "/", "raw_path": b"/",
                 "root_path": scope.get("root_path", "") + "/mcp"}
        await mcp_server_api.mcp_app(scope, receive, send)

app.router.routes.append(Route("/mcp", _MCPAppNoSlash()))
# Metadata under the MCP URL: OIDC name (ChatGPT) + RFC 8414 name.
app.router.routes.append(Route("/mcp/.well-known/openid-configuration",
                               _mcp_metadata.endpoint, methods=_mcp_metadata.methods))
app.router.routes.append(Route("/mcp/.well-known/oauth-authorization-server",
                               _mcp_metadata.endpoint, methods=_mcp_metadata.methods))
app.mount("/mcp", mcp_server_api.mcp_app)

# RFC 9728 protected resource metadata at the domain root: the WWW-Authenticate header
# points there (the sub-app copies the metadata only under the /mcp prefix).
# Claude also tries the variants without trailing slash and the root variant.
for _r in mcp_server_api.protected_resource_routes:
    app.add_route(_r.path, _r.endpoint, methods=_r.methods)
    app.add_route(_r.path.rstrip("/"), _r.endpoint, methods=_r.methods)
    app.add_route("/.well-known/oauth-protected-resource", _r.endpoint, methods=_r.methods)

# OAuth endpoints at the domain root (see above) + AS metadata in the path-suffix
# form (RFC 8414 Section 3.2.3) and under the OIDC name (ChatGPT variant).
for _r in _mcp_auth_routes:
    app.add_route(_r.path, _r.endpoint, methods=_r.methods)
    if _r.path == "/.well-known/oauth-authorization-server":
        app.add_route(_r.path + "/mcp", _r.endpoint, methods=_r.methods)
        app.add_route("/.well-known/openid-configuration", _r.endpoint, methods=_r.methods)
        app.add_route("/.well-known/openid-configuration/mcp", _r.endpoint, methods=_r.methods)


# ═══════════════════════════════════════════════════════════════════
# GLOBAL EXCEPTION HANDLERS
# ═══════════════════════════════════════════════════════════════════

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """401 → redirect to the login page instead of a JSON error."""
    if exc.status_code == 401:
        # Machine-to-machine (agent callback with X-Agent-Token): JSON error,
        # no login redirect (the agent has no browser account).
        if "X-Agent-Token" in request.headers:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=exc.status_code,
                                content={"detail": exc.detail})
        # fetch/XHR to the API: real 401 instead of 302 → /login. Otherwise
        # fetch follows the redirect, gets login HTML with 200 and poll timers
        # keep running forever (base.html: fetch wrapper reacts to 401).
        if request.url.path.startswith("/api/") and "text/html" not in request.headers.get("accept", ""):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=401, content={"detail": exc.detail})
        # Remember the target URL so we return to it after login
        # (excluding login/signup itself and API calls).
        next_url = ""
        if request.url.path not in ("/login", "/signup") and not request.url.path.startswith("/api/"):
            next_url = request.url.path
            if request.url.query:
                next_url += f"?{request.url.query}"
        login_url = f"/login?next={quote(next_url, safe='')}" if next_url else "/login"
        # HTMX-Requests: HX-Redirect Header (HTMX folgt automatisch)
        if "HX-Request" in request.headers:
            from fastapi.responses import Response
            return Response(status_code=401, headers={"HX-Redirect": login_url})
        return RedirectResponse(url=login_url, status_code=302)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# ═══════════════════════════════════════════════════════════════════
# WEB-PAGES (HTMX-gerendert)
# ═══════════════════════════════════════════════════════════════════

def _get_user_courses(user: User, session: Session, include_archived: bool = False) -> list[dict[str, Any]]:
    """Loads a user's courses with role (navbar etc.: without archived)."""
    memberships = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .order_by(UserCourse.id.desc())
    ).all()

    courses = []
    for m in memberships:
        course = session.get(Course, m.course_id)
        if course and not course.deleted_at:
            archived = enrollment_service.is_archived(course)
            if archived and not include_archived:
                continue
            courses.append({
                "id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "language": course.language,
                "role_in_course": m.role_in_course.value,
                "teaser_media_id": course.teaser_media_id,
                "archived": archived,
                "archived_at": course.archived_at.isoformat() if course.archived_at else "",  # str: Liste geht per tojson ins JS
            })
    return courses


def _discover_courses(user: User, session: Session) -> list[dict[str, Any]]:
    """"Discover courses": released courses without own membership
    + courses the user has left (re-joining is always possible)."""
    member_ids = set(session.exec(select(UserCourse.course_id).where(UserCourse.user_id == user.id)).all())
    former_ids = set(session.exec(
        select(CourseDeparture.course_id).where(CourseDeparture.user_id == user.id)
    ).all())
    candidates = session.exec(
        select(Course).where((Course.enroll_open == True) | (Course.id.in_(former_ids)))  # noqa: E712
    ).all()
    out = []
    for c in candidates:
        if c.id in member_ids or c.deleted_at or enrollment_service.is_archived(c):
            continue
        is_former = c.id in former_ids
        if not is_former and not enrollment_service.can_enroll(c):
            continue
        count = enrollment_service.student_count(session, c.id)
        out.append({
            "id": c.id,
            "name": c.name,
            "short_info": c.short_info,
            "language": c.language,
            "description": (c.description or "")[:500],
            "teaser_media_id": c.teaser_media_id,
            "profs": _course_profs(session, c.id),
            "student_count": count,
            "max_participants": c.max_participants,
            "is_full": c.max_participants is not None and count >= c.max_participants,
            "enroll_until": c.enroll_until,
            "is_former": is_former,
        })
    out.sort(key=lambda d: d["name"].casefold())
    return out


def _user_ctx(user: User, role: str) -> dict[str, Any]:
    """Template context for current_user (navbar + page header).

    Contains the profile picture (avatar) if set — central format for
    all pages so templates do not have to be built twice.
    """
    return {
        "id": user.id,
        "username": user.username,
        "name": user.name,
        "role": role,
        "avatar": media_service.avatar_url(user.avatar),
        "has_avatar": bool(user.avatar),
        "ai_chat": bool(PUBLIC_DOMAIN) and ai_token.ai_allowed(user),
        "ai_files": ai_workspace.allowed(user),
    }


def _course_profs(session: Session, course_id: int) -> list[dict[str, str]]:
    """All PROFs of a course with profile picture (discover courses)."""
    return [
        {"name": u.name or u.username, "avatar": media_service.avatar_url(u.avatar)} for u in session.exec(
            select(User).join(UserCourse, UserCourse.user_id == User.id)
            .where(UserCourse.course_id == course_id)
            .where(UserCourse.role_in_course == CourseRole.PROF)
        ).all()
    ]


def _course_teaser(session: Session, course: Course) -> dict | None:
    """Teaser medium of the course ({url, mime_type, media_type}) or None."""
    if not course.teaser_media_id:
        return None
    m = session.get(CourseMedia, course.teaser_media_id)
    if not m or m.deleted_at:
        return None
    return {
        "id": m.id,
        "url": media_service.media_url(m),
        "mime_type": m.mime_type,
        "media_type": m.media_type,
    }


def _course_tab_context(
    session: Session,
    user: User,
    request: Request,
    course_id: int,
    active_tab: str,
    page_title: str | None = None,
) -> tuple[UserCourse | None, dict[str, Any]]:
    """Shared template context for all course tab pages.

    Loads course + membership, determines the roles and builds the tab bar
    (role visibility regulated centrally — later extensible with script/slides/media).
    Access control (who may open which page)
    remains the route's job: `membership` can be None (e.g. admin
    without membership on the members page).
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    is_admin = user.role == GlobalUserRole.ADMIN
    role = membership.role_in_course if membership else None
    is_tutor = role in (CourseRole.PROF, CourseRole.TUTOR)
    is_prof = role == CourseRole.PROF

    # Slide decks: for students only if at least one is visible;
    # for tutor/PROF/admin always (possibly with empty state + create CTA)
    slides_decks = session.exec(
        select(CourseMaterial)
        .where(CourseMaterial.course_id == course_id)
        .where(CourseMaterial.material_type == MaterialType.SLIDES)
    ).all()

    # Script chapters: for students only once at least one is released
    visible_sections = session.exec(
        select(ScriptSection)
        .where(ScriptSection.course_id == course_id)
        .where(ScriptSection.is_visible == True)  # noqa: E712
    ).all()

    # Tasks: for students only once at least one is visible
    visible_tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)  # noqa: E712
    ).all()

    # Preview mode: non-member (discover course) sees info + released script/slides.
    # Whether the preview is allowed is checked by the route (enrollment_service.read_access/can_preview).
    preview = membership is None and not is_admin

    # Info: erster Tab, Default-Landing (Mitglieder, Admins, Vorschau)
    tabs: list[dict[str, Any]] = [
        {
            "key": "info",
            "icon": "ℹ️",
            "label": "Info",
            "url": f"/courses/{course_id}/info",
            "active": active_tab == "info",
        }
    ]
    if is_tutor or is_admin or visible_sections:
        tabs.append(
            {
                "key": "script",
                "icon": "📖",
                "label": tr("Lecture notes"),
                "url": f"/courses/{course_id}/script",
                "active": active_tab == "script",
            }
        )
    if is_tutor or is_admin or any(d.is_visible for d in slides_decks):
        tabs.append(
            {
                "key": "slides",
                "icon": "📽️",
                "label": tr("Slides"),
                "url": f"/courses/{course_id}/slides",
                "active": active_tab == "slides",
            }
        )

    if is_tutor or is_admin or visible_tasks:
        tabs.append(
            {
                "key": "tasks",
                "icon": "📝",
                "label": tr("Tasks"),
                "url": f"/courses/{course_id}/tasks",
                "active": active_tab == "tasks",
            }
        )
    if is_tutor:
        tabs.append(
            {
                "key": "overview",
                "icon": "📊",
                "label": tr("Overview"),
                "url": f"/courses/{course_id}/overview",
                "active": active_tab == "overview",
            }
        )
    # Forum: for all course members (student/tutor/PROF) + admins
    if membership is not None or is_admin:
        # Unread counter (sum over all NON-muted channels) as badge on the forum tab
        unread = forum.load_unread_counts(session, course_id, user.id)  # type: ignore[arg-type]
        muted = forum.muted_channel_ids(session, user.id)  # type: ignore[arg-type]
        forum_badge = sum(cnt for ch_id, cnt in unread.items() if ch_id not in muted)
        tabs.append(
            {
                "key": "forum",
                "icon": "💬",
                "label": "Forum",
                "url": f"/courses/{course_id}/forum",
                "active": active_tab == "forum",
                "badge": forum_badge,
            }
        )
    # Members: for all course members (read-only per role) + admins
    if membership is not None or is_admin:
        tabs.append(
            {
                "key": "members",
                "icon": "👥",
                "label": tr("Members"),
                "url": f"/courses/{course_id}/members",
                "active": active_tab == "members",
            }
        )
    if is_tutor or is_admin:
        tabs.append(
            {
                "key": "media",
                "icon": "🖼️",
                "label": tr("Media"),
                "url": f"/courses/{course_id}/media",
                "active": active_tab == "media",
            }
        )
    if is_tutor or is_admin:
        tabs.append(
            {
                "key": "references",
                "icon": "📚",
                "label": tr("References"),
                "url": f"/courses/{course_id}/references",
                "active": active_tab == "references",
            }
        )
    if is_prof or is_admin:
        tabs.append(
            {
                "key": "settings",
                "icon": "⚙️",
                "label": tr("Settings"),
                "url": f"/courses/{course_id}/settings",
                "active": active_tab == "settings",
            }
        )

    if preview:
        tabs = [t for t in tabs if t["key"] in ("info", "script", "slides")]
        # "Join course" right above the tab bar (course/_enroll_button.html)
        enroll = {
            "is_former": enrollment_service.departure(session, user.id, course_id) is not None,
            "is_full": enrollment_service.is_full(session, course),
            "student_count": enrollment_service.student_count(session, course_id),
            "max_participants": course.max_participants,
            "enroll_until": course.enroll_until,
        }

    ctx = {
        "request": request,
        "page_title": page_title or course.name,
        "current_user": _user_ctx(user, role.value if role else user.role.value),
        "courses": _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": is_admin,
        "can_create_courses": can_create_courses(user),
        "preview": preview,
        "enroll": enroll if preview else None,
        "is_archived": enrollment_service.is_archived(course),
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
            "teaser_media_id": course.teaser_media_id,
            "language": course.language,
        },
        "is_tutor": is_tutor,
        "is_prof": is_prof,
        "tabs": tabs,
        "active_tab": active_tab,
        "has_visible_sections": bool(visible_sections),
        "has_visible_tasks": bool(visible_tasks),
    }
    return membership, ctx


@app.get("/")
async def index(
    request: Request,
    session: Session = Depends(get_session),
):
    """Home page: About (guest), login (expired session) or dashboard."""
    # Check whether user is logged in
    token = request.cookies.get("access_token")
    if not token:
        # Guest (never logged in) → About page as landing
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/about", status_code=302)

    try:
        user = await get_current_user(request, session)
    except HTTPException:
        # Invalid token → login
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/login")

    all_courses = _get_user_courses(user, session, include_archived=True)
    courses = [c for c in all_courses if not c["archived"]]          # Navbar + „Meine Kurse“
    archived_courses = sorted((c for c in all_courses if c["archived"]),
                              key=lambda c: c["archived_at"], reverse=True)  # „Vergangene Kurse“
    discover_courses = _discover_courses(user, session)              # „Kurse entdecken“

    # Quick stats for students (only if the user has at least one STUDENT role)
    total_completed = 0
    total_points_earned = 0.0
    total_points_possible = 0
    total_medals = {"bronze": 0, "silver": 0, "gold": 0, "platinum": 0}
    stats_by_course = {}
    student_courses = [
        c for c in all_courses
        if c["role_in_course"] == CourseRole.STUDENT.value
    ]
    if student_courses:
        for c in student_courses:
            course_id = c["id"]
            tasks = session.exec(
                select(Task)
                .where(Task.course_id == course_id)
                .where(Task.is_visible == True)  # noqa: E712
            ).all()
            # Without tasks with points: no progress/points on the course tile
            point_tasks = [t for t in tasks if t.max_points > 0]
            if not point_tasks:
                continue
            course_earned = 0.0
            course_possible = 0
            completed_count = 0
            medals = {"bronze": 0, "silver": 0, "gold": 0, "platinum": 0}
            for task in point_tasks:
                course_possible += task.max_points
                subs = session.exec(
                    select(Submission)
                    .where(Submission.task_id == task.id)
                    .where(Submission.student_id == user.id)
                    .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
                ).all()

                latest = 0.0
                if subs:
                    human_points = 0.0
                    llm_points = 0.0
                    override_exists = False
                    for fb in subs[0].feedback_list:
                        if fb.source == FeedbackSource.HUMAN:
                            human_points = max(human_points, fb.points_earned)
                            override_exists = True
                        else:
                            llm_points = max(llm_points, fb.points_earned)
                    latest = human_points if override_exists else llm_points

                if subs:
                    completed_count += 1
                course_earned += latest

                # Medal count per task
                if task.max_points > 0:
                    pct = latest / task.max_points
                    if pct >= 1.0: medals["platinum"] += 1
                    elif pct >= 0.9: medals["gold"] += 1
                    elif pct >= 0.8: medals["silver"] += 1
                    elif pct >= 0.7: medals["bronze"] += 1

            total_completed += completed_count
            total_points_earned += course_earned
            total_points_possible += course_possible
            for tier in total_medals:
                total_medals[tier] += medals[tier]
            stats_by_course[course_id] = {
                "completed": completed_count,
                "total_tasks": len(point_tasks),
                "earned": course_earned,
                "possible": course_possible,
                "medals": medals,
            }

    pct = 0.0
    if total_points_possible > 0:
        pct = round(total_points_earned / total_points_possible * 100, 1)

    # Show role: admin stays "Admin", user shows the role in the current course
    # On the dashboard (no course) we show the global role
    display_role = global_role_label(user)

    # Course teaser (medium from the course settings) for the course cards
    teaser_ids = [c.get("teaser_media_id") for c in all_courses + discover_courses if c.get("teaser_media_id")]
    teaser_by_course: dict[int, dict] = {}
    if teaser_ids:
        for m in session.exec(select(CourseMedia).where(CourseMedia.id.in_(teaser_ids))).all():
            if not m.deleted_at:
                teaser_by_course[m.course_id] = {
                    "url": media_service.media_url(m),
                    "mime_type": m.mime_type,
                    "media_type": m.media_type,
                }

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "page_title": "Dashboard",
            "current_user": _user_ctx(user, display_role),
            "courses": courses,
            "archived_courses": archived_courses,
            "discover_courses": discover_courses,
            "teaser_by_course": teaser_by_course,
            "selected_course_id": None,
            "is_admin": user.role == GlobalUserRole.ADMIN,
            "can_create_courses": can_create_courses(user),
            "can_use_gallery": gallery_service.can_use_gallery(session, user),
            "total_completed": total_completed,
            "total_points_earned": total_points_earned,
            "total_points_possible": total_points_possible,
            "total_percentage": pct,
            "total_medals": total_medals,
            "stats_by_course": stats_by_course,
        },
    )


@app.get("/login")
async def login_page(request: Request):
    """Login-Seite anzeigen."""
    next_url = request.query_params.get("next", "")
    return templates.TemplateResponse("login.html", {"request": request, "next_url": next_url})


def _oidc_login_ctx() -> dict:
    """Login button info for login.html (Jinja global, also when rendering errors)."""
    from services import oidc_service
    with Session(engine) as s:
        cfg = oidc_service.get_config(s)
    return {"enabled": cfg["enabled"], "label": cfg.get("label", "")}


templates.env.globals["oidc_login"] = _oidc_login_ctx


@app.get("/about")
async def about_page(request: Request, session: Session = Depends(get_session)):
    """Public About page — pitch for lecturers, administration & students.

    Landing page for guests: anyone not logged in lands here via /.
    Logged-in users get the normal nav context.
    """
    ctx: dict[str, Any] = {
        "request": request,
        # og:title of the landing page (the <title> tag comes from the
        # title block in about.html — the two may differ).
        "page_title": tr("AICampus – AI platform for STEM teaching with local LLMs"),
        "page_description": tr(
            "AICampus uses AI to create teaching materials and exercises, grades "
            "submissions automatically and gives students instant feedback — "
            "powered by local LLMs on your own servers, without the cloud."
        ),
    }
    ctx["today_de"] = datetime.now().strftime(tr("%m/%d/%Y"))
    try:
        user = await get_current_user(request, session)
    except HTTPException:
        user = None
    if user:
        display_role = global_role_label(user)
        ctx.update({
            "current_user": _user_ctx(user, display_role),
            "courses": _get_user_courses(user, session),
            "selected_course_id": None,
            "is_admin": user.role == GlobalUserRole.ADMIN,
        })
    return templates.TemplateResponse("about.html", ctx)


@app.get("/u/{username}")
async def user_profile_page(
    username: str,
    request: Request,
    session: Session = Depends(get_session),
):
    """Profile card of a user: /u/<username>.

    Public profile: for everyone, also without login. Private (default): logged-in
    users only see name + picture, guests get a 404 like for unknown users.
    """
    try:
        viewer = await get_current_user(request, session)
    except HTTPException:
        viewer = None
    user = username_service.find_user_by_username(session, username)
    if not user or not (viewer or user.profile_public):
        raise HTTPException(404, tr("User not found."))
    is_own = bool(viewer and viewer.id == user.id)

    ctx: dict[str, Any] = {
        "request": request,
        "page_title": tr("{name} – Profile", name=user.name),
        "page_description": tr(
            "Public profile on AICampus: research interests, theses, hobbies."
        ),
        "profile_user": {
            "id": user.id,
            "username": user.username,
            "name": user.name,
            "avatar": media_service.avatar_url(user.avatar),
        },
        "profile_public": user.profile_public,
        "profile_md": (user.profile or "") if user.profile_public or is_own else "",
        "is_own_profile": is_own,
    }
    if viewer:
        display_role = global_role_label(viewer)
        ctx.update({
            "current_user": _user_ctx(viewer, display_role),
            "courses": _get_user_courses(viewer, session),
            "selected_course_id": None,
            "is_admin": viewer.role == GlobalUserRole.ADMIN,
        })
    return templates.TemplateResponse("profile.html", ctx)


@app.get("/messages", include_in_schema=False)
async def messages_redirect(
    request: Request,
    user: User = Depends(get_current_user),
):
    """Deep link for the DM panel → home page with ?chat=<id>.

    dm-panel.js opens the chat automatically on every panel page; a
    separate /messages page was just noise.
    """
    url = "/" + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(url=url, status_code=302)


@app.get("/datenschutz")
async def datenschutz_page(request: Request, session: Session = Depends(get_session)):
    """Public privacy policy."""
    ctx: dict[str, Any] = {
        "request": request,
        "page_title": tr("Privacy policy – AICampus"),
        "page_description": tr(
            "Which data AICampus processes and why, how usage is logged "
            "and which data protection rights you have."
        ),
        "stand_datum": datetime.now().strftime(tr("%m/%d/%Y")),
    }
    try:
        user = await get_current_user(request, session)
    except HTTPException:
        user = None
    if user:
        display_role = global_role_label(user)
        ctx.update({
            "current_user": _user_ctx(user, display_role),
            "courses": _get_user_courses(user, session),
            "selected_course_id": None,
            "is_admin": user.role == GlobalUserRole.ADMIN,
        })
    return templates.TemplateResponse("datenschutz.html", ctx)


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt(request: Request):
    """Crawler control: index only the public landing page.

    App areas are behind login (crawlers get 302→/login); the
    Disallow rules here prevent crawlers from requesting them anyway.
    """
    return PlainTextResponse(
        "User-agent: *\n"
        "Allow: /\n"
        "\n"
        "# Login/Registrierung + Kurs-Invite (kein Indexierungswert, noindex-Meta in den Templates)\n"
        "Disallow: /login\n"
        "Disallow: /signup\n"
        "Disallow: /join\n"
        "# App-Interna: API, Swagger-Doku, authentifizierte Dateien, Workspace-Previews\n"
        "Disallow: /api/\n"
        "Disallow: /docs\n"
        "Disallow: /redoc\n"
        "Disallow: /openapi.json\n"
        "Disallow: /media/\n"
        "Disallow: /avatars/\n"
        "Disallow: /preview/\n"
        "\n"
        f"Sitemap: {_public_base_url(request)}sitemap.xml\n"
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml(request: Request):
    """Sitemap of the indexable (public) pages.

    For new indexable pages (e.g. published docs) add further
    <url> entries here.
    """
    base = _public_base_url(request)
    lastmod = datetime.now().strftime("%Y-%m-%d")
    return Response(
        content=(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n"
            "  <url>\n"
            f"    <loc>{base}about</loc>\n"
            f"    <lastmod>{lastmod}</lastmod>\n"
            "    <changefreq>monthly</changefreq>\n"
            "    <priority>1.0</priority>\n"
            "  </url>\n"
            "</urlset>\n"
        ),
        media_type="application/xml; charset=utf-8",
    )


async def _do_login(
    username: str,
    password: str,
    session: Session,
    request: Request,
):
    """
    Shared login logic (used by POST /login and POST /api/auth/login).
    """
    username = username.strip()

    if not username or not password:
        return None, tr("Username and password required."), 400

    from services import login_guard
    wait = login_guard.retry_after(request, username)
    if wait:
        return None, tr("Too many failed attempts. Please try again in {n} minutes.", n=wait // 60 + 1), 429

    from services.settings_resolver import get_effective_ldap_config
    from services.auth_service import authenticate_user, create_access_token

    ldap_cfg = get_effective_ldap_config(session)

    user = await authenticate_user(
        username, password, session,
        use_ldap=ldap_cfg["use_ldap"],
        ldap_server=ldap_cfg["ldap_server"],
        ldap_base_dn=ldap_cfg["ldap_base_dn"],
        ldap_bind_dn=ldap_cfg["ldap_bind_dn"],
        ldap_bind_pw=ldap_cfg["ldap_bind_pw"],
        ldap_user_search=ldap_cfg["ldap_user_search"],
    )

    login_guard.record(request, username, success=bool(user))
    if not user:
        return None, tr("Invalid username or password."), 401

    token_data = {"sub": user.id, "username": user.username}
    token = create_access_token(token_data)

    return user, token, 200


@app.post("/login")
async def login_submit(
    request: Request,
    session: Session = Depends(get_session),
):
    """
    Login per Formular-POST (direkt an /login).

    Akzeptiert beide Content-Types:
    - application/x-www-form-urlencoded (normales HTML-Formular)
    - application/json (HTMX, Fetch-API, etc.)
    """
    content_type = request.headers.get("content-type", "")
    next_url = ""

    if "application/json" in content_type:
        # JSON-Body (HTMX / Fetch)
        body: dict = await request.json()
        username = str(body.get("username", ""))
        password = str(body.get("password", ""))
        next_url = str(body.get("next_url", ""))
    else:
        # Form-encoded (normales HTML-Formular)
        form = await request.form()
        username_val = form.get("username", "")
        password_val = form.get("password", "")
        if hasattr(username_val, "read"):
            username = ""
        else:
            username = str(username_val)
        if hasattr(password_val, "read"):
            password = ""
        else:
            password = str(password_val)
        next_url = str(form.get("next_url", ""))

    user, token, status = await _do_login(username, password, session, request)

    if not user:
        return templates.TemplateResponse("login.html", {
            "request": request,
            "error": token,  # Fehlermeldung
            "next_url": next_url,
        }, status_code=status)

    # Redirect to next_url or default
    redirect_to = next_url if next_url else "/"
    # Security check: allow only relative URLs (no external redirects)
    if not redirect_to.startswith("/"):
        redirect_to = "/"

    response = RedirectResponse(url=redirect_to, status_code=303)
    from services.auth_service import set_auth_cookie
    set_auth_cookie(response, token)
    return response


# ─── OIDC (Shibboleth) ─────────────────────────────────────────────
_OIDC_FLOW_COOKIE = "oidc_flow"


def _safe_next(next_url: str) -> str:
    """Relative targets only (no open redirect, not even //host)."""
    return next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"


def _login_error(request: Request, msg: str, status: int = 400):
    return templates.TemplateResponse(
        "login.html", {"request": request, "error": msg}, status_code=status)


@app.get("/auth/oidc/login")
async def oidc_login(request: Request, session: Session = Depends(get_session)):
    """Starts the OIDC login (redirect to the identity provider)."""
    import jwt as pyjwt
    from services import oidc_service
    from services.auth_service import SECRET_KEY, ALGORITHM
    from services.auth_service import DEBUG as _AUTH_DEBUG

    cfg = oidc_service.get_config(session)
    if not cfg["enabled"]:
        return _login_error(request, tr("Sign-in with university ID is not enabled."), 404)
    try:
        meta = await oidc_service.discover(cfg["discovery_url"])
    except Exception as e:
        logger.warning("[OIDC] Discovery fehlgeschlagen: %s", e)
        return _login_error(request, tr("Identity provider currently not reachable."), 502)

    flow = oidc_service.new_flow()
    flow["next"] = _safe_next(request.query_params.get("next", ""))
    redirect_uri = _public_base_url(request).rstrip("/") + oidc_service.CALLBACK_PATH
    response = RedirectResponse(
        oidc_service.authorization_url(meta, cfg, flow, redirect_uri), status_code=302)
    # Flow data signed in the cookie (10 min) — no server state needed
    flow["exp"] = int(datetime.now().timestamp()) + 600
    response.set_cookie(
        _OIDC_FLOW_COOKIE, pyjwt.encode({**flow, "typ": "oidc_flow"}, SECRET_KEY, algorithm=ALGORITHM),
        max_age=600, httponly=True, secure=not _AUTH_DEBUG, samesite="lax", path="/auth/oidc",
    )
    return response


@app.get("/auth/oidc/callback")
async def oidc_callback(request: Request, session: Session = Depends(get_session)):
    """Return from the identity provider: exchange code, create/find user, log in."""
    import jwt as pyjwt
    from services import oidc_service
    from services.auth_service import SECRET_KEY, ALGORITHM, create_access_token, set_auth_cookie

    params = request.query_params
    if params.get("error"):
        logger.info("[OIDC] IdP-Fehler: %s %s", params.get("error"), params.get("error_description"))
        return _login_error(request, tr("Sign-in with university ID was cancelled."))
    try:
        flow = pyjwt.decode(request.cookies.get(_OIDC_FLOW_COOKIE, ""), SECRET_KEY, algorithms=[ALGORITHM])
        if flow.get("typ") != "oidc_flow" or flow.get("state") != params.get("state"):
            raise ValueError("state")
    except Exception:
        return _login_error(request, tr("Sign-in expired — please try again."))

    cfg = oidc_service.get_config(session)
    if not cfg["enabled"]:
        return _login_error(request, tr("Sign-in with university ID is not enabled."), 404)
    redirect_uri = _public_base_url(request).rstrip("/") + oidc_service.CALLBACK_PATH
    try:
        meta = await oidc_service.discover(cfg["discovery_url"])
        claims = await oidc_service.exchange_code(meta, cfg, flow, params.get("code", ""), redirect_uri)
        user = oidc_service.get_or_create_user(session, cfg, claims)
    except oidc_service.OIDCError as e:
        return _login_error(request, str(e), 403)
    except Exception as e:
        logger.exception("[OIDC] Callback fehlgeschlagen: %s", e)
        return _login_error(request, tr("Sign-in with university ID failed."), 502)

    response = RedirectResponse(_safe_next(flow.get("next", "")), status_code=303)
    set_auth_cookie(response, create_access_token({"sub": user.id, "username": user.username}))
    response.delete_cookie(_OIDC_FLOW_COOKIE, path="/auth/oidc")
    return response


@app.get("/signup")
async def signup_page(request: Request, session: Session = Depends(get_session)):
    """Show the signup page. Already logged-in users go straight to the dashboard."""
    try:
        user = await get_current_user(request, session)
    except HTTPException:
        user = None
    if user:
        return RedirectResponse(url="/", status_code=302)

    next_url = request.query_params.get("next", "")
    return templates.TemplateResponse("signup.html", {"request": request, "next_url": next_url})


async def _render_signup_error(
    request: Request,
    error: str,
    next_url: str = "",
    username: str = "",
    name: str = "",
    email: str = "",
):
    """Re-render the signup page with an error message (entered values are kept)."""
    return templates.TemplateResponse("signup.html", {
        "request": request,
        "error": error,
        "next_url": next_url,
        "username": username,
        "name": name,
        "email": email,
    }, status_code=400)


@app.post("/signup")
async def signup_submit(
    request: Request,
    session: Session = Depends(get_session),
):
    """
    Self-service registration for students (role USER only, never admin).

    Accepts both content types like /login:
    - application/x-www-form-urlencoded (normal HTML form)
    - application/json (HTMX, Fetch API, etc.)

    On success: set JWT in cookie and redirect (auto-login).
    """
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body: dict = await request.json()
        username = str(body.get("username", "")).strip()
        name = str(body.get("name", "")).strip()
        email = str(body.get("email", "")).strip()
        password = str(body.get("password", ""))
        next_url = str(body.get("next_url", ""))
    else:
        form = await request.form()

        def _form_str(key: str) -> str:
            val = form.get(key, "")
            return str(val) if not hasattr(val, "read") else ""

        username = _form_str("username").strip()
        name = _form_str("name").strip()
        email = _form_str("email").strip()
        password = _form_str("password")
        next_url = _form_str("next_url")

    # ── Validierung ───────────────────────────────────────────
    if not username or not name or not email or not password:
        return await _render_signup_error(
            request, tr("Please fill in all fields."), next_url, username, name, email)

    if len(password) < 6:
        return await _render_signup_error(
            request, tr("The password must be at least 6 characters long."),
            next_url, username, name, email)

    if "@" not in email:
        return await _render_signup_error(
            request, tr("Please enter a valid email address."),
            next_url, username, name, email)

    if err := username_service.username_error(username):
        return await _render_signup_error(request, err, next_url, username, name, email)

    # Username check (case-insensitive so that e.g. 'Max' and 'max' do not collide)
    if username_service.username_taken(session, username):
        return await _render_signup_error(
            request, tr("Username '{name}' is already taken.", name=username),
            next_url, username, name, email)

    # ── User anlegen (immer Rolle USER, nie Admin) ───────────
    new_user = User(
        username=username,
        email=email,
        name=name,
        role=GlobalUserRole.USER,
        password_hash=hash_password(password),
    )
    session.add(new_user)
    session.commit()
    session.refresh(new_user)
    logger.info(f"[Signup] Neuer User '{username}' (ID {new_user.id}) registriert sich selbst.")

    # ── Auto-login: set JWT in cookie and redirect ─────
    from services.auth_service import create_access_token
    token = create_access_token({"sub": new_user.id, "username": new_user.username})

    redirect_to = next_url if next_url else "/"
    # Security check: allow only relative URLs (no external redirects)
    if not redirect_to.startswith("/"):
        redirect_to = "/"

    response = RedirectResponse(url=redirect_to, status_code=303)
    from services.auth_service import set_auth_cookie
    set_auth_cookie(response, token)
    return response


@app.get("/courses/{course_id}")
async def course_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course start: redirects to the info tab (access check/preview happens there)."""
    return RedirectResponse(url=f"/courses/{course_id}/info", status_code=302)


@app.get("/courses/{course_id}/info", response_class=HTMLResponse)
async def course_info_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Info': teaser + description (for all course members + admins).

    Non-members see a preview (info tab only, without files/search,
    with "Join course") if the course is released or they were
    a member before (enrollment_service.can_preview)."""
    membership, ctx = _course_tab_context(
        session, user, request, course_id, active_tab="info"
    )
    course = session.get(Course, course_id)
    if ctx["preview"] and not enrollment_service.can_preview(session, user, course):
        raise HTTPException(403, tr("You are not a member of this course."))
    ctx["page_title"] = tr("Info — {course}", course=ctx['course']['name'])
    ctx["teaser"] = _course_teaser(session, course)
    ctx["has_course_files"] = not ctx["preview"] and session.exec(
        select(CourseFile.id).where(CourseFile.course_id == course_id)
    ).first() is not None
    ctx["has_events"] = calendar_service.has_visible_events(session, user, course_id, preview=ctx["preview"])
    ctx["can_leave"] = membership is not None and membership.role_in_course == CourseRole.STUDENT
    ctx["calendar_groups"] = calendar_service.course_groups(session, course_id) if (ctx["is_tutor"] or ctx["is_admin"]) else []
    return templates.TemplateResponse("course/info.html", ctx)


@app.get("/api/courses/{course_id}/tasks/list-html")
async def tasks_list_fragment(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Tutor: server-rendered task list fragment (list + empty state).

    Serves the quiet live update of the tutor task list: on content_updated
    the page swaps only this HTML region instead of reloading (search +
    chips are preserved)."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)  # type: ignore[arg-type]
        .where(UserCourse.course_id == course_id)  # type: ignore[arg-type]
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission."))
    tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)  # type: ignore[arg-type]
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all()
    return templates.TemplateResponse(
        "course/task_list_fragment_tutor.html",
        {"request": request, "course": course, "tasks": tasks},
    )


@app.get("/courses/{course_id}/tasks")
async def tasks_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kurs-Tab 'Aufgaben': Aufgaben-Liste (Student- bzw. Tutor-Ansicht)."""
    membership, ctx = _course_tab_context(
        session, user, request, course_id, active_tab="tasks"
    )

    if not membership:
        raise HTTPException(403, tr("You are not a member of this course."))

    # Tasks laden
    tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all()

    # Template depending on role
    is_tutor = membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    template = "course/tasks_tutor.html" if is_tutor else "course/tasks_student.html"

    # For students: only visible tasks, compute my_points and has_feedback per task
    if not is_tutor:
        visible_tasks = [t for t in tasks if t.is_visible]
        if not visible_tasks:
            raise HTTPException(404, tr("No tasks available for this course."))
        task_list = []
        for t in visible_tasks:
            subs = session.exec(
                select(Submission)
                .where(Submission.task_id == t.id)
                .where(Submission.student_id == user.id)
                .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
            ).all()

            human_points = 0.0
            llm_points = 0.0
            override_exists = False
            has_feedback = False
            if subs:
                latest_sub = subs[0]  # newest
                for fb in latest_sub.feedback_list:
                    has_feedback = True
                    if fb.source == FeedbackSource.HUMAN:
                        human_points = max(human_points, fb.points_earned)
                        override_exists = True
                    else:
                        llm_points = max(llm_points, fb.points_earned)
            my_points = human_points if override_exists else llm_points

            task_list.append({
                "id": t.id,
                "title": t.title,
                "task_type": t.task_type.value,
                "max_points": t.max_points,
                "max_attempts": t.max_attempts,
                "attempts_used": len(subs),
                "deadline": t.deadline,
                "my_points": my_points,
                "has_feedback": has_feedback,
                "display_order": t.display_order,
            })
    else:
        task_list = [
            {
                "id": t.id,
                "title": t.title,
                "task_type": t.task_type.value,
                "max_points": t.max_points,
                "max_attempts": t.max_attempts,
                "deadline": t.deadline,
                "my_points": 0,
                "has_feedback": False,
                "is_visible": t.is_visible,
                "display_order": t.display_order,
            }
            for t in tasks
        ]

    ctx["tasks"] = task_list
    return templates.TemplateResponse(template, ctx)


def _render_script_page(session, user, request, course_id, open_section_id=None):
    """Shared rendering of the script tab (also for deep links to individual chapters).

    open_section_id: deep link /script/{section_id} → the template expands the
    chapter client-side (SQ_OPEN_SECTION in script.html).
    """
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="script")
    enrollment_service.read_access(session, user, course_id)  # member or preview

    is_tutor = ctx["is_tutor"] or ctx["is_admin"]
    q = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if not is_tutor:
        q = q.where(ScriptSection.is_visible == True)  # noqa: E712
    sections = session.exec(q.order_by(ScriptSection.display_order.asc())).all()  # type: ignore[attr-defined]
    if not is_tutor and not sections:
        raise HTTPException(404, tr("No lecture notes available for this course."))

    # Embed chapter list + number (role-dependent, like script-refmap) and
    # TOC visibility directly: both are purely position-based
    # (no content scan), so the first paint is correct without an API round trip and without
    # the (slow) script-refmap endpoint.
    ctx["sections"] = [
        {
            "id": s.id,
            "title": s.title,
            "is_visible": s.is_visible,
            "display_order": s.display_order,
            "updated_at": timeutil.utc_iso(s.updated_at),
            "num": i,
        }
        for i, s in enumerate(sections, start=1)
    ]
    ctx["toc_visible"] = bool(session.get(Course, course_id).toc_visible)
    ctx["page_title"] = tr("Lecture notes — {course}", course=ctx['course']['name'])
    ctx["code_editor"] = True  # CodeMirror (Markdown mode) for the chapter editors
    ctx["open_section_id"] = open_section_id
    return templates.TemplateResponse("course/script.html", ctx)


@app.get("/courses/{course_id}/script")
async def script_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Script': several Markdown chapters (shared view; tutor/PROF with editing)."""
    return _render_script_page(session, user, request, course_id)


@app.get("/courses/{course_id}/script/print")
@app.get("/courses/{course_id}/script/html")  # HTML-ZIP-Export (gleiche Seite)
async def script_full_print_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """PDF export of the whole script (table of contents + all chapters).
    Students: only visible chapters, TOC only if released."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    is_admin = user.role == GlobalUserRole.ADMIN
    enrollment_service.read_access(session, user, course_id)  # member or preview
    role = membership.role_in_course if membership else None
    is_tutor = is_admin or role in (CourseRole.PROF, CourseRole.TUTOR)

    q = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if not is_tutor:
        q = q.where(ScriptSection.is_visible == True)
    sections = session.exec(q.order_by(ScriptSection.display_order.asc())).all()  # type: ignore[attr-defined]

    ctx = {
        "request": request,
        "page_title": f"{course.name} - {tr('Lecture notes', lang=course.language)}",
        "current_user": _user_ctx(user, role.value if role else user.role.value),
        "courses": _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": is_admin,
        "can_create_courses": can_create_courses(user),
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
        },
        # Laufkopf/Toolbar-Titel (Vorlage script_print.html)
        # Default-Laufkopf (Titel/Inhaltsverzeichnis); Kapitel-Seiten bekommen
        # per Named Page ihren eigenen (script_full_print.html)
        "section": {"id": 0, "title": tr("Lecture notes", lang=course.language),
                    "header": tr("Table of contents", lang=course.language)},
        "chapter_num": None,
        "back_url": f"/courses/{course_id}/script",
        "chapters": [
            {"id": s.id, "title": s.title, "num": i, "header": tr("Ch. {n} · {title}", lang=course.language, n=i, title=s.title)}
            for i, s in enumerate(sections, 1)
        ],
        "show_toc": is_tutor or bool(course.toc_visible),
        "is_tutor": is_tutor,
        "export_html": request.url.path.endswith("/html"),
    }
    return templates.TemplateResponse("course/script_full_print.html", ctx)


@app.get("/courses/{course_id}/script/{section_id}")
async def script_section_page(
    course_id: int,
    section_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Deep link to a script chapter: renders the script tab and expands the
    chapter via #chapter hash (tracking: page_key 'script_section')."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    section = session.get(ScriptSection, section_id)
    if not section or section.course_id != course_id:
        raise HTTPException(404, tr("Chapter not found."))
    return _render_script_page(session, user, request, course_id, open_section_id=section_id)


@app.get("/courses/{course_id}/script/{section_id}/print")
@app.get("/courses/{course_id}/script/{section_id}/html")  # HTML-ZIP-Export (gleiche Seite)
async def script_section_print_page(
    course_id: int,
    section_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """PDF export of a script chapter: standalone print page (1:1
    rendering as in the script, applets adjustable interactively before export)."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    section = session.get(ScriptSection, section_id)
    if not section or section.course_id != course_id:
        raise HTTPException(404, tr("Chapter not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    is_admin = user.role == GlobalUserRole.ADMIN
    enrollment_service.read_access(session, user, course_id)  # member or preview
    role = membership.role_in_course if membership else None
    is_tutor = is_admin or role in (CourseRole.PROF, CourseRole.TUTOR)
    if not section.is_visible and not is_tutor:
        raise HTTPException(404, tr("Chapter not found."))

    # Chapter number (like script-refmap: role-dependent visibility +
    # display_order) — for the running head in print (margin box, server-side)
    q = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if not is_tutor:
        q = q.where(ScriptSection.is_visible == True)
    sections = session.exec(q.order_by(ScriptSection.display_order.asc())).all()  # type: ignore[attr-defined]
    chapter_num = next((i for i, s in enumerate(sections, 1) if s.id == section_id), None)

    # File name for the PDF save dialog (browser = document.title,
    # set in the template): "Course name - ChapterNo - Chapter title"
    pdf_name_parts = [course.name]
    if chapter_num:
        pdf_name_parts.append(str(chapter_num))
    pdf_name_parts.append(section.title)

    # Fully standalone page (without course tab bar): build context manually
    ctx = {
        "request": request,
        "page_title": " - ".join(pdf_name_parts),
        "current_user": _user_ctx(user, role.value if role else user.role.value),
        "courses": _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": is_admin,
        "can_create_courses": can_create_courses(user),
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
        },
        "section": {
            "id": section.id,
            "title": section.title,
            # Plain text for the running head (margin box does not render HTML math)
            "header": tr("Ch. {n} · {title}", lang=course.language, n=chapter_num, title=section.title) if chapter_num else section.title,
        },
        "chapter_num": chapter_num,
        "is_tutor": is_tutor,
    }
    ctx["export_html"] = request.url.path.endswith("/html")
    return templates.TemplateResponse("course/script_print.html", ctx)


@app.post("/api/analytics/home-tab")
async def track_home_tab_view(
    tab: str,
    user: User = Depends(get_current_user),
):
    """Beacon: home page tab (dashboard/calendar) opened — hash navigation,
    does not reach the server otherwise."""
    if tab in ("dashboard", "kalender", "gallery"):
        analytics.record_page_view(user.id, f"/#{tab}")
    return {"ok": True}


@app.post("/api/analytics/script-section")
async def track_script_section_view(
    course_id: int,
    section_id: int,
    user: User = Depends(get_current_user),
):
    """Beacon (sendBeacon): script chapter was opened — the content is
    lazy-loaded client-side, without this call the tracking would be blind.

    Counts as page view 'script_section' with the deep-link path; server-side
    dedupe (30 s, same path) prevents double counting on deep-link loads.
    """
    analytics.record_page_view(user.id, f"/courses/{course_id}/script/{section_id}")
    return {"ok": True}


def _slides_theme_ctx(session: Session, course_id: int) -> dict:
    """Resolved slide theme for template contexts (slide pages).

    Returns:
      slides_theme        – resolved theme JSON (for JS/modals)
      slides_theme_css    – CSS variables as declarations (for <style>:root{…})
      slides_theme_templates – template defaults (for design modal)
      slides_aspect_ratios  – aspect ratio map key→value (for design modal/JS)
      slides_aspect_labels  – aspect ratio labels (for design modal)
      slides_footer_text  – footer text ("Course — short description")
    """
    row = session.get(CourseSlidesTheme, course_id)
    theme = resolve_theme(row.theme if row else None)
    course = session.get(Course, course_id)

    logo_url = None
    if theme["logo_media_id"]:
        media = session.get(CourseMedia, theme["logo_media_id"])
        if media and media.course_id == course_id and media.media_type == "image":
            logo_url = media_service.media_url(media)

    colors = theme["colors"]
    css = (
        f"--slides-primary: {colors['primary']}; "
        f"--slides-accent: {colors['accent']}; "
        f"--slides-bg: {colors['background']}; "
        f"--slides-text: {colors['text']}; "
        f"--slides-font-scale: {theme['font_scale']}; "
        f"--slides-padding-scale: {theme['padding_scale']}; "
        f"--slides-footer-scale: {theme['footer_scale']}; "
        f"--slides-aspect: {theme['aspect_value']:.4f}; "
        f"--slides-logo-scale: {theme['logo_scale']}"
    )
    if logo_url:
        css += f"; --slides-logo: url(\"{logo_url}\")"

    return {
        "slides_theme": theme,
        "slides_theme_css": css,
        "slides_theme_templates": THEME_TEMPLATES,
        "slides_aspect_ratios": ASPECT_RATIOS,
        "slides_aspect_labels": ASPECT_LABELS,
        "slides_footer_text": (
            f"{course.name} — {course.short_info}" if course and course.short_info
            else course.name if course else ""
        ),
        "slides_has_logo": logo_url is not None,
    }


@app.get("/courses/{course_id}/slides")
async def slides_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Slides': slide decks as tiles (create, present, PDF, design)."""
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="slides")
    enrollment_service.read_access(session, user, course_id)  # member or preview

    is_tutor = ctx["is_tutor"] or ctx["is_admin"]
    decks = session.exec(
        select(CourseMaterial)
        .where(CourseMaterial.course_id == course_id)
        .where(CourseMaterial.material_type == MaterialType.SLIDES)
        .order_by(CourseMaterial.display_order.asc(), CourseMaterial.id.asc())  # type: ignore[attr-defined]
    ).all()
    if not is_tutor:
        decks = [d for d in decks if d.is_visible]
    shared_ids = {r.deck_id for r in session.exec(select(SlideAnnotationShare).where(SlideAnnotationShare.shared == True)).all()}  # noqa: E712

    ctx["decks"] = [
        {
            "id": d.id,
            "title": d.title,
            "is_visible": d.is_visible,
            # Access level: hidden | visible | notes (visible with notes)
            "access": "hidden" if not d.is_visible else ("notes" if d.id in shared_ids else "visible"),
            "slide_count": slide_count(d.content),
            # ISO UTC (…Z): the template outputs it via [data-ts], JS converts
            # client-side to local time. (A datetime here would not be serializable for
            # `decks | tojson` in the extra_Scripts block.)
            "updated_at": timeutil.utc_iso(d.updated_at),
        }
        for d in decks
    ]
    ctx.update(_slides_theme_ctx(session, course_id))
    ctx["page_title"] = tr("Slides — {course}", course=ctx['course']['name'])
    return templates.TemplateResponse("course/slides.html", ctx)


@app.get("/courses/{course_id}/slides/{deck_id}")
async def slides_deck_page(
    course_id: int,
    deck_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Slide-Deck-Ansicht (Vorschau aller Folien + Markdown-Editor)."""
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="slides")
    enrollment_service.read_access(session, user, course_id)  # member or preview

    deck = session.get(CourseMaterial, deck_id)
    if not deck or deck.course_id != course_id or deck.material_type != MaterialType.SLIDES:
        raise HTTPException(404, tr("Slide deck not found."))
    is_tutor = ctx["is_tutor"] or ctx["is_admin"]
    if not deck.is_visible and not is_tutor:
        raise HTTPException(404, tr("Slide deck not found."))
    # Students do not need the editor → straight to the presentation.
    if not is_tutor:
        return RedirectResponse(f"/courses/{course_id}/slides/{deck_id}/present")

    ctx["material"] = {
        "id": deck.id,
        "title": deck.title,
        "material_type": deck.material_type.value,
        "is_visible": deck.is_visible,
        "access": "hidden" if not deck.is_visible else ("notes" if slide_index_service.is_shared(session, deck.id) else "visible"),
    }
    ctx["material_kind"] = MaterialType.SLIDES.value
    ctx["material_label"] = tr("Slides")
    ctx.update(_slides_theme_ctx(session, course_id))
    ctx["page_title"] = f"{deck.title} — {ctx['course']['name']}"
    ctx["code_editor"] = True  # CodeMirror (Markdown mode) for the slide editor
    return templates.TemplateResponse("course/slides_edit.html", ctx)


@app.get("/i/{token}", include_in_schema=False)
async def invite_link(
    token: str,
    request: Request,
    session: Session = Depends(get_session),
    user: Optional[User] = Depends(get_optional_user),
):
    """Invitation link (key I): set guest cookie and redirect to the presentation."""
    inv = slide_invite_service.by_token(session, token)
    headers = {"Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
    if inv is None:
        return templates.TemplateResponse(
            "invite_invalid.html", {"request": request, "page_title": tr("Invalid link")},
            status_code=404, headers=headers)
    deck = session.get(CourseMaterial, inv.deck_id)
    # ?invited=1: students count as viewers and follow automatically (like guests), but stay logged in
    resp = RedirectResponse(f"/courses/{deck.course_id}/slides/{deck.id}/present?invited=1", status_code=302, headers=headers)
    if not slide_invite_service.is_member(session, user, deck.course_id):   # members do not need a guest cookie
        resp.set_cookie(slide_invite_service.COOKIE, token, max_age=slide_invite_service.COOKIE_MAX_AGE,
                        httponly=True, samesite="lax", secure=_public_base_url(request).startswith("https"))
    return resp


@app.get("/courses/{course_id}/slides/{deck_id}/present")
@app.get("/courses/{course_id}/slides/{deck_id}/html")  # HTML-ZIP-Export (gleiche Seite)
async def slides_present_page(
    course_id: int,
    deck_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: Optional[User] = Depends(get_optional_user),
):
    """Presentation (Reveal.js) / PDF export (with ?print-pdf). Guests with invitation link: student view."""
    guest = slide_invite_service.guest_for(request, session, user, course_id, deck_id)
    export_html = request.url.path.endswith("/html")
    if export_html and guest:
        raise HTTPException(404, tr("Slide deck not found."))  # guests: no export
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    deck = session.get(CourseMaterial, deck_id)
    if not deck or deck.course_id != course_id or deck.material_type != MaterialType.SLIDES:
        raise HTTPException(404, tr("Slide deck not found."))

    # Questions/notes in the presentation: course members (+ admins) only, no guests
    qa_member = False
    if guest:
        role, is_admin, is_tutor = None, False, False
    else:
        membership = session.exec(
            select(UserCourse)
            .where(UserCourse.user_id == user.id)
            .where(UserCourse.course_id == course_id)
        ).first()
        is_admin = user.role == GlobalUserRole.ADMIN
        role = membership.role_in_course if membership else None
        is_tutor = is_admin or role in (CourseRole.PROF, CourseRole.TUTOR)
        qa_member = membership is not None or is_admin
        if not deck.is_visible and not is_tutor:
            raise HTTPException(404, tr("Slide deck not found."))

    # Fully standalone page (without course tab bar): build context manually
    ctx = {
        "request": request,
        "page_title": tr("{title} — Presentation", title=deck.title),
        "current_user": None if guest else _user_ctx(user, role.value if role else user.role.value),
        "courses": [] if guest else _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": is_admin,
        "is_guest": bool(guest),
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
        },
        "deck": {
            "id": deck.id,
            "title": deck.title,
            "is_visible": deck.is_visible,
        },
        "is_tutor": is_tutor,
        "qa_member": qa_member,
        "export_html": export_html,
    }
    ctx.update(_slides_theme_ctx(session, course_id))
    return templates.TemplateResponse("course/slides_present.html", ctx)


@app.get("/courses/{course_id}/media")
async def media_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kurs-Tab 'Medien': Medienbibliothek (PROF/TUTOR/Admin)."""
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="media")
    if not (ctx["is_tutor"] or ctx["is_admin"]):
        raise HTTPException(403, tr("Only tutors, lecturers and administrators may manage the media."))
    ctx["page_title"] = tr("Media — {course}", course=ctx['course']['name'])
    ctx["can_use_gallery"] = gallery_service.can_use_gallery(session, user)
    ctx["can_share_gallery"] = ctx["can_use_gallery"] and (ctx["is_prof"] or ctx["is_admin"])
    return templates.TemplateResponse("course/media.html", ctx)


@app.get("/courses/{course_id}/references")
async def references_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kurs-Tab 'Quellen': Quellenbibliothek (PROF/TUTOR/Admin)."""
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="references")
    if not (ctx["is_tutor"] or ctx["is_admin"]):
        raise HTTPException(403, tr("Only tutors, lecturers and administrators may manage the references."))
    ctx["page_title"] = tr("References — {course}", course=ctx['course']['name'])
    return templates.TemplateResponse("course/references.html", ctx)


@app.get("/courses/{course_id}/applets/new")
async def applet_new_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Media studio: generate a new medium (applet/image) (PROF/admin only)."""
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="media")
    if not (ctx["is_tutor"] or ctx["is_admin"]):
        raise HTTPException(403, tr("Only tutors, lecturers and administrators may manage media."))
    ctx["page_title"] = tr("Create media item — {course}", course=ctx['course']['name'])
    ctx["can_use_gallery"] = gallery_service.can_use_gallery(session, user)
    ctx["can_share_gallery"] = ctx["can_use_gallery"] and (ctx["is_prof"] or ctx["is_admin"])
    ctx["media"] = None
    ctx["code_editor"] = True
    ctx["applet_api_script"] = _APPLET_API_SCRIPT
    ctx["applet_csp"] = APPLET_CSP
    return templates.TemplateResponse("course/applet_studio.html", ctx)


@app.get("/courses/{course_id}/applets/{media_id}")
async def applet_edit_page(
    course_id: int,
    media_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Media studio: edit a medium (PROF/admin only)."""
    membership, ctx = _course_tab_context(session, user, request, course_id, active_tab="media")
    if not (ctx["is_tutor"] or ctx["is_admin"]):
        raise HTTPException(403, tr("Only tutors, lecturers and administrators may manage media."))
    media = session.get(CourseMedia, media_id)
    if not media or media.course_id != course_id or media.media_type not in ("applet", "image"):
        raise HTTPException(404, tr("Media item not found."))
    ctx["page_title"] = tr("Edit media item — {course}", course=ctx['course']['name'])
    ctx["can_use_gallery"] = gallery_service.can_use_gallery(session, user)
    ctx["can_share_gallery"] = ctx["can_use_gallery"] and (ctx["is_prof"] or ctx["is_admin"])
    ctx["media"] = media
    ctx["code_editor"] = True
    ctx["applet_api_script"] = _APPLET_API_SCRIPT
    ctx["applet_csp"] = APPLET_CSP
    return templates.TemplateResponse("course/applet_studio.html", ctx)


_APPLET_HEIGHT_SCRIPT = (
    "\n<script>\n"
    "(function () {\n"
    "  var fontsDone = false;\n"
    "  // Measure the NATURAL content height (viewport-independent): body{height:100%}\n"
    "  // applets would otherwise report scrollHeight = their own iframe box (the\n"
    "  // flex:1 region swallows the rest) → the parent sets the box, the\n"
    "  // applet echoes it back (smaller) → feedback loop with a visible\n"
    "  // refit step per round. height:auto is atomic (no paint in between)\n"
    "  // and doesn't change the result for content-driven applets (height:auto).\n"
    "  //\n"
    "  // Preserve the scroll position: height:auto makes the content fit → the\n"
    "  // browser resets scrollTop to 0 (applet would be \"scrolled up\").\n"
    "  function contentH() {\n"
    "    var b = document.body, prev = b.style.height, h,\n"
    "        se = document.scrollingElement, st = se ? se.scrollTop : 0, bt = b.scrollTop;\n"
    "    b.style.height = \"auto\";\n"
    "    h = b.scrollHeight;\n"
    "    b.style.height = prev;\n"
    "    if (se && se.scrollTop !== st) se.scrollTop = st;\n"
    "    if (b.scrollTop !== bt) b.scrollTop = bt;\n"
    "    return h;\n"
    "  }\n"
    "  // Desired height: <meta name=\"aicampus-height\" content=\"450\"> — the\n"
    "  // applet fills the iframe flexibly, the parent sets the height =\n"
    "  // min(desired, available) without measuring (no feedback loop).\n"
    "  var wm = document.querySelector('meta[name=\"aicampus-height\"]'),\n"
    "      wish = wm ? parseFloat(wm.content) || 0 : 0,\n"
    "      lastIH = -1, lastCH = -1, lastIW = -1;\n"
    "  function report() {\n"
    "    // With a desired height do NOT measure (measuring disturbs e.g. internal scrolling).\n"
    "    if (wish) {\n"
    '      try { parent.postMessage({ source: "aicampus-applet", height: wish, wishH: wish, fontsReady: true }, "*"); } catch (e) {}\n'
    "      return;\n"
    "    }\n"
    "    var ch = contentH(), ih = window.innerHeight, iw = window.innerWidth;\n"
    "    // Legacy applets using vh/innerHeight: if the content height grows exactly with\n"
    "    // the iframe height, every parent resize would trigger the next one\n"
    "    // (\"slowly growing iframe\") → freeze the current height as the\n"
    "    // desired height (only at the same width — otherwise content with an\n"
    "    // aspect ratio may legitimately grow too).\n"
    "    if (!wish && lastIH >= 0 && iw === lastIW && ih !== lastIH && ch !== lastCH &&\n"
    "        Math.abs((ch - lastCH) - (ih - lastIH)) <= 2) wish = ih;\n"
    "    lastIH = ih; lastCH = ch; lastIW = iw;\n"
    "    // SILENT until release: the early (fallback-font) heights would trigger\n"
    "    // refits in the parent that the final font-swap reflow corrects again\n"
    "    // (visible scale steps = \"oscillating auto-scale\").\n"
    "    // Irrelevant with a desired height (static value) → report immediately.\n"
    '    if (!fontsDone && !wish) return;\n'
    "    // fillsBox: is the applet FLEXIBLE (body{height:100%})? Then the\n"
    "    // normal scrollHeight is stretched by the viewport floor height\n"
    "    // (> contentH) → the parent may fill the box up to an explicit\n"
    "    // {.height} (max height). Content-driven applets have\n"
    "    // scrollHeight == contentH → they stay at their content height.\n"
    "    var fillsBox = document.body.scrollHeight > ch;\n"
    '    try { parent.postMessage({ source: "aicampus-applet", height: ch, wishH: wish, fillsBox: fillsBox, fontsReady: true }, "*"); } catch (e) {}\n'
    "  }\n"
    "  // Release only once (a) the applet's web fonts are loaded AND (b) the\n"
    "  // height has been stable for 500 ms (after load). Both: stable MAY just\n"
    "  // mean the fonts are still loading (competing with the host page load)\n"
    "  // — and fonts-ready MAY come before the last reflow\n"
    "  // (the glyph swap is a separate layout pass). Cap: 4 s after load\n"
    "  // (hanging font loads must not keep the applet silent; the\n"
    "  // parent has its own caps).\n"
    "  function startStabilize() {\n"
    "    var fontsOk = (!document.fonts || document.fonts.status !== \"loading\"),\n"
    "        last = -1, stable = 0;\n"
    "    function check() {\n"
    "      if (fontsOk && stable >= 5) { clearInterval(iv); fontsDone = true; report(); }\n"
    "    }\n"
    "    if (!fontsOk && document.fonts.ready) {\n"
    "      document.fonts.ready.then(function () {\n"
    "        // Reset the counter: the 500 ms of stability only count AFTER\n"
    "        // the fonts finished (before that \"stable\" just means fallback font).\n"
    "        fontsOk = true; stable = 0; last = -1; check();\n"
    "      });\n"
    "    }\n"
    "    var iv = setInterval(function () {\n"
    "      if (wish) { clearInterval(iv); return; }\n"
    "      var h = contentH();\n"
    "      stable = (h === last) ? stable + 1 : 0;\n"
    "      last = h;\n"
    "      check();\n"
    "    }, 100);\n"
    "    setTimeout(function () { clearInterval(iv); fontsDone = true; report(); }, 4000);\n"
    "  }\n"
    "  // Start on the load event — OR immediately if the document is already\n"
    "  // complete when this script runs. Chromium delays script\n"
    "  // execution in HIDDEN iframes (print: the deck is hidden until doPrint)\n"
    "  // → the script may run AFTER the load event; a plain\n"
    "  // load listener would never fire and the applet would stay silent.\n"
    "  if (document.readyState === \"loading\") {\n"
    "    window.addEventListener(\"load\", startStabilize);\n"
    "  } else { startStabilize(); }\n"
    '  window.addEventListener("resize", report);\n'
    "  if (window.ResizeObserver) { new ResizeObserver(report).observe(document.body); }\n"
    "  report();\n"
    "  // Re-send the confirmation: the parent (slide show) only listens after a short\n"
    "  // deck mount; it could miss the one-time fontsDone signal.\n"
    "  // Unchanged heights don't trigger a refit in the parent (change check).\n"
    "  var _iv = setInterval(report, 250);\n"
    "  setTimeout(function () { clearInterval(_iv); }, 5000);\n"
    "  // PDF capture (chapter PDF export, script_print.html): the parent asks\n"
    '  // via postMessage { source: "aicampus-capture-request", id } for a\n'
    "  // screenshot of the CURRENT applet state (canvas applets: toDataURL,\n"
    "  // DOM applets: html2canvas) and receives the answer\n"
    '  // { source: "aicampus-capture-result", id, dataUrl } (null = error).\n'
    '  window.addEventListener("message", function (e) {\n'
    "    var d = e.data;\n"
    '    if (!d || d.source !== "aicampus-capture-request" || !d.id) return;\n'
    '    // resize: static WebGL applets usually only re-render (if at all) on resize\n'
    '    try { window.dispatchEvent(new Event("resize")); } catch (x) {}\n'
    "    requestAnimationFrame(function () {\n"
    "      var dataUrl = null;\n"
    "      try {\n"
    '        var cs = document.querySelectorAll("canvas");\n'
    "        if (cs.length) {\n"
    "          var best = null, area = 0;\n"
    "          for (var i = 0; i < cs.length; i++) {\n"
    "            var a = cs[i].width * cs[i].height;\n"
    "            if (a > area) { area = a; best = cs[i]; }\n"
    "          }\n"
    '          if (best) dataUrl = best.toDataURL("image/png");\n'
    "        }\n"
    "      } catch (err) { dataUrl = null; }\n"
    "      function done() {\n"
    '        try { parent.postMessage({ source: "aicampus-capture-result", id: d.id, dataUrl: dataUrl || null }, "*"); } catch (x) {}\n'
    "      }\n"
    "      if (dataUrl) { done(); return; }\n"
    '      var s = document.createElement("script");\n'
    '      s.src = "/static/vendor/html2canvas.min.js";\n'
    "      s.onload = function () {\n"
    "        try {\n"
    '          window.html2canvas(document.body, { useCORS: true, backgroundColor: "#ffffff" }).then(function (c) {\n'
    '            try { dataUrl = c.toDataURL("image/png"); } catch (t) { dataUrl = null; }\n'
    "            done();\n"
    "          }).catch(done);\n"
    "        } catch (x) { done(); }\n"
    "      };\n"
    "      s.onerror = done;\n"
    "      document.body.appendChild(s);\n"
    "    });\n"
    "  });\n"
    "})();\n"
    "</script>\n"
)


# Applet API (window.AICampus) — injected into <head> so applet code can use it
# already on load. Host: static/js/applet-task.js.
# State per user (everywhere): loadState() / saveState(state) — the host saves
# on behalf (sandboxed iframe), without a host only in memory.
# Task mode: params (URL hash), task = {mode, maxPoints, attemptsLeft},
# onTask(cb), submit({points, feedback}). Maximize: the applet asks the host
# to lay the iframe over the whole browser window (host: markdown-renderer.js,
# popover/top layer). Host confirms via {source:"aicampus-expanded"} →
# AICampus.expanded + window event "aicampus-expanded". Esc → back.
_APPLET_API_SCRIPT = (
    "<script>\n"
    "(function () {\n"
    "  if (window.__aicampusApi) return;\n"
    "  window.__aicampusApi = true;\n"
    "  var A = window.AICampus = window.AICampus || {};\n"
    "  var inFrame = window.parent !== window;\n"
    "  A.canExpand = inFrame;\n"
    "  A.expanded = false;\n"
    "  A.setExpanded = function (on) {\n"
    '    if (inFrame) try { parent.postMessage({ source: "aicampus-expand", expand: !!on }, "*"); } catch (e) {}\n'
    "  };\n"
    "  A.toggleExpanded = function () { A.setExpanded(!A.expanded); };\n"
    "  // No way out: the CSP does not cover navigation of the iframe itself\n"
    '  if (inFrame && window.navigation) navigation.addEventListener("navigate", function (e) {\n'
    "    var u = new URL(e.destination.url);\n"
    "    if (/^http/.test(u.protocol) && u.origin !== location.origin) e.preventDefault();\n"
    "  });\n"
    "  // Parameters from the URL hash (…/applet.html#level=2&mode=x)\n"
    "  A.params = {};\n"
    "  try { new URLSearchParams(location.hash.slice(1)).forEach(function (v, k) { A.params[k] = v; }); } catch (e) {}\n"
    "  // Task mode (applet task): the host sends aicampus-task-init →\n"
    "  // A.task = {mode: solve|practice|review, maxPoints, attemptsLeft}.\n"
    "  // Without a task (script/slides) A.task stays null, submit = no-op.\n"
    "  A.task = null;\n"
    "  var taskCbs = [], pend = {}, seq = 0, mem = null;\n"
    "  // Callbacks only AFTER the document is parsed and asynchronously: the init may\n"
    "  // arrive while still loading — the applet script (incl. code AFTER\n"
    "  // onTask(...)) should have run completely before.\n"
    "  function fire() {\n"
    '    if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", fire, { once: true }); return; }\n'
    "    setTimeout(function () { if (A.task) taskCbs.splice(0).forEach(function (cb) { try { cb(A.task); } catch (x) { console.error(x); } }); }, 0);\n"
    "  }\n"
    "  A.onTask = function (cb) { taskCbs.push(cb); if (A.task) fire(); };\n"
    "  // Request to the host → Promise (answer: aicampus-reply {id, …|error})\n"
    "  function ask(msg, ms) {\n"
    "    return new Promise(function (res, rej) {\n"
    "      var id = msg.id = ++seq;\n"
    "      pend[id] = [res, rej];\n"
    '      parent.postMessage(msg, "*");\n'
    '      if (ms) setTimeout(function () { if (pend[id]) { delete pend[id]; rej(new Error("Keine Antwort vom Host.")); } }, ms);\n'
    "    });\n"
    "  }\n"
    "  // State per user: without a host (opened directly, export) only in memory.\n"
    "  A.loadState = function () {\n"
    "    if (!inFrame) return Promise.resolve(mem);\n"
    '    return ask({ source: "aicampus-state-load" }, 3000).then(function (d) {\n'
    "      mem = d.state === undefined ? null : d.state; return mem;\n"
    "    }, function () { return mem; });\n"
    "  };\n"
    "  A.saveState = function (s) {\n"
    "    try { mem = s === undefined ? null : JSON.parse(JSON.stringify(s)); }\n"
    "    catch (e) { return Promise.reject(e); }\n"
    '    if (inFrame) try { parent.postMessage({ source: "aicampus-state-save", state: mem }, "*"); } catch (e) {}\n'
    "    return Promise.resolve();\n"
    "  };\n"
    "  A.submit = function (r) {\n"
    "    if (!A.task) return Promise.resolve(null);\n"
    '    if (A.task.mode !== "solve") return Promise.reject(new Error("Einreichen nicht (mehr) möglich."));\n'
    "    r = r || {};\n"
    '    var msg = { source: "aicampus-task-submit", points: r.points, feedback: r.feedback };\n'
    "    if (r.state !== undefined) msg.state = JSON.parse(JSON.stringify(r.state));\n"
    "    return ask(msg).then(function (d) {\n"
    "      A.task.mode = d.mode; A.task.attemptsLeft = d.attemptsLeft;\n"
    "      return { points: d.points, maxPoints: d.maxPoints, attemptsLeft: d.attemptsLeft, mode: d.mode };\n"
    "    });\n"
    "  };\n"
    '  window.addEventListener("message", function (e) {\n'
    "    var d = e.data;\n"
    "    if (!d || e.source !== window.parent) return;\n"
    '    if (d.source === "aicampus-expanded") {\n'
    "      A.expanded = !!d.expanded;\n"
    '      window.dispatchEvent(new CustomEvent("aicampus-expanded", { detail: { expanded: A.expanded } }));\n'
    '    } else if (d.source === "aicampus-task-init" && d.task) {\n'
    "      A.task = d.task;\n"
    "      fire();\n"
    '    } else if (d.source === "aicampus-reply" && pend[d.id]) {\n'
    "      var p = pend[d.id];\n"
    "      delete pend[d.id];\n"
    "      if (d.error) p[1](new Error(d.error)); else p[0](d);\n"
    "    }\n"
    "  });\n"
    '  if (inFrame) try { parent.postMessage({ source: "aicampus-task-hello" }, "*"); } catch (e) {}\n'
    '  window.addEventListener("keydown", function (e) {\n'
    '    if (e.key === "Escape" && A.expanded) A.setExpanded(false);\n'
    "  });\n"
    "})();\n"
    "</script>\n"
)
# Camera/microphone shim (getUserMedia via the host page, see file header)
_APPLET_API_SCRIPT += (
    "<script>\n"
    + (Path(__file__).parent / "static" / "js" / "applet-media-frame.js").read_text(encoding="utf-8")
    + "</script>\n"
)


def _with_applet_api_script(html: str) -> str:
    """Insert the applet API (window.AICampus) as early as possible (idempotent)."""
    if "__aicampusApi" in html:
        return html
    for pat in (r"<head\b[^>]*>", r"<body\b[^>]*>", r"<!doctype[^>]*>"):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            return html[: m.end()] + "\n" + _APPLET_API_SCRIPT + html[m.end():]
    return _APPLET_API_SCRIPT + html


def _with_applet_height_script(html: str) -> str:
    """Applet-HTML um Auto-Size-Boilerplate + Applet-API erweitern (idempotent)."""
    if "aicampus-applet" not in html:
        m = re.search(r"</body\s*>", html, re.IGNORECASE)
        if m:
            html = html[: m.start()] + _APPLET_HEIGHT_SCRIPT + html[m.start():]
        else:
            html = html + _APPLET_HEIGHT_SCRIPT
    return _with_applet_api_script(html)


# Applets load nothing from other servers: they may be written by the AI chat and
# must not carry data (incl. camera recordings) out. Libraries are local
# (/static/vendor). Leaving the iframe by navigation: guard in _APPLET_API_SCRIPT.
APPLET_CSP = (f"default-src 'self' {f'https://{PUBLIC_DOMAIN}' if PUBLIC_DOMAIN else ''} data: blob: 'unsafe-inline' 'unsafe-eval'; "
              "object-src 'none'; base-uri 'none'; form-action 'none'")


@app.get("/media/{course_id}/{filename}")
async def serve_media(
    course_id: int,
    filename: str,
    request: Request,
    session: Session = Depends(get_session),
    user: Optional[User] = Depends(get_optional_user),
):
    """Authenticated media delivery (no static mount!).

    Access for all course members. Who may see a medium is controlled by
    the visibility of the embedding content (task/script/slides).
    Guests with invitation link: only media that appear in the deck.
    Teaser medium + media embedded in the course description: for all
    logged-in users (discover courses / preview).
    """
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", filename):
        raise HTTPException(404, tr("Media item not found."))

    media = session.exec(
        select(CourseMedia).where(CourseMedia.file_path == f"course_{course_id}/{filename}")
    ).first()
    course = session.get(Course, course_id)
    is_public = bool(media and user and course and (
        course.teaser_media_id == media.id or filename in (course.description or "")))
    guest = None if is_public else slide_invite_service.guest_for(request, session, user, course_id)
    if not media:
        raise HTTPException(404, tr("Media item not found."))

    if guest and not slide_invite_service.deck_uses_media(session, guest, filename):
        raise HTTPException(404, tr("Media item not found."))

    path = media_service.resolve_media_path(course_id, filename)
    if not path:
        raise HTTPException(404, tr("File not found."))
    # Applets are replaced in place under the same URL (studio/MCP/version
    # restore) → no-store: the browser memory cache would deliver silent stale
    # content on live re-render (Chromium does not revalidate no-cache entries
    # for images in the memory cache). Images/video: file per path stays
    # unchanged (re-upload = new UUID) → no-cache suffices.
    headers = {
        "Cache-Control": "no-store" if media.media_type == "applet" else "no-cache"
    }
    if media.media_type == "applet" and not filename.lower().endswith(".svg"):
        # Explicitly mark HTML applets as HTML — no MIME guessing.
        # Auto-size boilerplate is injected server-side (also applies to manual edits).
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Content-Security-Policy"] = APPLET_CSP
        raw = path.read_text(encoding="utf-8")
        return HTMLResponse(content=_with_applet_height_script(raw), headers=headers)
    if media.media_type == "applet":  # SVG opened directly
        headers["Content-Security-Policy"] = APPLET_CSP
    return FileResponse(path, media_type=media.mime_type, headers=headers)


@app.get("/gallery/media/{filename}")
async def serve_gallery_media(
    filename: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Gallery media (only for gallery-authorized users, only active entries)."""
    gallery_service.require_gallery_user(session, user)
    item = session.exec(
        select(GalleryItem).where(GalleryItem.file_path == filename, GalleryItem.deleted_at.is_(None))
    ).first()
    path = gallery_service.resolve_gallery_file(filename) if item else None
    if not item or not path:
        raise HTTPException(404, tr("Media item not found."))
    if item.media_type == "applet" and not filename.lower().endswith(".svg"):
        raw = path.read_text(encoding="utf-8")
        return HTMLResponse(
            content=_with_applet_height_script(raw),
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                     "Content-Security-Policy": APPLET_CSP},
        )
    return FileResponse(path, media_type=item.mime_type, headers={"Cache-Control": "no-cache"})


@app.get("/avatars/{filename}")
async def serve_avatar(
    filename: str,
    request: Request,
    session: Session = Depends(get_session),
):
    """Profile picture delivery: for all logged-in users; public profiles also for guests."""
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", filename):
        raise HTTPException(404, tr("Avatar not found."))
    if not session.exec(select(User.id).where(
            User.avatar == f"avatars/{filename}", User.profile_public == True)).first():  # noqa: E712
        await get_current_user(request, session)

    path = media_service.resolve_avatar_path(filename)
    if not path:
        raise HTTPException(404, tr("Avatar not found."))

    mime = media_service.ALLOWED_MEDIA.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-cache"})


@app.get("/courses/{course_id}/forum")
async def forum_page(
    course_id: int,
    request: Request,
    channel: Optional[int] = Query(None, description="Ausgewählter Forum-Kanal"),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Forum': chat in channels for all course members (student/tutor/PROF)."""
    membership, ctx = _course_tab_context(
        session, user, request, course_id, active_tab="forum"
    )

    if not membership and user.role != GlobalUserRole.ADMIN:
        raise HTTPException(403, tr("You are not a member of this course."))

    channels = forum.load_channels_payload(
        session, course_id, user, ctx["current_user"]["role"]
    )
    active = next((c for c in channels if c["id"] == channel), None) if channel is not None else None
    channel_selected = active is not None
    if active is None:
        # No (valid) channel selected: desktop shows the first channel,
        # the narrow (mobile) view only the channel list (CSS in the template).
        active = channels[0] if channels else None

    ctx["page_title"] = f"Forum — {ctx['course']['name']}"
    ctx["forum_channels"] = channels
    ctx["active_channel"] = active
    ctx["channel_selected"] = channel_selected
    ctx["forum_messages"] = (
        forum.load_forum_payload(
            session, course_id, active["id"], user, ctx["current_user"]["role"], None
        )
        if active
        else []
    )
    return templates.TemplateResponse("course/forum.html", ctx)


@app.get("/courses/{course_id}/members")
async def members_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Members': for all course members, read-only per role.

    - PROF/admin: full management (roles, groups, add/remove)
    - TUTOR: list only with name / username / group
    - STUDENT: name / username only
    """
    membership, ctx = _course_tab_context(
        session, user, request, course_id, active_tab="members"
    )
    ctx["page_title"] = tr("Members — {course}", course=ctx['course']['name'])

    is_admin = user.role == GlobalUserRole.ADMIN

    # Admin: may do everything — even without membership
    if not is_admin and membership is None:
        raise HTTPException(403, tr("Only course members can see the member list."))

    if is_admin or membership.role_in_course == CourseRole.PROF:
        member_view = "full"
    elif membership.role_in_course == CourseRole.TUTOR:
        member_view = "tutor"
    else:
        member_view = "student"
    ctx["member_view"] = member_view

    # Load all members with user info
    user_courses = session.exec(
        select(UserCourse).where(UserCourse.course_id == course_id)
    ).all()

    members = [
        {
            "id": uc.id,
            "user_id": uc.user_id,
            "username": uc.user.username if uc.user else "unknown",
            "name": uc.user.name if uc.user else "unknown",
            "avatar": media_service.avatar_url(uc.user.avatar) if uc.user else None,
            "role_in_course": uc.role_in_course.value,
            "annotation": uc.annotation,
        }
        for uc in user_courses
    ]

    ctx["members"] = members
    if member_view == "full":
        course = session.get(Course, course_id)
        ctx["enrollment"] = {
            "enroll_open": course.enroll_open,
            "enroll_until": course.enroll_until.date().isoformat() if course.enroll_until else "",
            "max_participants": course.max_participants or "",
            "student_count": enrollment_service.student_count(session, course_id),
        }
        ctx["departures"] = [
            {"name": u.name or u.username, "username": u.username, "left_at": d.left_at}
            for d, u in session.exec(
                select(CourseDeparture, User).join(User, User.id == CourseDeparture.user_id)
                .where(CourseDeparture.course_id == course_id)
                .order_by(CourseDeparture.left_at.desc())
            ).all()
        ]
    return templates.TemplateResponse("course/members.html", ctx)


@app.get("/courses/{course_id}/settings")
async def course_settings_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Settings': edit course basics (PROF/admin only)."""
    membership, ctx = _course_tab_context(
        session, user, request, course_id, active_tab="settings"
    )
    if not (ctx["is_prof"] or ctx["is_admin"]):
        raise HTTPException(403, tr("Only lecturers and administrators may edit the settings."))
    archived_at = session.get(Course, course_id).archived_at
    ctx["archived_at"] = archived_at.date().isoformat() if archived_at else ""

    # Trash: soft-deleted course content (bypass so the filters see it)
    trash = []
    trash_queries = [
        ("task", Task, tr("Task")),
        ("material", CourseMaterial, tr("Slides")),
        ("section", ScriptSection, tr("Chapter")),
        ("media", CourseMedia, tr("Media item")),
    ]
    for kind, model, label in trash_queries:
        for row in session.exec(
            select(model)
            .where(model.course_id == course_id)
            .where(model.deleted_at.is_not(None))
            .execution_options(**SOFT_DELETE_BYPASS)
        ).all():
            trash.append(
                {"kind": kind, "id": row.id, "title": row.title, "label": label,
                 "deleted_at": row.deleted_at}
            )
    ctx["trash"] = trash

    ctx["page_title"] = tr("Settings — {course}", course=ctx['course']['name'])
    return templates.TemplateResponse("course/settings.html", ctx)


@app.post("/api/courses/{course_id}/trash/{kind}/{entity_id}")
async def trash_restore(
    course_id: int,
    kind: str,
    entity_id: int,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF)),
):
    """Restore a soft-deleted course item from the trash (PROF/admin)."""
    kind_model = {
        "task": Task,
        "material": CourseMaterial,
        "section": ScriptSection,
        "media": CourseMedia,
    }
    if kind not in kind_model:
        raise HTTPException(404, tr("Unknown trash type."))
    model = kind_model[kind]
    entity = session.get(model, entity_id, execution_options=SOFT_DELETE_BYPASS)
    if entity is None or entity.course_id != course_id:
        raise HTTPException(404, tr("Item not found."))
    if entity.deleted_at is None:
        raise HTTPException(409, tr("Item is not in the trash."))

    trash_service.restore(session, entity)
    # Rebuild usages from the Markdown scan (deleted usages reappear)
    sync_media_usages(session, course_id)
    if kind == "media":
        # Live update: open media lists/studio tabs show the tile again.
        notifications.push_content_updated(
            session, course_id, "applet" if entity.media_type == "applet" else "media", entity.id
        )
    labels = {"task": tr("Task"), "material": tr("Slides"), "section": tr("Chapter"), "media": tr("Media item")}
    return {"message": tr("{item} restored.", item=labels[kind]), "kind": kind, "id": entity.id}


@app.get("/join/{token}")
async def join_page(
    token: str,
    request: Request,
    session: Session = Depends(get_session),
):
    """
    Invitation page — student joins the course.

    Clicking the invitation link lands the student here.
    - If already logged in → join directly.
    - If not logged in → redirect to login with next URL.
    """
    invite = session.exec(
        select(CourseInvite).where(CourseInvite.token == token)
    ).first()

    if not invite:
        raise HTTPException(404, tr("Invite link invalid or no longer available."))

    # Check expiry
    if invite.expires_at and invite.expires_at < datetime.now():
        raise HTTPException(410, tr("This invite link has expired."))

    # Check max uses
    if invite.max_uses is not None and invite.used_count >= invite.max_uses:
        raise HTTPException(410, tr("This invite link has already reached its maximum number of uses."))

    course = session.get(Course, invite.course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    # Course teaser (medium from the course settings) for the invitation page
    teaser = _course_teaser(session, course)

    user = None
    try:
        user = await get_current_user(request, session)
    except HTTPException:
        pass

    if not user:
        # Not logged in → redirect to login with next URL
        next_url = f"/join/{token}"
        redirect = RedirectResponse(url=f"/login?next={next_url}", status_code=302)
        # We store a small message in the session flash (here via query param)
        return redirect

    assert user.id is not None, "User-ID ist None"
    user_id = user.id

    # Already in the course?
    existing = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user_id)
        .where(UserCourse.course_id == invite.course_id)
    ).first()

    # Existing members: the link may only upgrade (student → tutor → prof), never downgrade
    rank = {CourseRole.STUDENT: 0, CourseRole.TUTOR: 1, CourseRole.PROF: 2}
    upgrade = existing is not None and rank[invite.role] > rank[existing.role_in_course]
    if existing and not upgrade:
        return templates.TemplateResponse(
            "join.html",
            {
                "request": request,
                "page_title": tr("Join course — {course}", course=course.name),
                "current_user": _user_ctx(user, existing.role_in_course.value),
                "courses": _get_user_courses(user, session),
                "selected_course_id": invite.course_id,
                "course": {
                    "id": course.id,
                    "name": course.name,
                    "description": course.description,
                    "short_info": course.short_info,
                    "teaser": teaser,
                },
                "already_member": True,
            },
        )

    if upgrade:
        existing.role_in_course = invite.role
        session.add(existing)
    else:
        # Add to the course with the link role (link bypasses approval + capacity, not archiving)
        enrollment_service.enroll(session, user, course, via_invite=True, role=invite.role)

    invite.used_count += 1
    session.add(invite)
    session.commit()
    if upgrade:
        enrollment_service._sync_mcp(session, user_id)

    return templates.TemplateResponse(
        "join.html",
        {
            "request": request,
            "page_title": tr("Join course — {course}", course=course.name),
            "current_user": _user_ctx(user, invite.role.value),
            "courses": _get_user_courses(user, session),
            "selected_course_id": invite.course_id,
            "course": {
                "id": course.id,
                "name": course.name,
                "description": course.description,
                "short_info": course.short_info,
                "teaser": teaser,
            },
            "already_member": False,
            "join_role": {"STUDENT": tr("Student"), "TUTOR": tr("Tutor"), "PROF": tr("Lecturer")}[invite.role.value],
        },
    )


def _mc_context(task, is_tutor: bool, user_id: Optional[int] = None):
    """mc_data for the template context (None for non-MC tasks).

    Students see ONLY the option texts (shuffled if applicable, seed from
    user ID) — correct flags and feedback must not be
    discoverable in the DevTools.
    """
    if task.task_type.value != "mc" or not task.mc_data:
        return None
    try:
        data = parse_mc_data(task.mc_data)
    except McValidationError as e:
        logger.warning("mc_data of task %s is invalid: %s", task.id, e)
        return None
    if is_tutor:
        return _mc_tutor_view(data)
    return _mc_student_view(data, task_id=task.id, user_id=user_id)


def _pick_task_template(candidates: list[str]) -> str:
    """Picks the first existing template from candidates (fallback: last entry).

    Enables type-specific templates (e.g. task_detail_code.html,
    task_solve_workspace.html) with fallback to the base template,
    without missing files causing a 500 error.
    """
    for name in candidates:
        try:
            templates.env.get_template(name)
            return name
        except TemplateNotFound:
            continue
    return candidates[-1]


def _applet_options(session: Session, course_id: int) -> list[dict]:
    """HTML applets of the course (selection in the editor of an applet task)."""
    return [
        {"id": m.id, "title": m.title, "url": media_service.media_url(m)}
        for m in session.exec(
            select(CourseMedia)
            .where(CourseMedia.course_id == course_id, CourseMedia.media_type == "applet")
            .order_by(CourseMedia.title)
        ).all()
        if not m.file_path.lower().endswith(".svg")
    ]


@app.get("/courses/{course_id}/tasks/new")
async def new_task_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Neue Aufgabe erstellen."""
    user, _ = user_and_course
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    courses = _get_user_courses(user, session)

    # Determine role in the course
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    course_role = membership.role_in_course.value if membership else "TUTOR"

    # Global admin shows as PROF in the course context
    if user.role == GlobalUserRole.ADMIN:
        course_role = "PROF"

    # Template type: default "text", switchable via query param (e.g. ?task_type=mc).
    # Workspace is always selectable — without a reachable engine the view degrades cleanly.
    allowed_types = ("text", "workspace", "mc", "upload", "extern", "applet")
    tpl_type = request.query_params.get("task_type", "text")
    if tpl_type not in allowed_types:
        tpl_type = "text"
    template = _pick_task_template([f"tutor/task_detail_{tpl_type}.html", "tutor/task_detail_base.html"])

    # Show the prev link already on the new page: the new task lands
    # at the end of the list (display_order = max + 1, see create_task) →
    # "Previous" is the currently last task (TUT/PROF also sees
    # hidden ones, like in task_page). Without the link the layout
    # only jumps after creation + reload.
    prev_task = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .order_by(Task.display_order.desc())  # type: ignore[attr-defined]
    ).first()

    # Course tab bar: "Tasks" is active
    _tab_membership, tab_ctx = _course_tab_context(
        session, user, request, course_id, active_tab="tasks"
    )

    return templates.TemplateResponse(
        template,
        {
            "request": request,
            "page_title": tr("New task"),
            "tabs": tab_ctx["tabs"],
            "applet_options": _applet_options(session, course_id) if tpl_type == "applet" else [],
            "current_user": _user_ctx(user, course_role),
            "courses": courses,
            "selected_course_id": course_id,
            "is_admin": user.role == GlobalUserRole.ADMIN,
            "course": {
                "id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "description": course.description,
            },
            "task": None,
            "prev_task": {"id": prev_task.id, "title": prev_task.title} if prev_task else None,
            "next_task": None,
            "tpl_type": tpl_type,
            "is_tutor": True,
            "code_editor": True,  # CodeMirror (Markdown mode) for task description/model solution
        },
    )


@app.get("/courses/{course_id}/tasks/{task_id}")
async def task_page(
    course_id: int,
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Single task: edit (student) or create (tutor)."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(404, tr("Task not found."))

    if task.course_id != course_id:
        raise HTTPException(404, tr("Task not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership:
        raise HTTPException(403, tr("No access."))

    is_tutor = membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)

    # Students must not see hidden tasks
    if not is_tutor and not task.is_visible:
        raise HTTPException(404, tr("Task not found or not released yet."))

    # Tutors can view the task from the student's perspective with ?as_student=1
    is_student_view = is_tutor and request.query_params.get("as_student") in ("1", "true")

    # Course tab bar: "Tasks" is active. The tabs always show the
    # user's actual role — the as_student preview only affects
    # the content of the task page, not the navigation.
    _tab_membership, tab_ctx = _course_tab_context(
        session, user, request, course_id, active_tab="tasks",
    )

    is_workspace = task.task_type.value == "workspace"

    # Tutors in student view: show all tasks (also hidden) for prev/next
    show_hidden = is_tutor  # regardless of as_student or not

    # Type-specific template (task_detail_{type}.html / task_solve_{type}.html)
    # with fallback to the base template. Tutors can switch via ?task_type=
    # (e.g. open a text task in the MC template to change the type).
    if is_tutor and not is_student_view:
        tpl_type = task.task_type.value
        override = request.query_params.get("task_type")
        if override in ("text", "workspace", "mc", "upload", "extern", "applet"):
            tpl_type = override
        template = _pick_task_template([f"tutor/task_detail_{tpl_type}.html", "tutor/task_detail_base.html"])
    else:
        tpl_type = task.task_type.value
        template = _pick_task_template([f"student/task_solve_{tpl_type}.html", "student/task_solve_base.html"])

    courses = _get_user_courses(user, session)

    # Find previous and next task in the same course
    # Students: only visible tasks, TUTs/PROFs: all tasks
    prev_query = (
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.display_order < task.display_order)  # type: ignore[operator]
        .order_by(Task.display_order.desc())  # type: ignore[attr-defined]
    )
    if not show_hidden:
        prev_query = prev_query.where(Task.is_visible == True)  # type: ignore[operator]
    prev_task = session.exec(prev_query).first()

    # Students: only visible tasks, TUTs/PROFs: all tasks
    next_query = (
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.display_order > task.display_order)  # type: ignore[operator]
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    )
    if not show_hidden:
        next_query = next_query.where(Task.is_visible == True)  # type: ignore[operator]
    next_task = session.exec(next_query).first()

    my_submissions = []
    latest_points = 0
    # Text task: draft (autosave) for the editor start state —
    # without a draft the template falls back to text_template.
    draft_solution: Optional[str] = None
    draft_updated_at = None
    if not is_tutor or is_student_view:
        if task.task_type.value == "text":
            draft = session.exec(
                select(TaskDraft)
                .where(TaskDraft.task_id == task.id)
                .where(TaskDraft.user_id == user.id)
            ).first()
            if draft:
                draft_solution = draft.solution
                draft_updated_at = draft.updated_at
        subs = session.exec(
            select(Submission)
            .where(Submission.task_id == task.id)
            .where(Submission.student_id == user.id)
            .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
        ).all()
        # Serialize to safe dicts — no raw ORM objects to the template!
        my_submissions = []
        for sub in subs:
            feedbacks = []
            for fb in sub.feedback_list:
                feedbacks.append({
                    "id": fb.id,
                    "source": fb.source.value,
                    "points_earned": fb.points_earned,
                    "comment": fb.comment,
                    "giver_name": fb.giver.name if fb.giver else "LLM",
                    "giver_id": fb.giver.id if fb.giver else None,
                    "giver_username": fb.giver.username if fb.giver else None,
                    "giver_avatar": media_service.avatar_url(fb.giver.avatar) if fb.giver else None,
                    "created_at": fb.created_at,
                })
            my_submissions.append({
                "id": sub.id,
                "solution": sub.solution,
                "mc_answers": sub.mc_answers,
                "workspace_snapshot": sub.workspace_snapshot is not None,
                "upload_file": sub.upload_file,
                "mc_result": sub.mc_result,
                "applet_result": applet_task_service.parse_result(sub.applet_result),
                "attempt_number": sub.attempt_number,
                "submitted_at": sub.submitted_at,
                "status": sub.status.value,
                "solve_time_seconds": sub.solve_time_seconds,
                "feedback_list": feedbacks,
            })

        # MC: history result cards — the self-contained result persisted
        # at submission (option texts, status, feedback, points
        # in the task's original order). It is never
        # recomputed: old feedback stays unchanged, even if the
        # task is edited or reshuffled later.
        if task.task_type.value == "mc":
            for sub_dict in my_submissions:
                res = None
                raw = sub_dict.get("mc_result") or None
                if raw:
                    try:
                        cand = json.loads(raw)
                        if isinstance(cand, dict) and "questions" in cand:
                            res = cand
                    except ValueError:
                        res = None
                sub_dict["mc_result"] = res

        if my_submissions:
            latest_sub = my_submissions[0]  # newest (ordered desc)
            human_points = 0.0
            llm_points = 0.0
            override_exists = False
            for fb in latest_sub["feedback_list"]:
                if fb["source"] == "human":
                    human_points = max(human_points, fb["points_earned"])
                    override_exists = True
                else:
                    llm_points = max(llm_points, fb["points_earned"])
            latest_points = human_points if override_exists else llm_points

        # Compute the percentile for the current task
        student_members = session.exec(
            select(UserCourse)
            .where(UserCourse.course_id == course_id)
            .where(UserCourse.role_in_course == CourseRole.STUDENT)
        ).all()
        other_scores = []
        for member in student_members:
            if member.user_id == user.id:
                continue
            other_subs = session.exec(
                select(Submission)
                .where(Submission.task_id == task.id)
                .where(Submission.student_id == member.user_id)
                .order_by(Submission.submitted_at.desc())  # type: ignore[attrdefined]
            ).all()
            other_scores.append(_get_best_score(other_subs))
        task_percentile = _calculate_percentile(latest_points, other_scores)

        # Group average: all course students count (without submission = 0 points)
        all_scores = other_scores + [latest_points]
        task_group_avg = round(sum(all_scores) / len(all_scores), 1)
    else:
        task_percentile = None
        task_group_avg = None

    # Model solution only to students (or tutor in student view) if released —
    # otherwise it never even reaches the HTML.
    student_solution = (
        task.model_solution
        if (not is_tutor or is_student_view) and solution_released(task, len(my_submissions))
        else None)

    return templates.TemplateResponse(
        template,
        {
            "request": request,
            "page_title": task.title,
            "current_user": _user_ctx(user, membership.role_in_course.value),
            "courses": courses,
            "selected_course_id": course_id,
            "is_admin": user.role == GlobalUserRole.ADMIN,
            "student_solution": student_solution,
            "course": {
                "id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "description": course.description,
            },
            "task": {
                "id": task.id,
                "title": task.title,
                "task_type": task.task_type.value,
                "description": task.description,
                "max_points": task.max_points,
                "max_attempts": task.max_attempts,
                "deadline": task.deadline,
                "text_template": task.text_template,
                "model_solution": task.model_solution if is_tutor else None,
                "is_visible": task.is_visible if is_tutor else None,
                "hints_enabled": task.hints_enabled,
                "auto_grading_enabled": task.auto_grading_enabled,
                "solution_release": task.solution_release if is_tutor else None,
                # Workspace: main file for everyone (editor mode),
                # spec/dataset/status only for tutors
                "workspace_main_file": task.workspace_main_file,
                # Workspace environment (tutor only): simple fields in
                # task_detail_workspace.html
                "workspace_timeout": task.workspace_timeout if is_tutor else None,
                "workspace_cpu": task.workspace_cpu if is_tutor else None,
                "workspace_memory": task.workspace_memory if is_tutor else None,
                "workspace_disk_quota": task.workspace_disk_quota if is_tutor else None,
                "workspace_internet": task.workspace_internet if is_tutor else None,
                "workspace_assets_status": task.workspace_assets_status if is_tutor else None,
                # Compute engines/image spec (tutor only)
                "workspace_engines": (
                    json.loads(task.workspace_engines)
                    if (task.workspace_engines and is_tutor) else None),
                "workspace_image": task.workspace_image if is_tutor else None,
                # Multiple choice (student: option texts only, tutor: complete).
                # ?as_student=1 → student view (option order is
                # reshuffled on every page load).
                "mc_data": _mc_context(
                    task, is_tutor and not is_student_view, user.id),
                # Upload: template name for everyone (download button),
                # model solution file only for tutors
                "upload_template": task.upload_template,
                "has_upload_template": (
                    upload_service.task_upload_file(task.id, task.upload_template) is not None),
                "upload_solution_file": task.upload_solution_file if is_tutor else None,
                "has_upload_solution_file": (
                    upload_service.task_upload_file(task.id, task.upload_solution_file) is not None
                    if is_tutor else False),
                # Number of students with a submission (tutor only) —
                # "All as zip" button (matches the folder count in the zip)
                # Applet: medium URL incl. #parameters
                "applet_src": task.applet_src,
                "upload_submitter_count": (
                    len({s.student_id for s in task.submissions}) if is_tutor else 0),
            },
            "is_tutor": is_tutor,
            "is_student_view": is_student_view,
            "draft_solution": draft_solution,
            "draft_updated_at": draft_updated_at,
            "tabs": tab_ctx["tabs"],
            "tpl_type": tpl_type,
            # Applet task (tutor editor): selection of the course's HTML applets
            "applet_options": (_applet_options(session, course_id)
                               if is_tutor and not is_student_view and tpl_type == "applet" else []),
            "code_editor": is_tutor or is_workspace,  # Tutoren + Workspace-IDE: CodeMirror
            "my_submissions": my_submissions,
            "latest_points": latest_points,
            "total_attempts": len(my_submissions),
            # archived course → no more submissions (analogous to an expired deadline)
            "course_archived": tab_ctx["is_archived"],
            # all attempts used → no more submissions (analogous to an expired deadline)
            "attempts_exhausted": (task.task_type.value != "extern" and bool(task.max_attempts)
                                    and len(my_submissions) >= task.max_attempts),
            "task_percentile": task_percentile,
            "task_group_avg": task_group_avg,
            # Preview subdomain base (empty/null = off, see config)
            "preview_base_domain": PREVIEW_BASE_DOMAIN or None,

            "LLM_TIMEOUT": LLM_TIMEOUT,
            # Maximum grading window (LLM_TIMEOUT + possibly workspace test run):
            # frontend polling gives up only after that — same time base as
            # the server-side grading timeout (no 120s-vs-300s gap).
            "grading_poll_timeout": max_grading_seconds(task),
            "prev_task": {"id": prev_task.id, "title": prev_task.title} if prev_task else None,
            "next_task": {"id": next_task.id, "title": next_task.title} if next_task else None,
        },
    )


@app.get("/courses/{course_id}/tasks/{task_id}/print")
async def task_print_page(
    course_id: int,
    task_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """PDF export of a task (student view): task description, own
    latest submission, feedback and — if released — model solution.
    Uses the print page of the script export (script_print.html)."""
    course = session.get(Course, course_id)
    task = session.get(Task, task_id)
    if not course or not task or task.course_id != course_id:
        raise HTTPException(404, tr("Task not found."))
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership:
        raise HTTPException(403, tr("No access."))
    is_tutor = membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    if not is_tutor and not task.is_visible:
        raise HTTPException(404, tr("Task not found or not released yet."))

    subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user.id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    ttype = task.task_type.value
    sub_data = None
    feedback = []
    points = None
    if subs:
        sub = subs[0]
        sub_data = {
            "number": sub.attempt_number,
            "submitted_at": timeutil.utc_iso(sub.submitted_at),
            "solution": sub.solution if ttype in ("text", "upload", "workspace", "extern", "applet") else None,
            "upload_file": sub.upload_file,
            "has_workspace": sub.workspace_snapshot is not None,
            "mc": None,
        }
        if ttype == "mc" and sub.mc_result:
            try:
                res = json.loads(sub.mc_result)
                stems = [q.get("question", "") for q in parse_mc_data(task.mc_data)["questions"]]
                sub_data["mc"] = [
                    {"question": stems[q["index"]] if q["index"] < len(stems) else "",
                     "points": q["points"], "earned": q["earned"],
                     "multi_select": q.get("multi_select", False), "options": q["options"]}
                    for q in res.get("questions", [])]
            except (ValueError, KeyError, McValidationError):
                sub_data["mc"] = None
        human = [fb for fb in sub.feedback_list if fb.source.value == "human"]
        pts_src = human or list(sub.feedback_list)
        points = max((fb.points_earned for fb in pts_src), default=None)
        feedback = [
            {"giver": fb.giver.name if fb.giver else "LLM", "source": fb.source.value,
             "points": fb.points_earned, "comment": fb.comment or ""}
            for fb in sub.feedback_list]

    data = {
        "type": ttype,
        "max_points": task.max_points,
        "points": points,
        "attempts": len(subs),
        "max_attempts": task.max_attempts,
        "deadline": timeutil.deadline_iso(task.deadline),
        "description": task.description or "",
        "submission": sub_data,
        "feedback": feedback,
        "model_solution": task.model_solution if solution_released(task, len(subs)) else None,
    }
    ctx = {
        "request": request,
        "page_title": f"{course.name} - {task.title}",
        "current_user": _user_ctx(user, membership.role_in_course.value),
        "courses": _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": user.role == GlobalUserRole.ADMIN,
        "course": {"id": course.id, "name": course.name,
                   "description": course.description, "short_info": course.short_info},
        "section": {"id": task.id, "title": task.title, "header": tr("Task · {title}", lang=course.language, title=task.title)},
        "chapter_num": None,
        "is_tutor": is_tutor,
        "back_url": f"/courses/{course_id}/tasks/{task_id}",
        "back_label": "← " + tr("Back to task"),
        "print_data": data,
    }
    return templates.TemplateResponse("student/task_print.html", ctx)


@app.get("/courses/{course_id}/overview")
async def overview_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Course tab 'Overview': points table with Excel export (PROF/tutor)."""
    membership, ctx = _course_tab_context(
        session, user, request, course_id, active_tab="overview"
    )
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("Lecturers/tutors only."))

    ctx["page_title"] = tr("Overview — {course}", course=ctx['course']['name'])
    return templates.TemplateResponse("course/overview.html", ctx)


@app.get("/courses/{course_id}/live", response_class=HTMLResponse)
async def live_dashboard_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Anonymized live dashboard (PROF/tutor/admin).

    For everyone else (e.g. students following the link from the
    slides) a friendly access block is rendered instead of 403.
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    is_admin = user.role == GlobalUserRole.ADMIN
    can_view = is_admin or (
        membership is not None
        and membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    )

    ctx = {
        "request": request,
        "page_title": f"Live-Dashboard — {course.name}",
        "page_description": tr("Anonymized live dashboard for the course {course}", course=course.name),
        "current_user": _user_ctx(
            user,
            membership.role_in_course.value if membership else ("ADMIN" if is_admin else "USER"),
        ),
        "courses": _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": is_admin,
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
        },
        "can_view": can_view,
    }
    return templates.TemplateResponse("course/live_dashboard.html", ctx)


@app.get("/courses/{course_id}/live/mc", response_class=HTMLResponse)
async def live_mc_dashboard_page(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Anonymized MC details dashboard (PROF/tutor/admin).

    Answer distribution of the MC tasks (how often each option was
    chosen), without any student-identifying data. For everyone
    else (e.g. students) a friendly access block is rendered
    instead of 403.
    """
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    is_admin = user.role == GlobalUserRole.ADMIN
    can_view = is_admin or (
        membership is not None
        and membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    )

    mc_tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)  # type: ignore[attr-defined]
        .where(Task.task_type == TaskType.MC)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all()

    ctx = {
        "request": request,
        "page_title": tr("MC details — {course}", course=course.name),
        "page_description": tr("Anonymized MC details dashboard for the course {course}", course=course.name),
        "current_user": _user_ctx(
            user,
            membership.role_in_course.value if membership else ("ADMIN" if is_admin else "USER"),
        ),
        "courses": _get_user_courses(user, session),
        "selected_course_id": course_id,
        "is_admin": is_admin,
        "course": {
            "id": course.id,
            "name": course.name,
            "description": course.description,
            "short_info": course.short_info,
        },
        "mc_tasks": [
            {"id": t.id, "title": t.title, "max_points": t.max_points}
            for t in mc_tasks
        ],
        "can_view": can_view,
    }
    return templates.TemplateResponse("course/live_mc_dashboard.html", ctx)


@app.get("/courses/{course_id}/tasks/{task_id}/students/{student_id}/review")
async def submission_review_page(
    course_id: int,
    task_id: int,
    student_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Tutor: grading page for a student submission."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()

    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("Lecturers/tutors only."))

    task = session.get(Task, task_id)
    if not task or task.course_id != course_id:
        raise HTTPException(404, tr("Task not found."))

    student = session.get(User, student_id)
    if not student:
        raise HTTPException(404, tr("Student not found."))

    courses = _get_user_courses(user, session)

    # Course tab bar: "Overview" is active (grading is linked there)
    _tab_membership, tab_ctx = _course_tab_context(
        session, user, request, course_id, active_tab="overview"
    )

    # Previous and next visible tasks (like student view) — when a task
    # filter is passed (from the overview) navigate only within the filtered
    # tasks; same semantics as in the points table.
    filter_text = request.query_params.get("filter_text", "").strip()
    type_filter = request.query_params.get("type_filter", "").strip()

    nav_tasks = session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .where(Task.is_visible == True)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all()
    if filter_text:
        nav_tasks = [t for t in nav_tasks if multi_keyword_matches(t.title, filter_text)]
    type_values = parse_type_filter(type_filter)
    if type_values:
        nav_tasks = [t for t in nav_tasks if t.task_type.value in type_values]

    prev_task_obj = None
    next_task_obj = None
    for i, t in enumerate(nav_tasks):
        if t.id == task.id:
            prev_task_obj = nav_tasks[i - 1] if i > 0 else None
            next_task_obj = nav_tasks[i + 1] if i + 1 < len(nav_tasks) else None
            break

    # Filter/sort state taken over from the overview: used by the
    # review page for the student list and passed unchanged
    # to all navigation links.
    review_params = {
        k: request.query_params[k]
        for k in ("filter_text", "type_filter", "annotation_filter", "sort", "sort_dir")
        if request.query_params.get(k)
    }
    review_qs = ("?" + urlencode(review_params)) if review_params else ""

    # Calculate student's latest points for this task (like student view)
    student_subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task_id)
        .where(Submission.student_id == student_id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    latest_points = 0.0
    if student_subs:
        latest_sub = student_subs[0]  # newest
        human_points = 0.0
        llm_points = 0.0
        override_exists = False
        for fb in latest_sub.feedback_list:
            if fb.source == FeedbackSource.HUMAN:
                human_points = max(human_points, fb.points_earned)
                override_exists = True
            elif fb.source == FeedbackSource.LLM:
                llm_points = max(llm_points, fb.points_earned)
        latest_points = human_points if override_exists else llm_points

    task_type_display = {"text": tr("Text task"),
                         "workspace": tr("Workspace task"),
                         "mc": tr("Multiple-choice task"),
                         "upload": tr("Upload task"),
                         "extern": tr("External task"),
                         "applet": tr("Applet task")}.get(
        task.task_type.value, task.task_type.value
    )

    # Load hints for this student + task
    hints = session.exec(
        select(HintExchange)
        .where(HintExchange.task_id == task_id)
        .where(HintExchange.student_id == student_id)
        .order_by(HintExchange.created_at.asc())
    ).all()
    hints_data = [
        {
            "question": h.question,
            "llm_response": h.llm_response,
            "created_at": timeutil.utc_iso(h.created_at),
        }
        for h in hints
    ]

    return templates.TemplateResponse(
        "tutor/submission_review.html",
        {
            "request": request,
            "page_title": tr("Grading — {title}", title=task.title),
            "current_user": _user_ctx(user, membership.role_in_course.value),
            "is_admin": user.role == GlobalUserRole.ADMIN,
            "courses": courses,
            "selected_course_id": course_id,
            "course_id": course_id,
            "task_id": task_id,
            "student_id": student_id,
            "task_title": task.title,
            "task_type_display": task_type_display,
            "task_type": task.task_type.value,
            # CodeMirror shim for workspace submissions (read-only editor
            # in the solution display, see base.html {% if code_editor %})
            "code_editor": task.task_type.value in ("workspace", "upload"),
            "max_points": task.max_points,
            "student_name": student.name,
            "student_username": student.username,
            "course": {
                "id": course.id,
                "name": course.name,
                "short_info": course.short_info,
                "description": course.description,
            },
            "tabs": tab_ctx["tabs"],
            "latest_points": latest_points,
            "total_attempts": len(student_subs),
            "hints": hints_data,
            "hints_enabled": task.hints_enabled,
            "prev_task": {"id": prev_task_obj.id, "title": prev_task_obj.title} if prev_task_obj else None,
            "next_task": {"id": next_task_obj.id, "title": next_task_obj.title} if next_task_obj else None,
            "review_qs": review_qs,
        },
    )


@app.get("/settings")
async def settings_page(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """User settings: change name / password."""
    courses = _get_user_courses(user, session)
    use_ldap = not user.password_hash  # LDAP-User haben keinen DB-Password-Hash

    # Rolle anzeigen: Admin / Staff / User
    display_role = global_role_label(user)

    return templates.TemplateResponse(
        "user_settings.html",
        {
            "request": request,
            "page_title": tr("Settings"),
            "current_user": _user_ctx(user, display_role),
            "courses": courses,
            "selected_course_id": None,
            "is_admin": user.role == GlobalUserRole.ADMIN,
            "use_ldap": use_ldap,
            "code_editor": True,  # CodeMirror (Markdown mode) for the profile editor
            "profile_md": user.profile or "",
            "profile_public": user.profile_public,
            "mcp_url": (
                f"https://{PUBLIC_DOMAIN}/mcp/"
                if PUBLIC_DOMAIN
                else _public_base_url(request) + "mcp/"
            ),
        },
    )


@app.get("/notifications/archive")
async def notifications_archive_page(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Nachrichten-Archiv: gelesene Benachrichtigungen (read_at gesetzt)."""
    items = session.exec(
        select(Notification)
        .where(Notification.user_id == user.id)
        .where(Notification.read_at.is_not(None))
        .order_by(Notification.id.desc())
        .limit(100)
    ).all()

    return templates.TemplateResponse(
        "notifications_archive.html",
        {
            "request": request,
            "page_title": tr("Message archive"),
            "current_user": _user_ctx(
                user, global_role_label(user)
            ),
            "courses": _get_user_courses(user, session),
            "selected_course_id": None,
            "is_admin": user.role == GlobalUserRole.ADMIN,
            "archive_items": items,
        },
    )


@app.get("/admin")
async def admin_page(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Admin: Kurse verwalten, User erstellen, Settings."""
    # Admin check (manual, since we are in a page route)
    if user.role != GlobalUserRole.ADMIN:
        raise HTTPException(403, tr("Administrators only."))

    # All courses for the overview (incl. trash, for restore)
    all_courses = session.exec(
        select(Course).execution_options(**SOFT_DELETE_BYPASS)
    ).all()

    # Collect the user's memberships (for link logic)
    user_memberships = session.exec(
        select(UserCourse).where(UserCourse.user_id == user.id)
    ).all()
    member_course_ids = {m.course_id for m in user_memberships}
    membership_roles = {m.course_id: m.role_in_course.value for m in user_memberships}

    courses = [
        {
            "id": c.id,
            "name": c.name,
            "description": c.description,
            "short_info": c.short_info,
            "role_in_course": membership_roles.get(c.id, "NONE"),
            "is_member": c.id in member_course_ids,
            "deleted": c.deleted_at is not None,
        }
        for c in all_courses
    ]

    all_users = session.exec(
        select(User).execution_options(**SOFT_DELETE_BYPASS)
    ).all()

    return templates.TemplateResponse(
        "admin/dashboard.html",
        {
            "request": request,
            "page_title": "Admin",
            "current_user": _user_ctx(user, user.role.value),
            "courses": courses,
            "selected_course_id": None,
            "is_admin": True,
            "admin_warnings": admin_warnings.collect(),
            "all_users": [
                {
                    "id": u.id,
                    "username": u.username,
                    "name": u.name,
                    "email": u.email,
                    "role": u.role.value,
                    "deleted": u.deleted_at is not None,
                }
                for u in all_users
            ],
        },
    )
