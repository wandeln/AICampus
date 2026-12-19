# AICampus — Architecture & debugging

Component overview, project layout and troubleshooting.

## Components

1. **AICampus app** (FastAPI, single process): web UI (Jinja2 + HTMX +
   vanilla JS), REST API, grading orchestration, LLM client, media, import,
   MCP server. `main.py` (app, middleware, page routes) + routers in `api/` +
   business logic in `services/`. Database: SQLite in WAL mode
   (`data/aicampus.db`); schema migrations run automatically at startup
   (`database/base.py: migrate_schema`).
2. **Compute agent** (`compute_agent/`): separate FastAPI service on a
   (compute) server that manages the students' workspace containers through
   the **host's Docker daemon**: lifecycle, terminal PTY, runs, preview relay,
   image spec builds, GPU passthrough, idle reaper, disk quota watchdog, sleep
   backups.
3. **App ↔ agent:** HTTP + HMAC operation tokens (60 s, scoped), in both
   directions (agent callbacks: `api/agent_api.py`). Health polling (30 s
   cache) for the engine registry.
4. **LLM endpoints:** OpenAI-compatible APIs (private / public / image), see
   [configuration.md](configuration.md#llm).

Background work (import jobs, LLM answers, retention, sleep-backup cleanup)
runs inside the app process (asyncio tasks / threads) — there is no separate
worker or message queue.

## Project layout

```
AICampus/
├── main.py              # FastAPI app: lifespan (DB setup, admin bootstrap, migrations,
│                        #   background loops), middleware (auth, UI/course language,
│                        #   analytics, security headers, preview subdomains), page routes
├── config.py            # Central configuration (all env vars, see configuration.md)
├── .env.example         # Configuration template
├── Dockerfile           # App image
├── requirements.txt
├── migrate_*.py         # One-off migrations from older versions
│
├── database/
│   ├── base.py          # Engine, session, create_db_and_tables, migrate_schema
│   ├── models.py        # SQLModel tables (User, Course, Task, Submission, ScriptSection,
│   │                    #   CourseMaterial, CourseMedia, ContentVersion, GlobalSettings, …)
│   └── soft_delete.py   # Soft-delete helpers (trash)
│
├── api/                 # FastAPI routers (REST), one module per area:
│   │                    #   auth, admin, analytics, user_settings, i18n,
│   │                    #   course_members, course_search, course_files, course_transfer,
│   │                    #   calendar, tutor, student, review_workspace, image_specs,
│   │                    #   script, script_questions, script_notes, materials, slides,
│   │                    #   slide_annotations, media, gallery, references, importer,
│   │                    #   html_export, versions, forum, dm, notifications, push,
│   │                    #   agent_api (agent callbacks)
│   ├── mcp_server.py    # MCP server (mounted at /mcp)
│   ├── mcp_tokens.py / mcp_oauth.py / mcp_context.py   # MCP auth + "user focus"
│
├── services/            # Business logic (no HTTP), e.g.
│   ├── auth_service.py      # JWT, password hashing, LDAP, RBAC helpers
│   ├── oidc_service.py      # OIDC login (Shibboleth)
│   ├── llm_service.py       # LLM client (all generation/grading calls, output language)
│   ├── grading_service.py   # Grading orchestration for all task types
│   ├── workspace_service.py # Workspace lifecycle, task files, scripts, snapshots
│   ├── compute_client.py    # HTTP client for the compute agent (HMAC, health)
│   ├── import_service.py    # Import wizard job runner (stages, pause/resume/cancel)
│   ├── i18n.py              # Translations (tr/tc), language detection
│   ├── settings_resolver.py # Settings precedence (course → global → env → default)
│   ├── version_service.py / trash_service.py / retention.py
│   └── …                    # media, gallery, references, slides, calendar, notifications, …
│
├── prompts/             # LLM prompt templates (grading, hints, task/MC/workspace/applet
│                        #   generation, script, slides, import, markdown_manual, …)
├── i18n/                # Translation dictionaries: de.json (+ en.json overrides)
│
├── compute_agent/       # Compute agent (own service + Dockerfile)
│   ├── main.py          # Agent app (workspaces, assets, init builds, WS terminal)
│   ├── auth.py          # HMAC op tokens
│   ├── docker_ops.py    # Docker operations (containers, volumes, images, limits)
│   ├── spec.py / image_spec.py  # Workspace spec + image spec validation
│   ├── runs.py / terminal.py    # Run jobs, terminal sessions
│   ├── preview.py / preview_pipe.py  # Preview relay
│   ├── reaper.py / backup.py    # Idle reaper, disk quota, sleep backups
│   └── relay/           # Go relay binary (port forwarding inside containers)
│
├── templates/           # Jinja2 (layout base.html; course/, tutor/, student/, admin/,
│                        #   partials/ incl. about/privacy pages per language)
├── static/
│   ├── css/             # main.css, slides.css, workspace.css
│   ├── js/              # markdown-renderer.js, workspace.js, slides.js, i18n.js, …
│   └── vendor/          # Minified third-party libraries — do not open/edit
│
├── deploy/              # Compose files, nginx template, systemd units, backup script
├── scripts/             # Maintenance tools (migrations, i18n_check.py, verify_backup.sh, …)
├── docs/                # This documentation
└── data/                # Runtime data (gitignored): aicampus.db, media/, avatars/, gallery/,
                         #   workspaces/, submissions/, upload_tasks/, course_files/,
                         #   imports/, workspace_backups/, compute-assets/, …
```

## Internationalization (i18n)

- **Two language levels:** the **UI language** (`users.ui_language`; for
  visitors cookie `lang` → `Accept-Language` → English) for menus, messages
  and notifications, and the **course language** (`courses.language`) for
  content labels (Fig./Abb., box titles, references), exports and LLM output.
  A course has exactly one language.
- **English is the source language:** the English text is the key. One JSON
  dictionary per language in `i18n/<lang>.json`; missing keys fall back to
  English. Values can be plural objects (`{"one": …, "other": …}`).
  Placeholders are named (`{n}`), strings are never concatenated.
- **Usage:** Jinja and JS `_("…")` (UI language) and `_c("…")` (course
  language); Python `tr("…")` / `tc("…")`, `N_()` marks module constants.
  The browser loads the dictionary from `/i18n/<lang>.js`.
- The language of a request is set by middleware in `main.py` (ContextVar);
  the course language is detected from the URL.
- LLM calls get an automatic "output language" instruction (course
  language, or the asker's language for questions/chat).
- Markdown keywords are English; German keywords (e.g. `@startbox:hinweis`,
  `@kap:`) remain as aliases.
- **New language:** add `i18n/<code>.json` (`_name`, `_name_en`, `_flag` +
  translations), check with `python3 scripts/i18n_check.py`.

## MCP server

`api/mcp_server.py` implements a stateless Streamable-HTTP MCP server at
`/mcp`, so MCP clients (Claude, ChatGPT, …) can read and edit course content.

- **Auth:** personal access tokens (`aic_…`, user settings → MCP connection)
  or OAuth (authorization code + PKCE, with consent page). Course allowlist,
  membership and role are checked live on every call; write access is a
  per-course switch.
- **Tools:** course overview/search, read lecture notes, slides, tasks,
  applets, images, references, media and the content gallery; create/edit
  chapters, slide decks, tasks, applets, images, references, calendar events
  and course descriptions; version list/restore; `get_user_focus` (what the
  user currently has open in the browser); `markdown_manual`.
- **Privacy:** students see only released content without solutions;
  submissions, grades, members, forum and settings are never exposed. Every
  MCP edit creates a version.

## Debugging

### Logs

| Component | Source |
|---|---|
| App + agent (Docker) | `docker compose -f deploy/compose.local.yml logs -f <aicampus\|compute-agent>` |
| LLM calls | Admin console → LLM debug log |
| Retention / trash purge | `data/retention.log` |
| LLM tunnel | `journalctl -u aicampus-llm-tunnel -n 50` |
| Compute tunnel | `journalctl -u aicampus-compute-tunnel -n 50` |

The admin console also shows **warnings** for common operational problems
(missing/stale backups, low disk space, insecure configuration).

### API & health endpoints

- **Swagger UI / ReDoc:** `/docs` and `/redoc` — only with `DEBUG=true`.
- **Agent health:** `GET /health` on port 8700 (HMAC token required if
  `AGENT_KEY` is set; returns Docker status, GPUs and agent version). In the
  UI: admin console → Compute / Workspace (status + test button per engine).
- **LLM connection:** admin console → LLM configuration → test.

### Common symptoms

| Symptom | Cause / first check |
|---|---|
| Workspace tasks show "compute server not reachable" | Agent down? Tunnel down? Engine registry (URL/key)? `curl http://127.0.0.1:8700/health` |
| LLM timeouts | Increase `LLM_TIMEOUT` (local models), check LLM server load and tunnel logs |
| Agent does not start (Docker) | `AGENT_KEY` missing (Compose interpolation ignores `env_file` → shell export or `deploy/.env`) |
| `host.docker.internal` not reachable | Tunnel bound to the wrong IP (must be the bridge IP of the Compose network or `0.0.0.0`, see [installation.md §5](installation.md#5-reaching-the-llm-via-ssh-llm-tunnel-service)); UFW rules |
| No images to choose when creating a workspace task | No engine registered / no image specs installed on the engine |
| Untranslated text in a non-English UI | Missing dictionary entry — `python3 scripts/i18n_check.py` lists missing and unused keys |

### Database (development)

```bash
sqlite3 data/aicampus.db ".tables"
sqlite3 data/aicampus.db "select id, username, role from users limit 10;"
```

> Never edit production data without a backup:
> `sqlite3 data/aicampus.db ".backup backup.db"`.
