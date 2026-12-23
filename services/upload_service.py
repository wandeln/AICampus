"""Upload tasks: storage for template/model-solution files and
student submissions.

Each purpose has exactly ONE file, always the original as uploaded:
- data/upload_tasks/{task_id}/<name>        (template + model solution)
- data/submissions/{submission_id}/<name>   (submission; zips additionally get
  upload_extracted/ = lazy extraction cache)
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Optional

from config import (
    IMPORT_MAX_ENTRIES,
    IMPORT_MAX_EXTRACTED_BYTES,
    IMPORT_MAX_SINGLE_FILE_BYTES,
    SUBMISSION_DIR,
    UPLOAD_TASK_DIR,
    VERSION_SNAPSHOT_DIR,
)
from services.i18n import tr
from services.workspace_service import (
    MAX_LLM_FILE_CHARS,
    MAX_LLM_TOTAL_CHARS,
    WorkspaceService,
)

EXTRACTED_DIRNAME = "upload_extracted"


# ─── Paths ───────────────────────────────────────────────────────────

def task_upload_dir(task_id: int) -> Path:
    return UPLOAD_TASK_DIR / str(task_id)


def task_upload_file(task_id: int, name: Optional[str]) -> Optional[Path]:
    """Path of the template/model-solution file (or None)."""
    if not name:
        return None
    p = task_upload_dir(task_id) / name
    return p if p.is_file() else None


def submission_upload_dir(submission_id: int) -> Path:
    return SUBMISSION_DIR / str(submission_id)


def submission_upload_file(submission_id: int, name: Optional[str]) -> Optional[Path]:
    """Path of the submitted original file (or None)."""
    if not name:
        return None
    p = submission_upload_dir(submission_id) / name
    return p if p.is_file() else None


def safe_filename(name: str) -> str:
    """Client file name → safe basename (no path components)."""
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in (".", "..") or len(name) > 200:
        raise ValueError(tr("Invalid file name."))
    return name


# ─── Task files (template / model solution) ──────────────────────────

def save_task_file(task_id: int, name: str, data: bytes) -> None:
    d = task_upload_dir(task_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(data)


def remove_task_file(task_id: int, name: Optional[str]) -> None:
    if not name:
        return
    p = task_upload_dir(task_id) / name
    if p.is_file():
        p.unlink(missing_ok=True)


def copy_task_files(src_id: int, dst_id: int) -> None:
    """Copy a task's upload files (task duplication)."""
    src = task_upload_dir(src_id)
    if src.is_dir():
        shutil.copytree(src, task_upload_dir(dst_id), dirs_exist_ok=True)


def cleanup_task(task_id: int) -> None:
    shutil.rmtree(task_upload_dir(task_id), ignore_errors=True)


def cleanup_submission(submission_id: int, filename: Optional[str]) -> None:
    """Remove the submission file + extraction cache (the rest of
    SUBMISSION_DIR stays untouched for workspace snapshots etc.)."""
    d = submission_upload_dir(submission_id)
    p = d / EXTRACTED_DIRNAME
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    if filename:
        (d / filename).unlink(missing_ok=True)


# ─── Version snapshots (task files in task versions) ────────────
# Sister mechanism of workspace_service.capture_version_snapshot:
# at most 2 files per version (template + model solution), simply as
# file copies under version_snapshots/{id}/upload_files/.

def _task_upload_entries(task) -> list:
    entries = []
    for field in (task.upload_template, task.upload_solution_file):
        if not field:
            continue
        p = task_upload_dir(task.id) / field
        if p.is_file():
            st = p.stat()
            entries.append([field, int(st.st_size), int(st.st_mtime_ns)])
    return entries


