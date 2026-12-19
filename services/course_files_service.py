"""
Additional materials (info tab): folder tree + files per course.

DB: course_files (tree via parent_id), content on disk under
data/course_files/course_{cid}/{file_id}. Plan: docs/LLM-plans/course-files.md
"""

import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

from sqlmodel import Session, delete, func, select

from config import COURSE_FILES_DIR
from database.models import CourseFile, CourseFileDownload

# Displayable in the browser (inline), everything else as download — deliberately without
# HTML/SVG/XML (they could execute same-origin scripts).
_INLINE_PREFIXES = ("image/png", "image/jpeg", "image/gif", "image/webp",
                    "application/pdf", "video/", "audio/", "text/plain")


def course_dir(course_id: int) -> Path:
    return COURSE_FILES_DIR / f"course_{course_id}"


def blob_path(f: CourseFile) -> Path:
    return course_dir(f.course_id) / str(f.id)


def is_inline(mime: str) -> bool:
    return (mime or "").startswith(_INLINE_PREFIXES)


def clean_name(name: str) -> str:
    """Datei-/Ordnername ohne Pfadtrenner/Steuerzeichen (max. 255)."""
    name = re.sub(r"[\x00-\x1f/\\]", "", str(name or "")).strip()
    if name in ("", ".", ".."):
        return ""
    return name[:255]


def all_nodes(session: Session, course_id: int) -> list[CourseFile]:
    return list(session.exec(
        select(CourseFile).where(CourseFile.course_id == course_id)
        .order_by(CourseFile.sort_order.asc(), CourseFile.id.asc())  # type: ignore[attr-defined]
    ).all())


def to_dict(f: CourseFile) -> dict:
    return {
        "id": f.id, "parent_id": f.parent_id, "is_folder": f.is_folder,
        "name": f.name, "size": f.size, "mime": f.mime,
        "created_at": f.created_at.isoformat() if f.created_at else None,
        "url": None if f.is_folder else download_url(f),
    }


def download_url(f: CourseFile) -> str:
    from urllib.parse import quote
    return f"/api/courses/{f.course_id}/files/{f.id}/{quote(f.name)}"


def subtree_ids(nodes: list[CourseFile], root_id: int) -> set[int]:
    """root_id + all descendants (from an already loaded list)."""
    children: dict[Optional[int], list[int]] = {}
    for n in nodes:
        children.setdefault(n.parent_id, []).append(n.id)
    out, stack = set(), [root_id]
    while stack:
        i = stack.pop()
        if i in out:
            continue
        out.add(i)
        stack.extend(children.get(i, []))
    return out


def path_of(nodes_by_id: dict[int, CourseFile], f: CourseFile) -> str:
    """Folder path (without the entry itself), e.g. "Lecture/Week 1"."""
    parts, p, seen = [], f.parent_id, set()
    while p is not None and p in nodes_by_id and p not in seen:
        seen.add(p)
        parts.append(nodes_by_id[p].name)
        p = nodes_by_id[p].parent_id
    return "/".join(reversed(parts))


def next_order(session: Session, course_id: int, parent_id: Optional[int]) -> int:
    return (session.exec(
        select(func.max(CourseFile.sort_order))
        .where(CourseFile.course_id == course_id)
        .where(CourseFile.parent_id == parent_id)
    ).one() or 0) + 1


def unique_name(session: Session, course_id: int, parent_id: Optional[int], name: str) -> str:
    """"x.pdf" → "x (2).pdf" if already present in the folder."""
    taken = set(session.exec(
        select(CourseFile.name)
        .where(CourseFile.course_id == course_id)
        .where(CourseFile.parent_id == parent_id)
    ).all())
    if name not in taken:
        return name
    stem, dot, ext = name.rpartition(".")
    if not stem:  # no dot / ".bashrc"
        stem, dot, ext = name, "", ""
    i = 2
    while f"{stem} ({i}){dot}{ext}" in taken:
        i += 1
    return f"{stem} ({i}){dot}{ext}"


def ensure_folder(session: Session, course_id: int, parent_id: Optional[int],
                  name: str, user_id: Optional[int]) -> CourseFile:
    """Get or create folder `name` under parent_id (folder upload)."""
    existing = session.exec(
        select(CourseFile)
        .where(CourseFile.course_id == course_id)
        .where(CourseFile.parent_id == parent_id)
        .where(CourseFile.is_folder == True)  # noqa: E712
        .where(CourseFile.name == name)
    ).first()
    if existing:
        return existing
    folder = CourseFile(
        course_id=course_id, parent_id=parent_id, is_folder=True,
        name=unique_name(session, course_id, parent_id, name), size=0, mime="",
        sort_order=next_order(session, course_id, parent_id), created_by=user_id,
    )
    session.add(folder)
    session.flush()
    return folder


def soft_delete_subtree(session: Session, f: CourseFile) -> int:
    nodes = all_nodes(session, f.course_id)
    ids = subtree_ids(nodes, f.id)
    now = datetime.now()
    for n in nodes:
        if n.id in ids:
            n.deleted_at = now
            session.add(n)
    session.commit()
    return len(ids)


