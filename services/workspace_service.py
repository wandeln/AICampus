"""
Workspace service: orchestration between AICampus (DB, disk) and the
compute agents.

Responsibilities:
- Agent selection (effective compute config: course > global > .env, GPU routing, health cache)
- Access classes (explicit per file/folder, inheritance = most restrictive):
    ✏️ edit      → public, editable (in the student volume /workspace)
    🔒 readonly  → public, read-only (shared on the agent, ro mount)
    👤 hidden    → private (injected only during grading, student never sees it)
- ensure_workspace (client + starter files from disk)
- Asset sync & task image build via .init.sh/.init_hidden.sh (task save side effects)
- Snapshots (submission) + run history (WorkspaceRun)
"""

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from fastapi import HTTPException
from sqlmodel import Session, select

from compute_agent.version import agent_version
from config import (
    SUBMISSION_DIR,
    VERSION_SNAPSHOT_DIR,
    AI_WORKSPACE_RETENTION_DAYS,
    WORKSPACE_BACKUP_DIR,
    WORKSPACE_BACKUP_RETENTION_DAYS,
    WORKSPACE_DIR,
)
from database.base import engine
from services.i18n import tr
from database.models import (
    Course,
    ImageSpec,
    Task,
    TaskWorkspaceFile,
    TaskWorkspaceFolder,
    TaskWorkspaceOrder,
    User,
    WorkspaceRun,
    WorkspaceRunStatus,
)
from services.compute_client import (
    ComputeAgentError,
    ComputeAgentUnavailable,
    ComputeClient,
)

MAX_LOG_CHARS = 1_000_000       # stdout/stderr truncation (WorkspaceRun)
logger = logging.getLogger(__name__)


class AlreadyExistsError(ValueError):
    """Target (file/folder) already exists → API responds with 409."""


# ═══════════════════════════════════════════════════════════════════
# Sleep backups (workspace volumes that were moved to the server on
# idle kill; upload: api/agent_api.workspace_backup,
# restore: ensure_workspace → client.restore_volume)
# ═══════════════════════════════════════════════════════════════════

def workspace_backup_tar(key: str) -> Path:
    return WORKSPACE_BACKUP_DIR / f"{key}.tar.gz"


def workspace_backup_hash(key: str) -> str:
    """sha256 of the sleep backup ("" = no backup or saved before hashes existed)."""
    try:
        return json.loads((WORKSPACE_BACKUP_DIR / f"{key}.json").read_text()).get("sha256") or ""
    except (OSError, ValueError):
        return ""


def delete_workspace_backup(key: str) -> None:
    """Remove a key's sleep backup (+meta) (workspace reset,
    task delete). Missing files are fine."""
    tar = workspace_backup_tar(key)
    try:
        tar.unlink(missing_ok=True)
        tar.with_name(tar.name.replace(".tar.gz", ".json")).unlink(missing_ok=True)
    except OSError:
        pass


def delete_task_backups(course_id: int, task_id: int) -> None:
    """All sleep backups of a task (all students)."""
    pattern = f"ws-{course_id}-{task_id}-"
    for tar in WORKSPACE_BACKUP_DIR.glob(f"{pattern}*.tar.gz"):
        delete_workspace_backup(tar.name[:-len(".tar.gz")])


def prune_workspace_backups(retention_days: Optional[int] = None) -> int:
    """Delete backups older than the retention (default 30 days, AI workspaces
    180 days after last activity; meta `at` or file mtime as timestamp)."""
    n = 0
    for tar in WORKSPACE_BACKUP_DIR.glob("ws-*.tar.gz"):
        at: Optional[float] = None
        meta = tar.with_name(tar.name.replace(".tar.gz", ".json"))
        if meta.exists():
            try:
                at = float(json.loads(meta.read_text()).get("at") or 0) or None
            except (OSError, ValueError):
                at = None
        if at is None:
            try:
                at = tar.stat().st_mtime
            except OSError:
                continue
        days = retention_days if retention_days is not None else (
            AI_WORKSPACE_RETENTION_DAYS if tar.name.startswith("ws-0-0-")
            else WORKSPACE_BACKUP_RETENTION_DAYS)
        if at < time.time() - days * 86400:
            delete_workspace_backup(tar.name[:-len(".tar.gz")])
            n += 1
    return n


def prune_backup_loop(interval: float = 6 * 3600) -> None:
    """Retention thread (started in main.lifespan): check once every 6 h."""
    while True:
        try:
            n = prune_workspace_backups()
            if n:
                logger.info("sleep-backup retention: %d backup(s) deleted", n)
        except Exception as e:  # noqa: BLE001
            logger.warning("sleep-backup retention failed: %s", e)
        time.sleep(interval)
MAX_LLM_FILE_CHARS = 100_000    # per file in the LLM grading context
MAX_LLM_TOTAL_CHARS = 400_000   # total in the LLM grading context
HEALTH_TTL = 30                 # health cache (seconds)

# File limits
MAX_FILE_BYTES = 50 * 1024 * 1024            # 50 MB per file
MAX_WORKSPACE_TOTAL_BYTES = 512 * 1024 * 1024  # 512 MB per task workspace


# ═══════════════════════════════════════════════════════════════════
# Task validation & sync scheduling
# ═══════════════════════════════════════════════════════════════════
# These helpers live here (instead of in api/tutor.py) so that
# version_service.py (version restore) can reuse them without an API import.
# api/tutor.py imports them as aliases.

_WS_MEM_RE = re.compile(r"^\d+(\.\d+)?[bkmg]$", re.IGNORECASE)


def apply_workspace_env_fields(task: Task, body: dict) -> None:
    """Validate & apply workspace environment fields (only explicitly
    passed keys). HTTPException 400 on invalid values."""
    if "workspace_timeout" in body and body["workspace_timeout"] is not None:
        try:
            t = int(body["workspace_timeout"])
        except (TypeError, ValueError):
            raise HTTPException(400, tr("workspace_timeout must be a number."))
        if not (1 <= t <= 7200):
            raise HTTPException(400, tr("workspace_timeout must be between 1 and 7200."))
        task.workspace_timeout = t
    if "workspace_cpu" in body and body["workspace_cpu"] is not None:
        try:
            c = float(body["workspace_cpu"])
        except (TypeError, ValueError):
            raise HTTPException(400, tr("workspace_cpu must be a number."))
        if not (0 < c <= 32):
            raise HTTPException(400, tr("workspace_cpu must be greater than 0 (max. 32)."))
        task.workspace_cpu = c
    if "workspace_memory" in body:
        m = str(body["workspace_memory"] or "4g").strip().lower().replace(" ", "")
        if re.match(r"^\d+(\.\d+)?$", m):
            m += "g"  # UI/LLM send a GB number (4 → "4g")
        if not _WS_MEM_RE.match(m):
            raise HTTPException(400, tr("workspace_memory: number in GB (e.g. 4) or string with unit (e.g. '512m')."))
        task.workspace_memory = m
    if "workspace_disk_quota" in body:
        # empty/None/0 = no limit (stored as 0); no upper bound
        raw = body["workspace_disk_quota"]
        try:
            d = float(raw) if raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            raise HTTPException(400, tr("workspace_disk_quota must be a number."))
        if d < 0:
            raise HTTPException(400, tr("workspace_disk_quota must not be negative (empty/0 = no limit)."))
        task.workspace_disk_quota = d
    if "workspace_internet" in body:
        task.workspace_internet = bool(body["workspace_internet"])
    if "workspace_main_file" in body:
        mf = body["workspace_main_file"]
        if mf is not None:
            mf = str(mf).strip()
            if mf and (mf.startswith("/") or ".." in mf.split("/")):
                raise HTTPException(400, tr("workspace_main_file must be a relative path (no ..)."))
            task.workspace_main_file = mf or None
        else:
            task.workspace_main_file = None


def parse_engine_list(val) -> str | None:
    """Engine list (UI) → JSON string (empty list → None)."""
    if val in (None, "", []):
        return None
    if not isinstance(val, list):
        raise HTTPException(400, tr("workspace_engines must be a list"))
    names = [str(n).strip() for n in val if str(n).strip()]
    return json.dumps(names) if names else None


def check_image_spec(session: Session, course_id: int, name: str | None) -> str | None:
    """Validate workspace_image (the spec must exist in global or course scope)."""
    name = str(name or "").strip()
    if name:
        from services import image_spec_service
        if image_spec_service.resolve_spec(session, course_id, name) is None:
            raise HTTPException(
                400, tr("Image spec '{name}' does not exist (global or course)", name=name))
    return name or None


def validate_workspace_provided(session: Session, task: Task) -> None:
    """Validates ONLY the set workspace values: the image spec must be
    resolvable, listed engines must be registered
    (HTTPException 400 on typos).

    A missing image/engine is allowed: with auto-save the task is
    saved directly before the tutor has chosen a work environment.
    The agent sync starts automatically with the first runnable save
    (readiness gate in schedule_task_sync); until then the UI and
    students show a graceful notice (validate_task_ready).
    """
    if task.task_type.value != "workspace":
        return
    if task.workspace_image:
        from services import image_spec_service
        if image_spec_service.resolve_spec(
                session, task.course_id, task.workspace_image) is None:
            raise HTTPException(
                400, tr("Workspace task: image spec '{name}' does not exist (global or course).",
                        name=task.workspace_image))
    names = workspace_service.task_engine_names(task)
    if names:
        known = {a["name"] for a in
                 workspace_service.get_agents(session, task.course_id)}
        missing = [n for n in names if n not in known]
        if missing:
            raise HTTPException(
                400, tr("Workspace task: compute engine(s) not registered: {names}.",
                        names=', '.join(missing)))


# Strong references to running workspace sync threads (GC protection) references to running workspace sync threads (GC protection)
_task_sync_threads: list[threading.Thread] = []
# Coalescing: with several file changes in a short time (e.g. folder
# rename) only one sync runs; after it finishes it is triggered again if needed.
_task_sync_inflight: set[int] = set()
_task_sync_retry: set[int] = set()


def schedule_task_sync(task_id: int, force: bool = False) -> None:
    """Task save side effects (asset sync + init build) in the background —
    own session thread so the response does not wait for the agent.
    Strong thread references so nothing gets GC'd away.

    Readiness gate: if the task is not yet runnable (image spec /
    engine pool missing — possible because auto-save saves before the
    work environment is chosen), the sync is skipped. The first
    runnable save (tutor chooses image + engine → auto-save) then starts
    it automatically.

    force=True (manual "Sync & Init"): the init build is forced —
    .init.sh runs completely anew, the old init artifacts are deleted
    first and then regenerated (manifest = exactly this result)."""

    def _work() -> None:
        try:
            with Session(engine) as bg_session:
                task = bg_session.get(Task, task_id)
                if task and task.task_type.value == "workspace":
                    not_ready = workspace_service.validate_task_ready(bg_session, task)
                    if not_ready:
                        logger.info(
                            "Workspace sync (task %s) skipped (not yet "
                            "runnable): %s", task_id, not_ready)
                        return
                    # "pending" marker (object format like on_task_saved):
                    # The UI can poll "loading …" until the sync is done.
                    if workspace_service.is_enabled(bg_session, task.course_id):
                        try:
                            # Same agent set as on_task_saved (the task's engine pool,
                            # not ALL course agents) — otherwise the UI
                            # shows engines during the pending poll on which
                            # nothing is built at all.
                            task.workspace_assets_status = json.dumps({
                                a["url"]: {"assets": "pending",
                                           "task_image": "pending",
                                           "image": "pending"}
                                for a in workspace_service.target_agents(bg_session, task)
                            })
                            bg_session.add(task)
                            bg_session.commit()
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        workspace_service.on_task_saved(
                            bg_session, task, force=force)
                    except Exception as e:  # noqa: BLE001 — status lives in workspace_assets_status
                        logger.warning("Workspace sync (task %s) failed: %s", task_id, e)
        finally:
            _task_sync_inflight.discard(task_id)
            if _task_sync_retry.discard(task_id):
                schedule_task_sync(task_id)

    if task_id in _task_sync_inflight:
        _task_sync_retry.add(task_id)
        return
    _task_sync_inflight.add(task_id)
    t = threading.Thread(target=_work, daemon=True)
    _task_sync_threads.append(t)
    t.start()


# ── Path convention (the only place that derives it) ─────────────

def workspace_key(course_id: int, task_id: int, student_id: int) -> str:
    return f"ws-{course_id}-{task_id}-{student_id}"


def test_run_key(task: Task) -> str:
    """Throwaway workspace for the tutor test run (student_id=0 reserved,
    collides with no real user/submission IDs)."""
    return workspace_key(task.course_id, task.id, 0)


