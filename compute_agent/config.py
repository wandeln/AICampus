"""
Configuration of the compute agent (via environment variables, see .env / systemd unit).

The agent talks to the docker CLI, manages the workspace containers
and sits between AICampus (via SSH tunnel or 127.0.0.1) and the
Docker daemon of this host.
"""

import os
import pathlib


def _bool(val: str, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# ── Auth ──────────────────────────────────────────────────────────
# Shared HMAC secret with AICampus (COMPUTE_AGENT_KEY). Empty = auth
# disabled (local development only!).
AGENT_KEY: str = os.getenv("AGENT_KEY", "")

# ── Network ────────────────────────────────────────────────
# Native (systemd): binds only to 127.0.0.1 — the SSH tunnel is the
# only access path. Containerized (Compose) the agent runs on
# 0.0.0.0 INSIDE THE CONTAINER; security is kept via the Docker network
# access (no port to the host network unless deliberately published).
HOST: str = os.getenv("AGENT_HOST", "127.0.0.1")
# AICampus callback URL for sleep backups (see backup.py): on idle kill
# the workspace volume is uploaded here and then deleted.
# Empty = sleep backup inactive (old behavior: volume stays on the
# engine). The agent uses its own AGENT_KEY as HMAC for this.
AICAMPUS_URL: str = os.getenv("AICAMPUS_URL", "").strip()
PORT: int = int(os.getenv("AGENT_PORT", "8700"))
# Single public port: the raw preview front (preview.py) listens on
# HOST:PORT, answers preview requests itself and passes everything else
# byte-for-byte to the API (uvicorn) on 127.0.0.1:API_INTERNAL_PORT. So remote
# engines need only ONE port/tunnel for API + preview.
API_INTERNAL_PORT: int = int(os.getenv("AGENT_API_INTERNAL_PORT", "8699"))
# Legacy second preview port (Compose network only) — kept for AICampus
# versions that still connect to it.
PREVIEW_PORT: int = int(os.getenv("PREVIEW_PORT", "8701"))

# ── Directories on this host ──────────────────────────────────────
# /assets: shared public files/datasets per task (read-only mount)
ASSET_ROOT: str = os.getenv("ASSET_ROOT", "/opt/aicampus/assets")
# If the agent runs in a container (Compose setup), ASSET_ROOT is a
# container path that does not exist on the HOST — but the Docker daemon
# runs on the host and needs host paths for bind mounts.
# ASSET_ROOT_HOST names the same storage location as a host path.
# Empty (default) = native: ASSET_ROOT is already the host path.
ASSET_ROOT_HOST: str = os.getenv("ASSET_ROOT_HOST", "").strip()

# ── Preview relay ──────────────────────────────────────────────
# Statically compiled Go binary (built in the image via multi-stage; native:
# scripts/build_relay.sh). On the first preview request it is copied via docker cp
# into the workspace container (/tmp/relay) and started via docker exec;
# it dials 127.0.0.1:<port> there.
RELAY_PATH: str = os.getenv(
    "RELAY_PATH",
    str(pathlib.Path(__file__).resolve().parent / "relay" / "relay"),
)

# ── Container defaults ────────────────────────────────────────────
# Idle timeout: remove container after inactivity (volume stays).
IDLE_TIMEOUT: int = int(os.getenv("IDLE_TIMEOUT", "1200"))  # 20 min
# AI workspaces: days without use until the volume (already backed up) is removed.
KEEP_VOLUME_DAYS: int = int(os.getenv("KEEP_VOLUME_DAYS", "7"))
# Reaper sweep interval in s (disk quota + RAM cache + idle stop).
REAPER_INTERVAL: float = float(os.getenv("REAPER_INTERVAL", "10"))
# Max. parallel GPU jobs on this node (FIFO queue via semaphore).
GPU_MAX_JOBS: int = int(os.getenv("GPU_MAX_JOBS", "8"))
# Timeout for the init build (.init.sh in the build container) — downloads
# of large datasets can take a while; on overrun the build is
# aborted and init-generated data is cleaned up.
INIT_TIMEOUT: int = int(os.getenv("AGENT_INIT_TIMEOUT", "1800"))  # 30 min
# Use GPU only if nvidia-smi succeeds (auto) or forced (true).
GPU_ENABLED: str = os.getenv("GPU_ENABLED", "auto").strip().lower()
# Pull missing public images at startup (curated
# aicampus/* images are NOT pulled — they are built, see README).
AUTOPULL: bool = _bool(os.getenv("AGENT_AUTOPULL", "false"))

# ── Image list ────────────────────────────────────────────────────
# Repos that are hidden in the engine's image list and cannot be
# deleted via API (core images of the AICampus set: the running
# app/agent image should not be removed by accident).
HIDDEN_IMAGE_REPOS: frozenset[str] = frozenset(
    r.strip() for r in os.getenv(
        "HIDDEN_IMAGE_REPOS", "aicampus-app,aicampus-compute-agent"
    ).split(",") if r.strip()
)

# ── Limits (security) ──────────────────────────────────────────
MAX_FILE_SIZE: int = 50 * 1024 * 1024          # 50 MB per file
# Fallback disk quota per workspace (if the task has not set its own
# quota) + cap for snapshots (tar.gz) — merged with the task quota:
# snapshot cap = quota (clean up first when exceeded).
MAX_WORKSPACE_SIZE: int = 1024 * 1024 * 1024   # 1 GB
# Disk quota watchdog (reaper): from factor × quota the container is
# hard-stopped (volume stays) and auto-start is blocked until the
# usage falls below the threshold again (see reaper._check_disk_quota).
QUOTA_KILL_FACTOR: float = float(os.getenv("QUOTA_KILL_FACTOR", "1.5"))
# Root FS watchdog (reaper): the writable container layer (apt/pip
# installs, HOME, desktop settings) does not count against the volume
# quota — above this size the container is recreated (volume stays).
ROOTFS_LIMIT: int = int(os.getenv("AGENT_ROOTFS_LIMIT_MB", "4096")) * 1024 * 1024

# ── Network guard (netguard.py) ───────────────────────────────
# Host firewall for all container networks (aic-*): no internal targets.
NET_GUARD: bool = _bool(os.getenv("AGENT_NET_GUARD", "true"))
# Blocked destination ranges (private, tailnet/CGNAT, link-local) +
# optional extra ranges via AGENT_NET_BLOCK_EXTRA (comma list, e.g. a
# university network that trusts the engine IP).
NET_BLOCK_CIDRS: list[str] = [
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "169.254.0.0/16",
] + [c.strip() for c in os.getenv("AGENT_NET_BLOCK_EXTRA", "").split(",")
     if c.strip()]
MAX_ASSET_FILE: int = 5 * 1024 * 1024 * 1024   # 5 GB per asset file (datasets)
MAX_TIMEOUT: int = 7200                         # 2 h hard upper limit
DEFAULT_TIMEOUT: int = 900                      # 15 min
LOG_TAIL_LINES: int = 50                        # Log tail per run
