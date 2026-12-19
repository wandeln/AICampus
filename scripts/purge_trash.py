#!/usr/bin/env python3
"""Permanent deletion (purge) of trash contents.

The ONLY way to remove soft-deleted data from DB + disk —
deliberately no UI button (production: important data must never be lost
by accident). Automatically it only runs via services/retention.py
(TRASH_AUTO_PURGE, only after a verified backup).

Order matters (FK references):
  1. individually soft-deleted items (task/material/chapter/medium)
  2. then soft-deleted courses

Usage (in the `aicampus` container):
    python scripts/purge_trash.py --dry-run           # show items + approx. volume
    python scripts/purge_trash.py                     # empty the whole trash
    python scripts/purge_trash.py --course 3          # only course 3 (items + course)
    python scripts/purge_trash.py --task 12           # only task 12
    python scripts/purge_trash.py --older-than 30     # only things deleted > 30 days ago
"""

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlmodel import Session, select, update  # noqa: E402

from config import (  # noqa: E402
    MEDIA_DIR,
    SUBMISSION_DIR,
    UPLOAD_TASK_DIR,
    VERSION_SNAPSHOT_DIR,
    WORKSPACE_DIR,
)
from database.base import engine  # noqa: E402  (registers the soft-delete filter)
from database.models import (  # noqa: E402
    ContentVersion,
    Course,
    CourseFile,
    CourseMaterial,
    CourseMedia,
    ScriptSection,
    Submission,
    Task,
)
from database.soft_delete import SOFT_DELETE_BYPASS  # noqa: E402
from services import course_files_service, course_service, trash_service  # noqa: E402

# (kind, model, hard-delete function) — order irrelevant, we cover FKs ourselves
ITEM_SPECS = [
    ("task", Task, trash_service.hard_delete_task),
    ("material", CourseMaterial, trash_service.hard_delete_material),
    ("section", ScriptSection, trash_service.hard_delete_section),
    ("media", CourseMedia, trash_service.hard_delete_media),
    ("file", CourseFile, course_files_service.hard_delete),
]