def ensure_fresh_workspace(client: ComputeClient, key: str, spec: dict,
                           starter_files: list[dict] | None,
                           folders: list[str] | None = None) -> dict:
    """Create a throwaway workspace (test run, grading, rerun) with a GUARANTEED fresh
    volume.

    ``remove_workspace`` on the agent swallows Docker errors
    (check=False): a surviving volume/container makes
    ``workspace_create`` silently skip the starter files
    (fresh=False) — instead of the current task state the state of the
    previous run would be executed (e.g. deleted 👤/✏️ files are
    then missing). In that case delete once + recreate; still not
    fresh → clear error instead of silent stale data.
    """
    try:
        client.delete_workspace(key)
    except ComputeAgentError:
        pass  # was already gone
    resp = client.create_workspace(key, spec,
                                   starter_files=starter_files or None,
                                   folders=folders or None)
    if (starter_files or folders) and not resp.get("fresh"):
        client.delete_workspace(key)
        resp = client.create_workspace(key, spec,
                                       starter_files=starter_files or None,
                                       folders=folders or None)
        if not resp.get("fresh"):
            raise ComputeAgentError(tr(
                "The workspace could not be created fresh (old volume still "
                "blocks the container) — please try again."), 502)
    return resp


# ── Access classes (explicit per file/folder) ──────────────────
# Effective class = most restrictive of (own explicit, all folder
# ancestors). Restrictiveness: hidden > readonly > edit.
ACCESS_VALUES = ("edit", "readonly", "hidden")
ACCESS_RANK = {"edit": 0, "readonly": 1, "hidden": 2}
_ACCESS_BY_RANK = ("edit", "readonly", "hidden")

# Script conventions (fixed root paths, soft dot convention:
# 👤 scripts start with "."):
RUN_SCRIPT = "run.sh"
INIT_SCRIPT = ".init.sh"                    # 👤 (hidden); source: .private/, via init request
INIT_PRIVATE_SCRIPT = ".init_hidden.sh"
TEST_SCRIPT = "test.sh"
JUDGE_SCRIPT = ".test_private.sh"           # 👤 file; judge of the grading run
TEST_SOLUTION_SCRIPT = ".test_solution.sh"   # 👤 file; tutor test run


def task_workspace_dir(task_id: int) -> Path:
    return WORKSPACE_DIR / str(task_id)


def file_disk_path(task_id: int, path: str) -> Path:
    """Disk path of a TaskWorkspaceFile (all classes under the task dir;
    the access class lives in the DB, not in the path)."""
    base = task_workspace_dir(task_id)
    p = str(path).replace("\\", "/").lstrip("/")
    return base / p


def _ancestor_rank(path: str, folder_map: dict[str, str]) -> int:
    """Max rank over all folder ancestors of ``path``."""
    rank = 0
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    while parent:
        rank = max(rank, ACCESS_RANK.get(folder_map.get(parent, "edit"), 0))
        parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
    return rank


def effective_file_access(path: str, file_access: Optional[str],
                          folder_map: dict[str, str]) -> str:
    """Effective access class of a file (own + folder ancestors)."""
    own = ACCESS_RANK.get(file_access or "edit", 0)
    return _ACCESS_BY_RANK[max(own, _ancestor_rank(path, folder_map))]


def effective_folder_access(path: str, folder_map: dict[str, str]) -> str:
    """Effective access class of a folder (own row + ancestors)."""
    own = ACCESS_RANK.get(folder_map.get(path, "edit"), 0)
    return _ACCESS_BY_RANK[max(own, _ancestor_rank(path, folder_map))]


def _top_level(paths: set[str]) -> list[str]:
    """Paths without a real prefix within the set (top level for mounts)."""
    return sorted(
        p for p in paths
        if not any(p.startswith(q + "/") for q in paths if q != p)
    )


def readonly_mount_paths(files: list[TaskWorkspaceFile],
                         folder_map: dict[str, str]) -> list[str]:
    """Top-level 🔒 paths (files + folders) for the ro mounts of the
    student container (shared on the agent)."""
    ro_files = {
        f.path for f in files
        if effective_file_access(f.path, f.access, folder_map) == "readonly"
    }
    ro_folders = {
        p for p in folder_map
        if effective_folder_access(p, folder_map) == "readonly"
    }
    return _top_level(ro_files | ro_folders)


def hidden_mount_paths(files: list[TaskWorkspaceFile],
                       folder_map: dict[str, str]) -> list[str]:
    """Top-level 👤 paths (files + folders) for the rw mounts of
    init phase 2 (private agent region) & grading injection."""
    hid_files = {
        f.path for f in files
        if effective_file_access(f.path, f.access, folder_map) == "hidden"
    }
    hid_folders = {
        p for p in folder_map
        if effective_folder_access(p, folder_map) == "hidden"
    }
    return _top_level(hid_files | hid_folders)


# ── System scripts with a fixed access class ────────────────────
# These files govern the task's mechanics (run/test/init
# scripts). Their class is FIXED (not changeable per file):
#   🔒 read-only — students must not overwrite them;
#   👤 hidden — students never see them (private init, judge and
#     model-solution test-run scripts).
# All six ALWAYS live in the root (soft dot convention: 👤 scripts
# start with ".") — private scripts must never become visible to students.
SYSTEM_FILE_ACCESS = {
    "run.sh": "readonly",
    ".init.sh": "hidden",
    "test.sh": "readonly",
    ".init_hidden.sh": "hidden",
    ".test_private.sh": "hidden",
    ".test_solution.sh": "hidden",
}

# Stubs: created via ensure_system_stubs if the file tree is still
# empty on task save (self-healing) — so the tutor does not have to
# know the script names by heart.
SYSTEM_STUBS: dict[str, str] = {
    "run.sh": """#!/bin/bash
# Startbefehl der Aufgabe (Button „▶ Ausführen“ im Student-Container).
# Read-only für Studenten (🔒) — passe ihn hier an.
echo "Noch nicht konfiguriert: rufe hier den Startbefehl der Aufgabe auf (z. B. python main.py)."
""",
    ".init.sh": """#!/bin/bash
# Initialisierung (Phase 1): läuft bei jedem Task-Image-Build und lädt/
# erzeugt die editierbaren (✏️) und read-only (🔒) Dateien der Studenten.
# Für Studenten versteckt (👤) — sie sehen nur das Ergebnis.
# Darf NICHT in versteckte (👤) Pfade schreiben — dafür .init_hidden.sh.
exit 0
""",
    ".init_hidden.sh": """#!/bin/bash
# Private Initialisierung (Phase 2, nach .init.sh): darf in versteckte (👤)
# Pfade schreiben (z. B. .solution/, private Testdaten).
# Für Studenten nie sichtbar.
exit 0
""",
    "test.sh": """#!/bin/bash
# Öffentliche Tests: laufen im Student-Container gegen die
# Studenten-Antwort (Button „🧪 Test“). Read-only für Studenten (🔒).
echo "Noch keine öffentlichen Tests."
exit 0
""",
    ".test_private.sh": """#!/bin/bash
# Private Tests (Judge): laufen bei der Korrektur gegen die
# Studenten-Antwort. Für Studenten nie sichtbar (👤).
echo "Noch keine privaten Tests."
exit 0
""",
    ".test_solution.sh": """#!/bin/bash
# Tutor-Testlauf (Button „🧪 Musterlösung testen“): legt die Musterlösung
# aus .solution/ über die editierbaren Dateien und prüft sie gegen die
# öffentlichen + privaten Tests. Fehlende Skripte werden übersprungen;
# der Exit-Code des ersten Fehlers zählt. Reihenfolge/Selektion der
# Skripte ist frei anpassbar (z. B. mehrere Run-Skripte).
cd /workspace
rc=0

if [ -d .solution ]; then
  echo "── Musterlösung einbetten (.solution/) ──"
  cp -rf .solution/. ./
else
  echo "Keine Lösung spezifiziert"
  exit 0
fi

if [ -f run.sh ]; then
  echo "── run.sh ──"
  bash run.sh || rc=$?
fi
if [ -f test.sh ] && [ "$rc" -eq 0 ]; then
  echo "── test.sh ──"
  bash test.sh || rc=$?
fi
if [ -f .test_private.sh ] && [ "$rc" -eq 0 ]; then
  echo "── .test_private.sh ──"
  bash .test_private.sh || rc=$?
fi
exit $rc
""",
}


def system_file_access(path: str) -> Optional[str]:
    """Fixed access class of a system file (None = none)."""
    p = str(path).replace("\\", "/").lstrip("/")
    return SYSTEM_FILE_ACCESS.get(p)


def snapshot_abs_path(snapshot_rel: str) -> Path:
    """Relative path (submissions/{id}/workspace.tar.gz) → absolute."""
    return WORKSPACE_DIR.parent / snapshot_rel


