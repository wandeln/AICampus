"""
Database Engine + Session Management.

Provides SQLModel-compatible engine and session factory for dependency injection.
Supports both SQLite (dev) and PostgreSQL (production).
"""

import re

from sqlalchemy import event, inspect
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, create_engine, Session
from config import DATABASE_URL

# ─── Connection Pool Settings ────────────────────────────────────
if "sqlite" in DATABASE_URL:
    # NullPool: each session opens its own connection and closes it
    # after use. A bounded pool (default 5+10) ran completely empty with
    # long requests (LLM generation, import jobs) → all other
    # requests waited up to 30 s for a connection
    # (server outage 2026-10-06, see docs/LLM-plans/db-incident-2026-10-06.md).
    engine = create_engine(
        DATABASE_URL,
        echo=False,              # Set True for SQL-debug output
        poolclass=NullPool,
        connect_args={"check_same_thread": False},  # Required for SQLite + threads
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, connection_record):
        """Pragmas per connection (on connect: journal_mode only takes effect
        outside a transaction context).

        - WAL: readers and writers no longer block each other.
          Without WAL (journal_mode=delete) a single held
          read connection (e.g. a session during a multi-minute
          LLM call) blocked all writes with "database is locked".
        - busy_timeout: wait up to 10 s for a lock (e.g. from the
          compute agent), instead of 5 s like the pysqlite default.
        - foreign_keys: enforce FK constraints. Without them rows can
          reference deleted parents (e.g. a chapter in an
          already deleted course) and silently show up in a new course
          on ID reuse.
        """
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=10000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
else:
    engine = create_engine(
        DATABASE_URL,
        echo=False,
        pool_size=10,
        max_overflow=20,
        pool_recycle=3600,
    )


def create_db_and_tables():
    """Create all tables. Call once at app startup."""
    SQLModel.metadata.create_all(engine)


