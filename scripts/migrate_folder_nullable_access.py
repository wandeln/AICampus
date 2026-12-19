#!/usr/bin/env python3
"""
One-shot migration: make ``task_workspace_folders.access`` nullable
(NULL = explicitly "edit") + dedup duplicate (task_id, path) rows.

Background: since the folder persistence feature (folderApi) a row means
"explicit folder" — also with ``access=NULL`` (edit). The column was
historically NOT NULL (rows only existed for readonly/hidden) → INSERT/UPDATE
with NULL would otherwise crash (e.g. ``create_task_folder``,
``set_folder_access(None)``).

Part 1 — dedup (defensive, idempotent): reduce duplicate rows per (task_id, path)
to the highest id. The unique constraint
``uq_ws_folder_task_path`` prevents new duplicates; older leftovers
(race before the constraint existed) are cleaned up this way.

Part 2 — nullable access (idempotent, only if needed):
- SQLite: table rebuild (CREATE new / COPY / DROP / RENAME) with
  ``access VARCHAR(16)`` (nullable) + re-create indexes/constraint
  (DDL is transactional in SQLite — all or nothing).
- PostgreSQL: ``ALTER COLUMN access DROP NOT NULL``.

Usage (in the AICampus container so code + DB match):
    sudo docker compose -f deploy/compose.local.yml -f deploy/compose.dev.yml \\
        exec aicampus timeout 120 python -m scripts.migrate_folder_nullable_access --dry-run
    sudo docker compose -f deploy/compose.local.yml -f deploy/compose.dev.yml \\
        exec aicampus timeout 120 python -m scripts.migrate_folder_nullable_access
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(PROJECT_ROOT / ".env")

from database.base import create_db_and_tables, engine, migrate_schema  # noqa: E402
from database.models import TaskWorkspaceFolder  # noqa: E402
from sqlmodel import Session, select  # noqa: E402


def _access_is_not_null(conn) -> bool:
    """True if the access column is currently NOT NULL."""
    if engine.dialect.name == "postgresql":
        row = conn.exec_driver_sql("""
            SELECT a.attnotnull FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = 'task_workspace_folders'
              AND a.attname = 'access'
        """).fetchone()
        return bool(row and row[0])
    rows = conn.exec_driver_sql(
        "PRAGMA table_info(task_workspace_folders)").fetchall()
    # Zeilen: (cid, name, type, notnull, dflt_value, pk)
    return any(r[1] == "access" and int(r[3]) for r in rows)


def _dedup(session, dry_run: bool) -> int:
    """Part 1: clean up duplicate (task_id, path) rows (highest id stays)."""
    by_key: dict = {}
    for r in session.exec(select(TaskWorkspaceFolder)).all():
        by_key.setdefault((r.task_id, r.path), []).append(r)
    victims = [r for rows in by_key.values() if len(rows) > 1
               for r in sorted(rows, key=lambda x: x.id)[:-1]]
    for r in victims:
        print(f"Task {r.task_id} {r.path!r}: duplicate id={r.id} "
              f"(access={r.access!r}) → delete")
    if victims and not dry_run:
        for r in victims:
            session.delete(r)
        session.commit()
    return len(victims)


def _make_nullable(conn, dry_run: bool) -> bool:
    """Part 2: make the access column nullable. True if something was changed
    (or WOULD be changed in dry-run)."""
    if not _access_is_not_null(conn):
        return False
    print("access column is NOT NULL → making it nullable")
    if dry_run:
        print("  [dry-run] nichts geschrieben")
        return True
    if engine.dialect.name == "postgresql":
        conn.exec_driver_sql(
            "ALTER TABLE task_workspace_folders "
            "ALTER COLUMN access DROP NOT NULL")
    else:
        # SQLite: table rebuild (no direct nullability change).
        conn.exec_driver_sql("""
            CREATE TABLE task_workspace_folders_new (
                id INTEGER NOT NULL PRIMARY KEY,
                task_id INTEGER NOT NULL REFERENCES tasks(id),
                path VARCHAR(500) NOT NULL,
                access VARCHAR(16),
                updated_at DATETIME NOT NULL
            )""")
        conn.exec_driver_sql("""
            INSERT INTO task_workspace_folders_new
                (id, task_id, path, access, updated_at)
            SELECT id, task_id, path, access, updated_at
            FROM task_workspace_folders""")
        conn.exec_driver_sql("DROP TABLE task_workspace_folders")
        conn.exec_driver_sql(
            "ALTER TABLE task_workspace_folders_new "
            "RENAME TO task_workspace_folders")
        # DROP TABLE also dropped the index/constraint → re-create:
        conn.exec_driver_sql(
            "CREATE INDEX ix_task_workspace_folders_task_id "
            "ON task_workspace_folders (task_id)")
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX uq_ws_folder_task_path "
            "ON task_workspace_folders (task_id, path)")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="nur anzeigen, was migriert würde — nichts ändern")
    args = parser.parse_args()

    create_db_and_tables()
    migrate_schema()

    with Session(engine) as session:
        removed = _dedup(session, args.dry_run)
    with engine.begin() as conn:
        rebuilt = _make_nullable(conn, args.dry_run)

    if args.dry_run:
        print("\n[dry-run] no changes made.")
    else:
        print(f"\nDone: {removed} duplicate row(s) removed, "
              f"nullable rebuild: {'yes' if rebuilt else 'not needed'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