def capture_version_snapshot(task, version_id: int) -> Optional[str]:
    """Save the task's upload files as a version snapshot.

    Returns the relative path (version_snapshots/{id}/upload_files)
    or None (task type ≠ upload or no files). Digest check:
    auto-save fires on every typing pause — rewrite only on change."""
    if task.task_type.value != "upload":
        return None
    entries = _task_upload_entries(task)
    if not entries:
        return None
    digest = hashlib.sha256(
        json.dumps(entries, sort_keys=True).encode()).hexdigest()
    vdir = VERSION_SNAPSHOT_DIR / str(version_id)
    hash_path = vdir / "upload_manifest.sha256"
    if hash_path.exists() and hash_path.read_text().strip() == digest:
        return f"version_snapshots/{version_id}/upload_files"
    fdir = vdir / "upload_files"
    fdir.mkdir(parents=True, exist_ok=True)
    for p in fdir.iterdir():  # remove stale files from an earlier capture
        if p.is_file():
            p.unlink()
    for field in (task.upload_template, task.upload_solution_file):
        if not field:
            continue
        p = task_upload_dir(task.id) / field
        if p.is_file():
            shutil.copy2(p, fdir / field)
    hash_path.write_text(digest, encoding="utf-8")
    return f"version_snapshots/{version_id}/upload_files"


def restore_version_snapshot(task_id: int, snapshot_rel: str) -> Optional[Path]:
    """Apply a version snapshot to the task upload dir: replace current files
    with the snapshot files. Returns the backup path of the old
    state (None = was empty); semantics like workspace restore (the caller
    commits). On error the old state is restored automatically."""
    base = task_upload_dir(task_id)
    backup: Optional[Path] = None
    if base.exists() and any(base.iterdir()):
        backup = base.with_name(base.name + ".restore-bak")
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        shutil.move(str(base), str(backup))
    src = VERSION_SNAPSHOT_DIR / str(snapshot_rel.split("/")[-2]) / "upload_files"
    try:
        base.mkdir(parents=True, exist_ok=True)
        for p in src.iterdir():
            if p.is_file():
                shutil.copy2(p, base / p.name)
    except Exception:
        rollback_restore_backup(task_id, backup)
        raise
    return backup


def rollback_restore_backup(task_id: int, backup: Optional[Path]) -> None:
    """Restore the backup after a FAILED restore."""
    if not backup:
        return
    base = task_upload_dir(task_id)
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    try:
        shutil.move(str(backup), str(base))
    except OSError:
        shutil.rmtree(backup, ignore_errors=True)


def discard_restore_backup(backup: Optional[Path]) -> None:
    """Remove the backup after a SUCCESSFUL restore."""
    if backup and Path(backup).exists():
        shutil.rmtree(backup, ignore_errors=True)


def copy_version_snapshot(src_version_id: int, dst_version_id: int) -> str:
    """Copy an upload snapshot (restore creates a new version with the
    same file state — own copy = simple delete semantics)."""
    src = VERSION_SNAPSHOT_DIR / str(src_version_id) / "upload_files"
    dst_dir = VERSION_SNAPSHOT_DIR / str(dst_version_id)
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst_dir / "upload_files", dirs_exist_ok=True)
    manifest = VERSION_SNAPSHOT_DIR / str(src_version_id) / "upload_manifest.sha256"
    if manifest.exists():
        shutil.copy2(manifest, dst_dir / "upload_manifest.sha256")
    return f"version_snapshots/{dst_version_id}/upload_files"


# ─── Submission ─────────────────────────────────────────────────────