def snapshot_list_files(snapshot_rel: str) -> list[dict]:
    """File list of a workspace snapshot (read-only, e.g. submission view).

    Returns [{path, size, is_binary}]. Name normalization strips only
    an exact "./" prefix — NOT lstrip("./"), which would remove leading
    dots (.gitignore → gitignore).
    """
    p = snapshot_abs_path(snapshot_rel)
    if not p.is_file():
        raise HTTPException(404, tr("Snapshot not found."))
    files = []
    with tarfile.open(p, "r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            name = m.name.removeprefix("./")
            name = name.replace("\\", "/").lstrip("/")
            if not name or any(x == ".." for x in name.split("/")):
                continue
            is_binary = False
            try:
                f = tar.extractfile(m)
                if f is not None:
                    is_binary = b"\x00" in f.read(1024)
            except (OSError, EOFError):
                pass
            files.append({"path": name, "size": m.size, "is_binary": is_binary})
    return files


def snapshot_read_file(snapshot_rel: str, path: str) -> Optional[bytes]:
    """Content of a file from the snapshot (None = not contained)."""
    p = snapshot_abs_path(snapshot_rel)
    if not p.is_file():
        raise HTTPException(404, tr("Snapshot not found."))
    with tarfile.open(p, "r:gz") as tar:
        member = None
        for candidate in (path, "./" + path):
            try:
                member = tar.getmember(candidate)
                break
            except KeyError:
                continue
        if member is None or not member.isfile():
            return None
        f = tar.extractfile(member)
        if f is None:
            return None
        return f.read()


# ── Task image (.init.sh build, 1× per (task, init hash)) ─────────

def task_has_init(task: Task) -> bool:
    """Task needs a task image build (.init.sh and/or .init_hidden.sh)."""
    return (file_disk_path(task.id, INIT_SCRIPT).is_file()
            or file_disk_path(task.id, INIT_PRIVATE_SCRIPT).is_file())


def task_init_hash(session: Session, task: Task, base_image: str) -> str:
    """Identity of the task image:
    sha256(base_image + .init.sh + .init_hidden.sh + sorted access map)[:12].

    Script change OR access layout change (file/folder classes)
    → new hash → new init build. The agent only validates the format;
    the ref form is identical (docker_ops.task_image_ref).
    """
    init_p = file_disk_path(task.id, INIT_SCRIPT)
    priv_p = file_disk_path(task.id, INIT_PRIVATE_SCRIPT)
    fm = WorkspaceService.folder_map(session, task)
    access_map = {
        f.path: effective_file_access(f.path, f.access, fm)
        for f in WorkspaceService.task_files(session, task)
    }
    for p, a in fm.items():
        access_map[f"folder:{p}"] = a
    h = hashlib.sha256()
    h.update(base_image.encode())
    h.update(b"\n")
    h.update(init_p.read_bytes() if init_p.is_file() else b"")
    h.update(b"\n")
    h.update(priv_p.read_bytes() if priv_p.is_file() else b"")
    h.update(b"\n")
    h.update(json.dumps(access_map, sort_keys=True, ensure_ascii=False).encode())
    return h.hexdigest()[:12]


def task_image_ref(course_id: int, task_id: int, init_hash: str) -> str:
    return f"aicampus/task/{course_id}-{task_id}:{init_hash}"


# ── Health cache (module-level, per agent URL) ──────────────────────
# (timestamp, ok, error message, full health dict)

_HEALTH_CACHE: dict[str, tuple[float, bool, str, dict]] = {}
_HEALTH_LOCK = threading.Lock()


class WorkspaceService:
    # ═══════════════════════════════════════════════════════════
    # Agents
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    def is_enabled(session: Session, course_id: Optional[int] = None) -> bool:
        """Feature flag: effective compute config (course override > global > .env)."""
        from services.settings_resolver import get_effective_compute_config
        return get_effective_compute_config(session, course_id)["enabled"]

    @staticmethod
    def _normalize_agent(a: dict) -> dict:
        return {
            "name": str(a.get("name") or a["url"]),
            "url": str(a["url"]).rstrip("/"),
            "key": str(a.get("key") or ""),
            # GPU rule of the engine (JSON): None/"all" = all, "none", [0, 2]
            "gpus": a.get("gpus"),
            # Origin layer for the UI (read-only display):
            # "global" | "course" | "env"
            "scope": str(a.get("scope") or "global"),
        }

    @staticmethod
    def get_agents(session: Session, course_id: Optional[int] = None) -> list[dict]:
        """Agent registry: effective compute config (course override > global > .env)."""
        from services.settings_resolver import get_effective_compute_config
        return [
            WorkspaceService._normalize_agent(a)
            for a in get_effective_compute_config(session, course_id)["agents"]
        ]

    @staticmethod
    def _agent_healthy(agent: dict) -> tuple[bool, str]:
        url = agent["url"]
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get(url)
        if cached and time.time() - cached[0] < HEALTH_TTL:
            return cached[1], cached[2]
        try:
            client = ComputeClient(url=url, key=agent.get("key") or None)
            info = client.health(timeout=5.0)
            ok = bool(info.get("docker"))
            result = (time.time(), ok, "", info if ok else {})
        except ComputeAgentError as e:
            result = (time.time(), False, e.message[:200], {})
        with _HEALTH_LOCK:
            _HEALTH_CACHE[url] = result
        return result[1], result[2]

    @staticmethod
    def _agent_health(agent: dict) -> Optional[dict]:
        """Full health dict (gpu, gpu_info, …) from the cache;
        None = agent not healthy/reachable."""
        ok, _err = WorkspaceService._agent_healthy(agent)
        if not ok:
            return None
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get(agent["url"])
        return cached[3] if cached else None

    def pick_agent(self, session: Session,
                   course_id: Optional[int] = None,
                   engine_names: Optional[list[str]] = None) -> Optional[dict]:
        """Routing:
        - Engine pool: ordered list (Task.workspace_engines) or all
          registered engines (local preferred if no pool)
        - GPU rules are decided by the engine (gpus setting), not the task
        - First healthy engine of the pool — no silent fallback.
        """
        agents = self.get_agents(session, course_id)
        if engine_names:
            by_name = {a["name"]: a for a in agents}
            candidates = [by_name[n] for n in engine_names if n in by_name]
        else:
            candidates = sorted(agents, key=lambda a: 0 if a["name"] == "local" else 1)
        for agent in candidates:
            if self._agent_health(agent) is None:
                continue
            return agent
        return None

    def pick_agent_error(self, session: Session,
                         course_id: Optional[int] = None,
                         engine_names: Optional[list[str]] = None) -> str:
        """UI-suitable explanation of why pick_agent returns None."""
        pool_txt = ""
        if engine_names:
            pool_txt = " " + tr("The task requires the engine(s) \"{names}\".",
                                names=', '.join(engine_names))
        agents = self.get_agents(session, course_id)
        if engine_names:
            by_name = {a["name"]: a for a in agents}
            candidates = [by_name[n] for n in engine_names if n in by_name]
        else:
            candidates = agents
        if not candidates:
            return tr("No compute engine registered.") + pool_txt
        healthy = [a for a in candidates if self._agent_health(a)]
        if not healthy:
            return tr("Compute server unreachable — workspace currently "
                      "unavailable. Running and submitting will be possible "
                      "again once it is online.") + pool_txt
        return tr("Compute server unreachable.")

    @staticmethod
    def client_for(agent: dict) -> ComputeClient:
        return ComputeClient(url=agent["url"], key=agent.get("key") or None)

    @staticmethod
    def _gpu_enabled(session: Session, course_id: Optional[int] = None) -> bool:
        from services.settings_resolver import get_effective_compute_config
        return get_effective_compute_config(session, course_id)["gpu_enabled"]

    def status(self, session: Session, course_id: Optional[int] = None) -> dict:
        """For admin console + UI banner (degraded mode).
        gpu/gpu_info come from the health check (detected) — the old
        registry flag is overwritten.

        version/version_current: content hash of the agent source code
        (compute_agent/version.py — the same function the agent
        reports via /health). If the value is missing (old agent builds
        without a version field), version_current stays False; the UI
        then simply shows no version badge.
        """
        expected_version = agent_version()
        agents = []
        for a in self.get_agents(session, course_id):
            ok, err = self._agent_healthy(a)
            info = self._agent_health(a) or {}
            v = info.get("version") or ""
            agents.append({**a, "key": None, "healthy": ok, "error": err,
                           "gpu": bool(info.get("gpu")),
                           "gpu_info": info.get("gpu_info", ""),
                           "gpus": info.get("gpus") or [],
                           "version": v,
                           "netguard": info.get("netguard") or {},
                           "version_current": bool(v) and v == expected_version})
        return {
            "enabled": self.is_enabled(session, course_id),
            "gpu_enabled": self._gpu_enabled(session, course_id),
            "agents": agents,
        }

    _WS_KEY_RE = re.compile(r"^ws-(\d+)-(\d+)-(\d+)$")
    # States that NEVER run (new agent: clean {{.State}})
    _WS_STATE_NOT_RUNNING = {"exited", "created", "absent", "dead",
                             "paused", "restarting", "removing"}

    @classmethod
    def _ws_running(cls, state) -> bool:
        """Container running? A new agent reports {{.State}} (running/…);
        OLDER agent builds report the last word of {{.Status}}
        ("Up 5 minutes" → "minutes", "Exited (0) …" → "ago") — approximated there by
        exclusion (until all engines have the new agent image).
        """
        s = str(state or "").strip().lower()
        if not s:
            return False
        if s in cls._WS_STATE_NOT_RUNNING:
            return False
        return not s.endswith("ago")

    def engine_sessions(self, session: Session,
                        course_id: Optional[int] = None) -> list[dict]:
        """Live sessions per engine (active + inactive, incl. RAM/disk) —
        for the engine view in admin console/course settings.

        course_id=None → all courses (admin); otherwise only the course's
        sessions. Reachability per engine from the health cache
        (30 s); unreachable engines return empty instead of an error.
        """
        agents = self.get_agents(session, course_id)
        raw = []  # (agent_idx, entry, course_id, task_id, student_id)
        for idx, a in enumerate(agents):
            if self._agent_health(a) is None:
                continue
            try:
                entries = self.client_for(a).list_workspaces()
            except ComputeAgentError:
                continue
            for w in entries:
                m = self._WS_KEY_RE.match(str(w.get("key") or ""))
                if not m:
                    continue
                c, t, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if course_id is not None and c != course_id:
                    continue
                raw.append((idx, w, c, t, s))
        # names in ONE batch query each (instead of N+1)
        task_ids = {t for _, _, _, t, _ in raw}
        user_ids = {s for _, _, _, _, s in raw}
        course_ids = {c for _, _, c, _, _ in raw}
        tasks = ({t.id: t for t in session.exec(
            select(Task).where(Task.id.in_(list(task_ids)))).all()}
            if task_ids else {})
        users = ({u.id: u for u in session.exec(
            select(User).where(User.id.in_(list(user_ids)))).all()}
            if user_ids else {})
        courses = ({c.id: c for c in session.exec(
            select(Course).where(Course.id.in_(list(course_ids)))).all()}
            if course_ids else {})
        out = []
        for idx, a in enumerate(agents):
            sessions = []
            for aidx, w, c, t, s in raw:
                if aidx != idx:
                    continue
                u = users.get(s)
                sessions.append({
                    "key": w.get("key"),
                    "active": self._ws_running(w.get("state")),
                    "image": w.get("image") or "",
                    "course": courses[c].name if c in courses else "",
                    "task": tasks[t].title if t in tasks else (tr("AI workspace") if c == t == 0 else ""),
                    # student_id=0 = tutor test run (no user)
                    "user": u.name if u else ("Tutor-Testlauf" if s == 0 else ""),
                    # bytes (None = agent build does not report it / unmeasured)
                    "mem": w.get("mem"),
                    "disk": w.get("disk"),
                    "disk_quota_mb": w.get("disk_quota_mb"),
                    "last_activity": w.get("last_activity"),
                    # sleep backup on the server (volume moved off the engine)
                    "backed_up": bool(w.get("slept")),
                })
            out.append({"name": a["name"], "sessions": sessions})
        return out

    # ═══════════════════════════════════════════════════════════
    # Student workspace
    # ═══════════════════════════════════════════════════════════

    def task_engine_names(self, task: Task) -> Optional[list[str]]:
        from services import image_spec_service
        return image_spec_service.task_engine_names(task)

    def target_agents(self, session: Session, task: Task) -> list[dict]:
        """Agents on which task sync/init build run: the task's engine
        pool (task.workspace_engines) — without a pool: all registered
        agents of the course. Used by on_task_saved AND the pending marker
        (api/tutor.py) so both show the same agent set."""
        agents = self.get_agents(session, task.course_id)
        names = self.task_engine_names(task)
        if names:
            by_name = {a["name"]: a for a in agents}
            agents = [by_name[n] for n in names if n in by_name]
        return agents

    @staticmethod
    def validate_task_ready(session: Session, task: Task) -> Optional[str]:
        """Checks whether the task is startable (image spec + engine pool).

        Returns None = ok, otherwise a UI-suitable error message (student:
        degraded banner; tutor: notice in the task edit). Abstract —
        no agent health check (that runs separately via pick_task_agent).
        """
        from services import image_spec_service
        if not task.workspace_image:
            return tr("No image (image spec) is set for this task. "
                      "Please choose an image spec in the task editor.")
        row = image_spec_service.resolve_spec(
            session, task.course_id, task.workspace_image)
        if row is None:
            return tr("The image spec '{name}' no longer exists. Please "
                      "choose a different image in the task editor.",
                      name=task.workspace_image)
        names = workspace_service.task_engine_names(task)
        if not names:
            return tr("No compute engine is assigned to this task. "
                      "Please choose at least one engine in the task editor.")
        known = {a["name"] for a in workspace_service.get_agents(session, task.course_id)}
        missing = [n for n in names if n not in known]
        if missing:
            return tr("The assigned compute engine(s) no longer exist: "
                      "{names}. Please fix this in the task editor.",
                      names=', '.join(missing))
        return None

    def pick_task_agent(self, session: Session, task: Task) -> Optional[dict]:
        """Agent for a specific task (engine pool; GPU rules live
        with the engine, not the task)."""
        return self.pick_agent(session, task.course_id,
                               engine_names=self.task_engine_names(task))

    def ensure_workspace(self, session: Session, task: Task,
                         student_id: int,
                         starter_files: Optional[list[dict]] = None,
                         first_restore_tar: Optional[Path] = None,
                         hidden_folders: bool = False) -> dict:
        """Ensure the container (idempotent). Starter files (all with
        effective class ✏️ edit) are only written by the agent
        on a fresh volume.

        Review workspace: pass your own `starter_files` (e.g. +👤 for
        the tutor) and `first_restore_tar` (submission snapshot) — it
        is replayed over the FIRST fresh volume (no sleep backup present),
        after that the normal sleep backup flow applies.
        `hidden_folders`: create 👤 folders in the fresh volume
        (only useful with +👤 starter files).
        """
        agent = self.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(
                self.pick_agent_error(
                    session, task.course_id, self.task_engine_names(task)))
        client = self.client_for(agent)
        key = workspace_key(task.course_id, task.id, student_id)
        starter = (starter_files if starter_files is not None
                   else self.starter_files(session, task))
        folders = self.materialize_folders(
            session, task, include_hidden=hidden_folders)
        spec = self.workspace_spec_for_agent(session, task, agent)
        result = client.create_workspace(key, spec,
                                          starter_files=starter or None,
                                          folders=folders or None)
        if result.get("fresh"):
            # Sleep backup (existing state) wins; otherwise (first start)
            # the first restore (review: the submission snapshot).
            result["restored"] = self._restore_backup_if_any(client, key)
            if not result["restored"] and first_restore_tar \
                    and first_restore_tar.is_file():
                self._restore_tar_to_workspace(
                    client, key, first_restore_tar,
                    tr("the submitted solution is preserved unchanged"))
                result["restored"] = True
        result["agent"] = agent["name"]
        return result

    @staticmethod
    def _restore_tar_to_workspace(client: ComputeClient, key: str,
                                  tar: Path, safe_hint: str) -> None:
        """Extract a tar.gz into the fresh volume (only the starter files
        lie underneath — the restore wins).

        On failure the workspace is rolled back (container +
        volume gone) — the next status call starts fresh=true and
        repeats the restore. The source file is kept."""
        try:
            data = tar.read_bytes()
            client.restore_volume(key, data)
            logger.info("workspace %s: %s restored (%d bytes)",
                        key, tar.name, len(data))
        except ComputeAgentError as e:
            try:
                client.delete_workspace(key)
            except ComputeAgentError:
                pass
            raise ComputeAgentError(tr(
                "Work state could not be restored: {error} — reload the "
                "page ({hint}).", error=e.message, hint=safe_hint), 500) from e

    @classmethod
    def _restore_backup_if_any(cls, client: ComputeClient, key: str) -> bool:
        """Replay a sleep backup into the fresh volume (student comes
        back after an idle sleep)."""
        if int(key.rsplit("-", 1)[1]) >= cls.REVIEW_KEY_OFFSET:
            # Review: the state comes from the submission snapshot — a
            # (historical) backup would be the old, discarded edit state.
            delete_workspace_backup(key)
            return False
        tar = workspace_backup_tar(key)
        if not tar.is_file():
            return False
        cls._restore_tar_to_workspace(
            client, key, tar, tr("the backup is safe on the server"))
        return True

    def workspace_spec_for_agent(self, session: Session, task: Task,
                                 agent: dict) -> dict:
        """Slim spec (dict) for the agent: inject the concrete image reference from the
        image spec + environment (timeout/limits/internet/artifacts) from the
        task fields + the engine's GPU rule. With .init.sh the
        task image reference is additionally set (the agent starts the container
        from the built task image instead of the base image).

        Raises ComputeAgentError if the image is not resolvable
        (e.g. spec deleted) — the workspace must not start in that case
        (the tutor must set a different image).
        """
        from services import image_spec_service
        try:
            resolved = image_spec_service.resolve_task_image(session, task)
        except image_spec_service.ImageSpecError as e:
            raise ComputeAgentError(tr(
                "Workspace image invalid: {error} — please fix this in the "
                "task editor.", error=e), 500) from e
        if resolved is None:
            raise ComputeAgentError(tr(
                "Workspace image '{name}' cannot be resolved — please set a "
                "different image in the task editor.",
                name=task.workspace_image), 500)
        spec: dict = {
            "image": resolved["image"],
            "gpus": agent.get("gpus") or "all",
            "timeout": int(task.workspace_timeout or 900),
            "limits": {
                "cpu": float(task.workspace_cpu or 2.0),
                "memory": str(task.workspace_memory or "4g"),
            },
            "internet": bool(task.workspace_internet),
        }
        if task.workspace_disk_quota:
            spec["disk_quota_mb"] = int(round(task.workspace_disk_quota * 1024))
        if task.workspace_main_file:
            spec["main_file"] = task.workspace_main_file
        # 🔒 paths (top level, files + folders) → one ro bind mount each
        # from the shared asset directory (one copy for all students).
        fm = self.folder_map(session, task)
        ro_paths = readonly_mount_paths(self.task_files(session, task), fm)
        if ro_paths:
            spec["readonly_paths"] = ro_paths
        if task_has_init(task):
            spec["task_image"] = task_image_ref(
                task.course_id, task.id,
                task_init_hash(session, task, resolved["image"]))
        return spec

    def starter_files(self, session: Session, task: Task) -> list[dict]:
        """Starter files for student volumes: all files with
        effective class ✏️ edit (b64 list for the agent).

        🔒 files arrive via ro mount, 👤 files not at all in the
        student container — so neither belongs here.
        Only written on a fresh volume (reset) — afterwards the
        volume is the student's state (tutor changes to ✏️ files
        only take effect from the next reset; 🔒 is live via mount)."""
        fm = self.folder_map(session, task)
        out = []
        for f in self.task_files(session, task):
            if effective_file_access(f.path, f.access, fm) != "edit":
                continue
            p = file_disk_path(task.id, f.path)
            if not p.is_file():
                continue
            out.append({
                "path": f.path,
                "content_b64": base64.b64encode(p.read_bytes()).decode(),
            })
        return out

    def materialize_folders(self, session: Session, task: Task,
                            include_hidden: bool = False) -> list[str]:
        """Folders that must be created in fresh volumes although
        they (still) contain no files: explicit folders with effective
        class ✏️ (+ with ``include_hidden`` also 👤 — for the throwaway
        workspaces test run/grading/rerun that need the 👤 structure).

        🔒 folders are omitted: they are ro bind mounts whose mount points
        the Docker runtime creates at container start. Folders with files
        would arise anyway when writing the files — the mkdir
        is idempotent. Same convention as assets_sync/init_build.
        """
        fm = self.folder_map(session, task)
        wanted = {"edit", "hidden"} if include_hidden else {"edit"}
        return [p for p in sorted(fm)
                if effective_folder_access(p, fm) in wanted]

    # ═══════════════════════════════════════════════════════════
    # Task files (tutor file manager → disk + DB)
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    def save_task_file(session: Session, task: Task, path: str,
                       data: bytes, access: Optional[str] = None) -> TaskWorkspaceFile:
        """Write a file to disk + upsert the DB row.

        ``access``: explicit class (None = inherit, "readonly" | "hidden").
        If it is not passed, the previous value is kept
        (new file: inherit) — to reset to "inherit" there is
        ``set_file_access``. System scripts (``system_file_access``)
        ALWAYS keep their fixed class — passed values are
        ignored (self-healing for older rows).
        """
        if access is not None and access not in ("readonly", "hidden"):
            raise ValueError(tr("Invalid access class: '{access}'", access=access))
        fixed = system_file_access(path)
        if fixed is not None:
            access = fixed
            if fixed == "readonly":
                fm = WorkspaceService.folder_map(session, task)
                if effective_file_access(path, "readonly", fm) != "readonly":
                    raise ValueError(tr(
                        "\"{path}\" is a system script and must remain "
                        "readable for students — but its parent folder is "
                        "hidden.", path=path))
        p = file_disk_path(task.id, path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        sha = hashlib.sha256(data).hexdigest()
        row = session.exec(
            select(TaskWorkspaceFile).where(
                TaskWorkspaceFile.task_id == task.id,
                TaskWorkspaceFile.path == path,
            )
        ).first()
        if row is None:
            row = TaskWorkspaceFile(task_id=task.id, path=path)
        row.size = len(data)
        row.checksum = sha
        if access is not None:
            row.access = access
        row.is_binary = b"\x00" in data[:1024]
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    @staticmethod
    def delete_task_file(session: Session, task: Task, path: str) -> None:
        p = file_disk_path(task.id, path)
        if p.is_file():
            p.unlink()
        row = session.exec(
            select(TaskWorkspaceFile).where(
                TaskWorkspaceFile.task_id == task.id,
                TaskWorkspaceFile.path == path,
            )
        ).first()
        if row is not None:
            session.delete(row)
            session.commit()

    @staticmethod
    def move_task_file(session: Session, task: Task, src: str, dst: str) -> TaskWorkspaceFile:
        """Move/rename a file.

        The explicit access class travels with the file (the effective
        class can change through new ancestors). The system scripts
        stay in the root (run/test/init/grading logic depends on
        the fixed paths). Raises ValueError on an invalid move.
        """
        if src in SYSTEM_FILE_ACCESS:
            raise ValueError(tr(
                "\"{path}\" is a system script and must stay in the root folder.",
                path=src))
        src_p = file_disk_path(task.id, src)
        dst_p = file_disk_path(task.id, dst)
        if not src_p.is_file():
            raise ValueError(tr("Source file not found."))
        if dst_p.exists():
            raise AlreadyExistsError(tr("Target path already exists."))
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src_p, dst_p)
        row = session.exec(
            select(TaskWorkspaceFile).where(
                TaskWorkspaceFile.task_id == task.id,
                TaskWorkspaceFile.path == src,
            )
        ).first()
        if row is None:
            # file on disk but without a DB row → add it
            data = dst_p.read_bytes()
            row = TaskWorkspaceFile(task_id=task.id, path=dst)
            row.size = len(data)
            row.checksum = hashlib.sha256(data).hexdigest()
            row.is_binary = b"\x00" in data[:1024]
        else:
            row.path = dst
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    @staticmethod
    def task_files(session: Session, task: Task) -> list[TaskWorkspaceFile]:
        return session.exec(
            select(TaskWorkspaceFile)
            .where(TaskWorkspaceFile.task_id == task.id)
            .order_by(
                TaskWorkspaceFile.sort_order.asc().nulls_last(),
                TaskWorkspaceFile.path,
            )
        ).all()

    @staticmethod
    def get_task_file(session: Session, task: Task,
                      path: str) -> Optional[TaskWorkspaceFile]:
        return session.exec(
            select(TaskWorkspaceFile).where(
                TaskWorkspaceFile.task_id == task.id,
                TaskWorkspaceFile.path == path,
            )
        ).first()

    @staticmethod
    def order_map(session: Session, task: Task) -> dict[str, int]:
        """Display order (path → sort_order) for folders and
        [init] artifacts (task_workspace_orders)."""
        return {
            r.path: r.sort_order
            for r in session.exec(
                select(TaskWorkspaceOrder).where(
                    TaskWorkspaceOrder.task_id == task.id
                )
            ).all()
        }

    @staticmethod
    def reorder_workspace(session: Session, task: Task, order: list[str],
                          virtual_paths: set[str] | None = None) -> None:
        """Save the display order of a group within a folder.

        ``order`` is the complete, new order of a group
        (files + folders + [init] artifacts mixed — they are rendered
        separately in the view, so they count on their own). Files keep
        ``task_workspace_files.sort_order``; folders and virtual paths
        (``virtual_paths`` = [init] artifacts without a DB row) land in
        ``task_workspace_orders``. Purely cosmetic (disk/sync/grading
        stay untouched).

        Raises ValueError on mixed parent folders or an unknown
        path.
        """
        virtual = virtual_paths or set()
        if not order or len(order) > 500:
            raise ValueError(tr("Invalid order (empty or too long list)."))
        parents = {p.rsplit("/", 1)[0] if "/" in p else "" for p in order}
        if len(parents) > 1:
            raise ValueError(tr("Order mixes paths from different folders."))
        file_rows = {f.path: f for f in WorkspaceService.task_files(session, task)}
        fm = WorkspaceService.folder_map(session, task)
        known = list(file_rows) + list(virtual)
        for i, p in enumerate(order):
            if p in file_rows:
                file_rows[p].sort_order = i
            elif p in virtual or p in fm or any(x.startswith(p + "/") for x in known):
                row = session.exec(
                    select(TaskWorkspaceOrder).where(
                        TaskWorkspaceOrder.task_id == task.id,
                        TaskWorkspaceOrder.path == p,
                    )
                ).first()
                if row is None:
                    row = TaskWorkspaceOrder(task_id=task.id, path=p)
                    session.add(row)
                row.sort_order = i
            else:
                raise ValueError(tr("Unknown path in order: {path}", path=p))
        session.commit()

    # ═══════════════════════════════════════════════════════════
    # Access classes (files + folders, DB)
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    def task_folders(session: Session, task: Task) -> list[TaskWorkspaceFolder]:
        return session.exec(
            select(TaskWorkspaceFolder)
            .where(TaskWorkspaceFolder.task_id == task.id)
            .order_by(TaskWorkspaceFolder.path)
        ).all()

    @classmethod
    def folder_map(cls, session: Session, task: Task) -> dict[str, str]:
        """Explicit folder classes as a map (path → "readonly"/"hidden")."""
        return {f.path: f.access for f in cls.task_folders(session, task)}

    @staticmethod
    def set_file_access(session: Session, task: Task, path: str,
                        access: Optional[str]) -> TaskWorkspaceFile:
        """Explicit class of a file (None = inherit from the folders).

        System scripts (``system_file_access``) have a fixed class
        and cannot be changed.
        """
        if access is not None and access not in ("readonly", "hidden"):
            raise ValueError(tr("Invalid access class: '{access}'", access=access))
        if system_file_access(path) is not None:
            raise ValueError(
                f"„{path}“ ist ein System-Skript — seine Zugriffs-Klasse "
                "ist festgelegt und kann nicht geändert werden.")
        row = session.exec(
            select(TaskWorkspaceFile).where(
                TaskWorkspaceFile.task_id == task.id,
                TaskWorkspaceFile.path == path,
            )
        ).first()
        if row is None:
            raise ValueError(tr("File not found."))
        row.access = access
        row.updated_at = datetime.now()
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    @staticmethod
    def set_folder_access(session: Session, task: Task, path: str,
                          access: Optional[str]) -> None:
        """Explicit class of a folder (None = "edit").

        With None the row stays or is created — the
        folder is then explicit (persisted, even if it stays
        empty). Only ``delete_task_folder`` removes the row again.
        """
        p = str(path).replace("\\", "/").lstrip("/")
        if not p or p.endswith("/") or any(x == ".." for x in p.split("/")):
            raise ValueError(tr("Invalid folder path."))
        if access not in (None, "readonly", "hidden"):
            raise ValueError(tr("Invalid access class: '{access}'", access=access))
        # System scripts (e.g. run.sh, test.sh) must ALWAYS stay
        # readable for students — a folder that would hide them
        # (even via inheritance) must not get the setting.
        if access is not None:
            fm_new = dict(WorkspaceService.folder_map(session, task))
            fm_new[p] = access
            for f in WorkspaceService.task_files(session, task):
                if system_file_access(f.path) == "readonly" and \
                        effective_file_access(f.path, "readonly", fm_new) != "readonly":
                    raise ValueError(tr(
                        "\"{folder}\" contains the system script {path} — the "
                        "folder must not hide it (it must remain readable "
                        "read-only for students).", folder=p, path=f.path))
        # Self-healing: clean up duplicate rows of the same path (race with
        # parallel settings) before writing.
        rows = session.exec(
            select(TaskWorkspaceFolder).where(
                TaskWorkspaceFolder.task_id == task.id,
                TaskWorkspaceFolder.path == p,
            )
        ).all()
        for dup in rows[1:]:
            session.delete(dup)
        row = rows[0] if rows else None
        if row is None:
            session.add(TaskWorkspaceFolder(task_id=task.id, path=p,
                                            access=access))
        else:
            row.access = access
            row.updated_at = datetime.now()
            session.add(row)
        session.commit()

    @staticmethod
    def create_task_folder(session: Session, task: Task, path: str) -> None:
        """Create a (possibly empty) folder: disk + explicit
        row (access=NULL=edit) — so it stays visible even when empty
        (tree, student view, fresh volumes). An already implicit
        folder (files below it, no row) just becomes explicit.
        """
        p = str(path).replace("\\", "/").lstrip("/")
        if not p or p.endswith("/") or any(x == ".." for x in p.split("/")):
            raise ValueError(tr("Invalid folder path."))
        d = task_workspace_dir(task.id) / p
        if d.is_file():
            raise AlreadyExistsError(tr("\"{path}\" already exists as a file.", path=p))
        row = session.exec(
            select(TaskWorkspaceFolder).where(
                TaskWorkspaceFolder.task_id == task.id,
                TaskWorkspaceFolder.path == p,
            )
        ).first()
        if row is not None:
            raise AlreadyExistsError(tr("Folder already exists."))
        d.mkdir(parents=True, exist_ok=True)
        session.add(TaskWorkspaceFolder(task_id=task.id, path=p, access=None))
        session.commit()

    @staticmethod
    def delete_task_folder(session: Session, task: Task, path: str) -> None:
        """Remove a folder subtree from the task workspace: disk
        (directory incl. content) + DB rows (files + folder classes,
        also nested)."""
        p = str(path).replace("\\", "/").lstrip("/")
        if not p or p.endswith("/") or any(x == ".." for x in p.split("/")):
            raise ValueError(tr("Invalid folder path."))
        d = task_workspace_dir(task.id) / p
        if d.is_file():
            raise ValueError(tr("Path is a file — please delete it as a file."))
        prefix = p + "/"
        files = [f for f in session.exec(select(TaskWorkspaceFile).where(
            TaskWorkspaceFile.task_id == task.id)).all()
            if f.path == p or f.path.startswith(prefix)]
        folders = [r for r in session.exec(select(TaskWorkspaceFolder).where(
            TaskWorkspaceFolder.task_id == task.id)).all()
            if r.path == p or r.path.startswith(prefix)]
        orders = [r for r in session.exec(select(TaskWorkspaceOrder).where(
            TaskWorkspaceOrder.task_id == task.id)).all()
            if r.path == p or r.path.startswith(prefix)]
        if not d.is_dir() and not files and not folders:
            raise ValueError(tr("Folder not found."))
        for f in files:
            session.delete(f)
        for r in folders:
            session.delete(r)
        for r in orders:
            session.delete(r)
        if d.is_dir():
            shutil.rmtree(d)
        session.commit()

    @staticmethod
    def move_folder(session: Session, task: Task, src: str, dst: str) -> None:
        """Move/rename a folder (disk + DB rows for files,
        folder classes and display order). Raises ValueError on an
        invalid move."""
        src = str(src).replace("\\", "/").lstrip("/")
        dst = str(dst).replace("\\", "/").lstrip("/")
        if not src or not dst or src == dst or ".." in dst.split("/"):
            raise ValueError(tr("Invalid folder move."))
        base = task_workspace_dir(task.id)
        src_p = base / src
        dst_p = base / dst
        if not src_p.is_dir():
            raise ValueError(tr("Source folder not found."))
        if dst_p.exists():
            raise AlreadyExistsError(tr("Target folder already exists."))
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src_p, dst_p)
        psrc, pdst = src + "/", dst + "/"
        for row in session.exec(
            select(TaskWorkspaceFile)
            .where(TaskWorkspaceFile.task_id == task.id)
        ).all():
            if row.path == src:
                continue
            if row.path.startswith(psrc):
                row.path = pdst + row.path[len(psrc):]
                session.add(row)
        for row in session.exec(
            select(TaskWorkspaceFolder)
            .where(TaskWorkspaceFolder.task_id == task.id)
        ).all():
            if row.path == src:
                row.path = dst
            elif row.path.startswith(psrc):
                row.path = pdst + row.path[len(psrc):]
            else:
                continue
            session.add(row)
        for row in session.exec(
            select(TaskWorkspaceOrder)
            .where(TaskWorkspaceOrder.task_id == task.id)
        ).all():
            if row.path == src:
                row.path = dst
            elif row.path.startswith(psrc):
                row.path = pdst + row.path[len(psrc):]
            else:
                continue
            session.add(row)
        session.commit()

    def judge_script_path(self, session: Session, task: Task) -> Optional[str]:
        """Path of the hidden judge script (fixed root path .test_private.sh)
        or None → grading without private tests."""
        row = session.exec(
            select(TaskWorkspaceFile).where(
                TaskWorkspaceFile.task_id == task.id,
                TaskWorkspaceFile.path == JUDGE_SCRIPT,
            )
        ).first()
        if row is None or not file_disk_path(task.id, JUDGE_SCRIPT).is_file():
            return None
        fm = self.folder_map(session, task)
        if effective_file_access(JUDGE_SCRIPT, row.access, fm) != "hidden":
            return None
        return JUDGE_SCRIPT

    def ensure_system_stubs(self, session: Session, task: Task) -> list[str]:
        """Create system script stubs if the file tree is still empty
        (self-healing on task save) — the tutor does not have to know the
        script names by heart.

        Returns the created paths (empty if files or
        explicit folders already exist). Additionally creates .solution/ (👤) as a
        reference folder for the model solution.
        """
        if self.task_files(session, task) or self.task_folders(session, task):
            return []
        created: list[str] = []
        for path, content in SYSTEM_STUBS.items():
            self.save_task_file(session, task, path, content.encode("utf-8"))
            created.append(path)
        self.set_folder_access(session, task, ".solution", "hidden")
        return created

    # ═════════════════════════════════════════════════════════
    # Task save: assets + task image (1× per task change, per agent)
    # ═════════════════════════════════════════════════════════

    def sync_assets(self, session: Session, task: Task,
                    agent: Optional[dict] = None) -> dict:
        """Bring all student-visible files (effective class ≠ 👤)
        into the shared asset directory on the agent.

        Explicit folder paths (incl. empty ones) are passed along — the
        agent creates them and keeps them on purge.
        `delete_missing` is always on: files the tutor deleted
        also disappear on the agent host. Init-generated
        files are protected on the agent via the manifest.
        """
        agent = agent or self.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(tr("No agent available for asset sync"))
        client = self.client_for(agent)
        fm = self.folder_map(session, task)
        files = []
        for f in self.task_files(session, task):
            if effective_file_access(f.path, f.access, fm) == "hidden":
                continue
            p = file_disk_path(task.id, f.path)
            if not p.is_file():
                continue
            files.append({
                "path": f.path,
                "content_b64": base64.b64encode(p.read_bytes()).decode(),
            })
        result = client.sync_assets(task.course_id, task.id, files,
                                    delete_missing=True,
                                    folders=sorted(fm.keys()))
        result["agent"] = agent["name"]
        return result

    def _resolve_base_image(self, session: Session, task: Task) -> str:
        """Concrete image reference of the task (image spec) or error."""
        from services import image_spec_service
        try:
            resolved = image_spec_service.resolve_task_image(session, task)
        except image_spec_service.ImageSpecError as e:
            raise ComputeAgentError(
                tr("Init build failed: workspace image invalid: {error}", error=e), 500) from e
        if resolved is None:
            raise ComputeAgentError(tr(
                "Init build failed: workspace image cannot be resolved "
                "(image spec missing or deleted)."), 500)
        return resolved["image"]

    def init_build(self, session: Session, task: Task,
                   agent: Optional[dict] = None,
                   force: bool = False) -> dict:
        """Build the task image (.init.sh build) on the agent (idempotent
        via the init hash: same hash + existing image → immediately
        ready).

        force=True: skip idempotency — the script runs completely anew,
        old init artifacts are deleted + regenerated (clean sweep).

        Without .init.sh/.init_hidden.sh: remove orphaned task images
        (no task image needed anymore) → status "none".
        """
        agent = agent or self.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(tr("No agent available for init build"))
        client = self.client_for(agent)
        if not task_has_init(task):
            try:
                client.delete_task_images(task.course_id, task.id)
            except ComputeAgentError:
                pass
            return {"status": "none", "agent": agent["name"]}
        image = self._resolve_base_image(session, task)
        fm = self.folder_map(session, task)
        files = self.task_files(session, task)
        priv_p = file_disk_path(task.id, INIT_PRIVATE_SCRIPT)
        init_private_b64 = (base64.b64encode(priv_p.read_bytes()).decode()
                            if priv_p.is_file() else None)
        # .init.sh is 👤 → not in the asset sync; the agent fetches it via the
        # request body and persists it in the private region.
        init_p = file_disk_path(task.id, INIT_SCRIPT)
        init_b64 = (base64.b64encode(init_p.read_bytes()).decode()
                    if init_p.is_file() else None)
        # Folder structure for the build environment: explicit folders (from
        # the access map) + implicit parent folders of all files — in the
        # init build otherwise only what .init.sh itself creates exists.
        folder_paths = set(fm)
        for f in files:
            if "/" in f.path:
                folder_paths.add(f.path.rsplit("/", 1)[0])
        result = client.init_build(
            task.course_id, task.id, image,
            task_init_hash(session, task, image),
            deadline=task.deadline,
            readonly_paths=readonly_mount_paths(files, fm),
            hidden_paths=hidden_mount_paths(files, fm),
            init_b64=init_b64,
            init_private_b64=init_private_b64,
            folders=sorted(folder_paths),
            force=force,
        )
        result["agent"] = agent["name"]
        return result

    def init_status(self, session: Session, task: Task,
                   agent: Optional[dict] = None) -> dict:
        """Init status on the agent: none|ready|building|failed|idle."""
        agent = agent or self.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(tr("No agent available for init status"))
        client = self.client_for(agent)
        if not task_has_init(task):
            return {"status": "none", "agent": agent["name"]}
        result = client.init_status(task.course_id, task.id,
                                    task_init_hash(
                                        session, task,
                                        self._resolve_base_image(
                                            session, task)))
        result["agent"] = agent["name"]
        return result

    def stop_init_build(self, session: Session, task: Task,
                        agent: Optional[dict] = None) -> dict:
        """Abort the active init build on the agent."""
        agent = agent or self.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(tr("No agent available for init cancellation"))
        client = self.client_for(agent)
        result = client.init_stop(task.course_id, task.id,
                                  task_init_hash(
                                      session, task,
                                      self._resolve_base_image(
                                          session, task)))
        result["agent"] = agent["name"]
        return result

    def on_task_saved(self, session: Session, task: Task,
                      force: bool = False) -> dict:
        """Task save side effects: image spec + assets + init build on
        ALL engines of the pool (so the first student lands on a finished
        node). Errors are collected per agent, not raised.

        force=True (manual "Sync & Init"): the init build is forced —
        the script runs completely anew, the old init artifacts are
        deleted and regenerated.

        Persists the per-agent status as JSON in
        Task.workspace_assets_status: {agent_url: {assets, task_image,
        image, error?}} with status strings (UI chips per engine).
        """
        results = {"assets": [], "task_image": [], "image": []}
        if not self.is_enabled(session, task.course_id) or task.task_type.value != "workspace":
            return results
        # System script stubs on an empty tree (self-healing) — BEFORE the
        # agent loop so that asset sync + init build see the stubs.
        try:
            self.ensure_system_stubs(session, task)
        except Exception as e:  # noqa: BLE001 — stubs must not block the sync
            logger.warning("System stubs (task %s): %s", task.id, e)
        from services import image_spec_service
        spec_row = None
        if task.workspace_image:
            spec_row = image_spec_service.resolve_spec(
                session, task.course_id, task.workspace_image)
        agents = self.target_agents(session, task)
        status: dict = {}
        for agent in agents:
            a_status: dict = {
                "agent": agent["name"],
                "image": {"status": "skipped"},
            }
            if spec_row is not None:
                try:
                    a_status["image"] = self.client_for(agent).images_install(
                        {"name": spec_row.name, "dockerfile": spec_row.dockerfile})
                except ComputeAgentError as e:
                    a_status["image"] = {"status": "failed", "error": e.message}
            # Assets + init build AFTER the image: the init build uses
            # the image as its base (must be present on the node).
            try:
                a_status["assets"] = self.sync_assets(session, task, agent)
            except ComputeAgentError as e:
                a_status["assets"] = {"status": "failed", "error": e.message}
            try:
                a_status["task_image"] = self.init_build(
                    session, task, agent, force=force)
            except ComputeAgentError as e:
                a_status["task_image"] = {"status": "failed", "error": e.message}
            results["assets"].append(dict(a_status))
            results["task_image"].append(dict(a_status))
            results["image"].append(dict(a_status))
            st: dict = {
                "assets": a_status["assets"].get("status", "failed")
                if isinstance(a_status["assets"], dict) else str(a_status["assets"]),
                "task_image": a_status["task_image"].get("status", "failed")
                if isinstance(a_status["task_image"], dict) else str(a_status["task_image"]),
                "image": a_status["image"].get("status", "failed")
                if isinstance(a_status["image"], dict) else str(a_status["image"]),
            }
            errors = [str(sub.get("error")) for sub in a_status.values()
                      if isinstance(sub, dict) and sub.get("error")]
            if errors:
                st["error"] = "; ".join(errors)
            status[agent["url"]] = st
        task.workspace_assets_status = json.dumps(status)
        session.add(task)
        session.commit()
        return results

    def cleanup_plan(self, session: Session, task: Task, final: bool = False):
        """Remove the task's agent resources + local workspace files —
        two-stage: the agents are determined NOW (needs the DB), deletion
        only happens when the returned function is called. Permanent deletion
        (final): call only AFTER the DB commit so nothing is lost
        on an error; additionally removes the students' sleep backups."""
        course_id, task_id = task.course_id, task.id
        clients = [self.client_for(a) for a in self.get_agents(session, course_id)]

        def run() -> None:
            for client in clients:
                try:
                    client.delete_assets(course_id, task_id)
                    client.delete_task_images(course_id, task_id)
                except ComputeAgentError:
                    pass
            shutil.rmtree(task_workspace_dir(task_id), ignore_errors=True)
            if final:
                delete_task_backups(course_id, task_id)

        return run

    def delete_task_db_rows(self, session: Session, task: Task) -> None:
        """Remove the task's workspace DB rows.

        The tables have NOT NULL FKs to tasks.id without
        relationship cascade — session.delete(task) would otherwise
        set task_id=NULL and abort with IntegrityError (500).
        """
        for f in self.task_files(session, task):
            session.delete(f)
        for fo in self.task_folders(session, task):
            session.delete(fo)
        for row in session.exec(
            select(TaskWorkspaceOrder).where(TaskWorkspaceOrder.task_id == task.id)
        ).all():
            session.delete(row)
        for run in session.exec(
            select(WorkspaceRun).where(WorkspaceRun.task_id == task.id)
        ).all():
            session.delete(run)

    def discard_workspace_content(self, session: Session, task: Task) -> None:
        """Discard a task's workspace content (DB rows + files) when
        it stops being a workspace through a type change: session.delete(task)
        would otherwise later set the NOT NULL FKs to NULL and abort with
        IntegrityError (500).

        Version snapshots and sleep backups are kept (old
        workspace versions stay restorable); permanent
        deletion runs via trash_service.delete_task_rows.
        """
        try:
            self.cleanup_plan(session, task)()
        except Exception as e:  # noqa: BLE001
            logger.warning("Workspace cleanup (task %s) failed: %s", task.id, e)
        self.delete_task_db_rows(session, task)

    # ═══════════════════════════════════════════════════════════
    # Submission (snapshot) & run history
    # ═══════════════════════════════════════════════════════════

    def save_snapshot(self, session: Session, task: Task, student_id: int,
                      submission_id: int) -> str:
        """Save the workspace snapshot (tar.gz) from the agent.
        Returns the relative path (submissions/{id}/workspace.tar.gz)."""
        agent = self.pick_task_agent(session, task)
        if agent is None:
            raise ComputeAgentUnavailable(tr("No agent available for snapshot"))
        client = self.client_for(agent)
        key = workspace_key(task.course_id, task.id, student_id)
        data = client.snapshot(key)
        dest = SUBMISSION_DIR / str(submission_id)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "workspace.tar.gz").write_bytes(data)
        return f"submissions/{submission_id}/workspace.tar.gz"

    @staticmethod
    def extract_snapshot(snapshot_rel: str, dest: Path) -> None:
        """Safely extract a snapshot (no escaping; links are skipped, e.g. in venvs)."""
        src = snapshot_abs_path(snapshot_rel)
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(src, "r:gz") as tar:
            members = [m for m in tar.getmembers() if not (m.issym() or m.islnk())]
            for member in members:
                target = (dest / member.name).resolve()
                if not str(target).startswith(str(dest.resolve()) + os.sep) \
                        and target != dest.resolve():
                    raise ValueError(f"Ungültiger Snapshot-Eintrag: {member.name}")
            tar.extractall(dest, members=members)

    # ═══════════════════════════════════════════════════════════
    # Version snapshots (workspace file trees in task versions)
    # ═══════════════════════════════════════════════════════════

    def capture_version_snapshot(self, session: Session, task: Task,
                                 version_id: int) -> Optional[str]:
        """Save the task's workspace file build as a version snapshot.

        Returns the relative path (version_snapshots/{id}/workspace.tar.gz)
        or None (task type ≠ workspace). Overwrites the version's
        snapshot — unless nothing changed (digest check: auto-save
        fires on every typing pause, a rewrite would be pure waste).

        Large datasets do NOT belong here — they are downloaded by
        .init.sh during initialization (docs).
        """
        if task.task_type.value != "workspace":
            return None
        meta = self._version_meta(session, task)
        digest = self._version_digest(task, meta)
        vdir = VERSION_SNAPSHOT_DIR / str(version_id)
        hash_path = vdir / "manifest.sha256"
        if hash_path.exists() and hash_path.read_text().strip() == digest:
            return f"version_snapshots/{version_id}/workspace.tar.gz"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "meta.json").write_text(
            json.dumps(meta, sort_keys=True, indent=2), encoding="utf-8")
        base = task_workspace_dir(task.id)
        tmp = vdir / "workspace.tar.gz.tmp"
        with tarfile.open(tmp, "w:gz") as tar:
            if base.exists():
                for p in sorted(base.rglob("*")):
                    if p.is_file():
                        tar.add(p, arcname=p.relative_to(base).as_posix())
        tmp.replace(vdir / "workspace.tar.gz")
        hash_path.write_text(digest, encoding="utf-8")
        return f"version_snapshots/{version_id}/workspace.tar.gz"

    def version_files_unchanged(self, session: Session, task: Task,
                                version_id: int) -> bool:
        """True if the version's file snapshot matches the current files."""
        if task.task_type.value != "workspace":
            return True
        hash_path = VERSION_SNAPSHOT_DIR / str(version_id) / "manifest.sha256"
        return hash_path.exists() and hash_path.read_text().strip() == \
            self._version_digest(task, self._version_meta(session, task))

    @staticmethod
    def _version_meta(session: Session, task: Task) -> dict:
        """Metadata that lives in the DB and NOT in the file build itself
        (access classes/sorting) — otherwise lost on restore
        (meta.json next to the tar)."""
        return {
            "files": {
                f.path: {
                    "access": f.access,
                    "is_binary": f.is_binary,
                    "sort_order": f.sort_order,
                }
                for f in WorkspaceService.task_files(session, task)
            },
            "folders": {
                fo.path: {"access": fo.access}
                for fo in WorkspaceService.task_folders(session, task)
            },
            "orders": WorkspaceService.order_map(session, task),
        }

    @staticmethod
    def _version_digest(task: Task, meta: dict) -> str:
        """Fingerprint of the file build (path+size+mtime per file + JSON meta).
        Serves as the skip criterion for capture_version_snapshot."""
        base = task_workspace_dir(task.id)
        entries = []
        if base.exists():
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    st = p.stat()
                    entries.append([
                        p.relative_to(base).as_posix(),
                        int(st.st_size),
                        int(st.st_mtime_ns),
                    ])
        blob = json.dumps({"files": entries, "meta": meta}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()

    def restore_version_snapshot(self, session: Session, task: Task,
                                 snapshot_rel: str) -> Optional[Path]:
        """Apply a version snapshot to the task workspace: replace DB rows +
        disk files with the snapshot.

        Does NOT commit — the caller (version restore) commits together
        with the field changes (adapter.apply). Returns the backup path
        of the old file build (None = was empty); the caller is
        responsible for rolling it back (error) or discarding it
        (success). On an extraction error the old state is restored
        automatically.
        """
        base = task_workspace_dir(task.id)
        backup: Optional[Path] = None
        if base.exists():
            backup = base.with_name(base.name + ".restore-bak")
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            shutil.move(str(base), str(backup))
        for f in self.task_files(session, task):
            session.delete(f)
        for fo in self.task_folders(session, task):
            session.delete(fo)
        for row in session.exec(
            select(TaskWorkspaceOrder).where(TaskWorkspaceOrder.task_id == task.id)
        ).all():
            session.delete(row)
        meta_path = snapshot_abs_path(snapshot_rel).parent / "meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        try:
            self.extract_snapshot(snapshot_rel, base)
        except Exception:
            self.rollback_version_snapshot_backup(task.id, backup)
            raise
        now = datetime.now()
        for path, fm in (meta.get("files") or {}).items():
            p = file_disk_path(task.id, path)
            session.add(TaskWorkspaceFile(
                task_id=task.id, path=path,
                size=int(p.stat().st_size) if p.is_file() else 0,
                access=fm.get("access"),
                is_binary=bool(fm.get("is_binary", False)),
                sort_order=fm.get("sort_order"),
                updated_at=now,
            ))
        for path, fm in (meta.get("folders") or {}).items():
            session.add(TaskWorkspaceFolder(
                task_id=task.id, path=path,
                access=fm.get("access"), updated_at=now))
        for path, so in (meta.get("orders") or {}).items():
            session.add(TaskWorkspaceOrder(
                task_id=task.id, path=path, sort_order=int(so)))
        return backup

    @staticmethod
    def rollback_version_snapshot_backup(task_id: int,
                                         backup: Optional[Path]) -> None:
        """Restore the backup of the old file build after a FAILED restore
        (the current, partly extracted state is replaced)."""
        if not backup:
            return
        base = task_workspace_dir(task_id)
        if base.exists():
            shutil.rmtree(base, ignore_errors=True)
        try:
            shutil.move(str(backup), str(base))
        except OSError:
            shutil.rmtree(backup, ignore_errors=True)

    @staticmethod
    def discard_version_snapshot_backup(backup: Optional[Path]) -> None:
        """Remove the backup after a SUCCESSFUL restore."""
        if backup and Path(backup).exists():
            shutil.rmtree(backup, ignore_errors=True)

    def copy_version_snapshot(self, src_version_id: int,
                              dst_version_id: int) -> str:
        """Copy a version snapshot (restore creates a new version
        carrying the same file state — own copy = simple
        delete semantics)."""
        src = VERSION_SNAPSHOT_DIR / str(src_version_id)
        dst = VERSION_SNAPSHOT_DIR / str(dst_version_id)
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("workspace.tar.gz", "meta.json", "manifest.sha256"):
            p = src / name
            if p.exists():
                shutil.copy2(p, dst / name)
        return f"version_snapshots/{dst_version_id}/workspace.tar.gz"

    @staticmethod
    def record_run(session: Session, task: Task, student_id: int, command: str,
                   result: dict) -> Optional[WorkspaceRun]:
        """Create a WorkspaceRun row (job start)."""
        run = WorkspaceRun(
            run_id=str(result.get("run_id") or ""),
            task_id=task.id,
            student_id=student_id,
            command=command,
            started_at=datetime.now(),
            status=WorkspaceRunStatus.RUNNING,
        )
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    @staticmethod
    def update_run_from_status(session: Session, task: Task,
                               status: dict) -> Optional[WorkspaceRun]:
        """Update a WorkspaceRun from the agent status (final or not)."""
        run = session.exec(
            select(WorkspaceRun).where(WorkspaceRun.run_id == status.get("run_id"))
        ).first()
        if run is None:
            return None
        agent_status = status.get("status")
        if agent_status in ("running", "queued"):
            return run
        mapping = {
            "done": WorkspaceRunStatus.DONE,
            "timeout": WorkspaceRunStatus.TIMEOUT,
            "killed": WorkspaceRunStatus.KILLED,
        }
        run.status = mapping.get(agent_status, WorkspaceRunStatus.DONE)
        run.exit_code = status.get("exit_code")
        run.finished_at = datetime.now()
        # stdout/stderr: the agent delivers line lists, the backend already normalizes
        # to strings in some places → handle both tolerantly
        out = status.get("stdout")
        if isinstance(out, list):
            out = "\n".join(out)
        err = status.get("stderr")
        if isinstance(err, list):
            err = "\n".join(err)
        run.stdout = (out or "")[-MAX_LOG_CHARS:]
        run.stderr = (err or "")[-MAX_LOG_CHARS:]
        session.add(run)
        session.commit()
        return run

    # ═══════════════════════════════════════════════════════════
    # Grading context (fresh container, private files, LLM)
    # ═══════════════════════════════════════════════════════════

    @staticmethod
    def grading_key(task: Task, submission_id: int) -> str:
        """Throwaway workspace per submission (student_id=submission ID → collision-free)."""
        return workspace_key(task.course_id, task.id, submission_id)

    # Reserved student range for review workspaces (1M + submission ID):
    # collides with no real user IDs (0 = tutor test run).
    REVIEW_KEY_OFFSET = 1_000_000

    @classmethod
    def review_key(cls, task: Task, submission_id: int) -> str:
        """Review workspace per submission: the submitted solution is
        executed live here (tutor review / exam preparation).
        Separate key → the live workspaces and the snapshots stay
        untouched."""
        return workspace_key(task.course_id, task.id,
                             cls.REVIEW_KEY_OFFSET + submission_id)

    def review_starter_files(self, session: Session, task: Task,
                             include_hidden: bool = False) -> list[dict]:
        """Starter files of the review container: the task's ✏️ files
        (+ 👤 files, only for tutor/prof — private tests can thus be run
        interactively). The actual solution state arrives
        afterwards via tar restore of the submission snapshot (ensure_workspace
        with first_restore_tar)."""
        files = self.starter_files(session, task)
        if include_hidden:
            seen = {f["path"] for f in files}
            for e in self._hidden_injection_files(session, task):
                if e["path"] not in seen:
                    files.append(e)
                    seen.add(e["path"])
        return files

    @staticmethod
    def delete_review_workspace(session: Session, task: Task,
                                submission_id: int) -> None:
        """Clean up the review workspace: volume/container on the engine +
        sleep backup on the server (both are disposable — the
        state comes from the submission snapshot)."""
        key = WorkspaceService.review_key(task, submission_id)
        delete_workspace_backup(key)
        agent = workspace_service.pick_task_agent(session, task)
        if agent is None:
            return
        try:
            workspace_service.client_for(agent).delete_workspace(key)
        except ComputeAgentError:
            pass  # was already gone

    def has_init_artifacts_in(self, session: Session, task: Task, prefix: str,
                              task_paths: set[str]) -> bool:
        """Does the folder ("dir/") contain .init.sh results (manifest of the
        first reachable pool agent)? Real task files do not count."""
        if not task_has_init(task):
            return False
        for agent in self.target_agents(session, task):
            try:
                data = self.client_for(agent).init_artifacts(
                    task.course_id, task.id, "all")
            except ComputeAgentError:
                continue
            return any(str(e.get("path") or "").startswith(prefix)
                       and e["path"] not in task_paths
                       for e in data.get("files", []))
        return False

    def _private_init_artifact_entries(self, session: Session,
                                       task: Task) -> list[dict]:
        """Private (👤) init artifacts from the agent ({path, size, is_binary}).

        They come from the init build (.init_hidden.sh) and live in the
        private agent region — never visible to students, injected
        during grading. Agent unreachable → [] (grading continues
        without the init artifacts, as it does without an agent at all)."""
        from services.compute_client import ComputeAgentError
        agent = self.pick_task_agent(session, task)
        if agent is None:
            return []
        try:
            data = self.client_for(agent).init_artifacts(
                task.course_id, task.id, "private")
        except ComputeAgentError:
            return []
        return [e for e in data.get("files", []) if e.get("path")]

    def _private_init_artifact_bytes(self, session: Session, task: Task,
                                     path: str) -> Optional[bytes]:
        """Content of a private init artifact (None on error)."""
        from services.compute_client import ComputeAgentError
        agent = self.pick_task_agent(session, task)
        if agent is None:
            return None
        try:
            _size, data = self.client_for(agent).init_artifact_file(
                task.course_id, task.id, "private", path)
            return data
        except ComputeAgentError:
            return None

    def _hidden_injection_files(self, session: Session, task: Task) -> list[dict]:
        """All hidden (👤) files as starter entries (b64): DB
        files fresh from disk + private init artifacts from the
        agent region (results of .init_hidden.sh)."""
        fm = self.folder_map(session, task)
        out: list[dict] = []
        seen: set[str] = set()
        for f in self.task_files(session, task):
            if effective_file_access(f.path, f.access, fm) != "hidden":
                continue
            if f.path in seen:
                continue
            disk = file_disk_path(task.id, f.path)
            if not disk.is_file():
                continue
            out.append({
                "path": f.path,
                "content_b64": base64.b64encode(disk.read_bytes()).decode(),
            })
            seen.add(f.path)
        # Private init artifacts (.init_hidden.sh results, agent region)
        for e in self._private_init_artifact_entries(session, task):
            if e["path"] in seen:
                continue
            data = self._private_init_artifact_bytes(session, task, e["path"])
            if data is None or len(data) > MAX_WORKSPACE_TOTAL_BYTES:
                continue
            out.append({
                "path": e["path"],
                "content_b64": base64.b64encode(data).decode(),
            })
            seen.add(e["path"])
        return out

    def test_run_starter_files(self, session: Session, task: Task) -> list[dict]:
        """Starter files for the tutor test run: all editable (✏️)
        files + all hidden (👤) files (model solution, private
        tests) — the run checks the model solution against both tests."""
        return (self.starter_files(session, task)
                + self._hidden_injection_files(session, task))

    def grading_starter_files(self, session: Session, task: Task,
                              submission) -> list[dict]:
        """Starter files of the grading container:
        student snapshot (without 👤 paths) + all 👤 files fresh from
        disk + private init artifacts (agent region)."""
        fm = self.folder_map(session, task)
        file_acc = {f.path: f.access for f in self.task_files(session, task)}

        files: list[dict] = []
        seen: set[str] = set()
        if submission.workspace_snapshot:
            with tempfile.TemporaryDirectory(prefix="aicampus-grade-") as tmp:
                try:
                    self.extract_snapshot(
                        submission.workspace_snapshot, Path(tmp))
                except (tarfile.TarError, OSError, EOFError, zlib.error):
                    # Damaged/incomplete tar.gz (e.g. from
                    # older, silently truncated snapshots) — give the submission a
                    # clear error instead of a cryptic zlib error.
                    raise ValueError(tr(
                        "Student snapshot is corrupted or incomplete — "
                        "please submit the solution again"))
                for p in sorted(Path(tmp).rglob("*")):
                    if not p.is_file():
                        continue
                    rel = p.relative_to(Path(tmp)).as_posix()
                    # Only ✏️ files count from the snapshot:
                    # 👤 paths come fresh from disk (students must not
                    # own them), 🔒 paths are via ro bind mount
                    # in the grading container — docker cp there fails on
                    # lchown on the read-only mount.
                    if effective_file_access(rel, file_acc.get(rel), fm) != "edit":
                        continue
                    files.append({
                        "path": rel,
                        "content_b64": base64.b64encode(p.read_bytes()).decode(),
                    })
                    seen.add(rel)
        # 👤 files (disk + private init artifacts)
        for e in self._hidden_injection_files(session, task):
            if e["path"] in seen:
                continue
            files.append(e)
            seen.add(e["path"])
        return files

    @staticmethod
    def _strip_notebook_outputs(text: str) -> str:
        """Jupyter notebook (v4): remove outputs + execution_count of the code cells
        so that stored run outputs (e.g. base64 matplotlib
        images) do not blow up the LLM grading context.
        Invalid JSON: return unchanged."""
        try:
            nb = json.loads(text)
        except ValueError:
            return text
        if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
            return text
        for cell in nb["cells"]:
            if isinstance(cell, dict) and cell.get("cell_type") == "code":
                cell.pop("outputs", None)
                cell.pop("execution_count", None)
        return json.dumps(nb, ensure_ascii=False, indent=1)

    @staticmethod
    def _collect_texts(root: Path, max_file: int = MAX_LLM_FILE_CHARS,
                       max_total: int = MAX_LLM_TOTAL_CHARS) -> dict[str, str]:
        """Collect text files from the given directory for the LLM prompt
        (binaries/oversized files are skipped)."""
        out: dict[str, str] = {}
        total = 0
        if not root.is_dir():
            return out
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if total >= max_total:
                break
            try:
                data = p.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:1024]:
                continue  # binary — not sent to the LLM
            text = data.decode(errors="replace")
            if p.suffix == ".ipynb":
                text = WorkspaceService._strip_notebook_outputs(text)
            if len(text) > max_file:
                text = text[:max_file] + "\n… (gekürzt)"
            out[rel] = text
            total += len(text)
        return out

    def hint_file_context(self, task: Task, student_id: int,
                          agent: Optional[dict],
                          folder_map: dict[str, str],
                          file_access: dict[str, str]) -> tuple[str, bool]:
        """LLM hint context: the student's current code (workspace task).

        ONLY student-visible files (effectively ✏️ edit + 🔒 readonly) —
        👤 hidden NEVER gets in (model solution/private tests could
        otherwise leak to the student via the hint). Same
        context rules as grading: binary skip, notebook output
        strip, truncation (MAX_LLM_FILE_CHARS / MAX_LLM_TOTAL_CHARS).

        Returns ``(files, readable)``:
        - ``readable=True``  → the current state was read (``files``
          can be empty: the workspace is running and really empty).
        - ``readable=False`` → nothing readable (stopped without backup, agent
          down) — the caller then informs the LLM explicitly
          instead of staying silent.

        Source logic (status from the agent, not guessed):
        - Container **running** → read live (incl. 🔒).
        - Container **stopped** (manual/quota/after idle sleep) or
          unknown to the agent (agent down) → backup tar, if it is on
          the server. Since the manual stop the backup is created
          IMMEDIATELY on stop (like the idle sweep); when stopped
          the volume is frozen → existing backup = current state.
          Without a backup (e.g. cap exceeded) → ``readable=False``.
          The backup contains no 🔒 — ro mounts physically live
          outside the volume.

        DB-free method: ``agent``, ``folder_map`` and ``file_access``
        are collected by the caller BEFORE the session rollback."""
        def visible(rel: str) -> bool:
            return effective_file_access(
                rel, file_access.get(rel), folder_map) in ("edit", "readonly")

        def format_visible(files: dict[str, str]) -> str:
            kept = {p: t for p, t in files.items() if visible(p)}
            return "\n\n".join(
                f"=== {p} ===\n{kept[p]}" for p in sorted(kept))

        key = workspace_key(task.course_id, task.id, student_id)
        client = self.client_for(agent) if agent is not None else None

        # Workspace status from the agent (1 LIST call): `state` says whether
        # the container is running (→ live) or not (→ backup, see below).
        entry = None
        if client is not None:
            try:
                for w in client.list_workspaces():
                    if w.get("key") == key:
                        entry = w
                        break
            except ComputeAgentError:
                entry = None
        state = str(entry.get("state") or "").lower() if entry else ""

        if entry is not None and state == "running":
            # 1) live from the agent (container view: incl. 🔒 ro mounts)
            files: dict[str, str] = {}
            total = 0
            try:
                entries = client.list_files(key)
            except ComputeAgentError:
                entries = None
            if entries is not None:
                for e in sorted(entries, key=lambda x: str(x.get("path") or "")):
                    if total >= MAX_LLM_TOTAL_CHARS:
                        break
                    rel = str(e.get("path") or "")
                    if not rel or not visible(rel):
                        continue
                    try:
                        data = client.read_file(key, rel)
                    except ComputeAgentError:
                        continue  # too large / just gone — skip
                    if b"\x00" in data[:1024]:
                        continue  # binary — not sent to the LLM
                    text = data.decode(errors="replace")
                    if rel.endswith(".ipynb"):
                        text = self._strip_notebook_outputs(text)
                    if len(text) > MAX_LLM_FILE_CHARS:
                        text = text[:MAX_LLM_FILE_CHARS] + "\n… (gekürzt)"
                    files[rel] = text
                    total += len(text)
                return format_visible(files), True
            # ran, but file listing failed (e.g. PIDs limit):
            # the volume is the current state → no backup
            return "", False

        # 2) stopped (manual/quota/idle sleep) or unknown
        #    to the agent (agent down) → backup tar, if present
        backup_rel = f"workspace_backups/{key}.tar.gz"
        if snapshot_abs_path(backup_rel).is_file():
            with tempfile.TemporaryDirectory(prefix="aicampus-hint-") as tmp:
                try:
                    self.extract_snapshot(backup_rel, Path(tmp))
                except (ValueError, tarfile.TarError, OSError,
                        EOFError, zlib.error):
                    return "", False
                files = self._collect_texts(Path(tmp))
            return format_visible(files), True

        return "", False

    def grade_context(self, session: Session, task: Task, submission) -> dict:
        """Material for the LLM grading prompt (only relevant parts!):
        student_files (from snapshot, without 👤 paths) + private_files
        (all 👤 files from disk + private init artifacts from the agent).
        NEVER goes to the LLM: everything else (mounts, volume management …)."""
        fm = self.folder_map(session, task)
        file_acc = {f.path: f.access for f in self.task_files(session, task)}
        ctx: dict = {"student_files": {}, "private_files": {}}
        if submission.workspace_snapshot:
            with tempfile.TemporaryDirectory(prefix="aicampus-grade-") as tmp:
                try:
                    self.extract_snapshot(submission.workspace_snapshot, Path(tmp))
                except (ValueError, tarfile.TarError, OSError,
                        EOFError, zlib.error):
                    return ctx
                texts = self._collect_texts(Path(tmp))
                # ONLY the student's ✏️ files to the LLM — 🔒 (task template,
                # e.g. ro mount contents in older snapshots) and 👤
                # (private, never enters the volume anyway) stay out.
                for rel in [r for r in texts
                            if effective_file_access(
                                r, file_acc.get(r), fm) != "edit"]:
                    del texts[rel]
                ctx["student_files"] = texts
        total = 0
        for f in self.task_files(session, task):
            if effective_file_access(f.path, f.access, fm) != "hidden":
                continue
            if total >= MAX_LLM_TOTAL_CHARS:
                break
            p = file_disk_path(task.id, f.path)
            if not p.is_file():
                continue
            try:
                data = p.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:1024]:
                continue  # binary — not sent to the LLM
            text = data.decode(errors="replace")
            if len(text) > MAX_LLM_FILE_CHARS:
                text = text[:MAX_LLM_FILE_CHARS] + "\n… (gekürzt)"
            ctx["private_files"][f.path] = text
            total += len(text)
        # Add private init artifacts (text files)
        for e in self._private_init_artifact_entries(session, task):
            if total >= MAX_LLM_TOTAL_CHARS or e["path"] in ctx["private_files"]:
                break
            if e.get("is_binary"):
                continue
            data = self._private_init_artifact_bytes(session, task, e["path"])
            if data is None or b"\x00" in data[:1024]:
                continue
            text = data.decode(errors="replace")
            if len(text) > MAX_LLM_FILE_CHARS:
                text = text[:MAX_LLM_FILE_CHARS] + "\n… (gekürzt)"
            ctx["private_files"][e["path"]] = text
            total += len(text)
        return ctx