def _dir_size(d: Path) -> int:
    if not d.is_dir():
        return 0
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def _human(n: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _version_bytes(session: Session, entity_type: str, entity_ids: list[int]) -> int:
    """Size of the file snapshots of the content versions."""
    if not entity_ids:
        return 0
    total = 0
    for v in session.exec(
        select(ContentVersion).where(
            ContentVersion.entity_type == entity_type,
            ContentVersion.entity_id.in_(entity_ids),
        )
    ).all():
        if v.file_snapshot:
            total += _dir_size(VERSION_SNAPSHOT_DIR / str(v.id))
    return total


def _task_bytes(session: Session, task_id: int) -> int:
    total = _dir_size(WORKSPACE_DIR / str(task_id)) + _dir_size(UPLOAD_TASK_DIR / str(task_id))
    for sub in session.exec(select(Submission).where(Submission.task_id == task_id)).all():
        total += _dir_size(SUBMISSION_DIR / str(sub.id))
    return total + _version_bytes(session, "task", [task_id])


def _course_bytes(session: Session, course_id: int) -> int:
    """Course media directory + (active) tasks + versions of the remaining content."""
    total = _dir_size(MEDIA_DIR / f"course_{course_id}")
    total += _dir_size(course_files_service.course_dir(course_id))
    tasks = session.exec(select(Task).where(Task.course_id == course_id)).all()
    for t in tasks:
        total += _task_bytes(session, t.id)
    mats = session.exec(select(CourseMaterial).where(CourseMaterial.course_id == course_id)).all()
    secs = session.exec(select(ScriptSection).where(ScriptSection.course_id == course_id)).all()
    medias = session.exec(select(CourseMedia).where(CourseMedia.course_id == course_id)).all()
    total += _version_bytes(session, "slide_deck", [m.id for m in mats])
    total += _version_bytes(session, "script_section", [s.id for s in secs])
    total += _version_bytes(session, "applet", [m.id for m in medias])
    return total


def _item_bytes(session: Session, kind: str, row) -> int:
    if kind == "task":
        return _task_bytes(session, row.id)
    if kind == "material":
        return _version_bytes(session, "slide_deck", [row.id])
    if kind == "section":
        return _version_bytes(session, "script_section", [row.id])
    if kind == "media":
        p = MEDIA_DIR / row.file_path
        return p.stat().st_size if p.is_file() else 0
    if kind == "file":
        return row.size or 0
    return 0


def _claim(session: Session, model, row_id: int, older_than):
    """Re-check the entry right before deletion and lock it.

    Between listing and deletion it may have been restored —
    then it must NEVER be deleted. The conditional UPDATE (no-op) checks
    `deleted_at` atomically and holds the write lock until commit, so
    no restore can slip in during the deletion either.
    Returns the row or None (no longer in the trash → skip).
    """
    stmt = update(model).where(model.id == row_id, model.deleted_at.is_not(None))
    if older_than is not None:
        stmt = stmt.where(model.deleted_at < older_than)
    claimed = session.exec(
        stmt.values(deleted_at=model.deleted_at).execution_options(synchronize_session=False)
    ).rowcount == 1
    return session.get(model, row_id, execution_options=SOFT_DELETE_BYPASS) if claimed else None


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Papierkorb endgültig leeren (einziger Purge-Weg, s. Docstring)."
    )
    ap.add_argument("--dry-run", action="store_true",
                    help="nur anzeigen, was gelöscht würde (inkl. ca. Volumen)")
    ap.add_argument("--course", type=int, metavar="ID",
                    help="nur Items/Kurs dieses Kurses")
    ap.add_argument("--task", type=int, metavar="ID",
                    help="nur diese (soft gelöschte) Aufgabe")
    ap.add_argument("--older-than", type=int, metavar="TAGE",
                    help="nur Items, die länger als N Tage gelöscht sind")
    ap.add_argument("--yes", action="store_true",
                    help="Bestätigungs-Frage überspringen")
    args = ap.parse_args()

    older_than = (datetime.now() - timedelta(days=args.older_than)
                  if args.older_than is not None else None)

    with Session(engine) as session:
        # ── 1. Individually soft-deleted items ─────────────────────
        print("== Individually soft-deleted items ==")
        plan = []  # (kind, id, label, bytes)
        for kind, model, _fn in ITEM_SPECS:
            if args.task is not None and kind != "task":
                continue
            stmt = (
                select(model)
                .where(model.deleted_at.is_not(None))
                .execution_options(**SOFT_DELETE_BYPASS)
            )
            if args.course is not None:
                stmt = stmt.where(model.course_id == args.course)
            if older_than is not None:
                stmt = stmt.where(model.deleted_at < older_than)
            if args.task is not None:
                stmt = stmt.where(model.id == args.task)
            for row in session.exec(stmt).all():
                # Save label fields NOW (after commit they would be expired/detached)
                label = (f"[{kind:8}] id={row.id:4}  {getattr(row, 'title', None) or row.name!r}  "
                         f"(gelöscht {row.deleted_at:%d.%m.%Y})  Kurs {row.course_id}")
                plan.append((kind, row.id, label, _item_bytes(session, kind, row)))

        for kind, _id, label, size in plan:
            print(f"  {label}   ~{_human(size)}")

        # ── 2. Soft-deleted courses ────────────────────────────────
        course_plan = []
        if args.task is None:  # --task filter only affects items
            stmt = (
                select(Course)
                .where(Course.deleted_at.is_not(None))
                .execution_options(**SOFT_DELETE_BYPASS)
            )
            if args.course is not None:
                stmt = stmt.where(Course.id == args.course)
            if older_than is not None:
                stmt = stmt.where(Course.deleted_at < older_than)
            for c in session.exec(stmt).all():
                label = (f"[course  ] id={c.id:4}  {c.name!r} ({c.short_info})  "
                         f"(gelöscht {c.deleted_at:%d.%m.%Y})")
                course_plan.append((c.id, label, _course_bytes(session, c.id)))

        print("== Soft-deleted courses ==")
        for _id, label, size in course_plan:
            print(f"  {label}   ~{_human(size)}")

        total = sum(s for *_x, s in plan) + sum(s for *_x, s in course_plan)
        print(f"\nGesamt: {len(plan)} Items + {len(course_plan)} Kurse, ~{_human(total)}")

        if not plan and not course_plan:
            print("Trash is empty.")
            return
        if args.dry_run:
            print("\n[DRY-RUN] Nothing was deleted.")
            return
        if not args.yes:
            ans = input("Wirklich endgültig löschen? [ja/NEIN] ")
            if ans.strip().lower() not in ("ja", "yes", "j"):
                print("Aborted — nothing deleted.")
                return

    # ── Delete (per item try/except: log errors, carry on) ──
    models = {k: m for k, m, _f in ITEM_SPECS}
    hard_fns = {k: f for k, _m, f in ITEM_SPECS}
    ok, failed = 0, []

    for kind, item_id, label, _size in plan:
        try:
            with Session(engine) as session:
                fresh = _claim(session, models[kind], item_id, older_than)
                if fresh is None:
                    print(f"SKIP {label} (no longer in trash)")
                    continue
                hard_fns[kind](session, fresh)
            print(f"OK   {label}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            failed.append(label)
            print(f"FEHLER {label}: {e}")

    for course_id, label, _size in course_plan:
        try:
            with Session(engine) as session:
                fresh = _claim(session, Course, course_id, older_than)
                if fresh is None:
                    print(f"SKIP {label} (no longer in trash)")
                    continue
                course_service.hard_delete_course(session, fresh)
            print(f"OK   {label}")
            ok += 1
        except Exception as e:  # noqa: BLE001
            failed.append(label)
            print(f"FEHLER {label}: {e}")

    print(f"\nDone: {ok} deleted" + (f", {len(failed)} ERRORS" if failed else ""))
    if failed:
        print("Fehlgeschlagen:")
        for f in failed:
            print(f"  - {f}")
        sys.exit(1)


if __name__ == "__main__":
    main()