def hard_delete(session: Session, f: CourseFile) -> None:
    """Permanently delete a single (soft-deleted) entry (CLI purge)."""
    blob = None if f.is_folder else blob_path(f)
    session.exec(delete(CourseFileDownload).where(CourseFileDownload.file_id == f.id))
    session.delete(f)
    session.commit()
    if blob:  # file only AFTER the commit (on error everything stays recoverable)
        blob.unlink(missing_ok=True)


def hard_delete_course(session: Session, course_id: int) -> None:
    """Remove all rows of a course (incl. soft-deleted) — without commit;
    files are deleted by `remove_course_dir` after the commit."""
    session.exec(delete(CourseFileDownload).where(CourseFileDownload.course_id == course_id))
    session.exec(delete(CourseFile).where(CourseFile.course_id == course_id))


def remove_course_dir(course_id: int) -> None:
    shutil.rmtree(course_dir(course_id), ignore_errors=True)



# ─── Kopieren (Kurs duplizieren, Transfer-Export/-Import) ──────────────

def export_entries(nodes: list[CourseFile]) -> list[dict]:
    """Serialisierbare Knoten (key = alte ID, parent = alte Parent-ID)."""
    return [{
        "key": n.id, "parent": n.parent_id, "is_folder": n.is_folder, "name": n.name,
        "mime": n.mime, "size": n.size, "sort_order": n.sort_order,
    } for n in nodes]


def roots_of(entries: list[dict]) -> list[dict]:
    keys = {e.get("key") for e in entries}
    return [e for e in entries if e.get("parent") not in keys]


def subtree_size(entries: list[dict], key) -> int:
    children: dict = {}
    for e in entries:
        children.setdefault(e.get("parent"), []).append(e)
    total, stack = 0, [key]
    while stack:
        k = stack.pop()
        for c in children.get(k, []):
            total += int(c.get("size") or 0) if not c.get("is_folder") else 0
            stack.append(c.get("key"))
    return total


def import_entries(session: Session, course_id: int, entries: list[dict], blob_src,
                   user_id: Optional[int], root_keys: Optional[set] = None) -> int:
    """Adopt a node list into the course (roots appended to the end of the top level).

    blob_src(entry) → Path of the source file (missing → file is skipped).
    root_keys: only these roots (incl. subtree); None = all. Returns #files.
    """
    children: dict = {}
    for e in entries:
        children.setdefault(e.get("parent"), []).append(e)
    roots = [e for e in roots_of(entries) if root_keys is None or e.get("key") in root_keys]
    roots.sort(key=lambda e: int(e.get("sort_order") or 0))
    d = course_dir(course_id)
    d.mkdir(parents=True, exist_ok=True)
    order = next_order(session, course_id, None)
    copied = 0
    queue = [(e, None, True) for e in roots]  # (entry, new parent ID, is root)
    while queue:
        e, pid, is_root = queue.pop(0)
        is_folder = bool(e.get("is_folder"))
        src = None if is_folder else blob_src(e)
        if not is_folder and (src is None or not Path(src).is_file()):
            continue
        name = clean_name(e.get("name")) or ("Ordner" if is_folder else "Datei")
        n = CourseFile(
            course_id=course_id, parent_id=pid, is_folder=is_folder,
            name=unique_name(session, course_id, pid, name) if is_root else name,
            size=0 if is_folder else Path(src).stat().st_size,
            mime="" if is_folder else str(e.get("mime") or "application/octet-stream")[:150],
            sort_order=order if is_root else int(e.get("sort_order") or 0),
            created_by=user_id,
        )
        session.add(n)
        session.flush()
        if is_root:
            order += 1
        if is_folder:
            queue.extend((c, n.id, False) for c in children.get(e.get("key"), []))
        else:
            shutil.copy2(src, blob_path(n))
            copied += 1
    session.commit()
    return copied


def write_zip(nodes: list[CourseFile], root_id: Optional[int], dest: Path) -> list[CourseFile]:
    """Folder (root_id) or all materials (None) as zip to dest.
    Folder structure is preserved; duplicate names get " (2)". Returns files."""
    import zipfile
    children: dict[Optional[int], list[CourseFile]] = {}
    for n in nodes:
        children.setdefault(n.parent_id, []).append(n)
    files: list[CourseFile] = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        def walk(pid: Optional[int], prefix: str) -> None:
            used: set[str] = set()
            for n in children.get(pid, []):
                name, i = n.name, 2
                while name in used:
                    stem, dot, ext = n.name.rpartition(".")
                    name = f"{stem} ({i}).{ext}" if stem else f"{n.name} ({i})"
                    i += 1
                used.add(name)
                if n.is_folder:
                    zf.writestr(prefix + name + "/", "")
                    walk(n.id, prefix + name + "/")
                elif blob_path(n).is_file():
                    zf.write(blob_path(n), prefix + name)
                    files.append(n)
        walk(root_id, "")
    return files