# Singleton (stateless — the session always comes along)
workspace_service = WorkspaceService()


# ═══════════════════════════════════════════════════════════════════
# Used by MCP (api/mcp_server.py)
# ═══════════════════════════════════════════════════════════════════

def environment_context(session: Session, course_id: int) -> tuple[list[dict], list[dict]]:
    """(engines, image_specs) for choosing a work environment.
    engines: workspace_service.status() entries + "installed_specs"
    (specs already built on that engine; offline → empty)."""
    from services import image_spec_service
    engines = workspace_service.status(session, course_id).get("agents") or []
    specs = image_spec_service.list_specs(session, course_id)
    for a in engines:
        a["installed_specs"] = []
        if not specs:
            continue
        try:
            statuses = workspace_service.client_for(a).images_spec_status(
                [{"name": s["name"], "dockerfile": s["dockerfile"]} for s in specs])
        except ComputeAgentError:
            continue
        for s, st in zip(specs, statuses):
            if isinstance(st, dict) and st.get("installed"):
                a["installed_specs"].append(
                    {"name": s["name"], "dockerfile": s["dockerfile"]})
            elif isinstance(st, dict) and st.get("failed"):
                a.setdefault("failed_specs", {})[s["name"]] = st.get("error") or ""
    return engines, specs


