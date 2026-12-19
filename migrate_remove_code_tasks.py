"""One-off migration: delete code tasks (task_type='code') from the database.

Background: code tasks were replaced by workspace tasks
(see docs/LLM-plans/remove-code-tasks.md). The task type "code" no longer exists
after this run; the enum member TaskType.CODE and the
schema changes (DROP COLUMN code_template/test_code, RENAME
code_solution → mc_answers) are handled by migrate_schema() in
database/base.py on the next start.

For each code task the script also deletes all related rows
(submissions + feedback, hints, workspace file metadata, workspace runs,
media usages, content versions) as well as the corresponding
disk directories (data/workspaces/{task_id}, data/submissions/{submission_id}).

Idempotent: a second run finds nothing.

Run from the project root:  python3 migrate_remove_code_tasks.py
"""

import shutil
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path(__file__).parent.resolve()
DB_FILE = BASE_DIR / "data" / "aicampus.db"


def main() -> int:
    if not DB_FILE.exists():
        print(f"DB not found: {DB_FILE}")
        return 1

    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    # Note: SQLAlchemy persists enum member names ("CODE"), not
    # .value ("code") — catch both variants.
    task_rows = cur.execute(
        "SELECT id FROM tasks WHERE task_type IN ('code', 'CODE')"
    ).fetchall()
    task_ids = [r["id"] for r in task_rows]
    if not task_ids:
        print("No code tasks found — nothing to do.")
        return 0

    q = ",".join("?" * len(task_ids))
    print(f"{len(task_ids)} Code-Aufgabe(n): {task_ids}")

    # Submissions of these tasks (for feedback deletion + snapshot directories)
    sub_ids = [
        r["id"]
        for r in cur.execute(
            f"SELECT id FROM submissions WHERE task_id IN ({q})", task_ids
        )
    ]

    # 1) Kind-Zeilen zuerst
    if sub_ids:
        q2 = ",".join("?" * len(sub_ids))
        cur.execute(f"DELETE FROM feedback WHERE submission_id IN ({q2})", sub_ids)
    cur.execute(
        f"DELETE FROM workspace_runs WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        f"DELETE FROM submissions WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        f"DELETE FROM hint_exchanges WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        f"DELETE FROM task_workspace_files WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        f"DELETE FROM task_workspace_folders WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        f"DELETE FROM task_workspace_orders WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        f"DELETE FROM media_usages WHERE task_id IN ({q})", task_ids
    )
    cur.execute(
        "DELETE FROM content_versions WHERE entity_type='task' AND entity_id IN "
        f"({q})",
        task_ids,
    )
    # 2) Die Aufgaben selbst
    cur.execute(f"DELETE FROM tasks WHERE id IN ({q})", task_ids)
    con.commit()

    # 3) Disk-Relikte (falls vorhanden)
    for tid in task_ids:
        ws_dir = BASE_DIR / "data" / "workspaces" / str(tid)
        if ws_dir.is_dir():
            shutil.rmtree(ws_dir)
            print(f"  deleted: {ws_dir}")
    for sid in sub_ids:
        sub_dir = BASE_DIR / "data" / "submissions" / str(sid)
        if sub_dir.is_dir():
            shutil.rmtree(sub_dir)
            print(f"  deleted: {sub_dir}")

    remaining = cur.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type IN ('code', 'CODE')"
    ).fetchone()[0]
    print(f"Fertig. Verbleibende Code-Aufgaben: {remaining}")
    return 0 if remaining == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
