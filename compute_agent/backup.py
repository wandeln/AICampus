"""
Sleep backup: on idle kill the workspace volume is tarred, uploaded to the
AICampus server and then deleted (engine disk is freed). AI workspaces
(ws-0-0-*) keep their volume for a few days (docker_ops.keeps_volume).

The working state then lives on the server (data/workspace_backups/);
when the student returns, AICampus restores the backup into the freshly
revived volume (ensure_workspace → POST /workspaces/{key}/restore).

Inactive (old behavior: volume stays on the engine) if:
- AICAMPUS_URL is not set,
- the volume is not reachable from the host side (no /var/lib/docker view),
- the volume is over the cap (task disk quota or MAX_WORKSPACE_SIZE) —
  then the submit snapshot would be too large as well; the student must clean up.
"""

import hashlib
import logging
import os
import time
import urllib.error
import urllib.request

from . import auth, config, docker_ops

logger = logging.getLogger("compute_agent")

_RETRY_AFTER: dict[str, float] = {}  # key → timestamp of the last failure
_RETRY_WAIT = 300.0  # 5 min backoff if the server does not respond
_KEPT: dict[str, str] = {}  # key → reason already logged


def _log_kept(key: str, reason: str) -> None:
    """Volume stays on the engine: log once per reason, not on every idle check."""
    if _KEPT.get(key) != reason:
        _KEPT[key] = reason
        logger.warning("sleep-backup %s: not possible, files stay on the engine: %s",
                       key, reason)


def maybe_sleep_backup(key: str) -> bool:
    """Sleep backup after the idle kill (volume still exists).

    Returns True = done (touch registry, no more retry),
    False = retry in the next reaper sweep (upload error, with backoff).

    Runs inline in the sweep: the tar is bounded by the disk cap
    (quota or 1 GB) and only happens during sleep — the 10 s cycle
    only blocks noticeably in the (rare) 1 GB case.
    """
    from .reaper import REGISTRY  # lazy: reaper imports this module
    if not config.AICAMPUS_URL:
        return True  # Feature off — volume stays (old behavior)
    _course, _task, student = docker_ops.key_parts(key)
    if student >= 1_000_000:
        # Review workspace: state comes from the submission snapshot —
        # a backup would be pure waste, simply drop the volume.
        docker_ops.remove_volume_only(key)
        return True
    mountpoint = docker_ops.volume_mountpoint(key)
    if mountpoint is None:
        return True  # no volume: already backed up (or never created)
    if not os.path.isdir(mountpoint):
        _log_kept(key, "the agent has no access to /var/lib/docker/volumes")
        return True
    if docker_ops.keeps_volume(key) and docker_ops.saved_backup(key):
        return True  # kept volume, unchanged since the last backup
    last = _RETRY_AFTER.get(key)
    if last and time.time() - last < _RETRY_WAIT:
        return False
    try:
        spec = (REGISTRY.get(key) or {}).get("spec") or {}
        quota_mb = spec.get("disk_quota_mb")
        cap = quota_mb * 1024 * 1024 if quota_mb else config.MAX_WORKSPACE_SIZE
        usage = docker_ops.workspace_disk_usage(
            key, spec.get("readonly_paths") or [])
        data = docker_ops.volume_backup_tar(key, cap) if usage <= cap else None
        if data is None:
            _log_kept(key, f"larger than the limit of {cap // (1024 * 1024)} MB")
            return True  # student must clean up, as on submit
        if _upload(key, data):
            docker_ops.release_volume(key, hashlib.sha256(data).hexdigest())
            _RETRY_AFTER.pop(key, None)
            _KEPT.pop(key, None)
            REGISTRY.set_sleep(key, {"at": time.time(), "size": len(data)})
            logger.info(
                "sleep-backup %s: saved on the server (%.1f KB)",
                key, len(data) / 1024)
            return True
        _RETRY_AFTER[key] = time.time()
        return False
    except Exception as e:
        logger.warning("sleep-backup %s failed, files stay on the engine, "
                       "next attempt in 5 min: %s", key, e)
        _RETRY_AFTER[key] = time.time()
        return False


def _upload(key: str, data: bytes) -> bool:
    """Send tar.gz to AICampus (2 attempts).

    urllib (stdlib) instead of httpx — the agent deliberately keeps its
    dependencies small (see requirements.txt)."""
    _course, task, student = docker_ops.key_parts(key)
    url = config.AICAMPUS_URL.rstrip("/") + "/api/agent/workspace-backup"
    token = auth.make_token(config.AGENT_KEY, f"ws-backup:{key}",
                             task_id=task, student_id=student)
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"X-Agent-Token": token,
                 "Content-Type": "application/gzip"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                if 200 <= resp.status < 300:
                    return True
                body = resp.read(200).decode("utf-8", "replace")
                logger.warning("sleep-backup %s: HTTP %s: %s",
                               key, resp.status, body)
        except urllib.error.HTTPError as e:
            body = e.read(200).decode("utf-8", "replace")
            logger.warning("sleep-backup %s: HTTP %s: %s",
                           key, e.code, body)
        except Exception as e:
            logger.warning("sleep-backup %s: %s", key, e)
        time.sleep(5 * attempt)
    return False