def _sqlite_drop_column(conn, table: str, column: str) -> None:
    """Removes a column (SQLite).

    SQLite >= 3.35: ALTER TABLE ... DROP COLUMN; older versions:
    table rebuild (create new table, copy data, drop old one).
    """
    try:
        conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        return
    except Exception:
        pass  # SQLite < 3.35 → rebuild

    cols = [
        row[1]
        for row in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
        if row[1] != column
    ]
    create_sql = conn.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()[0]
    # Remove the column definition from the CREATE TABLE DDL. Two cases:
    # 1) own line (this is how SQLAlchemy creates the table)
    new_create = re.sub(
        rf"^[ \t]*{re.escape(column)}[ \t]+[^\n]*\n",
        "",
        create_sql,
        count=1,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    # 2) appended to the previous line (this is how SQLite rewrites the DDL after
    #    ALTER TABLE ... ADD COLUMN)
    if re.search(rf"\b{re.escape(column)}\b", new_create, flags=re.IGNORECASE):
        new_create = re.sub(
            rf",\s*{re.escape(column)}[ \t]+[A-Za-z0-9_()+'\" ]*",
            "",
            new_create,
            count=1,
            flags=re.IGNORECASE,
        )
    if re.search(rf"\b{re.escape(column)}\b", new_create, flags=re.IGNORECASE):
        raise RuntimeError(
            f"Migration: Spalte {table}.{column} konnte nicht aus dem CREATE-TABLE-DDL entfernt werden."
        )
    new_create = new_create.replace(",\n)", "\n)")
    new_table = f"{table}_migration_tmp"
    new_create = (
        new_create.replace(f'CREATE TABLE "{table}"', f'CREATE TABLE "{new_table}"', 1)
        .replace(f"CREATE TABLE {table}", f"CREATE TABLE {new_table}", 1)
    )
    quoted = ", ".join(f'"{c}"' for c in cols)
    conn.exec_driver_sql(new_create)
    conn.exec_driver_sql(f"INSERT INTO {new_table} ({quoted}) SELECT {quoted} FROM {table}")
    conn.exec_driver_sql(f"DROP TABLE {table}")
    conn.exec_driver_sql(f"ALTER TABLE {new_table} RENAME TO {table}")


def migrate_schema():
    """Migrates schema changes on existing databases.

    create_all() only creates missing tables, but doesn't add new
    columns or remove dropped ones. Here missing columns are
    added and obsolete columns removed (SQLite + PostgreSQL).
    """
    column_migrations = {
        "course_invites": {
            "role": "VARCHAR(7) NOT NULL DEFAULT 'STUDENT'",  # join role of the link
        },
        "users": {
            "avatar": "VARCHAR",  # relative path of the profile picture (avatars/<uuid>.<ext>)
            "deleted_at": "DATETIME",  # soft delete (null = active)
            "profile": "TEXT",  # profile bio (Markdown), public at /u/<username>
            "ui_language": "VARCHAR(10)",  # UI language (NULL = detect from browser once)
        },
        "global_settings": {
            # image endpoint (create/edit images, e.g. Qwen-Image via vLLM-Omni)
            "llm_image_api_url": "VARCHAR",
            "llm_image_api_key": "VARCHAR",
            "llm_image_model": "VARCHAR",
            # OIDC (Shibboleth login)
            "use_oidc": "BOOLEAN DEFAULT 0",
            "oidc_discovery_url": "VARCHAR",
            "oidc_client_id": "VARCHAR",
            "oidc_client_secret": "VARCHAR",
            "oidc_scopes": "VARCHAR",
            "oidc_allowed_affiliations": "VARCHAR",
            "oidc_button_label": "VARCHAR",
            # compute/workspaces (per-student Docker containers)
            "compute_enabled": "BOOLEAN DEFAULT 0",
            "compute_agents": "VARCHAR",  # JSON list [{name,url,key,gpu}]
            "compute_idle_timeout": "INTEGER DEFAULT 1200",
            "workspace_gpu_enabled": "BOOLEAN DEFAULT 0",
            "compute_gpu_max_jobs": "INTEGER DEFAULT 8",
        },
        "course_script_sections": {
            "summary": "TEXT",  # internal LLM summary (not for students)
            "deleted_at": "DATETIME",  # soft delete (null = active)
        },
        "forum_messages": {
            "channel_id": "INTEGER",  # forum channel the message belongs to
        },
        "script_questions": {
            "quote_ctx": "VARCHAR(2000)",  # context around the quote (unambiguous location)
            "quote_off": "INTEGER",  # start offset of the quote within quote_ctx
            "is_anonymous": "BOOLEAN DEFAULT 0",  # name hidden (except for the author)
            # questions about slides (presentation): deck + slide (null = script question)
            "deck_id": "INTEGER",
            "slide_uid": "VARCHAR(64)",
            "slide_h": "INTEGER DEFAULT 0",
            "slide_v": "INTEGER DEFAULT 0",
        },
        "script_notes": {
            # private notes on slides: deck + slide (null = script note)
            "deck_id": "INTEGER",
            "slide_uid": "VARCHAR(64)",
            "slide_h": "INTEGER DEFAULT 0",
            "slide_v": "INTEGER DEFAULT 0",
        },
        "mcp_events": {
            "error": "VARCHAR(500)",  # error message of failed tool calls (analytics)
        },
        "user_courses": {
            "annotation": "TEXT",  # free note per member (e.g. exercise group)
        },
        "courses": {
            "toc_visible": "BOOLEAN DEFAULT 1",  # table of contents visible to students
            "deleted_at": "DATETIME",  # soft delete (null = active)
            # short_info comes from the rename (see column_renames) — do NOT
            # add it here, otherwise it would be created twice and the rename skipped.
            "teaser_media_id": "INTEGER",  # teaser medium from the course media (null = none)
            # lifecycle: approval/self-enrollment + archiving
            "enroll_open": "BOOLEAN DEFAULT 0",
            "enroll_until": "DATETIME",
            "max_participants": "INTEGER",
            "archived_at": "DATETIME",
            "language": "VARCHAR(10) NOT NULL DEFAULT 'de'",  # course language; existing courses are German
        },
        "tasks": {
            # (legacy columns workspace_spec/workspace_dataset were replaced with the
            # script model — see column_drops; migration:
            # scripts/migrate_workspace_scripts.py, ran once.)
            "workspace_main_file": "VARCHAR",  # editor main file (relative)
            "workspace_assets_status": "TEXT",  # JSON per agent: assets + task_image status
            "workspace_engines": "VARCHAR",  # JSON list of engine names (ordered) — engine pool
            "workspace_image": "VARCHAR",  # image spec name (course scope > global)
            # script-based workspace model (environment per task):
            "workspace_timeout": "INTEGER DEFAULT 900",  # run timeout (s, 1–7200)
            "workspace_cpu": "REAL DEFAULT 2",  # CPU limit
            "workspace_memory": "VARCHAR DEFAULT '4g'",  # memory limit
            "workspace_disk_quota": "REAL DEFAULT 1.0",  # disk quota of the student volume in GB (0 = no limit)
            "workspace_internet": "BOOLEAN DEFAULT 0",  # internet for student runs
            "workspace_preview_root_ports": "VARCHAR",  # JSON list of ports without base-path preview (e.g. [8000])
            "mc_data": "TEXT",  # multiple choice: questions/options/feedback as JSON
            "text_template": "TEXT",  # text task: answer scaffold (cloze/table) as Markdown
            "auto_grading_enabled": "BOOLEAN DEFAULT 1",  # automatic LLM grading (default: ON)
            "solution_release": "VARCHAR(10) DEFAULT 'never'",  # sample solution for students: never | closed | always
            # upload tasks: original file names (file under data/upload_tasks/{task_id}/)
            "upload_template": "VARCHAR",  # template file (download for students)
            "upload_solution_file": "VARCHAR",  # sample solution file (hidden, LLM grading)
            "applet_src": "VARCHAR",  # applet task: /media/…/x.html#params
            "deleted_at": "DATETIME",  # soft delete (null = active)
        },
        "submissions": {
            "workspace_snapshot": "VARCHAR",  # path to workspace.tar.gz
            "mc_result": "TEXT",  # MC: persisted grading result (JSON)
            "upload_file": "VARCHAR",  # upload task: original file name (submissions/{id}/<name>)
            "applet_result": "TEXT",  # applet task: JSON {score, feedback, state}
        },
        "task_workspace_files": {
            "sort_order": "INTEGER",  # manual file order per folder (NULL = alphabetical)
            "access": "VARCHAR(16)",  # explicit access class (NULL=inherit; readonly/hidden)
        },
        "content_versions": {
            "file_snapshot": "VARCHAR",  # relative path of the workspace file tree snapshot (task versions only)
        },
        "workspace_runs": {
            "submission_id": "INTEGER",  # grading/tutor rerun: link to the submission
        },
        "course_settings": {
            "compute_enabled": "BOOLEAN",  # None = global settings (workspace tasks)
            "compute_gpu_enabled": "BOOLEAN",  # None = global (GPU passthrough)
            "compute_agents": "VARCHAR",  # JSON list [{name,url,key,gpu}] (override)
        },
        "course_materials": {
            "display_order": "INTEGER DEFAULT 0",  # order (multiple slide decks per course)
            "summary": "TEXT",  # internal LLM summary (not for students; slide decks)
            "deleted_at": "DATETIME",  # soft delete (null = active)
        },
        "course_imports": {
            "slides_plan": "JSON NOT NULL DEFAULT '[]'",  # slide plan (separate from the script plan)
            "references_status": "VARCHAR(20) DEFAULT 'pending'",  # stage: source import
            "reference_map": "JSON NOT NULL DEFAULT '{}'",  # detected sources (BibTeX keys)
            "ref_extract_status": "VARCHAR(20) DEFAULT 'pending'",  # stage: LLM source extraction
            "slides_plan_status": "VARCHAR(20) DEFAULT 'pending'",  # stage: slide planner
            "tasks_plan": "JSON NOT NULL DEFAULT '[]'",  # task plan (1 entry = 1 exercise task)
            "tasks_plan_status": "VARCHAR(20) DEFAULT 'pending'",  # stage: task planner
            "tasks_status": "VARCHAR(20) DEFAULT 'pending'",  # stage: task generation
        },
        "course_media": {
            "content_hash": "VARCHAR(64)",  # SHA256 of the source file (media import dedup)
            "deleted_at": "DATETIME",  # soft delete (null = active)
        },
        "llm_debug_entries": {
            "user_id": "INTEGER",  # triggering user (NULL = no user context)
        },
        "notifications": {
            "channel_id": "INTEGER",  # forum channel (forum_message only; auto-read on channel visit)
            "chat_id": "INTEGER",  # DM chat (dm_message only; auto-read on chat open)
        },
        "challenges": {
            "display_order": "INTEGER DEFAULT 0",  # order (tie → name)
        },
        "mcp_tokens": {
            "allow_write": "BOOLEAN DEFAULT 1",  # PAT write switch (settings → MCP)
        },
        # access per course ('read'/'write'); NULL = not yet migrated (see _migrate_mcp_course_access)
        "mcp_token_courses": {"access": "VARCHAR(10)"},
        "mcp_oauth_grant_courses": {"access": "VARCHAR(10)"},
        "mcp_oauth_tokens": {
            # replay tolerance for refresh rotation (ChatGPT 400s, see McpOAuthToken)
            "prev_refresh_hash": "VARCHAR(64)",
            "prev_refresh_valid_until": "DATETIME",
        },
    }
    column_drops = {
        "course_media": ["is_visible"],  # visibility is controlled by the embedding content
        "course_imports": ["refine_status"],  # stage "revision" dropped
        # YAML spec model replaced by scripts + simple fields (2026-09);
        # migration: scripts/migrate_workspace_scripts.py (once, ran).
        # artifact collection removed (2026-09): result data comes via
        # test output (test.sh/.test_private.sh echo metrics concisely).
        # code tasks removed (2026-10): template/tests replaced by workspace.
        "tasks": ["workspace_spec", "workspace_dataset", "workspace_artifacts",
                  "code_template", "test_code"],
        # is_public (path convention) replaced by explicit access classes;
        # migration: scripts/migrate_workspace_access.py (once).
        "task_workspace_files": ["is_public"],
        # invite link (2026-12): guest rights = student rights (deck access level);
        # link off = delete row (links with level 'off' are deleted beforehand).
        "slide_invites": ["level"],
        # public LLM endpoint removed (2026-12): external LLMs connect via MCP.
        "global_settings": ["llm_api_url_public", "llm_api_key_public", "llm_model_public"],
        "llm_debug_entries": ["is_public"],
    }
    # column renames (idempotent): table -> {old name: new name}
    column_renames = {
        # code tasks removed (2026-10): column now stores only the
        # MC answers (mc:v1:<json> payload).
        "submissions": {"code_solution": "mc_answers"},
        # semester label is optional and freely usable (course label/module number).
        "courses": {"semester": "short_info"},
    }
    is_sqlite = "sqlite" in DATABASE_URL

    with engine.begin() as conn:
        # unique constraint (max. one material per course & type) is obsolete:
        # multiple slide decks may exist per course (scripts are
        # chapters and live in course_script_sections).
        if is_sqlite:
            # In SQLite the constraint is part of the CREATE TABLE DDL
            # (UNIQUE table constraint, realized as auto index) and can't
            # be removed via DROP INDEX → rebuild the table without the
            # constraint, copy data, replace the old table.
            row = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='course_materials'"
            ).fetchone()
            if row and re.search(
                r"CONSTRAINT\s+uq_material_course_type\s+UNIQUE", row[0], re.IGNORECASE
            ):
                new_ddl = re.sub(
                    r"^\s*CONSTRAINT\s+uq_material_course_type\s+UNIQUE"
                    r"\s*\(course_id\s*,\s*material_type\)\s*,?\s*$",
                    "",
                    row[0],
                    count=1,
                    flags=re.IGNORECASE | re.MULTILINE,
                )
                tmp = "course_materials_migration_tmp"
                conn.exec_driver_sql(
                    new_ddl.replace("course_materials", tmp, 1)
                )
                conn.exec_driver_sql(
                    f"INSERT INTO {tmp} SELECT * FROM course_materials"
                )
                conn.exec_driver_sql("DROP TABLE course_materials")
                conn.exec_driver_sql(f"ALTER TABLE {tmp} RENAME TO course_materials")
                # secondary index is dropped with the old table → recreate
                conn.exec_driver_sql(
                    "CREATE INDEX ix_course_materials_course_id"
                    " ON course_materials (course_id)"
                )
        else:
            conn.exec_driver_sql(
                "ALTER TABLE course_materials DROP CONSTRAINT IF EXISTS uq_material_course_type"
            )

        for table, new_columns in column_migrations.items():
            if is_sqlite:
                rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
                if not rows:
                    continue
                existing = {row[1] for row in rows}
                for col, col_type in new_columns.items():
                    if col not in existing:
                        conn.exec_driver_sql(
                            f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"
                        )
            else:
                for col, col_type in new_columns.items():
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_type}"
                    )

        _migrate_slide_invites_off(conn)

        for table, dropped in column_drops.items():
            if is_sqlite:
                rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
                if not rows:
                    continue
                existing = {row[1] for row in rows}
                for col in dropped:
                    if col in existing:
                        _sqlite_drop_column(conn, table, col)
            else:
                for col in dropped:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table} DROP COLUMN IF EXISTS {col}"
                    )

        for table, renames in column_renames.items():
            if is_sqlite:
                # SQLite >= 3.25: ALTER TABLE ... RENAME COLUMN
                rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
                if not rows:
                    continue
                existing = {row[1] for row in rows}
                for old_name, new_name in renames.items():
                    if old_name in existing and new_name not in existing:
                        conn.exec_driver_sql(
                            f"ALTER TABLE {table} RENAME COLUMN {old_name} TO {new_name}"
                        )
            else:
                for old_name, new_name in renames.items():
                    row = conn.exec_driver_sql(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = :t AND column_name = :c",
                        {"t": table, "c": old_name},
                    ).fetchone()
                    if row:
                        conn.exec_driver_sql(
                            f"ALTER TABLE {table} RENAME COLUMN {old_name} TO {new_name}"
                        )

        _migrate_mcp_course_access(conn)

    # own connection: PRAGMA foreign_keys only takes effect outside a
    # transaction (see function).
    _migrate_courses_autoincrement()


