"""Aufgabe kopieren (Aufgabe duplizieren + Kurs duplizieren).

Kopiert alle Aufgaben-Daten inkl. Workspace-Dateien/-Rows und Upload-Dateien
— ohne Einreichungen, Feedback, Hints, Lauf-Historie und
``workspace_assets_status`` (die Kopie bekommt ihren eigenen Asset-Sync +
Init-Build: danach ``schedule_task_sync`` aufrufen, s. needs_workspace_sync).
"""

from __future__ import annotations

import shutil
from typing import Callable

from sqlmodel import Session, select

from database.models import (
    Task,
    TaskType,
    TaskWorkspaceFile,
    TaskWorkspaceFolder,
    TaskWorkspaceOrder,
)
from services import upload_service
from services.workspace_service import task_workspace_dir

# Felder, die 1:1 übernommen werden (Texte mit Medien-Referenzen s. _REWRITE)
_COPY_FIELDS = (
    "task_type", "max_points", "max_attempts", "deadline", "mc_data",
    "is_visible", "hints_enabled", "auto_grading_enabled", "solution_release",
    "workspace_timeout", "workspace_cpu", "workspace_memory", "workspace_disk_quota",
    "workspace_internet", "workspace_main_file", "workspace_engines", "workspace_image",
    "upload_template", "upload_solution_file",
)
_REWRITE = ("description", "model_solution", "text_template", "applet_src")


def clone_task(
    session: Session,
    src: Task,
    *,
    course_id: int,
    created_by: int,
    title: str,
    display_order: int,
    rewrite: Callable[[str], str] = lambda s: s,
) -> Task:
    """Kopie anlegen (flush, kein Commit). rewrite: z.B. Medien-URLs
    /media/{alt}/ → /media/{neu}/ beim Kurs-Duplizieren."""
    dst = Task(
        course_id=course_id,
        created_by=created_by,
        title=title,
        display_order=display_order,
        **{f: getattr(src, f) for f in _COPY_FIELDS},
        **{f: (rewrite(v) if (v := getattr(src, f)) else v) for f in _REWRITE},
    )
    session.add(dst)
    session.flush()  # ID für die Dateipfade
    try:
        if src.task_type == TaskType.WORKSPACE:
            _copy_workspace_content(session, src, dst)
        elif src.task_type == TaskType.UPLOAD:
            upload_service.copy_task_files(src.id, dst.id)  # type: ignore[arg-type]
    except Exception:
        shutil.rmtree(task_workspace_dir(dst.id), ignore_errors=True)  # type: ignore[arg-type]
        upload_service.cleanup_task(dst.id)  # type: ignore[arg-type]
        raise
    return dst


def needs_workspace_sync(task: Task) -> bool:
    return task.task_type == TaskType.WORKSPACE


def _copy_workspace_content(session: Session, src: Task, dst: Task) -> None:
    """Workspace-Inhalt (Disk-Dateien + DB-Rows) auf die Kopie übertragen."""
    src_dir = task_workspace_dir(src.id)  # type: ignore[arg-type]
    if src_dir.is_dir():
        shutil.copytree(src_dir, task_workspace_dir(dst.id))  # type: ignore[arg-type]

    for f in session.exec(
        select(TaskWorkspaceFile).where(TaskWorkspaceFile.task_id == src.id)
    ).all():
        session.add(TaskWorkspaceFile(
            task_id=dst.id, path=f.path, size=f.size, checksum=f.checksum,
            access=f.access, is_binary=f.is_binary, sort_order=f.sort_order,
        ))
    for fo in session.exec(
        select(TaskWorkspaceFolder).where(TaskWorkspaceFolder.task_id == src.id)
    ).all():
        session.add(TaskWorkspaceFolder(task_id=dst.id, path=fo.path, access=fo.access))
    for o in session.exec(
        select(TaskWorkspaceOrder).where(TaskWorkspaceOrder.task_id == src.id)
    ).all():
        session.add(TaskWorkspaceOrder(task_id=dst.id, path=o.path, sort_order=o.sort_order))