def apply_workspace_changes(session: Session, task: Task, cleaned: dict,
                            strict: bool = False) -> dict:
    """Apply validated changes (output of validate_workspace_generation:
    env, files (content|edits|data), delete_files, folders, workspace_image,
    workspace_engines) to a workspace task, commit and schedule the sync.

    strict=False (web LLM): unknown image/engine names are discarded.
    strict=True (MCP): they raise. ValueError on invalid input (files
    written before the error stay written — like a manual save).
    Returns a summary dict (written/edited/deleted/warnings/…)."""
    from services import file_edits, image_spec_service
    res: dict = {}
    changed = False
    if cleaned.get("env"):
        try:
            apply_workspace_env_fields(task, cleaned["env"])
        except HTTPException as e:
            raise ValueError(e.detail) from e
        changed = True
    written: list[str] = []
    edited: list[str] = []
    deleted: list[str] = []
    reclassified: list[str] = []
    warnings: list[str] = []
    total = sum(f.size for f in workspace_service.task_files(session, task))
    for f in cleaned.get("files") or []:
        p = f["path"]
        acc = f.get("access")  # None = keep, "edit" = own class off (inherit)
        exists = workspace_service.get_task_file(session, task, p) is not None
        if exists and not ({"content", "edits", "data"} & f.keys()):
            # access-only entry → change the class, keep the content
            workspace_service.set_file_access(session, task, p,
                                              None if acc == "edit" else acc)
            reclassified.append(p)
            continue
        if "edits" in f:
            if workspace_service.get_task_file(session, task, p) is None:
                raise ValueError(tr("LLM edits for “{path}” not possible: "
                                    "file does not exist in the task.", path=p))
            try:
                existing = file_disk_path(task.id, p).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                raise ValueError(tr("LLM edits for “{path}” not possible: "
                                    "not a readable text file (binary file?).", path=p)) from e
            new_content, applied, warns = file_edits.apply_file_edits(existing, f["edits"])
            warnings.extend(warns)
            data = new_content.encode("utf-8")
            edited.append(tr("{path} ({n} edits)", path=p, n=applied))
        else:  # "data" = bytes from a URL upload (MCP), otherwise text content
            data = f["data"] if "data" in f else f.get("content", "").encode("utf-8")
            written.append(p)
        total += len(data)
        if total > MAX_WORKSPACE_TOTAL_BYTES:
            raise ValueError(tr("Workspace volume exceeded (max. 512 MB in total)."))
        workspace_service.save_task_file(session, task, p, data,
                                         access=None if acc == "edit" else acc)
        if acc == "edit" and exists and system_file_access(p) is None:
            workspace_service.set_file_access(session, task, p, None)
    # Deletions: ONLY real task files — init artifacts (no DB row) are skipped.
    # "dir/" = folder incl. contents.
    for p in cleaned.get("delete_files") or []:
        if p.endswith("/"):
            inside = [f.path for f in workspace_service.task_files(session, task)
                      if f.path.startswith(p)]
            if workspace_service.has_init_artifacts_in(session, task, p, set(inside)):
                warnings.append(p + ": " + tr(
                    "Contains init artifacts — these are read-only "
                    "(regenerate them with a new init build)."))
                continue
            try:
                workspace_service.delete_task_folder(session, task, p.rstrip("/"))
            except ValueError as e:
                warnings.append(f"{p}: {e}")
                continue
            deleted.extend(inside or [p])
            continue
        if workspace_service.get_task_file(session, task, p) is None:
            warnings.append(
                tr("“{path}” not deleted: does not exist as a task file "
                   "(possibly a .init.sh result — managed by the init build).", path=p))
            continue
        workspace_service.delete_task_file(session, task, p)
        deleted.append(p)
    for p, a in (cleaned.get("folders") or {}).items():
        workspace_service.set_folder_access(session, task, p, None if a == "edit" else a)
        changed = True
    if written or edited or deleted or reclassified:
        changed = True
    if "workspace_image" in cleaned:
        name = cleaned["workspace_image"]
        if name and image_spec_service.resolve_spec(session, task.course_id, name):
            task.workspace_image = name
        elif strict:
            raise ValueError(tr("Image spec '{name}' does not exist (global or course)",
                                name=name))
        res["workspace_image"] = name if (name and task.workspace_image == name) else None
        changed = True
    if "workspace_engines" in cleaned:
        known = {a["name"] for a in workspace_service.get_agents(session, task.course_id)}
        wanted = cleaned["workspace_engines"] or []
        missing = [n for n in wanted if n not in known]
        if strict and missing:
            raise ValueError(tr("Workspace task: compute engine(s) not registered: {names}.",
                                names=', '.join(missing)))
        names = [n for n in wanted if n in known]
        task.workspace_engines = json.dumps(names) if names else None
        res["workspace_engines"] = names or None
        changed = True
    if changed:
        session.add(task)
        session.commit()
        schedule_task_sync(task.id)
    res.update({"written": written, "edited": edited, "deleted": deleted,
                "reclassified": reclassified, "warnings": warnings, "changed": changed})
    return res


