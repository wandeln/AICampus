"""
AICampus: central configuration / settings

All configuration values are read from environment variables or the .env file.
Enables flexible deployment without code changes.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# load .env file (if present)
load_dotenv()

# ─── Project root ───────────────────────────────────────────────
BASE_DIR = Path(__file__).parent.resolve()
DB_FILE = BASE_DIR / "data" / "aicampus.db"
DB_FILE.parent.mkdir(parents=True, exist_ok=True)

# Course media (images/applets): data/media/course_{id}/<uuid>.<ext>
# Served via the authenticated route GET /media/{course_id}/{filename} (no static mount!)
MEDIA_DIR = BASE_DIR / "data" / "media"
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

# Content gallery (media shared across courses): data/gallery/<uuid>.<ext>
# Served via the authenticated route GET /gallery/media/{filename}
GALLERY_DIR = BASE_DIR / "data" / "gallery"
GALLERY_DIR.mkdir(parents=True, exist_ok=True)

# Profile pictures: data/avatars/<uuid>.<ext>
# Served via the authenticated route GET /avatars/{filename} (no static mount!)
AVATAR_DIR = BASE_DIR / "data" / "avatars"
AVATAR_DIR.mkdir(parents=True, exist_ok=True)

# Default profile picture for users without their own uploaded picture
DEFAULT_AVATAR_URL = "/static/default-avatar.png"

# Workspace tasks: file trees of the tasks (public + private in .private/)
# data/workspaces/{task_id}/<path> or data/workspaces/{task_id}/.private/<path>
WORKSPACE_DIR = BASE_DIR / "data" / "workspaces"
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

# Submission snapshots: data/submissions/{submission_id}/workspace.tar.gz
# Upload tasks: submitted file (1 file) under data/submissions/{id}/<name>
SUBMISSION_DIR = BASE_DIR / "data" / "submissions"
SUBMISSION_DIR.mkdir(parents=True, exist_ok=True)

# Sleep backups: workspace volumes that moved from the compute engine
# to the server on idle kill (data/workspace_backups/ws-{c}-{t}-{s}.tar.gz
# + .json meta). On the next workspace start they are restored into the fresh
# volume (see services/workspace_service.ensure_workspace).
WORKSPACE_BACKUP_DIR = BASE_DIR / "data" / "workspace_backups"
WORKSPACE_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
# Retention: backup is deleted X days after last activity.
WORKSPACE_BACKUP_RETENTION_DAYS = int(
    os.getenv("WORKSPACE_BACKUP_RETENTION_DAYS", "30"))

# Upload tasks: template + sample solution files (file as uploaded,
# name from task fields) under data/upload_tasks/{task_id}/<name>
UPLOAD_TASK_DIR = BASE_DIR / "data" / "upload_tasks"
UPLOAD_TASK_DIR.mkdir(parents=True, exist_ok=True)

# Size limit for upload tasks (per uploaded file: template,
# sample solution, student submission)
UPLOAD_MAX_FILE_BYTES = 200 * 1024 * 1024  # 200 MB

# Additional materials (info tab): arbitrary files, folder tree in the DB,
# content under data/course_files/course_{cid}/{file_id}
COURSE_FILES_DIR = BASE_DIR / "data" / "course_files"
COURSE_FILES_DIR.mkdir(parents=True, exist_ok=True)

# Version snapshots of the workspace file trees in task versions:
# data/version_snapshots/{version_id}/workspace.tar.gz (+ meta.json)
VERSION_SNAPSHOT_DIR = BASE_DIR / "data" / "version_snapshots"
VERSION_SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)

# ─── Server ──────────────────────────────────────────
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
DEBUG = os.getenv("DEBUG", "true").lower() in ("true", "1", "yes")
# Base domain of the preview subdomains (workspace web UIs): each app
# gets https://<task>-<port>-<user>-<h6>.<PREVIEW_BASE_DOMAIN>/ —
# the apps run on / (no base path), routing/auth is handled by the
# middleware in services/preview_proxy.py. Prerequisites: wildcard
# DNS + TLS (wildcard certificate) + nginx server block WITHOUT
# X-Frame-Options. Empty = off.
PREVIEW_BASE_DOMAIN = os.getenv("PREVIEW_BASE_DOMAIN", "").strip().lower()
# Public base domain of the app for generated URLs (e.g. MCP URL in
# the user settings): the UI always shows URLs with this domain, not with
# the request's host — otherwise outdated access domains (e.g.
# cg2-04.…-bonn.de) leak into copied configs. Empty = derive from request (dev).
PUBLIC_DOMAIN = os.getenv("PUBLIC_DOMAIN", "").strip().lower()

# ─── Database ──────────────────────────────────────────────────
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"sqlite:///{DB_FILE}"
)

# ─── Auth / JWT ─────────────────────────────────────────────────
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me-in-production")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "480"))  # 8h

# ─── LLM / OpenAI-compatible endpoint ──────────────────────────
LLM_API_URL = os.getenv("LLM_API_URL", "http://localhost:8001/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "sk-default")
LLM_MODEL = os.getenv("LLM_MODEL", "Qwen3-32B")
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.1"))
LLM_TIMEOUT = int(os.getenv("LLM_TIMEOUT", "120"))

# Public endpoint for non-sensitive tasks
# (e.g. generating new tasks or sample solutions).
# Leave empty = the private endpoint (as above) is used.
LLM_API_URL_PUBLIC = os.getenv("LLM_API_URL_PUBLIC", "")
LLM_API_KEY_PUBLIC = os.getenv("LLM_API_KEY_PUBLIC", "")
LLM_MODEL_PUBLIC = os.getenv("LLM_MODEL_PUBLIC", "")

# AI assistant (OpenCode container per user, see docs/LLM-plans/ai-chat-opencode.md)
AI_ENGINE = os.getenv("AI_ENGINE", "")  # compute engine name (empty = first reachable, local first)
# Who may use the AI chat: comma list of roles (admin, staff, user) and/or usernames; "all" = everyone
AI_CHAT_USERS = {x.strip().lower() for x in os.getenv("AI_CHAT_USERS", "admin").split(",") if x.strip()}
AI_MAX_CONCURRENT = int(os.getenv("AI_MAX_CONCURRENT", "4"))  # parallel LLM requests, all users
AI_MAX_CONCURRENT_USER = int(os.getenv("AI_MAX_CONCURRENT_USER", "2"))
AI_CONTEXT_TOKENS = int(os.getenv("AI_CONTEXT_TOKENS", "200000"))  # older history gets summarized
AI_OUTPUT_TOKENS = int(os.getenv("AI_OUTPUT_TOKENS", "32000"))

# Image endpoint (create/edit images, e.g. Qwen-Image via vLLM-Omni).
# OpenAI-compatible /v1 with /v1/images/generations + /v1/images/edits.
# Default points to the venusberg image tunnel (8002).
LLM_IMAGE_API_URL = os.getenv("LLM_IMAGE_API_URL", "http://localhost:8002/v1")
LLM_IMAGE_API_KEY = os.getenv("LLM_IMAGE_API_KEY", "sk-default")
LLM_IMAGE_MODEL = os.getenv("LLM_IMAGE_MODEL", "qwen-image-turbo")

# ─── Retention periods (services/retention.py) ──────────────
# Permanently empty the trash: "off" | "dry-run" (log only) | "on"
TRASH_AUTO_PURGE = os.getenv("TRASH_AUTO_PURGE", "dry-run").strip().lower()
TRASH_RETENTION_DAYS = int(os.getenv("TRASH_RETENTION_DAYS", "90"))

# ─── LDAP (optional) ───────────────────────────────────────────
LDAP_ENABLED = os.getenv("LDAP_ENABLED", "false").lower() in ("true", "1", "yes")
LDAP_SERVER = os.getenv("LDAP_SERVER", "ldap.uni.de")
LDAP_BASE_DN = os.getenv("LDAP_BASE_DN", "ou=people,dc=uni,dc=de")
LDAP_BIND_DN = os.getenv("LDAP_BIND_DN", "cn=admin,dc=uni,dc=de")
LDAP_BIND_PW = os.getenv("LDAP_BIND_PW", "")
LDAP_USER_SEARCH = os.getenv("LDAP_USER_SEARCH", "(uid={username})")

# ─── Compute / workspaces ──────────────────────────────────────────
# Connection to compute engines for workspace tasks (per-student Docker containers
# on a separate or local server, see docs/installation.md).
# Workspace tasks are always available; without a reachable engine the
# views degrade cleanly (no feature flag anymore).
COMPUTE_AGENT_URL = os.getenv("COMPUTE_AGENT_URL", "http://127.0.0.1:8700")
COMPUTE_AGENT_KEY = os.getenv("COMPUTE_AGENT_KEY", "")
# True only if a local agent is EXPLICITLY declared (compose `environment`
# or .env) — then it appears in the admin registry as the "local" engine.
# The bare hardcoded default above doesn't count as a declaration.
COMPUTE_AGENT_URL_EXPLICIT = "COMPUTE_AGENT_URL" in os.environ

# ─── Web push (M3: browser push via FCM/VAPID) ─────────────────
# One-time generated ECDSA P-256 pair (base64url). The private key
# signs the VAPID JWT for the FCM web push endpoint (never leaves the
# server); the public key is handed out to the browsers
# (PushManager.subscribe). PUSH_APP_URL = canonical site URL,
# serves as the VAPID "sub" claim. Push is only active if all three
# values are set → otherwise the feature is cleanly hidden.
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "")
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "")
PUSH_APP_URL = os.getenv("PUSH_APP_URL", "").strip().rstrip("/")


def push_enabled() -> bool:
    """Web push available? (keys + site URL set in .env)"""
    return bool(VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY and PUSH_APP_URL)


# ─── Time ──────────────────────────────────────────────────────
# Campus zone: interprets deadlines without a zone marker. The web UI
# supplies the creator's browser zone (deadline_tz); the MCP path
# and old DB entries supply naive wall-clock times → campus zone.
# All other timestamps consistently use UTC (see services/timeutil.py).
CAMPUS_TIMEZONE = os.getenv("CAMPUS_TIMEZONE", "Europe/Berlin")

# ─── Frontend ───────────────────────────────────────────────────
CODEMIRROR_THEME = os.getenv("CODEMIRROR_THEME", "dracula")
CODEMIRROR_VERSION = "5.65.16"

# ─── Excel export ────────────────────────────────────────────────
EXCEL_SHEET_NAME = os.getenv("EXCEL_SHEET_NAME", "Punktestand")

# ─── Course material import (zip) ─────────────────────────────────
# Staging directory: data/imports/course_{id}/{job_id}/
# (upload.zip + extracted/ + sidecars/ = .md conversions of docx/pptx/pdf)
IMPORT_DIR = BASE_DIR / "data" / "imports"
IMPORT_DIR.mkdir(parents=True, exist_ok=True)

IMPORT_MAX_ZIP_BYTES = int(os.getenv("IMPORT_MAX_ZIP_BYTES", str(500 * 1024 * 1024)))            # 500 MB
IMPORT_MAX_SINGLE_FILE_BYTES = int(os.getenv("IMPORT_MAX_SINGLE_FILE_BYTES", str(200 * 1024 * 1024)))  # 200 MB
IMPORT_MAX_ENTRIES = int(os.getenv("IMPORT_MAX_ENTRIES", "10000"))
IMPORT_MAX_EXTRACTED_BYTES = int(os.getenv("IMPORT_MAX_EXTRACTED_BYTES", str(1024 * 1024 * 1024)))  # 1 GB
IMPORT_MIN_FREE_DISK_FACTOR = float(os.getenv("IMPORT_MIN_FREE_DISK_FACTOR", "3.0"))  # free space ≥ factor × zip size
IMPORT_LLM_CONCURRENCY = int(os.getenv("IMPORT_LLM_CONCURRENCY", "2"))     # parallel LLM calls per import (GPU protection)
IMPORT_FILE_CONCURRENCY = int(os.getenv("IMPORT_FILE_CONCURRENCY", "4"))   # parallel file analyses
IMPORT_CHUNK_CHARS = int(os.getenv("IMPORT_CHUNK_CHARS", "40000"))         # max. characters per text chunk (analysis)
CHAPTER_INPUT_WARN_CHARS = int(os.getenv("CHAPTER_INPUT_WARN_CHARS", "120000"))    # warning threshold for very large chapter source texts (script, no cap)
IMPORT_SLIDE_DECK_SOURCE_WARN_CHARS = int(os.getenv("IMPORT_SLIDE_DECK_SOURCE_WARN_CHARS", "120000"))  # warning threshold for very large deck source texts (slides, no cap)
IMPORT_READ_CHARS = int(os.getenv("IMPORT_READ_CHARS", "30000"))           # per read_file call of the planner
IMPORT_READ_LINES = int(os.getenv("IMPORT_READ_LINES", "1500"))
IMPORT_PLAN_MAX_ITERATIONS = int(os.getenv("IMPORT_PLAN_MAX_ITERATIONS", "10"))
IMPORT_PLAN_TOOL_BUDGET = int(os.getenv("IMPORT_PLAN_TOOL_BUDGET", "150000"))  # sum of the tool results (planner)
IMPORT_GATHER_MAX_ITERATIONS = int(os.getenv("IMPORT_GATHER_MAX_ITERATIONS", "8"))  # agentic source collection (script/slides)
IMPORT_PNG_DPI = int(os.getenv("IMPORT_PNG_DPI", "300"))                   # PDF figure → PNG
IMPORT_PNG_MAX_DIM = int(os.getenv("IMPORT_PNG_MAX_DIM", "4096"))          # dimension cap (PNG file size)
IMPORT_EMBED_MIN_PX = int(os.getenv("IMPORT_EMBED_MIN_PX", "150"))         # PDF-embedded image: max. edge < → noise (M2)
IMPORT_MEDIA_TRIAGE_MAX_IMAGES = int(os.getenv("IMPORT_MEDIA_TRIAGE_MAX_IMAGES", "300"))  # M3b: max. LLM triage calls per import (rest stays "unknown")
IMPORT_SCAN_PNG_DPI = int(os.getenv("IMPORT_SCAN_PNG_DPI", "150"))             # M3: page PNG DPI (vision input)
IMPORT_PAGE_CONCURRENCY = int(os.getenv("IMPORT_PAGE_CONCURRENCY", "2"))       # M3: parallel page transcriptions
IMPORT_SLIDE_DECK_MAX_SLIDES_1TO1 = int(os.getenv("IMPORT_SLIDE_DECK_MAX_SLIDES_1TO1", "150"))  # safety cap for source slides (1:1 mode)
# feature timeouts in seconds (local models can be slow)
IMPORT_TIMEOUT_ANALYSIS = int(os.getenv("IMPORT_TIMEOUT_ANALYSIS", "180"))
IMPORT_TIMEOUT_MEDIA = int(os.getenv("IMPORT_TIMEOUT_MEDIA", "120"))
IMPORT_TIMEOUT_PLAN = int(os.getenv("IMPORT_TIMEOUT_PLAN", "900"))
IMPORT_TIMEOUT_CONVERT = int(os.getenv("IMPORT_TIMEOUT_CONVERT", "600"))

# ─── AICampus transfer (course materials export/import, PROF/admin) ──
# Staging directory for import zips: data/aicampus_transfer/course_{id}/{token}/
# (upload.zip + extracted/). Size limits: IMPORT_MAX_* above.
TRANSFER_DIR = BASE_DIR / "data" / "aicampus_transfer"
TRANSFER_DIR.mkdir(parents=True, exist_ok=True)