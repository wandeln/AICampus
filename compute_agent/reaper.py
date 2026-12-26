"""
Reaper: remove containers after idle timeout. With sleep backup
(AICAMPUS_URL set) the volume is sent as tar.gz to the
AICampus server and then deleted (see backup.py); without it, it
is kept (old behavior).

Registry (in-memory): key → {spec, last_activity}. On agent restart
the registry is reconstructed from the Docker labels (the spec is supplied
later via the idempotent POST /workspaces). Workspaces with an active
run job are immune (no kill in the middle of training).
"""

import logging
import threading
import time

from . import backup, config, docker_ops, runs

logger = logging.getLogger(__name__)


class WorkspaceRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}

    def register(self, key: str, spec: dict) -> None:
        # Merge instead of replace: POST /workspaces arrives on every status poll,
        # and the state (disk/mem/hold) must NEVER get lost in the process.
        with self._lock:
            item = self._items.get(key) or {}
            item["spec"] = spec
            item["last_activity"] = time.time()
            self._items[key] = item

    def touch(self, key: str) -> None:
        with self._lock:
            if key in self._items:
                self._items[key]["last_activity"] = time.time()

    def get(self, key: str) -> dict | None:
        with self._lock:
            item = self._items.get(key)
            return dict(item) if item else None

    def remove(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)

    def all_items(self) -> list[tuple[str, dict]]:
        """All entries as (key, info) pairs (copies — mutation only goes
        through the registry methods)."""
        with self._lock:
            return [(k, dict(v)) for k, v in self._items.items()]

    def set_disk(self, key: str, disk: dict | None) -> None:
        """Disk quota state per workspace (cache for UI + watchdog).

        `all_items()`/`get()` return copies — mutations only go through the methods.
        """
        with self._lock:
            if key in self._items:
                self._items[key]["disk"] = disk

    def set_hold(self, key: str, hold: dict) -> None:
        """Auto-Start-Hold: {reason: "user"|"quota"}.

        "user"  = manual stop (ends only with an explicit start),
        "quota" = lock after quota kill + auto cleanup (ends when
                  the student restarts via ▶ Start).
        """
        with self._lock:
            if key in self._items:
                self._items[key]["hold"] = hold

    def clear_hold(self, key: str) -> None:
        with self._lock:
            if key in self._items:
                self._items[key].pop("hold", None)

    def set_mem(self, key: str, mem: dict | None) -> None:
        """RAM usage per workspace (UI cache, reaper cycle)."""
        with self._lock:
            if key in self._items:
                self._items[key]["mem"] = mem

    def set_sleep(self, key: str, sleep: dict | None) -> None:
        """Sleep backup state: {at, size} (None = remove).

        Set by backup.maybe_sleep_backup after a successful upload —
        the volume is gone then, the work state lives on the
        AICampus server (UI: "Backup on server")."""
        with self._lock:
            if key in self._items:
                self._items[key]["sleep"] = sleep

    def rebuild_from_docker(self) -> int:
        """After restart: fill known containers with a grace period."""
        n = 0
        try:
            for ws in docker_ops.list_workspaces():
                with self._lock:
                    if ws["key"] not in self._items:
                        self._items[ws["key"]] = {
                            "spec": None,  # comes via POST /workspaces
                            "last_activity": time.time(),  # full idle period
                        }
                        n += 1
        except Exception:
            pass
        return n


REGISTRY = WorkspaceRegistry()


def _sweep() -> None:
    """One reaper pass: disk quota, RAM cache, idle containers.

    RAM comes from ONE docker-stats call for all containers (one call
    per container costs 1–3 s — too expensive for the 10 s cycle).
    """
    now = time.time()
    active = runs.active_keys()
    mems = docker_ops.all_workspace_mem_usage()
    for key, info in REGISTRY.all_items():
        if not (docker_ops.keeps_volume(key) and docker_ops.saved_backup(key)):
            _check_disk_quota(key, info)  # (asleep with a kept volume: nothing changes)
        mem = mems.get(key)
        if mem is not None:
            REGISTRY.set_mem(key, {"usage": mem, "at": now})
        if key in active:
            continue
        idle = (info.get("spec") or {}).get("idle_timeout") or config.IDLE_TIMEOUT
        if now - info["last_activity"] <= idle:
            continue
        if docker_ops.container_state(key) is not None:
            try:
                docker_ops.stop_container_only(key)
            except Exception:
                continue  # retry in the next sweep
        if not backup.maybe_sleep_backup(key):
            continue  # upload failed → volume stays, retry (backoff)
        REGISTRY.touch(key)  # container gone + volume gone (or feature off) → done