def task_build_status(session: Session, task: Task) -> dict:
    """Live build status per engine of the task (for MCP/LLM authors):
    {engine: {"image": ready|building|failed|missing, "image_error",
    "init": none|ready|building|failed|idle, "init_error"}} — errors with the
    last build-log lines so the Dockerfile / .init.sh can be fixed."""
    from services import image_spec_service
    row = (image_spec_service.resolve_spec(session, task.course_id, task.workspace_image)
           if task.workspace_image else None)
    out: dict = {}
    for agent in workspace_service.target_agents(session, task):
        st: dict = {}
        try:
            if row is not None:
                img = (workspace_service.client_for(agent).images_spec_status(
                    [{"name": row.name, "dockerfile": row.dockerfile}]) or [{}])[0]
                st["image"] = ("ready" if img.get("installed") else
                               "building" if img.get("building") else
                               "failed" if img.get("failed") else "missing")
                if img.get("error"):
                    st["image_error"] = img["error"]
            if st.get("image") in (None, "ready"):
                init = workspace_service.init_status(session, task, agent)
                st["init"] = init.get("status")
                if init.get("error"):
                    st["init_error"] = str(init["error"])[-1500:]
        except ComputeAgentError as e:
            st["error"] = str(e)
        st["url"] = agent["url"]
        out[agent["name"]] = st
    return out