def save_submission_file(submission_id: int, name: str, data: bytes) -> None:
    d = submission_upload_dir(submission_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(data)


# ─── Lazy zip extraction ─────────────────────────────────────────────

def extracted_dir_of(file_path: Path) -> Path:
    return file_path.parent / EXTRACTED_DIRNAME


def is_zip_file(file_path: Path) -> bool:
    """Zip check via magic bytes (does not trust the extension)."""
    try:
        with open(file_path, "rb") as f:
            return f.read(4) == b"PK\x03\x04"
    except OSError:
        return False


def _safe_extract_zip(zip_path: Path, extracted: Path) -> None:
    """Extract a zip safely: entries with unsafe paths, symlinks/special files and
    files that are too large are skipped. Raises ValueError on the hard limits."""
    base = extracted.resolve()
    total = 0
    with zipfile.ZipFile(zip_path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > IMPORT_MAX_ENTRIES:
            raise ValueError(tr("Zip contains too many files (max. {n}).", n=IMPORT_MAX_ENTRIES))
        for info in infos:
            name = info.filename
            if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
                continue
            target = (extracted / name).resolve()
            if not target.is_relative_to(base):
                continue
            mode = (info.external_attr >> 28) & 0o170000
            if mode in (0o120000, 0o140000, 0o010000):  # symlink/socket/FIFO
                continue
            if info.file_size > IMPORT_MAX_SINGLE_FILE_BYTES:
                continue
            total += info.file_size
            if total > IMPORT_MAX_EXTRACTED_BYTES:
                raise ValueError(tr("Zip extracts too much data (max. 1 GB)."))
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)


def ensure_extracted(zip_path: Path) -> Path:
    """Extract a zip into the adjacent upload_extracted/ (safe, idempotent).

    Extract into a temp dir + atomic rename → no half-extracted directory on
    parallel calls. Raises ValueError (limits) or
    zipfile.BadZipFile (not a valid zip)."""
    out = extracted_dir_of(zip_path)
    if out.is_dir():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.parent / f"{EXTRACTED_DIRNAME}.tmp-{os.getpid()}"
    try:
        tmp.mkdir(parents=True)
        _safe_extract_zip(zip_path, tmp)
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        os.replace(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return out


# ─── LLM context ─────────────────────────────────────────────────────

def _single_file_text(p: Path, max_file: int) -> Optional[str]:
    try:
        data = p.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:1024]:
        return None  # binary — not sent to the LLM
    text = data.decode(errors="replace")
    if p.suffix == ".ipynb":
        text = WorkspaceService._strip_notebook_outputs(text)
    if len(text) > max_file:
        text = text[:max_file] + "\n… (gekürzt)"
    return text


def collect_upload_texts(
    file_path: Path,
    max_file: int = MAX_LLM_FILE_CHARS,
    max_total: int = MAX_LLM_TOTAL_CHARS,
) -> dict[str, str]:
    """Text files of an upload file for the LLM prompt (zip → extracted
    files, otherwise the single file) — same rules as
    workspace grading (binary skip, notebook output strip, truncation)."""
    if not file_path.is_file():
        return {}
    if is_zip_file(file_path):
        try:
            root = ensure_extracted(file_path)
        except (ValueError, zipfile.BadZipFile, OSError):
            return {}
        return WorkspaceService._collect_texts(root, max_file, max_total)
    text = _single_file_text(file_path, max_file)
    return {file_path.name: text} if text is not None else {}


def list_upload_files(file_path: Path) -> list[dict]:
    """File list for the read-only viewer (zip → extracted tree)."""
    if not file_path.is_file():
        return []
    if is_zip_file(file_path):
        try:
            root = ensure_extracted(file_path)
        except (ValueError, zipfile.BadZipFile, OSError):
            return []
        out = []
        for p in sorted(root.rglob("*")):
            if p.is_file():
                out.append({
                    "path": p.relative_to(root).as_posix(),
                    "size": p.stat().st_size,
                })
        return out
    return [{"path": file_path.name, "size": file_path.stat().st_size}]


def read_upload_file(file_path: Path, rel_path: str, max_bytes: int = 2_000_000) -> bytes:
    """Content of a file from an upload file (viewer). Raises
    FileNotFoundError (unknown file) or ValueError (path argument)."""
    if ".." in rel_path.replace("\\", "/").split("/") or rel_path.startswith(("/", "\\")):
        raise ValueError(tr("Invalid file path."))
    if is_zip_file(file_path):
        root = ensure_extracted(file_path)
        p = (root / rel_path).resolve()
        if not p.is_relative_to(root.resolve()):
            raise ValueError(tr("Invalid file path."))
    else:
        if rel_path != file_path.name:
            raise FileNotFoundError(rel_path)
        p = file_path
    if not p.is_file():
        raise FileNotFoundError(rel_path)
    return p.read_bytes()[:max_bytes]