# write only counts if the user is tutor/prof in the course (or global admin).
_MCP_CAN_WRITE_SQL = (
    "(EXISTS (SELECT 1 FROM users u WHERE u.id = {uid} AND u.role = 'ADMIN')"
    " OR EXISTS (SELECT 1 FROM user_courses uc WHERE uc.user_id = {uid}"
    " AND uc.course_id = {tbl}.course_id AND uc.role_in_course IN ('PROF', 'TUTOR')))"
)


def _migrate_slide_invites_off(conn) -> None:
    """One-time before dropping slide_invites.level: links with level 'off'
    were invalid → delete them (without the level column they would count as active)."""
    cols = {c["name"] for c in inspect(conn).get_columns("slide_invites")} if inspect(conn).has_table("slide_invites") else set()
    if "level" in cols:
        conn.exec_driver_sql("DELETE FROM slide_invites WHERE level = 'off'")


def _migrate_mcp_course_access(conn) -> None:
    """One-time (idempotent, only rows with access IS NULL): old global
    write switch → per-course access. 'write' only where writing was actually
    possible so far (switch on AND tutor/prof/admin), otherwise 'read'.
    """
    tok_uid = "(SELECT t.user_id FROM mcp_tokens t WHERE t.id = mcp_token_courses.token_id)"
    conn.exec_driver_sql(
        "UPDATE mcp_token_courses SET access = CASE WHEN"
        " COALESCE((SELECT t.allow_write FROM mcp_tokens t WHERE t.id = mcp_token_courses.token_id), TRUE)"
        " AND " + _MCP_CAN_WRITE_SQL.format(uid=tok_uid, tbl="mcp_token_courses") +
        " THEN 'write' ELSE 'read' END WHERE access IS NULL"
    )
    conn.exec_driver_sql(
        "UPDATE mcp_oauth_grant_courses SET access = CASE WHEN"
        " EXISTS (SELECT 1 FROM mcp_oauth_tokens o WHERE o.user_id = mcp_oauth_grant_courses.user_id"
        " AND o.client_id = mcp_oauth_grant_courses.client_id AND o.allow_write)"
        " AND " + _MCP_CAN_WRITE_SQL.format(uid="mcp_oauth_grant_courses.user_id", tbl="mcp_oauth_grant_courses") +
        " THEN 'write' ELSE 'read' END WHERE access IS NULL"
    )