def prune_stale_spec_images(course_id: Optional[int] = None,
                            force_refs: Iterable[str] = (),
                            tasks: Iterable[tuple[int, int]] = ()) -> None:
    """Background: remove spec images (aicampus/spec/*) that are no longer the
    current version of ANY image spec (all scopes) from the engines (global +
    course). Without force — the agent refuses images still used by
    containers; those are retried after the next spec save/delete.

    After deleting a spec: force_refs (its tags) are removed together with the
    containers using them (files stay in the volumes), as are the .init.sh
    images of the tasks (course_id, task_id) that lost their image."""

    def _work() -> None:
        from services import ai_workspace, image_spec_service
        try:
            with Session(engine) as s:
                current = {t for row in s.exec(select(ImageSpec)).all()
                           for t in image_spec_service.spec_info(row)["tags"]}
                current.update(ai_workspace.image_tags())
                agents = {a["url"]: a for cid in {None, course_id, *(c for c, _ in tasks)}
                          for a in workspace_service.get_agents(s, cid)}
        except Exception:  # noqa: BLE001
            logger.exception("Spec image prune: setup failed")
            return
        for agent in agents.values():
            try:
                client = workspace_service.client_for(agent)
                refs = [i["ref"] for i in client.images_list()]
            except ComputeAgentError:
                continue
            for ref in refs:
                if not ref.startswith("aicampus/spec/") or ref in current:
                    continue
                try:
                    client.images_remove(ref, force=ref in force_refs)
                    logger.info("Spec image removed on %s: %s", agent["name"], ref)
                except ComputeAgentError as e:
                    logger.info("Spec image %s on %s kept: %s", ref, agent["name"], e)
            for cid, tid in tasks:
                try:
                    client.delete_task_images(cid, tid)
                except ComputeAgentError as e:
                    logger.info("Task images %s/%s on %s kept: %s", cid, tid, agent["name"], e)

    threading.Thread(target=_work, daemon=True).start()


def resync_tasks_using_spec(session: Session, scope: str, name: str) -> int:
    """After saving an image spec: schedule the sync of all workspace tasks
    that resolve to this spec (scope + name) — the changed Dockerfile gets a
    new image tag, the sync builds it on the tasks' engines (otherwise the
    tasks would only start again after their next save). Returns the count."""
    from services import image_spec_service
    q = select(Task).where(Task.workspace_image == name)
    if scope != "global":
        q = q.where(Task.course_id == int(scope))
    n = 0
    for t in session.exec(q).all():
        if t.task_type.value != "workspace":
            continue
        row = image_spec_service.resolve_spec(session, t.course_id, name)
        if row is not None and row.scope == scope:
            schedule_task_sync(t.id)
            n += 1
    prune_stale_spec_images(None if scope == "global" else int(scope))
    return n
