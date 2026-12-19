#!/usr/bin/env python3
"""
One-shot migration: ``init.sh`` → ``.init.sh`` (rename + access class
readonly → hidden).

``init.sh`` is hidden from students (👤): the student container
no longer shows it, the agent fetches the script source via init request
(b64) and persists it in the private region (``.private/.init.sh``)
— the asset sync no longer transfers it (hidden filter).

For all workspace tasks with an ``init.sh`` DB row, the
disk file and DB row (TaskWorkspaceFile.path) are renamed and the
explicit access class set to ``hidden`` (the DB update runs
raw, NOT via move_task_file/set_file_access — the system script
guards block both). Orphan case (disk file without DB row):
``.init.sh`` is re-created via save_task_file (access=hidden is
enforced anyway via system_file_access).

Idempotent: nothing happens without an ``init.sh`` row/file. Conflict
(``init.sh`` AND ``.init.sh`` both exist) → task is skipped +
reported (resolve manually).

AFTER the migration ``workspace_service.on_task_saved(session, task)``
is called for all affected tasks (best
effort): asset sync (purge removes the old ``init.sh`` from the agent)
+ init build with new hash (path rename + access change readonly→
hidden change the access map → hash is guaranteed to change).

USAGE: run only AFTER rebuilding the compute-agent (the new
agent expects ``.init.sh`` in .private/ and does not wrongly purge the old
``init.sh``):
    sudo -n docker compose -f deploy/compose.local.yml up -d --build \\
        compute-agent
    sudo -n docker compose -f deploy/compose.local.yml exec aicampus \\
        timeout 300 python -m scripts.migrate_init_sh_hidden --dry-run
    sudo -n docker compose -f deploy/compose.local.yml exec aicampus \\
        timeout 300 python -m scripts.migrate_init_sh_hidden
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
    file_disk_path,
    workspace_service,
)
from sqlmodel import Session, select  # noqa: E402

OLD = "init.sh"
NEW = ".init.sh"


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

        migrated: list[Task] = []
        for task in tasks:
            files = {f.path: f for f in workspace_service.task_files(session, task)}
            old_p = file_disk_path(task.id, OLD)
            new_p = file_disk_path(task.id, NEW)

            if NEW in files:
                if OLD in files or old_p.is_file():
                    print(f"Task {task.id} ({task.title!r}): SKIPPED — "
                          f"{NEW} already exists AND {OLD} too; please "
                          f"resolve manually.")
                else:
                    print(f"Task {task.id} ({task.title!r}): skipped "
                          f"(already {NEW})")
                continue

            if OLD not in files and not old_p.is_file():
                print(f"Task {task.id} ({task.title!r}): skipped "
                      f"(no {OLD})")
                continue

            if OLD in files:
                row = files[OLD]
                note = "" if old_p.is_file() else \
                    " (nur DB-Zeile, keine Disk-Datei)"
                print(f"Task {task.id} ({task.title!r}): {OLD} → {NEW} "
                      f"(access → hidden){note}")
                if not args.dry_run:
                    if old_p.is_file():
                        old_p.rename(new_p)
                    row.path = NEW
                    row.access = "hidden"
                    session.add(row)
                    session.commit()
                migrated.append(task)
            else:
                # Orphan: Disk-Datei ohne DB-Zeile → neu anlegen
                print(f"Task {task.id} ({task.title!r}): {OLD} ohne DB-Zeile "
                      f"→ {NEW} anlegen (access → hidden)")
                if not args.dry_run:
                    data = old_p.read_bytes()
                    old_p.unlink(missing_ok=True)
                    workspace_service.save_task_file(
                        session, task, NEW, data, access="hidden")
                migrated.append(task)

        if args.dry_run:
            print("\n[dry-run] no changes made "
                  "(on_task_saved would be called AFTER the real run for "
                  f"{len(migrated)} task(s)).")
            return 0

        # Asset sync (purge removes the old init.sh from the agent) +
        # init build with new hash — best effort, only report errors.
        for task in migrated:
            try:
                result = workspace_service.on_task_saved(session, task)
                for a in result.get("assets", []):
                    print(
                        f"  Task {task.id} / {a.get('agent')}: "
                        f"assets={a.get('assets', {}).get('status', '?')} "
                        f"task_image={a.get('task_image', {}).get('status', '?')}")
            except Exception as e:  # noqa: BLE001 — not fatal
                print(f"  Task {task.id}: on_task_saved failed "
                      f"(next task save fixes it): {e}")

        print(f"\nFertig: {len(migrated)} Task(s) migriert.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