def _migrate_courses_autoincrement() -> None:
    """One-time: rebuild courses table without ID reuse (SQLite).

    Without AUTOINCREMENT SQLite sets the next course ID to the last
    deleted rowid — orphaned leftover data of the deleted course would
    then silently "belong" to the new course (incident 2026-10-20:
    test course 37 deleted → its chapter + student views ended up in the
    new course 37 "VRVis Demo"). AUTOINCREMENT makes ID reuse
    impossible; the migration runs with FKs OFF and its own connection,
    because PRAGMA foreign_keys has no effect inside a transaction.
    """
    if "sqlite" not in DATABASE_URL:
        return
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        row = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='courses'"
        ).fetchone()
        if not row or "AUTOINCREMENT" in (row[0] or "").upper():
            return
        cur.execute("PRAGMA foreign_keys=OFF")
        ddl = row[0]
        ddl = ddl.replace(
            "id INTEGER NOT NULL,",
            "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,",
        )
        ddl = re.sub(r"^[ \t]*PRIMARY KEY \(id\),[ \t]*\n", "", ddl, flags=re.MULTILINE)
        tmp = "courses_autoincrement_tmp"
        ddl = ddl.replace("CREATE TABLE courses", f"CREATE TABLE {tmp}", 1)
        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute(ddl)
            cur.execute(f"INSERT INTO {tmp} SELECT * FROM courses")
            cur.execute("DROP TABLE courses")
            cur.execute(f"ALTER TABLE {tmp} RENAME TO courses")
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        cur.execute("PRAGMA foreign_keys=ON")
    finally:
        raw.close()


def get_session():
    """Yield a DB session. Use as FastAPI dependency: `Depends(get_session)`"""
    with Session(engine) as session:
        yield session


# register soft delete read filter (must run before the first queries)
from database import soft_delete  # noqa: E402,F401