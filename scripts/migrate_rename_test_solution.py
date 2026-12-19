#!/usr/bin/env python3
"""
One-shot migration: `.run_solution.sh` → `.test_solution.sh` (rename) +
update of the stub content to the robust version.

Part 1 — rename: for all workspace tasks with a file
``.run_solution.sh`` the disk file and DB row
(TaskWorkspaceFile.path) are renamed to ``.test_solution.sh``.

Part 2 — stub content: ``.test_solution.sh`` files whose content is
a known older default variant (e.g. replaces the fragile
`set -e` version that aborted on missing scripts) are replaced by
the current robust stub from `SYSTEM_STUBS`: missing
`run.sh`/`test.sh`/`.test_private.sh` are skipped, a missing
`.solution/` folder → output "Keine Lösung spezifiziert" (exit 0).
INDIVIDUALLY customized scripts (detected: no default marker) are left
untouched and only reported.

Idempotent: both can safely be run multiple times.

Usage (in the AICampus container so code + DB match):
    sudo docker compose -f deploy/compose.local.yml exec aicampus \\
        timeout 120 python -m scripts.migrate_rename_test_solution --dry-run
    sudo docker compose -f deploy/compose.local.yml exec aicampus \\
        timeout 120 python -m scripts.migrate_rename_test_solution

Side effect (one-time): the access map is part of the init hash →
tasks with init.sh get a new task image built after the rename
(functionally identical, init.sh does not see the 👤 file).
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

from database.base import create_db_and_tables, engine, migrate_schema  # noqa: E402
from database.models import Task, TaskType  # noqa: E402
from services.workspace_service import (  # noqa: E402
    SYSTEM_STUBS,
    file_disk_path,
    workspace_service,
)
from sqlmodel import Session, select  # noqa: E402

OLD = ".run_solution.sh"
NEW = ".test_solution.sh"


def _is_legacy_stub(content: str) -> bool:
    """True if the content is an older DEFAULT variant of the
    test-run script (→ replaceable by the current stub).
    Individual scripts (without default marker) return False."""
    c = content.strip()
    if "Keine Lösung spezifiziert" in c:
        return False  # aktuelle Version
    if "cp -rf .solution/. ./" not in c:
        return False  # not a default script (e.g. accidentally HTML)
    # older variants: `set -e` versions OR the previous robust
    # stub (recognizable by the "Musterlösung einbetten" header)
    return "set -e" in c or "Musterlösung einbetten" in c


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="nur anzeigen, was migriert würde — nichts ändern")
    args = parser.parse_args()

    create_db_and_tables()
    migrate_schema()

    with Session(engine) as session:
        tasks = session.exec(
            select(Task).where(Task.task_type == TaskType.WORKSPACE)
        ).all()
        if not tasks:
            print("Keine Workspace-Tasks gefunden.")
            return 0

        renamed = 0
        updated = 0
        for task in tasks:
            files = {f.path: f for f in workspace_service.task_files(session, task)}
            old_p = file_disk_path(task.id, OLD)
            new_p = file_disk_path(task.id, NEW)

            # ── Teil 1: Rename (idempotent) ────────────────────────
            if OLD in files:
                if NEW in files:
                    print(f"Task {task.id} ({task.title!r}): ABORTED — "
                          f"{OLD} AND {NEW} exist, please resolve "
                          f"manually.")
                    continue
                note = "" if old_p.is_file() else " (nur DB-Zeile, keine Disk-Datei)"
                print(f"Task {task.id} ({task.title!r}): {OLD} → {NEW}{note}")
                if args.dry_run:
                    print("  [dry-run] nichts geschrieben")
                else:
                    if old_p.is_file():
                        new_p.parent.mkdir(parents=True, exist_ok=True)
                        old_p.rename(new_p)
                    files[OLD].path = NEW
                    session.add(files[OLD])
                    session.commit()
                    renamed += 1

            # ── Teil 2: Stub-Content → aktuelle robuste Version ────
            if NEW in files and new_p.is_file():
                if _is_legacy_stub(new_p.read_text(encoding="utf-8")):
                    print(f"Task {task.id} ({task.title!r}): {NEW} → aktueller "
                          f"robuster Stub")
                    if not args.dry_run:
                        new_p.write_text(SYSTEM_STUBS[NEW], encoding="utf-8")
                        updated += 1
                else:
                    print(f"Task {task.id} ({task.title!r}): {NEW} with "
                          f"individual content → unchanged (check "
                          f"manually!)")
            elif NEW not in files and OLD not in files:
                print(f"Task {task.id} ({task.title!r}): skipped "
                      f"(no {NEW})")

        if args.dry_run:
            print("\n[dry-run] no changes made.")
        else:
            print(f"\nFertig: {renamed} Task(s) umbenannt, "
                  f"{updated} Stub(s) aktualisiert.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