def _check_disk_quota(key: str, info: dict) -> None:
    """Disk quota watchdog: warning at 100%, stop + cleanup at 150%.

    Measurement happens host-side (volume mountpoint of the Docker daemon,
    see docker_ops.workspace_disk_usage) — cannot be killed from inside the
    container and works even with a stopped container. At >150%
    the container is SOFT-stopped (volume stays) and automatically
    cleaned up: the newest files (typ. logs/checkpoints, see
    purge_newest_files) are deleted until usage is below 100% again —
    the student's own (older) files are kept. Afterwards
    auto-start stays locked (hold "quota"); the student restarts
    the environment on their own time via ▶ Start (lifts the lock).
    Missing quota (None/0) = no limit. Errors stay silent (best
    effort).
    """
    try:
        spec = info.get("spec") or {}
        quota_mb = spec.get("disk_quota_mb")
        # measure ALL workspaces (not just quota tasks): the engine UI
        # (admin/course settings) shows disk usage per session.
        usage = docker_ops.workspace_disk_usage(
            key, spec.get("readonly_paths") or [])
        disk = dict(info.get("disk") or {})
        disk.update({"usage": usage, "quota_mb": quota_mb,
                     "at": time.time()})
        if not quota_mb:
            # No limit → no over/hard state (UI shows only the usage).
            disk.update({"over": False, "hard": False, "killed_at": None})
            REGISTRY.set_disk(key, disk)
            return
        over = usage > quota_mb * 1024 * 1024
        hard = usage > int(quota_mb * config.QUOTA_KILL_FACTOR) * 1024 * 1024
        disk.update({"over": over, "hard": hard})
        if hard:
            if docker_ops.container_state(key) == "running":
                _note_runs_for_quota_kill(key, usage, quota_mb)
                # SOFT stop (no rm!): exited container + volume stay.
                docker_ops.stop_container_soft(key)
                disk["killed_at"] = time.time()
            # Automatic cleanup (host-side, works even with a
            # stopped container): newest files gone until below
            # 100% — after that the student can ▶ Start in peace.
            n_purged, freed = docker_ops.purge_newest_files(
                key, quota_mb * 1024 * 1024,
                spec.get("readonly_paths") or [])
            if n_purged:
                disk["purged"] = {"count": n_purged, "bytes": freed,
                                  "at": time.time()}
                usage -= freed
                disk.update({"usage": usage,
                             "over": usage > quota_mb * 1024 * 1024,
                             "hard": usage > int(quota_mb *
                                                 config.QUOTA_KILL_FACTOR)
                                                 * 1024 * 1024})
            # Auto-start stays locked until the student restarts via ▶ Start
            # (no auto-start, no kill loop). A
            # manual stop (hold "user") takes precedence and is not
            # overwritten.
            if (info.get("hold") or {}).get("reason") != "user":
                REGISTRY.set_hold(key, {"reason": "quota"})
        else:
            disk["killed_at"] = None
        REGISTRY.set_disk(key, disk)
    except Exception:
        pass


def _note_runs_for_quota_kill(key: str, usage: int, quota_mb: int) -> None:
    """Before the quota kill: notify + stop active runs.

    The container kill ends the processes anyway; the note makes the
    reason understandable in the console output.
    """
    usage_mb = usage // (1024 * 1024)
    for rid in runs.active_run_ids(key):
        job = runs.get_run(key, rid)
        if job is not None:
            with job._lock:
                if job.status in ("queued", "running"):
                    job.stderr.append(
                        f"[agent] Gestoppt: Speicherlimit um 50%+ "
                        f"überschritten ({usage_mb} MB von {quota_mb} MB) — "
                        "Container wurde beendet. Die neuesten Dateien "
                        "(z. B. Checkpoints/Logs) wurden automatisch "
                        "gelöscht, bis das Limit wieder eingehalten ist; "
                        "ältere Dateien bleiben erhalten.")
        runs.stop_run(key, rid)


def _check_rootfs() -> None:
    """Root FS watchdog: the writable container layer (apt/pip installs,
    HOME, desktop settings) is outside the volume quota. Above
    ROOTFS_LIMIT the container is removed (volume = student files stays);
    the next access recreates it with a fresh layer."""
    for key, size in docker_ops.all_rootfs_usage().items():
        if size <= config.ROOTFS_LIMIT:
            continue
        logger.warning("Root FS of %s too large (%d MB) — container is recreated",
                       key, size // (1024 * 1024))
        try:
            docker_ops.stop_container_only(key)
        except Exception:
            pass


def reaper_loop(stop_event: threading.Event) -> None:
    """Background loop (every 30 s), runs in its own thread."""
    last_prune = 0.0
    last_rootfs = 0.0
    while not stop_event.is_set():
        try:
            _sweep()
            if time.time() - last_rootfs >= 300:  # `docker ps --size` is slow
                last_rootfs = time.time()
                _check_rootfs()
            runs.maybe_garbage_collect()
            docker_ops.cull_deadline_images()  # task images after deadline
            now = time.time()
            if now - last_prune >= 3600:  # hourly, moderate (see helper)
                last_prune = now
                docker_ops.prune_build_artifacts()  # build cache + dangling
                docker_ops.prune_kept_volumes()
        except Exception:
            pass
        stop_event.wait(config.REAPER_INTERVAL)
