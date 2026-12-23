# AICampus — Configuration

All configuration options and how they are resolved.

## Precedence (highest → lowest)

1. **Course settings** (per course)
2. **Global settings** (admin console)
3. **`.env` / environment variables** (this document; read by `config.py`)
4. **Defaults** (hard-coded in `config.py`)

Layers 1–2 apply to the LLM endpoints, LDAP, OIDC and the compute engines
(`services/settings_resolver.py`). Everything else comes from `.env` /
defaults only. Course-level overrides that are exposed in the UI (course →
settings) are the compute engines and workspace switches; course-level LLM
and LDAP overrides exist in the data model but are only reachable through
the admin API.

> `.env.example` in the repo root is the template. With Docker, the `.env` in
> the **repo root** is loaded via `env_file`.

## Server & database

| Variable | Default | Description |
|---|---|---|
| `HOST` | `0.0.0.0` | Bind address (uvicorn) |
| `PORT` | `8000` | Port |
| `DEBUG` | `true` | Debug mode; also enables `/docs`, `/redoc`, `/openapi.json` — **set `false` in production** |
| `DATABASE_URL` | `sqlite:///<repo>/data/aicampus.db` | SQLAlchemy URL. SQLite (WAL mode) is the supported database; in Docker the compose file sets `sqlite:////app/data/aicampus.db` |
| `PUBLIC_DOMAIN` | *(empty)* | Public domain used for URLs shown in the UI (e.g. the MCP URL in the user settings). Empty = derived from the request |
| `PREVIEW_BASE_DOMAIN` | *(empty = off)* | Base domain for **preview subdomains** of workspace web UIs: each app gets `https://<task>-<port>-<user>-<h6>.<domain>/`. Requires wildcard DNS + wildcard TLS certificate + an nginx server block without `X-Frame-Options` ([installation.md §3.3](installation.md#33-preview-subdomains-wildcard-dns--certificate-via-dns-01)). Empty = previews run through the same-origin proxy `/preview/…` |
| `CAMPUS_TIMEZONE` | `Europe/Berlin` | Time zone for deadlines without an explicit zone (MCP, legacy data); the web UI sends the browser's zone |

## Auth / JWT

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | `dev-secret-change-me-in-production` | **JWT signing secret — must be set in production** (the admin console warns otherwise). Also used to derive the preview subdomain tag |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `480` | Session lifetime (8 h) |

Local passwords are stored as salted SHA-256 hashes; the session token is an
httpOnly cookie.

## LLM

AICampus talks to OpenAI-compatible endpoints. There are up to three:

- **Private endpoint** — used for everything involving personal data
  (grading, hints, questions) and as fallback for the others.
- **Public endpoint** (optional) — for non-sensitive generation (tasks,
  sample solutions). Empty = private endpoint.
- **Image endpoint** (optional) — image generation/editing in the media
  library (e.g. Qwen-Image via vLLM-Omni).

| Variable | Default | Description |
|---|---|---|
| `LLM_API_URL` | `http://localhost:8001/v1` | Private endpoint |
| `LLM_API_KEY` | `sk-default` | API key (private) |
| `LLM_MODEL` | `Qwen3-32B` | Model name (private) |
| `LLM_TEMPERATURE` | `0.1` | Sampling temperature |
| `LLM_TIMEOUT` | `120` | Request timeout (seconds) |
| `LLM_API_URL_PUBLIC` / `LLM_API_KEY_PUBLIC` / `LLM_MODEL_PUBLIC` | *(empty)* | Public endpoint — empty = private endpoint |
| `AI_CHAT_USERS` | `admin` | Who may use the AI chat: comma list of roles (`admin`, `staff`, `user`) and/or usernames, `all` = everyone. Staff/admins get a container with files, everyone else chats without one |
| `LLM_IMAGE_API_URL` / `LLM_IMAGE_API_KEY` / `LLM_IMAGE_MODEL` | `http://localhost:8002/v1` / `sk-default` / `qwen-image-turbo` | Image endpoint |
| `LLM_MAX_CONTINUATIONS` | `4` | Follow-up requests when an answer is cut off (`finish_reason=length`) |
| `REPORT_TIMEOUT` | `180` | Timeout for large report prompts (s) |
| `APPLET_TIMEOUT` / `APPLET_MAX_TOKENS` | `600` / `40000` | Applet generation budget |
| `SLIDES_MAX_TOKENS` | `16384` | Token budget for slide deck generation |

Vision features (media descriptions, handwriting → LaTeX, PDF page
transcription in the import) need a vision-capable model on the private
endpoint. LLM output language follows the course language automatically.

### Examples

**vLLM on a university GPU server:**

```bash
LLM_API_URL=http://llm-server.uni.example:8001/v1
LLM_API_KEY=sk-your-key
LLM_MODEL=Qwen3-32B
```

**Ollama (local):**

```bash
LLM_API_URL=http://localhost:11434/v1
LLM_API_KEY=ollama
LLM_MODEL=qwen2.5:32b
```

**SSH tunnel to an LLM server reachable only via SSH** (systemd service that
survives reboots, incl. Docker/UFW notes):
[installation.md §5](installation.md#5-reaching-the-llm-via-ssh-llm-tunnel-service).

### In the UI

- **Admin console → LLM configuration:** private / public / image endpoint,
  model, key, **connection test**, custom grading prompt (default prompts
  live in `prompts/`).
- **Admin console → LLM debug log:** recent LLM calls (kept 7 days).

## Login: LDAP and OIDC (optional)

| Variable | Default | Description |
|---|---|---|
| `LDAP_ENABLED` | `false` | Enable LDAP authentication |
| `LDAP_SERVER` | `ldap.uni.de` | Server URL (`ldap://…` / `ldaps://…`) |
| `LDAP_BASE_DN` | `ou=people,dc=uni,dc=de` | Search base |
| `LDAP_BIND_DN` | `cn=admin,dc=uni,dc=de` | Bind DN |
| `LDAP_BIND_PW` | *(empty)* | Bind password |
| `LDAP_USER_SEARCH` | `(uid={username})` | User filter — for Active Directory e.g. `(sAMAccountName={username})` |

LDAP can also be configured (with a connection test) in the admin console.
With LDAP enabled, users are created automatically on their first successful
login; passwords are then managed by LDAP.

**OIDC** (e.g. Shibboleth via OpenID Connect, authorization code flow + PKCE)
is configured **only in the admin console** (discovery URL, client ID/secret,
scopes, allowed affiliations, button label). Redirect URI:
`https://<domain>/auth/oidc/callback`. IdP accounts are linked to AICampus
users only via the IdP subject, never by name.

Self-registration (`/signup`) creates ordinary users. The global role
**Staff** (may create courses) and **Admin** are assigned in the admin
console.

## Compute / workspaces

| Variable | Default | Description |
|---|---|---|
| `COMPUTE_AGENT_URL` | `http://127.0.0.1:8700` | URL of the fallback engine "local". It is used only as long as no global engines are registered in the admin console (and shown there if set explicitly, e.g. by the compose file) |
| `COMPUTE_AGENT_KEY` | *(empty)* | HMAC key — **must equal the agent's `AGENT_KEY`**. Empty = no auth (development only!) |
| `WORKSPACE_BACKUP_RETENTION_DAYS` | `30` | Sleep backups (idle workspaces moved to the server) are deleted this many days after the last activity |

> **Engine registry:** engines (local + remote) are registered in the admin
> console (name, URL, key, allowed GPUs). Once one global engine is
> registered, the `.env` engine no longer applies — register the local
> agent there too if you still need it. Courses can add their own
> engines (course → settings). Details:
> [installation.md §4](installation.md#4-mode-b--multi-server-compute-servers--ssh-tunnel).

Compute agent variables (set in the compose files or `deploy/.env` on the
compute server):

| Variable | Default | Description |
|---|---|---|
| `AGENT_KEY` | *(empty)* | HMAC key (required by `compose.compute-only.yml`) |
| `AGENT_HOST` / `AGENT_PORT` | `127.0.0.1` / `8700` | Bind address / port |
| `ASSET_ROOT` / `ASSET_ROOT_HOST` | `/opt/aicampus/assets` / — | Asset directory inside the agent container and the same path on the host (compose derives it from `${PWD}` — **run compose from the repo root**) |
| `GPU_ENABLED` | `auto` | `auto` / `true` / `false` |
| `GPU_MAX_JOBS` | `8` | Parallel GPU jobs per agent |
| `IDLE_TIMEOUT` | `1200` | Seconds until an idle workspace container is stopped |
| `AGENT_INIT_TIMEOUT` | `1800` | Timeout for task image builds (`.init.sh`) |
| `AICAMPUS_URL` | *(empty)* | URL of the AICampus app; enables sleep backups (idle workspace volumes are moved to the server and restored on return) |
| `QUOTA_KILL_FACTOR` | `1.5` | Container is stopped when disk usage exceeds factor × quota |
| `AGENT_AUTOPULL` | `false` | Pull missing public images at startup |
| `AGENT_ROOTFS_LIMIT_MB` | `4096` | Max. size of a container's writable root FS layer; above it the container is recreated (volume stays) |
| `AGENT_NET_GUARD` | `true` | Host firewall for container networks (no private ranges/tailnet, host only 80/443) |
| `AGENT_NET_BLOCK_EXTRA` | *(empty)* | Additional blocked destination ranges (comma list, e.g. a university network that trusts the engine IP) |

## Web push (optional)

Browser push notifications are enabled only if all three values are set:

| Variable | Description |
|---|---|
| `VAPID_PRIVATE_KEY` / `VAPID_PUBLIC_KEY` | ECDSA P-256 key pair (base64url), generated once, e.g. with `npx web-push generate-vapid-keys` |
| `PUSH_APP_URL` | Canonical site URL (used as VAPID `sub` claim) |

## Languages

- **UI language** per user (user settings; fallback: browser language, then
  English). **Course language** per course (course settings): content labels
  (Fig./Abb., box titles, references), exports and LLM output.
- Dictionaries live in `i18n/<lang>.json` (key = English source text, value =
  translation). English is the source language; `i18n/en.json` only holds a
  few overrides.
- **Adding a language:** create `i18n/<code>.json` with `_name` (native name),
  `_name_en` (English name, used in LLM prompts) and `_flag`, then translate
  the keys from `i18n/de.json`. No restart is needed. Check completeness with
  `python3 scripts/i18n_check.py`.

## Data retention

| Variable | Default | Description |
|---|---|---|
| `TRASH_AUTO_PURGE` | `dry-run` | Permanently purge the trash: `off` / `dry-run` (log only) / `on`. Only runs if the nightly backup succeeded |
| `TRASH_RETENTION_DAYS` | `90` | Days in the trash before purging |
| `BACKUP_REPO` / `BACKUP_PASSWORD` | *(empty)* | restic repository + password for `deploy/aicampus-backup.sh` ([installation.md §6](installation.md#6-backups--data-locations)) |

## Miscellaneous

| Variable | Default | Description |
|---|---|---|
| `CODEMIRROR_THEME` | `dracula` | Code editor theme |
| `EXCEL_SHEET_NAME` | `Punktestand` | Sheet name of the Excel score export |

## Course material import (ZIP)

| Variable | Default | Description |
|---|---|---|
| `IMPORT_MAX_ZIP_BYTES` | 500 MB | Max. ZIP size |
| `IMPORT_MAX_SINGLE_FILE_BYTES` | 200 MB | Max. size of a single file |
| `IMPORT_MAX_ENTRIES` | `10000` | Max. entries in the ZIP |
| `IMPORT_MAX_EXTRACTED_BYTES` | 1 GB | Max. extracted size |
| `IMPORT_MIN_FREE_DISK_FACTOR` | `3.0` | Free disk space ≥ factor × ZIP size |
| `IMPORT_LLM_CONCURRENCY` | `2` | Parallel LLM calls per import (**protects the GPU**) |
| `IMPORT_FILE_CONCURRENCY` | `4` | Parallel file analyses |
| `IMPORT_PAGE_CONCURRENCY` | `2` | Parallel PDF page transcriptions |
| `IMPORT_TIMEOUT_ANALYSIS` / `_MEDIA` / `_PLAN` / `_CONVERT` | `180` / `120` / `900` / `600` s | Per-stage timeouts (local models can be slow) |
| `IMPORT_PNG_DPI` / `IMPORT_PNG_MAX_DIM` | `300` / `4096` | PDF figure → PNG (DPI, max. dimension) |
| `IMPORT_SLIDE_DECK_MAX_SLIDES_1TO1` | `150` | Safety cap for source slides (1:1 mode) |

The remaining `IMPORT_*` variables (chunk sizes, planner budgets, media
triage) are fine-tuning for the LLM pipeline — the defaults work well.

## Docker Compose specifics

| Variable | Where | Description |
|---|---|---|
| `COMPUTE_AGENT_KEY` | shell export or `deploy/.env` | Interpolated into the agent as `AGENT_KEY` — Compose does **not** use `env_file` for `${…}` interpolation |
| `AICAMPUS_DEV` | `compose.dev.yml` | `1` = asset version (`?v=`) from file mtime, for live editing |
