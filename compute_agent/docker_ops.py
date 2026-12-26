"""
Docker operations of the compute agent (via docker CLI, subprocess).

All functions are synchronous; FastAPI runs them in the thread pool
(sync-def endpoints). Container model:
- Container `aicampus-{key}`, key = ws-{course}-{task}-{student}
- Volume `aicampus-{key}` → /workspace (the only PERSISTENT place)
- Writable root FS (ephemeral container layer, size watched by the reaper),
  /tmp as tmpfs; for each 🔒 path (spec.readonly_paths) a ro bind mount
  from the shared asset directory to /workspace
- The image's own ENTRYPOINT runs (e.g. s6 /init of desktop images),
  CMD = sleep infinity
- Networks: bridge interfaces named `aic-*` → host firewall (netguard.py)
  blocks internal targets for all of them
- Container is ephemeral (reaper), state lives in the volume
"""

import base64
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import config

_KEY_RE = re.compile(r"^ws-(\d+)-(\d+)-(\d+)$")  # ws-{course}-{task}-{student}


class DockerError(Exception):
    """Error with HTTP status (409 = state, 500 = daemon error, …)."""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.status = status


def key_parts(key: str) -> tuple[int, int, int]:
    """key → (course_id, task_id, student_id)."""
    m = _KEY_RE.match(key)
    if not m:
        raise DockerError(f"Ungültiger Workspace-Key: {key!r}", 400)
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def container_name(key: str) -> str:
    return f"aicampus-{key}"


def volume_name(key: str) -> str:
    return f"aicampus-{key}"


def ws_network_name(key: str) -> str:
    return f"aicampus-net-{key}"


# Bridge interface prefix of ALL AICampus container networks — the host
# firewall (netguard.py) matches `-i aic+` (max. 15 chars per interface).
BRIDGE_PREFIX = "aic-"
INIT_NETWORK = "aicampus-net-init"


def _bridge_name(network: str) -> str:
    return BRIDGE_PREFIX + hashlib.sha1(network.encode()).hexdigest()[:11]


def ensure_network(network: str) -> None:
    """Isolated bridge network with an `aic-*` interface (idempotent).

    Outbound to the internet works (NAT), internal targets are blocked by
    the host firewall (netguard.py); the container is invisible to other
    containers — and vice versa (no mutual port access between students).
    Old networks without the `aic-*` interface (before the firewall) are
    replaced (only possible without attached containers — callers remove
    the container first).
    """
    bridge = _bridge_name(network)
    proc = _docker("network", "inspect", "-f",
                   '{{index .Options "com.docker.network.bridge.name"}}',
                   network, check=False, timeout=30)
    if proc.returncode == 0:
        if proc.stdout.decode().strip() == bridge:
            return
        _docker("network", "rm", network, check=False, timeout=30)
    proc = _docker("network", "create",
                   "-o", f"com.docker.network.bridge.name={bridge}",
                   network, check=False, timeout=30)
    if proc.returncode != 0 and "already exists" not in proc.stderr.decode():
        raise DockerError("Workspace-Netzwerk konnte nicht angelegt werden", 500)


def ensure_ws_network(key: str) -> None:
    """Network of an internet=true workspace (see ensure_network)."""
    ensure_network(ws_network_name(key))


def remove_ws_network(key: str) -> None:
    """Best effort: only works if no container is attached to it anymore."""
    _docker("network", "rm", ws_network_name(key), check=False, timeout=30)


def asset_dir(course: int, task: int) -> Path:
    return Path(config.ASSET_ROOT) / str(course) / str(task)


def _daemon_path(p: str | Path) -> str:
    """Bind mount source for the Docker daemon (runs on the HOST).

    If the agent itself runs in a container, ASSET_ROOT is a container
    path the daemon can't see (it would create an empty directory
    → empty mounts). ASSET_ROOT_HOST translates to the host path.
    """
    s = str(p)
    if config.ASSET_ROOT_HOST:
        root = config.ASSET_ROOT
        if s == root or s.startswith(root + os.sep):
            return config.ASSET_ROOT_HOST.rstrip(os.sep) + s[len(root):]
    return s


# ── Base CLI ─────────────────────────────────────────────────────

def _docker(*args, input_bytes: bytes | None = None, timeout: int = 60,
            check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            ["docker", *args], input=input_bytes,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise DockerError(f"docker {' '.join(args[:2])} timeout", 504)
    if check and proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip()
        raise DockerError(f"docker {args[0]} fehlgeschlagen: {err[:500]}", 500)
    return proc


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        _docker("info", check=False, timeout=10)
        return True
    except Exception:
        return False


_GPU_CACHE: bool | None = None


def gpu_available() -> bool:
    """GPU + nvidia-container-toolkit on this host? Result is cached.

    1) host nvidia-smi (if the agent runs systemd-native),
    2) fallback: small test container (if the agent itself runs
       containerized and doesn't see /usr/bin/nvidia-smi).
    """
    global _GPU_CACHE
    if config.GPU_ENABLED == "false":
        return False
    if _GPU_CACHE is not None:
        return _GPU_CACHE
    try:
        proc = subprocess.run(["nvidia-smi", "-L"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=15)
        _GPU_CACHE = proc.returncode == 0
        return _GPU_CACHE
    except FileNotFoundError:
        pass
    except Exception:
        _GPU_CACHE = False
        return _GPU_CACHE
    # No nvidia-smi (agent itself runs containerized) → check the host's
    # nvidia Docker runtime. Deliberately NO test container:
    # it would pull a CUDA image (several GB) and block the health check
    # for minutes.
    try:
        proc = _docker("info", "--format", "{{ json .Runtimes }}",
                       check=False, timeout=15)
        runtimes = json.loads(proc.stdout.decode() or "{}")
        _GPU_CACHE = "nvidia" in runtimes
    except Exception:
        _GPU_CACHE = False
    return _GPU_CACHE


# ── Images ────────────────────────────────────────────────────────

def image_exists(image: str) -> bool:
    proc = _docker("image", "inspect", image, check=False)
    return proc.returncode == 0


def pull_image(image: str) -> None:
    _docker("pull", image, timeout=1800)


def resolve_image(image: str) -> str:
    """Check image reference (and pull if public and autopull is on).

    AICampus-supplied refs (aicampus/spec/*, curated aicampus/* images)
    are NOT pulled — AICampus installs those on the engine via image spec.
    If such an image is missing → clear 409 message.
    """
    if not image_exists(image) and config.AUTOPULL \
            and not image.startswith("aicampus/"):
        try:
            pull_image(image)
        except DockerError as e:
            raise DockerError(f"Image-Pull fehlgeschlagen: {e}", 409) from e
    if not image_exists(image):
        if image.startswith("aicampus/spec/") and spec_build_running(image):
            raise DockerError(
                f"Image {image} wird gerade gebaut — bitte in ein paar "
                "Minuten erneut versuchen", 409)
        if image.startswith("aicampus/spec/"):
            raise DockerError(
                f"Image {image} fehlt auf diesem Node — es wird beim "
                "Speichern der Aufgabe automatisch gebaut (Status in der "
                "Aufgabe ansehen)", 409)
        if image.startswith("aicampus/task/"):
            raise DockerError(
                f"Task-Image {image} fehlt auf diesem Node — die "
                "Initialisierung (.init.sh-Build) läuft noch oder ist "
                "fehlgeschlagen (Status in der Aufgabe ansehen)", 409)
        raise DockerError(f"Image {image} fehlt auf diesem Node", 409)
    return image


# ── GPU details (for health/status) ───────────────────────────

_GPU_INFO_CACHE: str | None = None


def gpu_info() -> str:
    """Best-effort GPU label, e.g. "2× NVIDIA A40" (empty = unknown).

    Only works if the agent sees nvidia-smi directly (systemd-native
    or containerized with --gpus all); otherwise it stays empty — the
    boolean `gpu` in health remains the source of truth.
    """
    global _GPU_INFO_CACHE
    if _GPU_INFO_CACHE is not None:
        return _GPU_INFO_CACHE
    try:
        proc = subprocess.run(["nvidia-smi", "-L"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=15)
        if proc.returncode == 0:
            counts: dict[str, int] = {}
            for line in proc.stdout.decode().splitlines():
                line = line.strip()
                if not line:
                    continue
                m = re.match(r"GPU \d+:\s*(.+?)\s*\(UUID:", line)
                name = m.group(1) if m else line
                counts[name] = counts.get(name, 0) + 1
            _GPU_INFO_CACHE = ", ".join(f"{n}× {k}" for k, n in counts.items())
            return _GPU_INFO_CACHE
    except Exception:
        pass
    _GPU_INFO_CACHE = ""
    return ""


_GPU_LIST_CACHE: list[int] | None = None


def gpu_list() -> list[int]:
    """Indices of the available GPUs (nvidia-smi -L) → [0, 1, …]; cached.

    Containerized agent without GPU visibility (no nvidia-smi) → [].
    The engine UI uses this to show the GPUs allowed per engine (checkboxes);
    the rule applies to ALL containers on the engine.
    """
    global _GPU_LIST_CACHE
    if config.GPU_ENABLED == "false":
        return []
    if _GPU_LIST_CACHE is not None:
        return _GPU_LIST_CACHE
    try:
        proc = subprocess.run(["nvidia-smi", "-L"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=15)
        if proc.returncode == 0:
            n = sum(1 for l in proc.stdout.decode().splitlines()
                    if l.strip().startswith("GPU"))
            _GPU_LIST_CACHE = list(range(n))
            return _GPU_LIST_CACHE
    except Exception:
        pass
    _GPU_LIST_CACHE = []
    return []


# ── Image registry (install image specs, see plan) ────────────

_BUILD_TIMEOUT = 3600  # 1 h hard limit per build (base pull included)
_BUILDS: dict[str, dict] = {}   # ref → {status, start, error, log_tail}
_BUILDS_LOCK = threading.Lock()


def list_images() -> list[dict]:
    """Local images + running builds (spec metadata from labels)."""
    proc = _docker(
        "images", "--format",
        "{{.ID}}\t{{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.CreatedSince}}",
        check=False, timeout=30)
    out = []
    for line in proc.stdout.decode().splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or not parts[1]:
            continue
        img_id, ref = parts[0], parts[1]
        if ":" in ref:
            repo, _tag = ref.rsplit(":", 1)
        else:
            repo, _tag = ref, ""
        if repo == "<none>" or repo in config.HIDDEN_IMAGE_REPOS:
            continue
        out.append({"id": img_id[:12], "ref": ref, "size": parts[2],
                    "created": parts[3], "spec_name": None, "spec_hash": None})
    # Labels: `docker images` doesn't know {{.Label}} → inspect in one go
    # (all image IDs as arguments). Besides the spec labels, the
    # task image labels (aicampus.task / aicampus.task.hash) are read too.
    ids_proc = _docker("images", "--format", "{{.ID}}", check=False, timeout=30)
    ids = ids_proc.stdout.decode().split()
    labels: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}
    if ids:
        proc = _docker(
            "image", "inspect", "--format",
            '{{.Id}}\t{{index .Config.Labels "aicampus.spec.name"}}\t'
            '{{index .Config.Labels "aicampus.spec.hash"}}\t'
            '{{index .Config.Labels "aicampus.task"}}\t'
            '{{index .Config.Labels "aicampus.task.hash"}}',
            *ids, check=False, timeout=30)
        for line in proc.stdout.decode().splitlines():
            parts = line.split("\t")
            if not parts or not parts[0]:
                continue
            full_id = parts[0].replace("sha256:", "")[:12]
            # A missing label is printed by the Go template as "<no value>"
            labels[full_id] = tuple(
                parts[i] if i < len(parts) and parts[i] != "<no value>" else None
                for i in range(1, 5))
    for img in out:
        name, img_hash, task_name, task_hash = \
            labels.get(img["id"], (None, None, None, None))
        img["spec_name"], img["spec_hash"] = name, img_hash
        img["task_name"], img["task_hash"] = task_name, task_hash
    with _BUILDS_LOCK:
        for ref, b in _BUILDS.items():
            if b["status"] == "building":
                out.append({"ref": ref, "size": None, "created": None,
                            "spec_name": None, "spec_hash": None,
                            "building": True,
                            "build_log": b.get("log_tail", "")[-2000:]})
            elif b["status"] == "failed":
                out.append({"ref": ref, "size": None, "created": None,
                            "spec_name": None, "spec_hash": None,
                            "build_failed": True,
                            "build_log": (b.get("error") or "")[-2000:]})
    return out


def _do_spec_build(ref: str, dockerfile: str,
                   spec_name: str = "", spec_hash: str = "") -> None:
    with tempfile.TemporaryDirectory(prefix="aicampus-imgbuild-") as tmp:
        ctx = Path(tmp)
        (ctx / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        # Same isolated network as init builds (netguard: internet yes,
        # internal networks/tailnet/host ports no). Works with the classic
        # builder (the agent image has no buildx; BuildKit would reject a
        # custom network → the build fails loudly instead of running open).
        args = ["docker", "build", "--network", INIT_NETWORK, "--force-rm",
                "-t", ref, "-f", str(ctx / "Dockerfile")]
        if spec_name:
            args += ["--label", f"aicampus.spec.name={spec_name}"]
        if spec_hash:
            args += ["--label", f"aicampus.spec.hash={spec_hash}"]
        args.append(str(ctx))
        try:
            ensure_network(INIT_NETWORK)
            proc = subprocess.run(
                args,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=_BUILD_TIMEOUT)
            out = proc.stdout.decode(errors="replace")
            ok = proc.returncode == 0
        except subprocess.TimeoutExpired:
            out, ok = "Build-Timeout (1 h)", False
        except Exception as e:  # noqa: BLE001
            out, ok = str(e), False
    if ok:
        # Remove build leftovers (build cache + legacy intermediate images),
        # otherwise every spec build leaves GBs on the engine.
        prune_after_spec_build()
    with _BUILDS_LOCK:
        b = _BUILDS.get(ref)
        if b is not None:
            b["status"] = "done" if ok else "failed"
            b["log_tail"] = out[-4000:]
            b["error"] = None if ok else out[-1000:]


def install_spec_image(spec_dict: dict) -> dict:
    """Install image spec on this node (idempotent).

    spec_dict: {name, dockerfile}.
    No-op spec (only FROM): base image must exist — on explicit
    admin action ALWAYS try a pull (not tied to AGENT_AUTOPULL).
    Otherwise: ONE background build with a deterministic tag.
    """
    from . import image_spec
    name = spec_dict["name"]
    dockerfile = spec_dict["dockerfile"]
    details = []
    if not image_spec.has_build_content(dockerfile):
        ref = image_spec.base_image(dockerfile)
        if not image_exists(ref):
            try:
                pull_image(ref)
            except DockerError as e:
                raise DockerError(
                    f"Basis-Image {ref} fehlt und der Pull ist fehlgeschlagen: "
                    f"{e} (ist es ein öffentliches Image?)", 409) from e
            if not image_exists(ref):
                raise DockerError(
                    f"Basis-Image {ref} fehlt auf diesem Node", 409)
        details.append({"ref": ref, "status": "ready"})
    else:
        ref = image_spec.image_tags(name, dockerfile)[0]
        h = image_spec.content_hash(dockerfile)
        if image_exists(ref):
            details.append({"ref": ref, "status": "ready"})
            return {"status": "ready", "tags": [ref], "details": details}
        with _BUILDS_LOCK:
            b = _BUILDS.get(ref)
            if b and b["status"] == "building":
                details.append({"ref": ref, "status": "building"})
            else:
                _BUILDS[ref] = {"status": "building", "start": time.time(),
                                "error": None, "log_tail": ""}
                threading.Thread(target=_do_spec_build,
                                 args=(ref, dockerfile, name, h),
                                 daemon=True).start()
                details.append({"ref": ref, "status": "building"})
    status = "ready" if all(d["status"] == "ready" for d in details) else "building"
    return {"status": status,
            "tags": [d["ref"] for d in details],
            "details": details}


def spec_build_running(ref: str) -> bool:
    with _BUILDS_LOCK:
        return (_BUILDS.get(ref) or {}).get("status") == "building"


def wait_spec_build(ref: str, timeout: float = _BUILD_TIMEOUT) -> None:
    """Block while a spec build for `ref` runs on this node."""
    end = time.time() + timeout
    while spec_build_running(ref) and time.time() < end:
        time.sleep(5)


def spec_image_status(spec_dict: dict) -> dict:
    """Installation status of an image spec on this node (for UI filter).

    Same ref resolution as install_spec_image: no-op spec → base image,
    build spec → deterministic spec tag. installed = ref present
    (otherwise a new install would be needed — a repeated install call
    would otherwise be a no-op).
    """
    from . import image_spec
    if not image_spec.has_build_content(spec_dict["dockerfile"]):
        refs = [image_spec.base_image(spec_dict["dockerfile"])]
    else:
        refs = image_spec.image_tags(spec_dict["name"], spec_dict["dockerfile"])
    with _BUILDS_LOCK:
        builds = [dict(_BUILDS.get(r) or {}) for r in refs]
    installed = all(image_exists(r) for r in refs)
    out = {
        "refs": refs,
        "installed": installed,
        "building": any(b.get("status") == "building" for b in builds),
    }
    failed = [b for b in builds if b.get("status") == "failed"]
    if failed and not installed:
        # last build log lines → the author (LLM/MCP) can fix the Dockerfile
        out["failed"] = True
        log = failed[0].get("log_tail") or failed[0].get("error") or ""
        out["error"] = re.sub(r"\x1b\[[0-9;]*m", "", log)[-1500:]
    return out


def remove_image(ref: str, force: bool = False) -> int:
    """Remove image; returns number of forcibly terminated containers.

    Blocked: core repos, running build or containers using the image.
    With force: running containers are stopped (gracefully,
    10 s) and all dependent containers removed — workspace files
    stay in their named volume.
    """
    last = ref.rsplit("/", 1)[-1]
    repo = last.rsplit(":", 1)[0] if ":" in last else last
    if repo in config.HIDDEN_IMAGE_REPOS:
        raise DockerError(
            "Core-Image des AICampus-Sets kann nicht entfernt werden", 409)
    with _BUILDS_LOCK:
        b = _BUILDS.get(ref)
        if b and b["status"] == "building":
            raise DockerError("Build läuft noch — bitte später erneut versuchen", 409)
    proc = _docker("ps", "-a", "--filter", f"ancestor={ref}",
                   "--format", "{{.ID}}\t{{.State}}", check=False, timeout=30)
    rows = []
    for line in proc.stdout.decode().splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0]:
            rows.append((parts[0], parts[1]))
    removed = 0
    if rows:
        if not force:
            raise DockerError(
                f"Image wird von {len(rows)} Container(s) genutzt — "
                "gewaltsames Löschen beendet sie", 409)
        for cid, state in rows:
            if state in ("running", "paused"):
                _docker("stop", "-t", "10", cid, check=False, timeout=30)
            _docker("rm", "-f", cid, check=False, timeout=30)
            removed += 1
    proc = _docker("rmi", ref, check=False, timeout=60)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip()
        if "No such image" in err or "not found" in err.lower():
            with _BUILDS_LOCK:
                _BUILDS.pop(ref, None)
            return removed
        raise DockerError(f"Image-Löschen fehlgeschlagen: {err[:300]}", 500)
    with _BUILDS_LOCK:
        _BUILDS.pop(ref, None)
        _BUILDS.pop(ref + "-gpu", None)
    return removed


# ── Container lifecycle ───────────────────────────────────────────

def container_state(key: str) -> str | None:
    """running / created / exited / … or None (no container)."""
    proc = _docker("inspect", "-f", "{{.State.Status}}",
                   container_name(key), check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode().strip()


def volume_exists(key: str) -> bool:
    proc = _docker("volume", "inspect", volume_name(key), check=False)
    return proc.returncode == 0


def _spec_gpus(spec: dict) -> str | list[int]:
    """GPU mode of the workspace spec: "all" | "none" | [int, …].

    Comes from the engine rule "gpus" (injected by AICampus); without
    injection: "none" (GPU capability follows from the compute engine).
    """
    gpus = spec.get("gpus")
    if gpus is None:
        return "none"
    return gpus


_NVIDIA_RUNTIME: bool | None = None


def nvidia_runtime_available() -> bool:
    """Has the daemon registered an "nvidia" runtime? (cached)

    Docker doesn't switch to the nvidia runtime automatically for
    --gpus requests (at least up to v28): the container then runs on
    runc — the /dev/nvidia* nodes are mounted, but the
    driver libraries (NVML/CUDA) are missing and the GPU is dead. With a
    registered nvidia runtime it is therefore passed explicitly via --runtime;
    without registration the flag is omitted (legacy setups
    inject via the default runtime).
    """
    global _NVIDIA_RUNTIME
    if _NVIDIA_RUNTIME is None:
        try:
            proc = _docker("info", "--format", "{{json .Runtimes}}",
                           check=False, timeout=30)
            runtimes = json.loads(proc.stdout.decode() or "{}")
            _NVIDIA_RUNTIME = "nvidia" in runtimes
        except Exception:
            _NVIDIA_RUNTIME = False
    return _NVIDIA_RUNTIME


def _gpu_args(spec: dict) -> list[str]:
    """--gpus flags from the GPU mode (see _spec_gpus).

    "all": GPU capability present → --gpus all, otherwise silently CPU.
    [int, …]: explicit devices — WITHOUT GPU capability = clear error
    (config error of the engine rule, no silent fallback).
    "none"/empty: no flag.
    With a registered nvidia runtime additionally --runtime nvidia
    (see nvidia_runtime_available).
    """
    gpus = _spec_gpus(spec)
    if not gpus or gpus == "none":
        return []
    runtime = ["--runtime", "nvidia"] if nvidia_runtime_available() else []
    if gpus == "all":
        return (runtime + ["--gpus", "all"]) if gpu_available() else []
    if isinstance(gpus, list) and gpus:
        if not gpu_available():
            raise DockerError(
                "GPU-Devices angefordert, aber dieser Node hat keine GPU-"
                f"Fähigkeit (gefordert: {', '.join(map(str, gpus))}) — "
                "Engine-GPU-Konfiguration prüfen", 409)
        return runtime + ["--gpus", f'"device={",".join(str(g) for g in gpus)}"']
    return []


# /tmp tmpfs: the preview relay (/tmp/relay) must be executable there.
# IMPORTANT: set `exec` explicitly — the Docker daemon adds `noexec`
# (and `nodev`) to tmpfs by default, and without an explicit `exec`
# the daemon default wins. Security level stays the same: the
# student has exec rights on /workspace anyway.
_TMPFS_SPEC = "/tmp:rw,nosuid,exec,size=256m,mode=1777"


def _build_create_args(key: str, spec: dict, image: str,
                       override_entrypoint: bool = False) -> list[str]:
    course, _task, _student = key_parts(key)
    args = [
        "create",
        "--name", container_name(key),
        "--label", f"aicampus.ws={key}",
        "--label", f"aicampus.course={course}",
        "--label", f"aicampus.mounts={_mounts_hash(spec, course, _task)}",
        # No --read-only: images with their own init (e.g. s6 in
        # linuxserver/webtop) need a writable root FS. Students are root
        # in the container anyway; the root FS is the ephemeral container
        # layer (gone on recreate, size watched by the reaper, grading
        # runs in a fresh one-shot container). Persistent = /workspace.
        "--tmpfs", _TMPFS_SPEC,
        # 64 MB default is too small for desktops/browsers (Chromium,
        # Selkies); /dev/shm only counts against the memory limit when used.
        "--shm-size", "1g",
        "-v", f"{volume_name(key)}:/workspace",
        # 1024 (was 256→512): ML kernels are thread-hungry — a
        # torch training without OMP_NUM_THREADS sizes OpenBLAS/OMP/CPU pools
        # to the host core count (a single kernel: 200–300 threads), plus
        # TB (~53) + Jupyter + preview relays. 512 was too tight with a kernel + 2
        # preview apps → EAGAIN ("can't start new thread", relays
        # died, file tree emptied). 1024 gives headroom; fork bomb protection
        # remains: CPU limit + memory limit bound the damage, the bomb
        # pins the container at 1024 (≈1024 threads ≈ CPU spin, no
        # host kernel pressure).
        "--pids-limit", "1024",
        # Isolated network per container (outbound via NAT, NO
        # container visibility) — not the shared default bridge.
        "--network", (ws_network_name(key) if spec["internet"] else "none"),
        "-w", spec["working_dir"],
        "-e", "PYTHONDONTWRITEBYTECODE=1",
    ]
    limits = spec.get("limits") or {}
    if limits.get("cpu"):
        args += ["--cpus", str(limits["cpu"])]
    if limits.get("memory"):
        mem = str(limits["memory"])
        args += ["--memory", mem, "--memory-swap", mem]
    args += _gpu_args(spec)
    # Shared read-only areas (access class 🔒): per top-level path
    # a ro bind mount from the asset directory (file OR folder).
    # Bind mounts are live — tutor changes are immediately visible in running
    # containers. Missing sources (no sync yet)
    # are skipped; the mount hash (label) forces the containers to be
    # recreated when they appear (ensure_container).
    a_dir = asset_dir(course, _task)
    for rp in spec.get("readonly_paths") or []:
        src = a_dir / rp
        if src.exists():
            args += ["-v", f"{_daemon_path(src.resolve())}:/workspace/{rp}:ro"]
    # The image's own ENTRYPOINT stays (s6 /init of desktop images starts
    # its services and then runs the CMD; wrapper scripts `exec "$@"`),
    # only the CMD is replaced. override_entrypoint=True = fallback for
    # images whose ENTRYPOINT is a program (would exit immediately).
    if override_entrypoint:
        args += ["--entrypoint", "/bin/sh", image, "-c", "sleep infinity"]
    else:
        args += [image, "sleep", "infinity"]
    return args


_ENTRYPOINT_CACHE: dict[str, bool] = {}


# Plain shell entrypoints (e.g. task images committed by older init builds:
# ENTRYPOINT ["/bin/sh"]) are not an init — they get the old override.
_SHELL_ENTRYPOINTS = {"", "null", "[]", '["/bin/sh"]', '["sh"]', '["/bin/bash"]',
                      '["bash"]', '["/bin/sh","-c"]', '["/bin/bash","-c"]'}


def image_has_entrypoint(image: str) -> bool:
    """True if the image defines its own (non-shell) ENTRYPOINT (cached)."""
    if image not in _ENTRYPOINT_CACHE:
        proc = _docker("image", "inspect", "-f", "{{json .Config.Entrypoint}}",
                       image, check=False, timeout=30)
        out = proc.stdout.decode().strip()
        _ENTRYPOINT_CACHE[image] = (proc.returncode == 0
                                    and out not in _SHELL_ENTRYPOINTS)
    return _ENTRYPOINT_CACHE[image]


def _image_entry_changes(image: str) -> list[str]:
    """`docker commit --change` args that restore the ENTRYPOINT of
    `image` (build containers run with --entrypoint /bin/sh, which would
    otherwise end up in the committed task image)."""
    proc = _docker("image", "inspect", "-f", "{{json .Config.Entrypoint}}",
                   image, check=False, timeout=30)
    ep = proc.stdout.decode().strip() if proc.returncode == 0 else ""
    if ep in ("", "null"):
        ep = "[]"
    return ["--change", f"ENTRYPOINT {ep}"]


def _mounts_hash(spec: dict, course: int, task: int) -> str:
    """Fingerprint of the ro mount layout (path + source status).

    Ends up as label `aicampus.mounts`; if the layout changes (new 🔒
    path, source appears/disappears, 🔒 FILE is edited), the
    container is recreated (volume stays). File sources need
    size+mtime in the hash: a ro file bind mount sticks to the old inode
    when the source is replaced — without a fingerprint a running
    container would see the old file version forever. Folder sources are live
    (inode stable), so presence is enough."""
    a_dir = asset_dir(course, task)
    # `pvb:4` = PIDs limit 512→1024 (see _build_create_args) — a static
    # marker forces a one-time recreate of all existing containers
    # (which carry the old limit) on agent update. IMPORTANT: marker
    # and create args always deploy together, otherwise the hash never matches
    # and the container is recreated on every access.
    # `rw:5` = writable root FS + own ENTRYPOINT + shm + aic-* network
    # (firewall) — forces a one-time recreate of all old containers.
    parts = [f"tmpfs:{_TMPFS_SPEC}", "pvb:4", "rw:5"]
    for rp in sorted(spec.get("readonly_paths") or []):
        src = a_dir / rp
        if src.is_dir():
            parts.append(f"{rp}:d")
        elif src.is_file():
            try:
                st = src.stat()
                parts.append(f"{rp}:f:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                parts.append(f"{rp}:f")
        else:
            parts.append(f"{rp}:n")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _container_label(key: str, label: str) -> str | None:
    proc = _docker("inspect", "-f", "{{index .Config.Labels \"%s\"}}" % label,
                   container_name(key), check=False)
    if proc.returncode != 0:
        return None
    val = proc.stdout.decode().strip()
    return None if val in ("", "<no value>") else val


def _desired_image(key: str, spec: dict) -> str:
    """Runnable image of the task: task commit image > base image
    (if the init build didn't change the image — marker in the
    asset dir, replaces the former alias tag) > spec image.

    Fallback: task_image set, but nothing resolvable AND the init
    scripts are gone → spec image, so the container
    still starts. With init scripts present, a missing
    image remains a hard error (409).
    """
    task_image = spec.get("task_image")
    if task_image:
        course, task, _ = key_parts(key)
        if ":" in task_image:
            resolved = resolve_task_image(
                course, task, task_image.rsplit(":", 1)[-1])
            if resolved:
                return resolved
        if task_has_init(course, task):
            return task_image  # build pending → hard error (409)
    return spec["image"]


def _container_image(key: str) -> str | None:
    """Image reference the container was created with (None = no container)."""
    proc = _docker("inspect", "-f", "{{.Config.Image}}",
                   container_name(key), check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode().strip()


# Kept volumes (AI workspaces ws-0-0-*): after the sleep backup the volume stays
# on the engine, so the next start need not unpack anything. A marker next to the
# volume data holds the sha256 of the backup = "volume unchanged since then".
# Every container start removes it. The lock keeps starting and removing apart.
_volume_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


def keeps_volume(key: str) -> bool:
    return key_parts(key)[:2] == (0, 0)


def _saved_marker(key: str) -> Path | None:
    mp = volume_mountpoint(key)
    return Path(mp).parent / "aicampus-saved" if mp else None


def saved_backup(key: str) -> str | None:
    """sha256 of the backup that equals the volume (None = none or changed since)."""
    marker = _saved_marker(key)
    try:
        return marker.read_text() if marker else None
    except OSError:
        return None


def release_volume(key: str, sha256: str) -> None:
    """After the backup: mark (kept volumes) or remove the volume — unless the
    container was started again in the meantime."""
    with _volume_locks[key]:
        if container_state(key) is not None:
            return
        if keeps_volume(key):
            marker = _saved_marker(key)
            if marker:
                marker.write_text(sha256)
        else:
            remove_volume_only(key)


def drop_outdated_volume(key: str, backup: str) -> None:
    """Before a start: remove a kept volume that is not the state of the server's
    backup (used on another engine or reset since) → fresh volume + restore."""
    with _volume_locks[key]:
        if container_state(key) is None and saved_backup(key) not in (None, backup):
            remove_volume_only(key)


def prune_kept_volumes() -> None:
    """Remove kept volumes after KEEP_VOLUME_DAYS without use (only backed up ones)."""
    out = _docker("volume", "ls", "-q", "--filter", "name=aicampus-ws-0-0-",
                  check=False).stdout.decode()
    for name in out.split():
        key = name.removeprefix("aicampus-")
        if not _KEY_RE.match(key) or not keeps_volume(key):
            continue
        with _volume_locks[key]:
            marker = _saved_marker(key)
            if (marker and marker.is_file() and container_state(key) is None
                    and time.time() - marker.stat().st_mtime > config.KEEP_VOLUME_DAYS * 86400):
                remove_volume_only(key)


def create_container(key: str, spec: dict) -> str:
    """Create container (and start). Returns the resolved image."""
    _gpu_args(spec)  # list[int] without GPU capability → clear 409
    if spec["internet"]:
        ensure_ws_network(key)
    image = resolve_image(_desired_image(key, spec))
    native = image_has_entrypoint(image)
    _docker(*_build_create_args(key, spec, image, override_entrypoint=not native),
            timeout=120)
    _docker("start", container_name(key), timeout=60)
    if native and not _stays_running(key):
        # ENTRYPOINT is a program, not an init/wrapper → container exited
        # right away. Fallback: old deterministic entry point.
        _docker("rm", "-f", container_name(key), timeout=60, check=False)
        _docker(*_build_create_args(key, spec, image, override_entrypoint=True),
                timeout=120)
        _docker("start", container_name(key), timeout=60)
    elif native:
        _link_workspace_home(key)
    return image


def _link_workspace_home(key: str) -> None:
    """Desktop images (own ENTRYPOINT, e.g. webtop: HOME=/config) start
    file manager/terminal/IDE in HOME — make /workspace (the only
    persistent place) visible there: link on the desktop + in HOME.
    Best effort (root FS is writable; recreated with the container)."""
    _docker("exec", container_name(key), "sh", "-c",
            'mkdir -p "$HOME/Desktop" && ln -sfn /workspace "$HOME/Desktop/workspace" '
            '&& ln -sfn /workspace "$HOME/workspace"',
            timeout=30, check=False)


def _stays_running(key: str, wait: float = 3.0) -> bool:
    """Container still running `wait` seconds after the start?"""
    deadline = time.time() + wait
    while time.time() < deadline:
        if container_state(key) != "running":
            return False
        time.sleep(0.5)
    return container_state(key) == "running"


def ensure_container(key: str, spec: dict) -> dict:
    """Ensure container: running → ok; stopped → start; missing → create.

    Idempotent. Starter files are written ONLY if the volume
    is still fresh (student's first start). If the container runs with
    a different image than desired (e.g. task image change after
    .init.sh change) OR with a different ro mount layout (label
    aicampus.mounts), the container is recreated — the volume
    (student files) is kept.
    """
    course, task, _ = key_parts(key)
    desired = _desired_image(key, spec)
    state = container_state(key)
    if state is not None and (
            _container_image(key) not in (None, desired)
            or _container_label(key, "aicampus.mounts") != _mounts_hash(spec, course, task)):
        # image/mount mismatch → remove container (volume stays), recreate
        clean_phantom_mounts(key)  # clean up mount point leftovers BEFORE rm
        _docker("rm", "-f", container_name(key), timeout=60, check=False)
        state = None
    if state == "running":
        return {"state": "running", "fresh": False}
    if state in ("created", "exited", "paused"):
        if state != "created":
            _docker("start", container_name(key), timeout=60)
        return {"state": "running", "fresh": False}
    # recreate (volume stays)
    with _volume_locks[key]:
        had_volume = volume_exists(key)
        marker = _saved_marker(key) if keeps_volume(key) else None
        if marker:
            marker.unlink(missing_ok=True)
        image = create_container(key, spec)
    return {"state": "running", "fresh": not had_volume, "image": image}


def remove_workspace(key: str) -> None:
    """Remove container (volume stays!); with force for running jobs."""
    c = container_name(key)
    if container_state(key) is not None:
        _docker("rm", "-f", c, timeout=60, check=False)
    _docker("volume", "rm", volume_name(key), check=False)
    remove_ws_network(key)
    _PORT_CONFIRMED.pop(key, None)  # fresh container = fresh confirmation


def remove_volume_only(key: str) -> None:
    """Remove only the /workspace volume (sleep backup lives on the
    server; engine disk is freed). Container/network are already gone then."""
    _docker("volume", "rm", volume_name(key), check=False)


def stop_container_only(key: str) -> None:
    """Remove only the container (idle kill by the reaper), volume stays."""
    if container_state(key) is not None:
        clean_phantom_mounts(key)  # clean up mount point leftovers BEFORE rm
        _docker("rm", "-f", container_name(key), timeout=60, check=False)
        remove_ws_network(key)
    _PORT_CONFIRMED.pop(key, None)  # fresh container = fresh confirmation


def stop_container_soft(key: str) -> None:
    """Stop container WITHOUT removing it (manual stop + quota kill).

    The (exited) container stays, so that file/port operations
    can revive it via docker start (see _ensure_running) —
    prerequisite for a student to be able to clean up at all after a
    quota kill. The idle reaper removes it after IDLE_TIMEOUT.
    Volume is kept (in both cases)."""
    if container_state(key) in ("running", "created"):
        _docker("stop", container_name(key), timeout=60)
    _PORT_CONFIRMED.pop(key, None)  # processes dead = confirmation outdated


def list_workspaces() -> list[dict]:
    proc = _docker("ps", "-a", "--filter", "label=aicampus.ws",
                   "--format", "{{.Labels}}\t{{.State}}", check=False)
    out = []
    for line in proc.stdout.decode().splitlines():
        if "\t" not in line:
            continue
        labels, state = line.split("\t", 1)
        key = None
        for part in labels.split(","):
            if part.startswith("aicampus.ws="):
                key = part.split("=", 1)[1]
                break
        if key:
            # {{.State}} = clean status (running/exited/created) —
            # {{.Status}} would be human text ("Up 5 min") without a
            # machine-readable state field.
            out.append({"key": key, "state": state.strip() or "?"})
    return out


# ── File operations (via docker exec in the container) ──────────────

def safe_workspace_path(path: str) -> str:
    """Sanitize path: relative, no .., result under /workspace."""
    p = path.replace("\\", "/").lstrip("/")
    if not p or p.startswith("..") or any(x.startswith("..") for x in p.split("/")):
        raise DockerError("Ungültiger Dateipfad", 400)
    full = os.path.normpath("/workspace/" + p)
    if not full.startswith("/workspace/"):
        raise DockerError("Ungültiger Dateipfad", 400)
    return full


def safe_asset_path(path: str) -> str:
    p = path.replace("\\", "/").lstrip("/")
    if not p or any(x in ("", "..") for x in p.split("/")):
        raise DockerError("Ungültiger Asset-Pfad", 400)
    return os.path.normpath(p)


def _is_readonly_workspace_path(rel: str, spec: dict | None) -> bool:
    """Read-only paths in the workspace (access class 🔒): the path itself
    or something below it (ro bind mounts from the asset dir)."""
    for rp in (spec or {}).get("readonly_paths") or []:
        if rel == rp or rel.startswith(rp + "/"):
            return True
    return False


def _ensure_running(key: str) -> None:
    state = container_state(key)
    if state == "running":
        return
    if state is None:
        raise DockerError("Workspace existiert nicht — erst POST /workspaces", 409)
    # Stopped workspace (hold "user" = manual, "quota" = watchdog):
    # do NOT start on demand — the stop stays in place, start only happens
    # via ▶ Start. (Quota: start first, THEN clean up via the file tree.)
    from . import reaper  # lazy: reaper imports docker_ops (cycle)
    hold = (reaper.REGISTRY.get(key) or {}).get("hold") or {}
    if hold.get("reason") == "user":
        raise DockerError("Arbeitsumgebung ist gestoppt — bitte erst starten (▶ Starten).", 409)
    if hold.get("reason") == "quota":
        raise DockerError(
            "Arbeitsumgebung ist gestoppt: Disk-Limit um mehr als 50% "
            "überschritten (neueste Dateien wurden automatisch gelöscht) "
            "— bitte ▶ Starten.", 409)
    _docker("start", container_name(key), timeout=60)


# ── Preview relay ───────────────────────────────────────────────

_RELAY_LOCAL_SHA: str | None = None  # SHA of the local binary (lazy, 1×)


def _relay_local_sha() -> str:
    """SHA-256 of the local relay binary (lazy — read 2 MB only once)."""
    global _RELAY_LOCAL_SHA
    if _RELAY_LOCAL_SHA is None:
        rel = Path(config.RELAY_PATH)
        if not rel.exists():
            raise DockerError(
                "Relay-Binary fehlt im Agent — compute-agent neu bauen "
                "bzw. scripts/build_relay.sh ausführen", 500)
        _RELAY_LOCAL_SHA = hashlib.sha256(rel.read_bytes()).hexdigest()
    return _RELAY_LOCAL_SHA


def ensure_relay(key: str) -> None:
    """Ensure relay binary in the container (/tmp/relay, on demand).

    ALWAYS in-container check (SHA-256 marker /tmp/.relay_sha), deliberately
    NO in-memory cache: /tmp (tmpfs) can be wiped at any time
    (container recreate, manual cleanup in the terminal) — a
    stale cache would then block ALL previews with 502
    until the agent restarts (observed empirically). The check is
    a small `docker exec` (test -x + cat) — negligible
    compared to the relay spawn itself.

    NO docker cp: the container has a read-only rootfs, and the daemon
    rejects cp targets outside the volumes (here: tmpfs /tmp)
    ("container rootfs is marked read-only") — the binary is
    streamed via exec stdin instead (sh redirect writes into the
    writable tmpfs).

    After an agent image update (changed relay binary) the
    SHA differs → the binary is replaced automatically in RUNNING
    containers.
    """
    _ensure_running(key)
    want = _relay_local_sha()
    code, out, _err, _ = _run_capped(
        ["docker", "exec", container_name(key), "sh", "-c",
         "test -x /tmp/relay && cat /tmp/.relay_sha 2>/dev/null"],
        timeout=30, cap=1024)
    have = out.decode("latin-1").strip()
    if code != 0 or have != want:
        # temp+rename (atomic mv): /tmp/relay can NOT be
        # overwritten while a relay process with the old binary
        # is still running (ETXTBSY "Text file busy") — with active
        # preview traffic the update would otherwise be a hard 500. With
        # mv the old process keeps its old inode (finishes
        # cleanly), new execs automatically get the new binary.
        rel = Path(config.RELAY_PATH)
        _docker("exec", "-i", container_name(key), "sh", "-c",
                f"cat > /tmp/relay.new && chmod +x /tmp/relay.new "
                f"&& mv -f /tmp/relay.new /tmp/relay "
                f"&& echo {want} > /tmp/.relay_sha",
                input_bytes=rel.read_bytes(),
                timeout=120)


def _run_capped(cmd: list[str], timeout: int, cap: int,
                input_bytes: bytes | None = None,
                on_progress: Callable[[bytes], None] | None = None) -> tuple[int, bytes, bytes, bool]:
    """subprocess with timeout + output cap.

    Returns (exit_code, stdout, stderr, timed_out). On cap overflow
    the rest is discarded (pipe keeps being read, process doesn't block).

    on_progress: optional callback per chunk read — gets the
    tail (last ~8 KB) of the combined stdout+stderr output, for
    live logs (e.g. init build). The caller may throttle.
    """
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    if input_bytes is not None:
        try:
            proc.stdin.write(input_bytes)
        except BrokenPipeError:
            pass
        proc.stdin.close()

    out, err = bytearray(), bytearray()
    overflow = {"out": False, "err": False}
    live = bytearray() if on_progress is not None else None

    def drain(pipe, buf: bytearray, flag: str) -> None:
        # os.read (not pipe.read!): BufferedReader.read(n) on a
        # pipe blocks until n bytes or EOD accumulate — that would fire
        # the live log (on_progress) only at process end.
        # os.read returns immediately as soon as data is there.
        try:
            while True:
                chunk = os.read(pipe.fileno(), 65536)
                if not chunk:
                    break
                if len(buf) < cap:
                    buf.extend(chunk[: cap - len(buf)])
                else:
                    overflow[flag] = True
                if live is not None:
                    live.extend(chunk)
                    if len(live) > 16384:
                        del live[: len(live) - 8192]
                    try:
                        on_progress(bytes(live))
                    except Exception:
                        pass
        except Exception:
            pass

    t1 = threading.Thread(target=drain, args=(proc.stdout, out, "out"), daemon=True)
    t2 = threading.Thread(target=drain, args=(proc.stderr, err, "err"), daemon=True)
    t1.start()
    t2.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, 9)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.wait(timeout=10)
    t1.join(timeout=5)
    t2.join(timeout=5)

    if overflow["out"]:
        out += b"\n... (weitere Ausgabe nicht aufgezeichnet)\n"
    if overflow["err"]:
        err += b"\n... (weitere Ausgabe nicht aufgezeichnet)\n"
    return proc.returncode, bytes(out), bytes(err), timed_out


def exec_sync(key: str, command: str, working_dir: str = "/workspace",
              timeout: int = 60, cap: int = 2_000_000) -> dict:
    """Synchronous run (short commands)."""
    _ensure_running(key)
    code, out_b, err_b, timed_out = _run_capped(
        ["docker", "exec", "-i", "-w", working_dir, container_name(key),
         "sh", "-c", command],
        timeout=timeout, cap=cap,
    )
    return {
        "exit_code": None if timed_out else code,
        "stdout": out_b.decode(errors="replace")[-1_000_000:],
        "stderr": err_b.decode(errors="replace")[-1_000_000:],
        "timed_out": timed_out,
    }


# ── Port detection / kill (preview) ──────────────────────────────

# One-time scan in the container: first the LISTEN sockets from
# /proc/net/tcp{,6} (inode + port hex + bind address hex), then the
# fd walk (PID → inode). No procps/ss needed (missing in slim images);
# mawk has no strtonum → port hex goes to Python.
#
# The bind address is included because the preview relay ALWAYS
# dials 127.0.0.1 (see relay/relay.go): only listeners reachable from
# there make sense in the UI — i.e. 0.0.0.0 / 127.0.0.1 /
# :: (dual stack) or v4-mapped ::ffff: forms thereof. Listeners bound
# exclusively to ::1 or to the NIC IP (eth0)
# would be visible in the list but NOT answerable via preview —
# likewise the Docker built-in DNS (127.0.0.11, from which the daemon injects
# listeners into the container netns for user-defined networks).
# Filtering happens in _port_scan via an address whitelist (little-endian
# hex, see _loopback_reachable).
_PORT_SCAN_SCRIPT = (
    'echo "L"; '
    'awk \'FNR>1 && $4=="0A" {split($2,a,":"); '
    'print $10" "a[2]" "a[1]}\' '
    '/proc/net/tcp /proc/net/tcp6 2>/dev/null; '
    'echo "P"; '
    'for f in /proc/[0-9]*/fd/*; do '
    'l=$(readlink "$f" 2>/dev/null) || continue; '
    'case "$l" in socket:*) '
    'ino=${l#socket:[}; ino=${ino%]}; '
    'case "$ino" in *[!0-9]*) continue;; esac; '
    'pid=${f#/proc/}; pid=${pid%%/*}; '
    'echo "$pid $ino";; esac; done'
)


# /proc addresses are little-endian: 127.0.0.1 → "0100007F",
# 127.0.0.11 (Docker DNS) → "0B00007F", 172.18.0.2 → "020012AC".
_REACHABLE_V4 = ("00000000", "0100007F")  # 0.0.0.0, 127.0.0.1


def _loopback_reachable(addr: str) -> bool:
    """HEX bind address from /proc/net/tcp{,6} → reachable via 127.0.0.1?

    True only for the addresses the preview relay (127.0.0.1) can
    actually connect to: v4 wildcard, 127.0.0.1, v6 wildcard
    (dual stack) and the rare explicit v4-mapped binds
    ::ffff:0.0.0.0 / ::ffff:127.0.0.1. ::1, NIC IPs and 127.0.0.11
    drop out → are not listed in the UI.
    """
    a = addr.upper()
    if len(a) == 8:
        return a in _REACHABLE_V4
    if len(a) == 32:
        if a == "0" * 32:  # :: (dual stack, v4-mapped connects assumed)
            return True
        if a[16:24] == "FFFF0000":  # ::ffff:a.b.c.d → check the v4 part
            return a[24:32] in _REACHABLE_V4
    return False


def _port_scan(key: str) -> dict[int, set[str]]:
    """LISTEN ports reachable by the preview relay: {port: {pid, …}}.

    Collects ALL PIDs holding the socket inode (formerly only the
    first). Listeners on bind addresses 127.0.0.1 can't
    connect to (::1, NIC IP, Docker DNS) stay hidden.
    """
    _ensure_running(key)
    code, out_b, _err, _ = _run_capped(
        ["docker", "exec", container_name(key), "sh", "-c", _PORT_SCAN_SCRIPT],
        timeout=30, cap=1_000_000)
    if code != 0:
        raise DockerError("Port-Scan im Workspace fehlgeschlagen", 500)
    pids_by_ino: dict[str, set[str]] = {}
    listeners: list[tuple[str, int]] = []
    section = None
    for line in out_b.decode(errors="replace").splitlines():
        if line in ("L", "P"):
            section = line
            continue
        parts = line.split()
        if section == "L":
            if len(parts) != 3:
                continue
            ino, port_hex, addr = parts
            try:
                port = int(port_hex, 16)
            except ValueError:
                continue
            if 0 < port <= 65535 and _loopback_reachable(addr):
                listeners.append((ino, port))
        elif section == "P":
            if len(parts) != 2:
                continue
            pid, ino = parts
            pids_by_ino.setdefault(ino, set()).add(pid)
    ports: dict[int, set[str]] = {}
    for ino, port in listeners:
        ports.setdefault(port, set()).update(pids_by_ino.get(ino, ()))
    return ports


# anti-flicker debounce (see list_workspace_ports): last scan per key.
# Cleared in remove_workspace/stop_container_only (fresh
# container = fresh confirmation).
_PORT_CONFIRMED: dict[str, dict[int, set[str]]] = {}

# Ports from here on (Linux ephemeral range, default range 32768–60999)
# are usually not web services but internal helper listeners
# (esp. Jupyter kernel ZMQ channels shell/iopub/stdin/control, ML
# helper ports) → hidden from the preview list. Direct preview
# via URL (/preview/{task}/{port}) stays possible for every port.
_HIDDEN_PORT_MIN = 32768


def list_workspace_ports(key: str) -> list[dict]:
    """CONFIRMED ports listening in the container: [{port, pid}] (sorted).

    Confirmed = seen in two consecutive scans (UI poll is
    ~8 s): real web services are stable across scans and appear
    one poll later; short-lived helper listeners (e.g. ephemeral
    localhost ports that ML tools open around their main process) would
    otherwise be visible in the UI as a "ghost port" until the process dies —
    the preview click on them then ends in "connection refused".
    Also works with network=none (loopback always exists).
    """
    ports = _port_scan(key)
    prev = _PORT_CONFIRMED.get(key)
    _PORT_CONFIRMED[key] = ports
    if prev is None:
        return []  # first scan: everything goes into confirmation first
    confirmed = {p: pids for p, pids in ports.items() if p in prev}
    return [{"port": p, "pid": min(pids) if pids else None}
            for p, pids in sorted(confirmed.items())
            if p < _HIDDEN_PORT_MIN]


# Like runs._TREE_KILL, but with a signal parameter (15/9): recursively send
# the signal to the process tree (children first, then root).
_TREE_SIGNAL = (
    'kt(){ r=$1; sig=$2; for d in /proc/[0-9]*; do p=${d#/proc/}; '
    '[ "$p" = "$r" ] && continue; s=$(cat "$d/stat" 2>/dev/null) || continue; '
    's=${s##*) }; set -- $s; [ "$2" = "$r" ] && kt $p $sig; done; '
    'kill -$sig "$r" 2>/dev/null; }'
)


def _port_tree_signal(key: str, pids: set[str], sig: int) -> None:
    """Send a signal to the process tree of each PID.

    check=True: if the docker-exec spawn failed (e.g. PIDs limit
    EAGAIN), the kill did NOT happen → raise the error instead of a
    silent 200. The exit code itself doesn't matter (verification is
    via re-scan); hence `true` at the end.
    """
    for p in pids:
        if not p.isdigit():
            raise DockerError(f"Ungültige PID aus Port-Scan: {p!r}", 500)
    cmd = (_TREE_SIGNAL + "; "
           + "".join(f"kt {p} {sig}; " for p in sorted(pids)) + "true")
    _docker("exec", container_name(key), "sh", "-c", cmd, timeout=30)


def kill_workspace_port(key: str, port: int, force: bool = False) -> None:
    """Kill the port's process tree and VERIFY via re-scan.

    - without force: SIGTERM, wait up to 5 s. If the port is still in use afterwards
      → 409 (UI can offer the force kill as a second step).
    - force: SIGKILL across the whole tree. Still in use afterwards → 409
      (process e.g. in uninterruptible sleep).
    - Port not (or no longer) in use → 404.
    """
    pids = _port_scan(key).get(port) or set()
    if not pids:
        raise DockerError(f"Port {port} wird nicht (mehr) belegt", 404)
    _port_tree_signal(key, pids, 9 if force else 15)
    deadline = time.monotonic() + (3.0 if force else 5.0)
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if not _port_scan(key).get(port):
            return
    if force:
        msg = (f"Port {port} ist auch nach erzwungener Beendigung noch belegt — "
               f"Prozess hängt vermutlich (uninterruptible State). "
               f"Workspace ggf. zurücksetzen.")
    else:
        msg = (f"Port {port} ist nach dem Stop-Versuch noch belegt — "
               f"Prozess reagiert nicht auf SIGTERM.")
    raise DockerError(msg, 409)


def list_files(key: str) -> list[dict]:
    _ensure_running(key)
    code, out_b, _err, _ = _run_capped(
        ["docker", "exec", container_name(key),
         "sh", "-c", "find /workspace -type f -printf '%s %p\\n' 2>/dev/null"],
        timeout=30, cap=10_000_000,
    )
    if code != 0:
        # exec fails e.g. because of the container's PIDs limit (EAGAIN). Previously
        # an EMPTY list was silently returned → the file tree in the UI "emptied"
        # itself without any error (only DB-maintained folders stayed visible).
        raise DockerError(
            "Dateilistung fehlgeschlagen — Container nicht antwortfähig "
            "(PIDs-/Ressourcen-Limit?)", 500)
    files = []
    for line in out_b.decode(errors="replace").splitlines():
        if " " not in line:
            continue
        size, path = line.split(" ", 1)
        rel = path[len("/workspace/"):]
        if rel:
            files.append({"path": rel, "size": int(size) if size.isdigit() else 0})
    return files


def list_dirs(key: str) -> list[str]:
    """All directories under /workspace (relative, sorted) — also empty ones,
    so that e.g. folders created via terminal/mkdir are visible in the tree."""
    _ensure_running(key)
    code, out_b, _err, _ = _run_capped(
        ["docker", "exec", container_name(key),
         "sh", "-c", "find /workspace -mindepth 1 -type d -printf '%p\\n' 2>/dev/null"],
        timeout=30, cap=1_000_000,
    )
    if code != 0:
        # see list_files: no silent empty list on executor errors.
        raise DockerError(
            "Verzeichnisliste fehlgeschlagen — Container nicht "
            "antwortfähig (PIDs-/Ressourcen-Limit?)", 500)
    dirs = []
    for line in out_b.decode(errors="replace").splitlines():
        rel = line[len("/workspace/"):]
        if rel:
            dirs.append(rel)
    return sorted(dirs)


def read_file(key: str, path: str) -> bytes:
    full = safe_workspace_path(path)
    _ensure_running(key)
    code, out_b, _err, _ = _run_capped(
        ["docker", "exec", "-i", container_name(key), "cat", full],
        timeout=120, cap=config.MAX_FILE_SIZE + 1,
    )
    if code != 0 or len(out_b) > config.MAX_FILE_SIZE:
        raise DockerError("Datei nicht lesbar oder zu groß", 404)
    return out_b


def write_file(key: str, path: str, data: bytes,
               spec: dict | None = None) -> int:
    full = safe_workspace_path(path)
    if _is_readonly_workspace_path(full[len("/workspace/"):], spec):
        raise DockerError("Datei ist read-only (vom Tutor verwaltet)", 403)
    if len(data) > config.MAX_FILE_SIZE:
        raise DockerError("Datei zu groß (max. 50 MB)", 413)
    _ensure_running(key)
    parent = os.path.dirname(full)
    code, _o, err_b, _ = _run_capped(
        ["docker", "exec", "-i", container_name(key), "sh", "-c",
         f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(full)}"],
        timeout=120, cap=64 * 1024, input_bytes=data,
    )
    if code != 0:
        raise DockerError(f"Schreiben fehlgeschlagen: {err_b.decode(errors='replace')[:300]}", 500)
    return len(data)


def move_file(key: str, src: str, dst: str,
              spec: dict | None = None) -> None:
    full_src = safe_workspace_path(src)
    full_dst = safe_workspace_path(dst)
    src_rel = full_src[len("/workspace/"):]
    dst_rel = full_dst[len("/workspace/"):]
    if _is_readonly_workspace_path(src_rel, spec):
        raise DockerError("Datei ist read-only (vom Tutor verwaltet)", 403)
    if _is_readonly_workspace_path(dst_rel, spec):
        raise DockerError("Zielpfad ist read-only (vom Tutor verwaltet)", 403)
    _ensure_running(key)
    parent = os.path.dirname(full_dst)
    code, _o, err_b, _ = _run_capped(
        ["docker", "exec", "-i", container_name(key), "sh", "-c",
         f"test -e {shlex.quote(full_src)} && "
         f"mkdir -p {shlex.quote(parent)} && "
         f"mv {shlex.quote(full_src)} {shlex.quote(full_dst)}"],
        timeout=60, cap=64 * 1024,
    )
    if code != 0:
        msg = err_b.decode(errors="replace")[:300] or "Zielpfad belegt?"
        raise DockerError(f"Verschieben fehlgeschlagen: {msg}", 400)


def create_dir(key: str, path: str, spec: dict | None = None) -> None:
    full = safe_workspace_path(path)
    if _is_readonly_workspace_path(full[len("/workspace/"):], spec):
        raise DockerError("Ordner ist read-only (vom Tutor verwaltet)", 403)
    _ensure_running(key)
    code, _o, err_b, _ = _run_capped(
        ["docker", "exec", container_name(key), "sh", "-c",
         f"mkdir -p {shlex.quote(full)}"],
        timeout=30, cap=64 * 1024,
    )
    if code != 0:
        raise DockerError(
            f"Ordner-Anlage fehlgeschlagen: {err_b.decode(errors='replace')[:300]}", 500)


def delete_path(key: str, path: str, spec: dict | None = None) -> None:
    full = safe_workspace_path(path)
    if _is_readonly_workspace_path(full[len("/workspace/"):], spec):
        raise DockerError("Datei ist read-only (vom Tutor verwaltet)", 403)
    _ensure_running(key)
    code, _o, _e, _ = _run_capped(
        ["docker", "exec", container_name(key), "sh", "-c",
         f"rm -rf {shlex.quote(full)}"],
        timeout=30, cap=64 * 1024,
    )
    if code != 0:
        raise DockerError("Löschen fehlgeschlagen", 500)


def write_starter_files(key: str, files: list[dict],
                        folders: list[str] | None = None) -> int:
    """Write starter files (path + content_b64) + empty folders into a FRESH
    volume.

    Uses docker cp via a temp folder (also works with a
    stopped/new container, since /workspace is the volume mount).

    ``folders``: explicit task folders that must exist even without files
    (e.g. an empty .solution/ — would otherwise be missing in the volume,
    because files otherwise create the folder first). docker cp is
    tar-based and keeps empty directories. Same convention
    as assets_sync (host asset dir) and init_build (build sources).
    """
    n = 0
    with tempfile.TemporaryDirectory(prefix="aicampus-starter-") as tmp:
        for d in folders or []:
            rel = safe_workspace_path(str(d))  # raises on an unclean path
            os.makedirs(os.path.join(tmp, os.path.relpath(rel, "/workspace")),
                        exist_ok=True)
        for f in files:
            rel = safe_workspace_path(f["path"])  # raises on an unclean path
            target = os.path.join(tmp, os.path.relpath(rel, "/workspace"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(base64.b64decode(f["content_b64"]))
            if os.path.basename(target).endswith(".sh"):
                os.chmod(target, 0o755)  # scripts executable (seed volumes)
            n += 1
        if n == 0 and not (folders or []):
            return 0
        # All in one go: docker cp (source ending in / → copy contents)
        _docker("cp", tmp + "/.", f"{container_name(key)}:/workspace", timeout=300)
    return n


def clean_phantom_mounts(key: str) -> None:
    """Remove 0-byte placeholders from the /workspace volume that the
    Docker runtime creates at container start for every 🔒 file mount target
    (mount point, if nothing exists there). As long as the ro mount
    exists they hide beneath it; if the mount disappears
    (access class 🔒→✏️/👤, file deleted), they would become visible as empty
    shadow files in the student volume.

    Call BEFORE the container rm (reads its mounts + image). Best
    effort: a failed run is harmless (the next rm cleans
    up again)."""
    proc = _docker("inspect", "-f", "{{json .Mounts}}",
                   container_name(key), check=False)
    if proc.returncode != 0:
        return  # no container → nothing to clean
    image = _container_image(key)
    if not image or not volume_exists(key):
        return
    try:
        mounts = json.loads(proc.stdout.decode() or "[]")
    except ValueError:
        return
    phantoms = sorted(
        m["Destination"][len("/workspace/"):]
        for m in mounts
        if m.get("Type") == "bind"
        and str(m.get("Destination", "")).startswith("/workspace/"))
    if not phantoms:
        return
    # file → rm -f; folder → rmdir (only if empty — under a 🔒 mount
    # the student can't put anything in, so it's always safe).
    script = "; ".join(
        f"if [ -d {q} ]; then rmdir {q} 2>/dev/null; else rm -f {q}; fi"
        for q in (shlex.quote(f"/ws/{p}") for p in phantoms))
    _docker("run", "--rm", "--entrypoint", "/bin/sh",
            "-v", f"{volume_name(key)}:/ws", image, "-c", script,
            check=False, timeout=120)


def snapshot(key: str, cap: int | None = None,
            exclude_paths: list[str] | None = None) -> bytes:
    """tar.gz of the /workspace volume (with size cap).

    exclude_paths: 🔒 ro mounts (spec.readonly_paths). They do NOT live
    in the named volume (shared asset region, e.g. datasets from .init.sh)
    and count neither against the disk quota nor toward the submission — from the
    container's point of view tar would still include them and inflate the
    snapshot by several GB, hence explicitly excluded.

    When the cap is reached the snapshot is rejected instead of being
    silently truncated: a truncated tar.gz would be unreadable at grading
    and the submission would be irrecoverably damaged.
    """
    _ensure_running(key)
    cap = cap or config.MAX_WORKSPACE_SIZE
    cmd = ["docker", "exec", container_name(key), "tar", "-czf", "-"]
    # Anchored on "./<path>": prunes exactly the ro mount, but never
    # student files with the same name deeper in the tree (e.g. src/data).
    for rp in exclude_paths or []:
        cmd += ["--exclude", f"./{rp}"]
    cmd += ["-C", "/workspace", "."]
    code, out_b, _err, _ = _run_capped(cmd, timeout=600, cap=cap)
    if code != 0:
        raise DockerError("Snapshot fehlgeschlagen", 500)
    # _run_capped aborts the stream at cap (exit code stays 0, since the
    # pipe drain lets tar finish normally) → size check as a guard.
    if len(out_b) >= cap:
        raise DockerError(
            f"Workspace-Snapshot überschreitet das Größenlimit "
            f"({cap // (1024 * 1024)} MB) — bitte unnötige Dateien "
            f"(z. B. Datasets, Logs, alte Checkpoints) aus dem "
            f"Workspace löschen und erneut einreichen", 413)
    return out_b


def volume_backup_tar(key: str, cap: int) -> bytes | None:
    """tar.gz of the /workspace volume, HOST-SIDE (sleep backup).

    Also works with a stopped container (volume mountpoint).
    Contains exactly the named volume — 🔒 ro mounts are physically
    not in it (no double backup of the task datasets).

    None = volume not reachable host-side (feature not available in this
    deployment) or above `cap` after tarring
    (the volume then stays on the engine, see backup.maybe_sleep_backup).
    Unreadable files raise: the volume is deleted after the backup, so an
    incomplete one must never count as a success.
    """
    mp = volume_mountpoint(key)
    if not mp or not os.path.isdir(mp):
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for root, dirs, files in os.walk(mp):
            # dirs too: empty folders and symlinks to folders (venv/lib64)
            for name in sorted(dirs) + sorted(files):
                p = os.path.join(root, name)
                rel = os.path.relpath(p, mp).replace(os.sep, "/")
                try:
                    tar.add(p, arcname=rel, recursive=False)
                except FileNotFoundError:
                    continue  # gone at the same moment → skip
    data = buf.getvalue()
    return data if len(data) <= cap else None


def restore_volume_tar(key: str, data: bytes) -> int:
    """Unpack sleep backup (tar.gz) into the /workspace volume (host-side).

    Returns the number of restored files. Existing
    files (starter files in the fresh volume) are overwritten by the backup
    — the student's state wins. Path escapes and
    device files are rejected; symlinks are allowed (venvs etc.).
    """
    mp = volume_mountpoint(key)
    if not mp or not os.path.isdir(mp):
        raise DockerError(
            "Volume nicht hostseitig erreichbar — Restore nicht möglich", 500)
    n_files = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            name = member.name.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise DockerError(f"Ungültiger Backup-Eintrag: {member.name}", 500)
            if member.isdev():
                raise DockerError(f"Device-Files nicht erlaubt: {member.name}", 500)
            n_files += 1 if member.isfile() else 0
        tar.extractall(mp)
    return n_files


def volume_mountpoint(key: str) -> str | None:
    """Host mountpoint of the /workspace named volume (for host-side
    disk measurement + cleanup); None if the volume is missing."""
    proc = _docker("volume", "inspect", "-f", "{{.Mountpoint}}",
                   volume_name(key), check=False)
    if proc.returncode != 0:
        return None
    p = proc.stdout.decode(errors="replace").strip()
    return p or None


def workspace_disk_usage(key: str, exclude_paths: list[str] | None = None) -> int:
    """Used bytes in the /workspace volume (sum of file sizes).

    Primarily HOST-SIDE (os.walk over the volume mountpoint) — works
    even with a stopped container and can't be influenced from the student
    container (quota safety net, see plan + reaper._check_disk_quota).
    Fallback: docker exec (only with a running container). `exclude_paths`
    (🔒 top-level mounts) are always left out — shared assets
    don't count against the student quota. Returns 0 on failure
    (best effort; the quota must not cripple the workspace).
    """
    mp = volume_mountpoint(key)
    if mp and os.path.isdir(mp):
        try:
            excl = {str(p).strip("/") for p in (exclude_paths or [])
                    if str(p).strip("/")}
            total = 0
            for root, dirs, files in os.walk(mp):
                rel = os.path.relpath(root, mp)
                top = None if rel == "." else rel.split(os.sep)[0]
                if top in excl:
                    dirs[:] = []
                    files = []
                    continue
                for name in files:
                    try:
                        total += os.lstat(os.path.join(root, name)).st_size
                    except OSError:
                        pass
            return total
        except Exception:
            pass  # e.g. no ro mount in the agent (foreign data root) → fallback
    if container_state(key) != "running":
        return 0
    prune = ""
    for p in exclude_paths or []:
        prune += f" -path {shlex.quote('/workspace/' + p)} -prune -o"
    shell = (
        f"find /workspace{prune} -type f -printf '%s\\n' 2>/dev/null | "
        "{ s=0; while read -r n; do s=$((s + n)); done; echo $s; }"
    )
    try:
        code, out_b, _err, _timed = _run_capped(
            ["docker", "exec", container_name(key), "sh", "-c", shell],
            timeout=120, cap=4096,
        )
    except Exception:
        return 0
    if code != 0:
        return 0
    try:
        return int(out_b.decode(errors="replace").strip() or 0)
    except ValueError:
        return 0


def purge_newest_files(key: str, target_bytes: int,
                       exclude_paths: list[str] | None = None
                       ) -> tuple[int, int]:
    """Deletes the NEWEST files in the /workspace volume (host-side)
    until the sum of the remaining files is ≤ target_bytes.

    Heuristic: the student's own files have been there "from the beginning"
    (old mtime); the volume typically fills with new
    artifacts (logs, checkpoints) → those are removed first.
    `exclude_paths` (🔒 top-level mounts) are not touched. Returns
    (number of deleted files, freed bytes); (0, 0) if there is nothing
    to do or measurement isn't possible (foreign data root without mount).
    """
    mp = volume_mountpoint(key)
    if not (mp and os.path.isdir(mp)):
        return 0, 0
    excl = {str(p).strip("/") for p in (exclude_paths or [])
            if str(p).strip("/")}
    entries: list[tuple[float, int, str]] = []
    total = 0
    try:
        for root, dirs, files in os.walk(mp):
            rel = os.path.relpath(root, mp)
            top = None if rel == "." else rel.split(os.sep)[0]
            if top in excl:
                dirs[:] = []
                continue
            for name in files:
                p = os.path.join(root, name)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                entries.append((st.st_mtime, st.st_size, p))
                total += st.st_size
        if total <= target_bytes:
            return 0, 0
        entries.sort(key=lambda e: e[0], reverse=True)  # newest first
        freed = 0
        count = 0
        for _mtime, size, p in entries:
            if total - freed <= target_bytes:
                break
            try:
                os.remove(p)
                freed += size
                count += 1
            except OSError:
                continue
        return count, freed
    except Exception:
        return 0, 0


_MEM_UNIT_MULT = {
    "B": 1, "KB": 1024, "KiB": 1024, "MB": 1024**2, "MiB": 1024**2,
    "GB": 1024**3, "GiB": 1024**3, "TB": 1024**4, "TiB": 1024**4,
}


def workspace_mem_usage(key: str) -> int | None:
    """Current RAM usage of the container in bytes (docker stats).

    Reads the first component of MemUsage ("1.2GiB / 4GiB"); None
    if the container isn't running or the measurement fails
    (best effort — pure UI info).
    """
    if container_state(key) != "running":
        return None
    try:
        proc = _docker("stats", "--no-stream",
                       "--format", "{{.MemUsage}}",
                       container_name(key),
                       check=False, timeout=30)
        if proc.returncode != 0:
            return None
        line = proc.stdout.decode(errors="replace").strip()
        m = re.match(r"([\d.]+)\s*([KMGTPE]?i?B)\b", line)
        if not m:
            return None
        return int(float(m.group(1)) * _MEM_UNIT_MULT.get(m.group(2), 1))
    except Exception:
        return None


def all_workspace_mem_usage() -> dict[str, int]:
    """RAM usage of all RUNNING workspaces in ONE
    docker-stats call (instead of one call per container, which takes
    1–3 s). Returns {key: bytes}; failed entries are simply
    missing (best effort — pure UI info)."""
    try:
        proc = _docker("stats", "--no-stream",
                       "--format", "{{.Name}} {{.MemUsage}}",
                       check=False, timeout=30)
        if proc.returncode != 0:
            return {}
        out: dict[str, int] = {}
        for line in proc.stdout.decode(errors="replace").splitlines():
            parts = line.split(" ", 1)
            if len(parts) != 2:
                continue
            name, mem = parts
            if not name.startswith("aicampus-ws-"):
                continue
            m = re.match(r"([\d.]+)\s*([KMGTPE]?i?B)\b", mem)
            if m:
                out[name[len("aicampus-"):]] = int(
                    float(m.group(1)) * _MEM_UNIT_MULT.get(m.group(2), 1))
        return out
    except Exception:
        return {}


def all_rootfs_usage() -> dict[str, int]:
    """Size of the writable container layer (SizeRw) of all workspace
    containers in ONE `docker ps --size` call. {key: bytes}; best effort."""
    try:
        proc = _docker("ps", "-a", "--size", "--filter", "label=aicampus.ws",
                       "--format", "{{.Names}}\t{{.Size}}",
                       check=False, timeout=120)
        if proc.returncode != 0:
            return {}
        out: dict[str, int] = {}
        for line in proc.stdout.decode(errors="replace").splitlines():
            name, _, size = line.partition("\t")
            m = re.match(r"([\d.]+)\s*([kKMGT]?i?B)\b", size)
            if name.startswith("aicampus-ws-") and m:
                unit = m.group(2).replace("kB", "KB")
                out[name[len("aicampus-"):]] = int(
                    float(m.group(1)) * _MEM_UNIT_MULT.get(unit, 1))
        return out
    except Exception:
        return {}


# ── Assets (shared public files per task) ───────────────────

# Reserved directories in the asset dir (NEVER listed, synced
# or purged): .private/ = 👤 init artifacts + .init_hidden.sh (private
# agent region, grading only), .seeds/ = ✏️ init artifacts (fresh
# student volumes are populated from it), .init_alias/ = marker files
# for init builds without image change (replace the old alias tags on
# the base image, see task_image_alias). .init_tmp_* = build temp.
RESERVED_ASSET_DIRS = (".private", ".seeds", ".init_alias", ".init_backup")
INIT_TMP_PREFIX = ".init_tmp_"
INIT_MANIFEST_NAME = ".init_manifest.json"
# Sync sidecar: task files of the last (full mirror) sync — the
# build clean sweep uses them to distinguish task files from
# init artifacts. Dot file → falls through snapshots/purge.
TASK_FILES_NAME = ".task_files.json"
# Backup of the old init artifacts (moved by the clean sweep; rollback
# restores them, on success it is discarded).
INIT_BACKUP_NAME = ".init_backup"


def _is_reserved_asset_part(part: str) -> bool:
    return part in RESERVED_ASSET_DIRS or part.startswith(INIT_TMP_PREFIX)


def _iter_asset_files(base: Path):
    """Files of the asset dir (without reserved directories, without
    dot files and partial build files)."""
    if not base.is_dir():
        return
    for root, dirs, files in os.walk(base):
        rel_root = Path(root).relative_to(base)
        if rel_root.parts and _is_reserved_asset_part(rel_root.parts[0]):
            continue
        dirs[:] = [d for d in dirs if not _is_reserved_asset_part(d)]
        for fn in files:
            if fn.startswith(".") or fn.endswith((".part", ".progress")):
                continue
            yield Path(root) / fn


def _check_under(base: Path, target: Path) -> None:
    try:
        target.resolve().relative_to(base.resolve())
    except ValueError:
        raise DockerError("Asset-Pfad entweicht dem Asset-Ordner", 400)


def _file_matches(path: Path, data: bytes) -> bool:
    try:
        with open(path, "rb") as fh:
            off = 0
            while off < len(data):
                if fh.read(1 << 20) != data[off:off + (1 << 20)]:
                    return False
                off += 1 << 20
            return fh.read(1) == b""
    except OSError:
        return False


def write_asset_file(course: int, task: int, relpath: str, data: bytes) -> int:
    if len(data) > config.MAX_ASSET_FILE:
        raise DockerError("Asset zu groß (max. 5 GB)", 413)
    base = asset_dir(course, task)
    target = base / safe_asset_path(relpath)
    _check_under(base, target)
    # Do NOT rewrite unchanged contents: os.replace would swap the
    # inode — a 🔒 file bind mount in a running
    # container sticks to the old inode (stale view), and the
    # mount hash (file mtime) would trigger a container
    # recreate on EVERY sync.
    try:
        st = target.stat()
        if st.st_size == len(data) and _file_matches(target, data):
            if target.name.endswith(".sh") and not st.st_mode & 0o111:
                os.chmod(target, 0o755)
            return len(data)
    except OSError:
        pass
    os.makedirs(target.parent, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    tmp.write_bytes(data)
    # scripts executable — ro bind mounts show the bits live, so the
    # student can start ./run.sh & co. directly in the terminal.
    if target.name.endswith(".sh"):
        os.chmod(tmp, 0o755)
    os.replace(tmp, target)
    return len(data)


def ensure_asset_dir(course: int, task: int, relpath: str) -> None:
    """Create explicit folder in the asset dir (persisted 🔒/👤 folders
    that may also stay empty)."""
    base = asset_dir(course, task)
    target = base / safe_asset_path(relpath)
    _check_under(base, target)
    if target.exists() and not target.is_dir():
        raise DockerError("Asset-Pfad ist eine Datei", 400)
    target.mkdir(parents=True, exist_ok=True)


def list_assets(course: int, task: int) -> list[dict]:
    base = asset_dir(course, task)
    out = []
    for p in sorted(_iter_asset_files(base)):
        out.append({"path": str(p.relative_to(base)), "size": p.stat().st_size})
    return out


def remove_asset_tree(course: int, task: int) -> None:
    base = asset_dir(course, task)
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)


def _live_mount_sources(course: int, task: int) -> set[str]:
    """Host source paths currently hanging as bind mounts in running
    workspace containers of the task.

    rmdir/replacement of such a source desyncs the mount on the old
    inode (stale view in the container, possibly kernel hang) — purge/prune
    therefore must not clean active sources."""
    prefix = f"aicampus-ws-{course}-{task}-"
    out: set[str] = set()
    proc = _docker("ps", "--filter", f"label=aicampus.course={course}",
                   "--format", "{{.Names}}", check=False)
    if proc.returncode != 0:
        return out
    for name in proc.stdout.decode().splitlines():
        name = name.strip()
        if not name.startswith(prefix):
            continue
        p2 = _docker("inspect", "-f", "{{range .Mounts}}{{.Source}}\n{{end}}",
                     name, check=False, timeout=30)
        if p2.returncode == 0:
            out.update(l.strip() for l in p2.stdout.decode().splitlines()
                       if l.strip())
    return out


def purge_missing_assets(course: int, task: int, keep_paths: list[str],
                         keep_dirs: list[str] | None = None) -> list[str]:
    """Delete remote files that are no longer in keep_paths.

    Init-generated SHARED files (from the manifest .init_manifest.json)
    are NEVER deleted — they belong to the init build and are only managed
    via rebuild. keep_dirs: explicit folders (even empty) are kept.
    """
    base = asset_dir(course, task)
    if not base.is_dir():
        return []
    man = _read_init_manifest(base)
    keep = set(keep_paths) | man["shared"]
    keep = {k for k in keep if not k.endswith("/")}
    keep_dirs = {d.strip().strip("/") for d in (keep_dirs or []) if d.strip()}
    # init folders (manifest) are kept even when empty — they can only be
    # changed via a new init build.
    keep_dirs |= man["shared_dirs"]
    removed: list[str] = []
    for p in sorted(_iter_asset_files(base)):
        rel = str(p.relative_to(base))
        if rel not in keep:
            p.unlink(missing_ok=True)
            removed.append(rel)
    # clean up swept-empty folders (bottom to top) — explicit
    # folders (keep_dirs) stay, even when they are empty.
    dirs = [d for d in base.rglob("*") if d.is_dir()
            and not _is_reserved_asset_part(d.relative_to(base).parts[0])]
    live = _live_mount_sources(course, task)
    for d in sorted(dirs, key=lambda x: len(str(x)), reverse=True):
        if str(d.relative_to(base)) in keep_dirs:
            continue
        if d.resolve() in live:
            continue  # active 🔒 mount → rmdir would make the mount stale
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    return removed


# ── Task images (2-phase init build, 1× per (task, init hash)) ─────
#
# Phase 1 (.init.sh, 👤 script, public areas; source: .private/, comes
# via init request): build container from the base image with
# /workspace = host temp dir (rw, ✏️ area) + per 🔒 path an rw bind (shared).
# 👤 paths are NOT mounted. Then commit → intermediate image (or
# directly final image if there is no phase 2).
# Phase 2 (.init_hidden.sh, 👤): container from the phase-1 commit + per
# 👤 path an rw bind (private region asset_dir/.private/). Commit → final.
# The task image is pure environment (base + packages), contains no
# task files. Init artifacts: 🔒 writers end up in the shared asset dir,
# ✏️ writers in the seed store (.seeds/), 👤 writers in .private/ —
# tracked by .init_manifest.json {shared, seed, private} (re-init cleanup
# + purge protection).
#
# Storage optimization: init scripts that do NOT change the image
# (e.g. only file downloads into /workspace) produce NO commit —
# the ref is set via docker tag as an alias of the base image
# (phase-1 image if a commit exists). docker diff decides
# (bind mount writes don't land in the image layer); the ref
# always exists afterwards → status/workspace logic runs unchanged.

INIT_BUILDS: dict[str, dict] = {}   # "{course}:{task}:{hash}" → build status
INIT_BUILDS_LOCK = threading.Lock()
# Task locks: builds of the same task share the build container name
# (aicampus-init-{c}-{t}) — parallel builds of the same task would fight each
# other via rm -f/create (race on fast re-clicks).
INIT_TASK_LOCKS: dict[tuple[int, int], threading.Lock] = {}
INIT_TASK_LOCKS_LOCK = threading.Lock()


def _init_task_lock(course: int, task: int) -> threading.Lock:
    with INIT_TASK_LOCKS_LOCK:
        l = INIT_TASK_LOCKS.get((course, task))
        if l is None:
            l = threading.Lock()
            INIT_TASK_LOCKS[(course, task)] = l
        return l


@contextmanager
def asset_sync_lock(course: int, task: int):
    """Task lock for asset sync write access (assets_sync endpoint).

    Same lock as the init build (tlock): the sync waits until a
    running build has left the before/after snapshot window.
    Without the lock a synced user file could land between the snapshots
    and wrongly end up as an init artifact (shared) in the manifest
    — or be deleted as a "new file" by the build rollback.
    """
    l = _init_task_lock(course, task)
    l.acquire()
    try:
        yield
    finally:
        l.release()


def task_image_ref(course: int, task: int, init_hash: str) -> str:
    return f"aicampus/task/{course}-{task}:{init_hash}"


def task_image_alias(course: int, task: int, init_hash: str) -> str | None:
    """Base image ref if the init build did NOT produce its own image
    (marker file in the asset dir; replaces the former alias tag, which
    showed up in docker images as a full-size line); otherwise None."""
    p = asset_dir(course, task) / ".init_alias" / init_hash
    try:
        if p.is_file():
            ref = p.read_text(encoding="utf-8").strip()
            return ref or None
    except OSError:
        pass
    return None


def resolve_task_image(course: int, task: int, init_hash: str) -> str | None:
    """Runnable image for (task, init hash): commit > alias marker.

    None = neither commit image nor valid marker present.
    """
    ref = task_image_ref(course, task, init_hash)
    if image_exists(ref):
        return ref
    aliased = task_image_alias(course, task, init_hash)
    if aliased and image_exists(aliased):
        return aliased
    return None


def _init_id(course: int, task: int, init_hash: str) -> str:
    return f"{course}:{task}:{init_hash}"


def init_build_running(course: int, task: int) -> bool:
    """True if an init build is currently running for (course, task)
    (regardless of hash). The sync purge MUST pause then: the
    manifest (purge protection for init artifacts) is only written at the END of the
    build — a purge in between deletes running
    downloads and finished artifacts from the shared asset dir."""
    prefix = f"{course}:{task}:"
    with INIT_BUILDS_LOCK:
        return any(k.startswith(prefix) and b.get("status") == "building"
                   for k, b in INIT_BUILDS.items())


def _init_container_name(course: int, task: int) -> str:
    return f"aicampus-init-{course}-{task}"


def _init_tmp_dir(course: int, task: int, init_hash: str) -> Path:
    """Build temp dir (✏️ area; under the asset root so the
    Docker daemon sees it) — removed after success/abort."""
    return asset_dir(course, task) / f"{INIT_TMP_PREFIX}{init_hash}"


def task_has_init(course: int, task: int) -> bool:
    """Task needs an init build (👤 script sources in .private/)."""
    priv_dir = asset_dir(course, task) / ".private"
    return ((priv_dir / ".init.sh").is_file()
            or (priv_dir / ".init_hidden.sh").is_file())


def _read_init_manifest(base: Path) -> dict:
    """Init manifest (path sets; empty on error).

    shared/seed/private = relative FILE paths per store (asset dir /
    .seeds/ / .private/); shared_dirs/seed_dirs/private_dirs =
    relative FOLDER paths (before/after diff of the build: exactly the
    folders .init.sh created — incl. empty ones). Protects
    init artifacts from the sync purge, read-only in the tutor tree."""
    m = base / INIT_MANIFEST_NAME
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            out = {}
            for k in ("shared", "seed", "private"):
                out[k] = {str(x) for x in (data.get(k) or [])
                          if isinstance(x, str)}
                out[k + "_dirs"] = {str(x) for x in (data.get(k + "_dirs") or [])
                                    if isinstance(x, str)}
            return out
    except Exception:
        pass
    return {"shared": set(), "seed": set(), "private": set(),
            "shared_dirs": set(), "seed_dirs": set(),
            "private_dirs": set()}


def _asset_file_snapshot(base: Path) -> set[str]:
    """Current (non-reserved) asset files (relative to the asset dir)."""
    return {str(p.relative_to(base)) for p in _iter_asset_files(base)}


def _asset_file_snapshot_meta(base: Path) -> dict[str, tuple[int, int]]:
    """Asset files → (size, mtime_ns), relative to the asset dir."""
    out: dict[str, tuple[int, int]] = {}
    for p in _iter_asset_files(base):
        try:
            st = p.stat()
        except OSError:
            continue
        out[str(p.relative_to(base))] = (st.st_size, st.st_mtime_ns)
    return out


def _asset_dir_snapshot(base: Path) -> set[str]:
    """Asset folders (without reserved + dot folders), relative to the
    asset dir — mirrors the file semantics of _iter_asset_files."""
    out: set[str] = set()
    if not base.is_dir():
        return out
    for root, dirs, _files in os.walk(base):
        rel_root = Path(root).relative_to(base)
        if rel_root.parts and _is_reserved_asset_part(rel_root.parts[0]):
            continue
        dirs[:] = [d for d in dirs
                   if not _is_reserved_asset_part(d)
                   and not d.startswith(".")]
        for d in dirs:
            out.add(str(rel_root / d))
    return out


def _dir_snapshot(d: Path) -> set[str]:
    """All folders under d (relative to d, incl. dot folders); empty
    if d is missing — for the .seeds/.private regions (mirrors the
    file semantics of _dir_file_snapshot)."""
    out: set[str] = set()
    if not d.is_dir():
        return out
    for p in d.rglob("*"):
        if p.is_dir():
            out.add(str(p.relative_to(d)))
    return out


def read_task_files(base: Path) -> set[str]:
    """Task files of the last asset sync (sidecar .task_files.json).

    The sync always sends the full mirror (delete_missing=True) → the
    list is exactly the currently synced (student-visible) files.
    """
    m = base / TASK_FILES_NAME
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data if isinstance(x, str)}
    except Exception:
        pass
    return set()


def write_task_files(base: Path, paths: list[str]) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / TASK_FILES_NAME).write_text(
        json.dumps(sorted({str(p) for p in paths if str(p).strip()}),
                   indent=1, ensure_ascii=False),
        encoding="utf-8")


def _prepare_init_cleansweep(base: Path) -> tuple[dict, Path | None]:
    """BEFORE the build: delete old init artifacts (with backup).

    Manifest semantics: exactly the result of THIS build — artifacts
    of earlier builds that are no longer produced must disappear.
    That is only determinable if they are gone before the .init.sh run
    (otherwise "no longer produced" and "deterministically regenerated"
    are indistinguishable on the file system). Task files (sync sidecar)
    stay untouched. Runs under the task lock (no other writer).

    Returns (old manifest, backup directory or None).
    """
    old = _read_init_manifest(base)
    stores = {"shared": base, "seed": base / ".seeds",
              "private": base / ".private"}
    task_files = read_task_files(base)
    backup = base / INIT_BACKUP_NAME
    moved = 0
    for scope in ("shared", "seed", "private"):
        store = stores[scope]
        for rel in sorted(old.get(scope) or ()):
            target = store / rel
            if scope == "shared" and rel in task_files:
                continue  # rare path collision: task file wins
            if not target.is_file():
                continue
            dst = backup / scope / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(dst))
            moved += 1
    # init folder: empty → gone (the build regenerates it if needed),
    # not empty (task/foreign files survived the file clean sweep)
    # → leave untouched, the data must not be shaved off too.
    # Children first, so parents are empty after their children
    # are cleaned and go away as well.
    for scope in ("shared", "seed", "private"):
        store = stores[scope]
        for rel in sorted(old.get(f"{scope}_dirs") or (),
                          key=len, reverse=True):
            target = store / rel
            if not target.is_dir():
                continue
            try:
                if not any(target.iterdir()):
                    shutil.rmtree(target, ignore_errors=True)
            except OSError:
                pass
    if moved == 0:
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        return old, None
    return old, backup


def _restore_init_backup(base: Path, backup: Path | None,
                         old_manifest: dict | None) -> None:
    """Rollback: restore old artifacts (backup) + old manifest."""
    if backup and backup.is_dir():
        stores = {"shared": base, "seed": base / ".seeds",
                  "private": base / ".private"}
        for scope, store in stores.items():
            src_root = backup / scope
            if not src_root.is_dir():
                continue
            for p in sorted(src_root.rglob("*")):
                if not p.is_file():
                    continue
                dst = store / p.relative_to(src_root)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    shutil.move(str(p), str(dst))
        shutil.rmtree(backup, ignore_errors=True)
    if old_manifest is not None:
        # recreate old init folders (the file restore above
        # only brings back files) → exact pre-build state.
        stores = {"shared": base, "seed": base / ".seeds",
                  "private": base / ".private"}
        for scope, store in stores.items():
            for rel in sorted(old_manifest.get(f"{scope}_dirs") or ()):
                try:
                    (store / rel).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
        (base / INIT_MANIFEST_NAME).write_text(
            json.dumps({k: sorted(v) for k, v in old_manifest.items()},
                       indent=1, ensure_ascii=False),
            encoding="utf-8")


def _dir_file_snapshot(d: Path) -> set[str]:
    """All files under d (relative to d); empty if d is missing."""
    if not d.is_dir():
        return set()
    return {str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()}


def _prune_empty_dirs(base: Path, live: set[str] | None = None) -> None:
    """Clean empty (non-reserved) folders from bottom to top.
    `live`: active bind mount sources (see _live_mount_sources) stay.
    """
    dirs = [d for d in base.rglob("*") if d.is_dir()
            and not _is_reserved_asset_part(d.relative_to(base).parts[0])]
    for d in sorted(dirs, key=lambda x: len(str(x)), reverse=True):
        if live is not None and d.resolve() in live:
            continue
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass


def _cleanup_init_writes(base: Path, before_shared: set[str],
                         before_private: set[str], tmp: Path,
                         backup: Path | None = None,
                         old_manifest: dict | None = None) -> None:
    """Roll back init writes of a failed/aborted build
    (newly created files in shared + private region,
    temp dir, emptied folders) + restore pre-build state
    (clean sweep backup of the old artifacts, old manifest)."""
    priv_dir = base / ".private"
    for p in sorted(_iter_asset_files(base),
                    key=lambda x: len(str(x)), reverse=True):
        if str(p.relative_to(base)) not in before_shared:
            p.unlink(missing_ok=True)
    if priv_dir.is_dir():
        for p in sorted(priv_dir.rglob("*"), key=lambda x: len(str(x)),
                        reverse=True):
            if p.is_file() and str(p.relative_to(priv_dir)) not in before_private:
                p.unlink(missing_ok=True)
    if tmp.is_dir():
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        live = _live_mount_sources(int(base.parent.name), int(base.name))
    except (ValueError, OSError):
        live = set()
    _prune_empty_dirs(base, live)
    _restore_init_backup(base, backup, old_manifest)


def _set_init_status(id_key: str, status: str,
                     error: str | None = None, log_tail: str | None = None) -> None:
    with INIT_BUILDS_LOCK:
        b = INIT_BUILDS.get(id_key)
        if b is not None:
            b["status"] = status
            if error is not None:
                b["error"] = error
            if log_tail is not None:
                b["log_tail"] = log_tail


# Ephemeral paths that init scripts typically dirty but that are
# NOT a real image change (package manager caches, logs, bind files
# managed by Docker) — without a filter e.g. a plain
# "apt-get update" or "pip download" would trigger an almost empty commit.
_EPHEMERAL_IMAGE_PATHS = (
    "/root/.cache", "/root/.pip", "/root/.npm",
    "/var/cache", "/var/log", "/var/tmp", "/var/lib/apt",
    "/root/.bash_history",
    "/etc/resolv.conf", "/etc/hostname", "/etc/hosts",
)


def _compact_cr_log(log: str) -> str:
    """Compress tqdm-\r progress updates (only the final state per line).

    Without compression the \r updates eat the last 4 KB of the
    log tail and hide the actual script output."""
    out = []
    for line in log.split("\n"):
        parts = [p for p in line.split("\r") if p]
        out.append(parts[-1] if parts else "")
    return "\n".join(out)


def _is_pycache_path(p: str) -> bool:
    """Python import artifact: .pyc file or __pycache__ directory
    (also newly CREATED ones, i.e. without trailing slash in the path)."""
    return p.endswith(".pyc") or "__pycache__" in p.split("/")


def _image_changes(container: str) -> list[str] | None:
    """Real image changes via docker diff (empty = image unchanged).

    Bind mount writes (the entire /workspace area) do NOT land in
    the image layer — the filter is a safeguard. Ephemeral paths
    (caches, logs, see _EPHEMERAL_IMAGE_PATHS) are ignored.
    Python import artifacts (__pycache__/.pyc) are NOT a real change:
    a plain file download via `python -c` would otherwise trigger a
    multi-GB commit of the entire base image. docker diff
    additionally marks the complete ancestor chain of changed paths
    as "C" — a "C" path containing only __pycache__ noise
    is thus noise as well.
    None = diff failed (→ defensively treated as "changed",
    i.e. don't skip the commit)."""
    proc = _docker("diff", container, check=False, timeout=60)
    if proc.returncode != 0:
        return None
    # line format: "A /path" (created), "C /path" (changed),
    # "D /path" (deleted)
    entries: list[tuple[str, str]] = []
    for line in proc.stdout.decode().splitlines():
        if not line or line[0] not in "ACD":
            continue
        p = line[1:].strip()
        if p:
            entries.append((line[0], p))
    pycache = {p for _, p in entries if _is_pycache_path(p)}
    out: list[str] = []
    for flag, p in entries:
        if not p or p == "/workspace" or p.startswith("/workspace/"):
            continue
        if any(p == e or p.startswith(e + "/") for e in _EPHEMERAL_IMAGE_PATHS):
            continue
        if _is_pycache_path(p):
            continue
        if flag == "C" and any(pc.startswith(p + "/") for pc in pycache):
            continue
        out.append(p)
    return out


def _do_init_build(id_key: str, course: int, task: int, init_hash: str,
                   image: str, deadline: str | None,
                   readonly_paths: list[str], hidden_paths: list[str],
                   folders: list[str]) -> None:
    """2-phase init build + cleanup of the old task image variants."""
    # Task save starts the spec build and the init build together: the init
    # build needs the spec image as its base → wait until that build is done.
    _set_init_status(id_key, "building", log_tail=f"Warte auf Image-Build {image} …")
    wait_spec_build(image)
    _do_init_build_core(id_key, course, task, init_hash, image, deadline,
                        readonly_paths, hidden_paths, folders)
    # Clean up AFTER the build (the build container is removed in finally
    # by then): every hash change (script edit, access layout change)
    # otherwise creates a new task image or an alias marker that is
    # never referenced again (pile-up).
    ref = task_image_ref(course, task, init_hash)
    if image_exists(ref) or task_image_alias(course, task, init_hash):
        try:
            remove_task_images(course, task, keep=ref)
        except Exception:  # noqa: BLE001 — cleanup must not break the build
            pass


def _do_init_build_core(id_key: str, course: int, task: int, init_hash: str,
                        image: str, deadline: str | None,
                        readonly_paths: list[str], hidden_paths: list[str],
                        folders: list[str]) -> None:
    """2-phase init build (see section header) + artifact collection.

    Shared time budget (config.INIT_TIMEOUT) for both phases;
    shared live log (separator line before phase 2). The 👤 script sources
    (.init.sh, .init_hidden.sh) are persisted in .private/ in start_init_build BEFORE the start
    (before snapshots contain them → rollback
    doesn't delete them).
    """
    ref = task_image_ref(course, task, init_hash)
    p1_ref = ref + "-p1"
    name = _init_container_name(course, task)
    base = asset_dir(course, task)
    priv_dir = base / ".private"
    tmp = _init_tmp_dir(course, task, init_hash)

    # Task lock BEFORE the before snapshot: the asset sync holds the same
    # lock during its write phase (asset_sync_lock) — so no
    # synced user file can land between the before and after snapshot
    # and wrongly end up as an init artifact (shared) in the manifest
    # (rollback case: be deleted as a "new file").
    tlock = _init_task_lock(course, task)
    tlock.acquire()
    # Clean sweep: old init artifacts gone (with backup) → manifest =
    # exactly the result of THIS build (see _prepare_init_cleansweep).
    # Runs under the task lock → no sync race while moving.
    old_manifest, backup = _prepare_init_cleansweep(base)
    before_meta = _asset_file_snapshot_meta(base)
    before_shared = set(before_meta)
    before_private = _dir_file_snapshot(priv_dir)
    with INIT_BUILDS_LOCK:
        b = INIT_BUILDS.get(id_key)
        if b is not None:
            b["_before_shared"] = before_shared
            b["_before_private"] = before_private
            b["_tmp"] = str(tmp)
            b["_p1_created"] = False
            b["_backup"] = str(backup) if backup else None
            b["_old_manifest"] = old_manifest
    _docker("rm", "-f", name, check=False, timeout=60)
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    # Lay out the task's folder structure in the host sources: the
    # ✏️ build environment is otherwise empty (fresh temp dir), and 🔒/👤
    # subfolders only exist if a sync has already written them.
    # This way .init.sh can also write into existing folders. Routing per
    # region; ancestors of a 👤 top do NOT stay in tmp (phase 1 must not
    # see the 👤 neighborhood — Docker creates the folder in phase 2
    # itself as mount parent).
    for d in sorted(folders):
        if any(d == hp or d.startswith(hp + "/") for hp in hidden_paths):
            target = priv_dir / d
        elif any(hp.startswith(d + "/") for hp in hidden_paths):
            continue
        elif any(d == rp or d.startswith(rp + "/") for rp in readonly_paths):
            target = base / d
        else:
            target = tmp / d
        target.mkdir(parents=True, exist_ok=True)

    # Ensure mount sources for all 🔒 top-level paths: if the
    # host source is missing, the rw mount would silently be omitted and
    # .init.sh would write into the temp dir — the artifacts would then be lost on
    # build cleanup (no mount, no manifest entry). A
    # file can't be at a missing location (not yet
    # synced) → creating a folder is the only sensible default.
    for rp in readonly_paths:
        src = base / rp
        if not src.exists():
            src.mkdir(parents=True, exist_ok=True)

    # Folder before snapshots AFTER laying out the folder structure
    # (tutor layout) + the mount sources: only folders that .init.sh
    # creates ITSELF end up as [init] folders in the manifest (diff to the
    # after snapshot) — the tutor layout doesn't count.
    before_dirs = _asset_dir_snapshot(base)
    before_tmp_dirs = _dir_snapshot(tmp)
    before_priv_dirs = _dir_snapshot(priv_dir)

    # Shared time budget for both phases
    deadline_ts = time.time() + config.INIT_TIMEOUT
    phase_logs: list[str] = []
    live_tail = {"cur": ""}
    last_live = 0.0

    def _live() -> None:
        # Live log for the UI — throttle: max. 1 update/s (combined tail)
        nonlocal last_live
        now = time.time()
        if now - last_live < 1.0:
            return
        last_live = now
        tail = ("\n".join(phase_logs + [live_tail["cur"]]))[-8000:]
        _set_init_status(id_key, "building", log_tail=tail)

    def _on_progress(tail: bytes) -> None:
        live_tail["cur"] = tail.decode(errors="replace")
        _live()

    # Committed task images keep the base image's ENTRYPOINT (build
    # containers run with --entrypoint /bin/sh, see _commit).
    entry_changes = _image_entry_changes(image)

    def _make_container(img: str, private_phase: bool) -> None:
        args = [
            "create",
            "--name", name,
            "--label", "aicampus.init-build=1",
            "--label", f"aicampus.task={course}/{task}",
            "--label", f"aicampus.task.hash={init_hash}",
        ]
        if deadline:
            args += ["--label", f"aicampus.task.deadline={deadline}"]
        ensure_network(INIT_NETWORK)
        args += ["--network", INIT_NETWORK, "--pids-limit", "1024",
                 "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m,mode=1777"]
        # ✏️ area = host temp dir (rw); 🔒 areas = shared asset dir
        # (rw, so .init.sh may write). 👤 paths ONLY in phase 2
        # (rw from the private region) — mount enforcement.
        # /tmp as tmpfs (like the student container): .init.sh scratch doesn't
        # land in the image commit (diff skip logic, see section header).
        args += ["-v", f"{_daemon_path(tmp.resolve())}:/workspace:rw"]
        for rp in readonly_paths:
            src = base / rp
            if src.is_file() or src.is_dir():
                args += ["-v", f"{_daemon_path(src.resolve())}:/workspace/{rp}:rw"]
        if private_phase:
            for hp in hidden_paths:
                src = priv_dir / hp
                src.parent.mkdir(parents=True, exist_ok=True)
                args += ["-v", f"{_daemon_path(src.resolve())}:/workspace/{hp}:rw"]
        args += ["-w", "/workspace", "--entrypoint", "/bin/sh",
                 img, "-c", "sleep infinity"]
        _docker(*args, timeout=120)
        _docker("start", name, timeout=60)

    def _commit(target_ref: str) -> None:
        # docker commit does NOT support label flags — the cleanup labels
        # (aicampus.task, .hash, .deadline) come as create labels of the
        # build container and are inherited by the commit.
        _docker("stop", name, timeout=60)
        _docker("commit", "--change", 'CMD ["sleep", "infinity"]',
                *entry_changes, name, target_ref, timeout=600)

    def _run_script(script_name: str) -> str:
        left = int(deadline_ts - time.time())
        if left <= 0:
            raise DockerError(
                f"Init-Timeout ({config.INIT_TIMEOUT} s gesamt) — das "
                "Zeitbudget ist aufgebraucht", 504)
        # stdbuf: bash/echo buffer stdout in blocks on pipes (docker
        # exec socket) — without line buffering the init output would only appear
        # at exit and the live log in the UI would stay empty.
        _init_cmd = (
            f"if command -v stdbuf >/dev/null 2>&1; then "
            f"exec stdbuf -oL -eL bash /workspace/{script_name}; "
            f"else exec bash /workspace/{script_name}; fi"
        )
        code, out_b, err_b, timed_out = _run_capped(
            ["docker", "exec", "-i", "-w", "/workspace", name, "bash", "-c",
             _init_cmd],
            timeout=left, cap=2_000_000,
            on_progress=_on_progress,
        )
        log = (out_b + b"\n" + err_b).decode(errors="replace")
        if timed_out:
            raise DockerError(
                f"Init-Timeout ({config.INIT_TIMEOUT} s gesamt) — "
                "Init-Skript läuft zu lang, der Build wurde abgebrochen", 504)
        if code != 0:
            raise DockerError(
                f"{script_name} beendet mit Exit-Code {code}: {log[-500:]}", 500)
        return log

    try:
        init_p = priv_dir / ".init.sh"
        priv_p = priv_dir / ".init_hidden.sh"
        has_p1 = init_p.is_file()
        has_p2 = priv_p.is_file()
        if not has_p1 and not has_p2:
            # scripts were deleted during the build (sync race) →
            # abort cleanly; no "failed", since no error occurred.
            _set_init_status(
                id_key, "none",
                log_tail=".init.sh/.init_hidden.sh nicht mehr vorhanden — "
                         "Build abgebrochen.")
            # restore pre-build state (clean sweep was already
            # performed) → no artifacts lost.
            _restore_init_backup(base, backup, old_manifest)
            return

        # ── Phase 1: .init.sh (public: may write to ✏️+🔒, NOT to 👤) ──
        p1_ref_image: str | None = None   # phase-1 commit (only if needed)
        if has_p1:
            _make_container(image, private_phase=False)
            shutil.copy2(init_p, tmp / ".init.sh")
            phase_logs.append(_compact_cr_log(_run_script(".init.sh")))
            # Commit ONLY on real image changes (installing packages
            # etc.) — plain file downloads into /workspace (bind mounts)
            # leave the image unchanged (see _image_changes).
            changes = _image_changes(name)
            if changes is None or changes:
                # Commit: phase-2 intermediate image OR directly final image
                _commit(p1_ref if has_p2 else ref)
                if has_p2:
                    p1_ref_image = p1_ref
                    with INIT_BUILDS_LOCK:
                        b = INIT_BUILDS.get(id_key)
                        if b is not None:
                            b["_p1_created"] = True
            else:
                phase_logs.append("(Keine Image-Änderungen — Commit übersprungen.)")
            _docker("rm", "-f", name, check=False, timeout=60)

        # ── Phase 2: .init_hidden.sh (👤, from the phase-1 commit) ──
        if has_p2:
            live_tail["cur"] = "\n── .init_hidden.sh ──\n"
            phase_logs.append("── .init_hidden.sh ──")
            _make_container(p1_ref_image or image, private_phase=True)
            shutil.copy2(priv_p, tmp / ".init_hidden.sh")
            phase_logs.append(_compact_cr_log(_run_script(".init_hidden.sh")))
            changes = _image_changes(name)
            if changes is None or changes:
                _commit(ref)
            elif p1_ref_image:
                # Phase 2 didn't change the image → take the phase-1 image
                # as the final image (tag instead of a new commit).
                _docker("tag", p1_ref, ref, timeout=60)
                phase_logs.append(
                    "(Keine Image-Änderungen — Phasen-1-Image wird verwendet.)")

        # ── Secure the ref: commit missing (image unchanged) → alias marker ──
        if not image_exists(ref):
            # No phase changed the image (e.g. only file downloads
            # into /workspace) → task image = base image. A marker in the
            # asset dir documents that (no alias tag anymore: it would
            # show up in docker images as a full-size line); containers
            # run directly on the base image.
            alias_dir = base / ".init_alias"
            alias_dir.mkdir(parents=True, exist_ok=True)
            (alias_dir / init_hash).write_text(image, encoding="utf-8")
            phase_logs.append(
                "(Keine Image-Änderungen — Task-Image ist das "
                "Basis-Image.)")

        # ── Collect artifacts + write manifest ──
        # Manifest = exactly the result of THIS build: old artifacts
        # were cleaned-swept beforehand (see _prepare_init_cleansweep) →
        # everything that is new/changed now comes from this run,
        # and whatever is no longer produced is gone.
        after_meta = _asset_file_snapshot_meta(base)
        after_private = _dir_file_snapshot(priv_dir)
        after_dirs = _asset_dir_snapshot(base)
        after_priv_dirs = _dir_snapshot(priv_dir)
        mount_paths = list(readonly_paths) + list(hidden_paths)
        # ✏️ writers = temp dir contents (minus scripts; mount overlays
        # don't physically exist there — filter as a safeguard).
        seed: set[str] = set()
        seed_dirs: set[str] = set()
        for p in tmp.rglob("*"):
            rel = str(p.relative_to(tmp))
            if any(rel == m or rel.startswith(m + "/") for m in mount_paths):
                continue
            if p.is_file():
                if rel in (".init.sh", ".init_hidden.sh"):
                    continue
                seed.add(rel)
            elif p.is_dir():
                seed_dirs.add(rel)
        seeds_dir = base / ".seeds"
        seeds_dir.mkdir(parents=True, exist_ok=True)
        for rel in sorted(seed):
            src = tmp / rel
            dst = seeds_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
        # Also create empty seed folders (exist_ok: folders with
        # files were already created above) → .seeds mirrors the
        # init structure exactly, including empty directories.
        for rel in sorted(seed_dirs):
            (seeds_dir / rel).mkdir(parents=True, exist_ok=True)
        # .seeds = exactly the result of this build: delete older seeds of earlier
        # builds (they would otherwise keep flowing into fresh student
        # volumes without being visible in the tree).
        for rel in sorted(_dir_file_snapshot(seeds_dir) - seed):
            (seeds_dir / rel).unlink(missing_ok=True)
        # private = write diff: old artifacts were clean-swept, the
        # script sources .init.sh/.init_hidden.sh are in the before snapshot
        # (persisted BEFORE the build) → diff = exactly the new artifacts.
        private = sorted(after_private - before_private)
        # shared = new/changed since the before snapshot (after the
        # clean sweep): unchanged task files of the sync drop out,
        # overwritten task files (path collision) → init wins →
        # read-only.
        shared = sorted(p for p, m in after_meta.items()
                        if before_meta.get(p) != m)
        # [init] folders = before/after diff per store: exactly the folders
        # that .init.sh created (incl. empty ones). Access inherits the
        # target folder (store): shared→🔒, seed→✏️ (root), private→👤.
        shared_dirs = sorted(after_dirs - before_dirs)
        seed_dirs = sorted(seed_dirs - before_tmp_dirs)
        private_dirs = sorted(after_priv_dirs - before_priv_dirs)
        manifest = {
            "shared": shared,
            "seed": sorted(seed),
            "private": private,
            "shared_dirs": shared_dirs,
            "seed_dirs": seed_dirs,
            "private_dirs": private_dirs,
        }
        (base / INIT_MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=1, ensure_ascii=False),
            encoding="utf-8")
        # Build successful → discard clean sweep backup.
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
        _set_init_status(id_key, "ready",
                         log_tail=("\n".join(phase_logs))[-4000:])
    except Exception as e:  # noqa: BLE001 — build thread must never die
        # Rollback: new files in shared + private region, temp dir,
        # phase-1 intermediate image, clean sweep backup + old manifest.
        _cleanup_init_writes(base, before_shared, before_private, tmp,
                             backup=backup, old_manifest=old_manifest)
        with INIT_BUILDS_LOCK:
            b = INIT_BUILDS.get(id_key)
            if b is not None and b.get("_p1_created"):
                _docker("rmi", "-f", p1_ref, check=False, timeout=60)
        _set_init_status(id_key, "failed", error=str(e)[:1000])
    finally:
        _docker("rm", "-f", name, check=False, timeout=60)
        shutil.rmtree(tmp, ignore_errors=True)
        tlock.release()


def _persist_init_scripts(course: int, task: int,
                          init_b64: str | None,
                          init_private_b64: str | None) -> None:
    """Persist 👤 script sources (.init.sh, .init_hidden.sh) in the private region
    — they are hidden (not part of the asset sync) and come
    ONLY via init request from the backend (b64).

    RUNS BEFORE the task_has_init check in start_init_build (the sources
    must exist before the check sees them). None → remove old file
    (task no longer has the script). Legacy names are cleaned up
    too, so old orphans don't fool task_has_init.
    """
    base = asset_dir(course, task)
    priv_dir = base / ".private"
    try:
        priv_dir.mkdir(parents=True, exist_ok=True)
        for name, b64 in ((".init.sh", init_b64),
                          (".init_hidden.sh", init_private_b64)):
            if b64 is not None:
                (priv_dir / name).write_bytes(base64.b64decode(str(b64)))
            else:
                (priv_dir / name).unlink(missing_ok=True)
        (base / "init.sh").unlink(missing_ok=True)
        (priv_dir / "init_private.sh").unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        raise DockerError(f"Init-Skripte konnten nicht persistiert werden: {e}")


def start_init_build(course: int, task: int, init_hash: str, image: str,
                     deadline: str | None = None,
                     readonly_paths: list[str] | None = None,
                     hidden_paths: list[str] | None = None,
                     init_b64: str | None = None,
                     init_private_b64: str | None = None,
                     folders: list[str] | None = None,
                     force: bool = False) -> dict:
    """Start task image build (idempotent: present → ready).

    force=True skips the existence check (manual "Sync & Init"):
    the script runs completely anew and the old init artifacts are
    deleted + regenerated (clean sweep in the build core).
    """
    _persist_init_scripts(course, task, init_b64, init_private_b64)
    if not task_has_init(course, task):
        return {"status": "none"}
    ref = task_image_ref(course, task, init_hash)
    if not force and (
            image_exists(ref) or task_image_alias(course, task, init_hash)):
        return {"status": "ready", "ref": ref}
    id_key = _init_id(course, task, init_hash)
    with INIT_BUILDS_LOCK:
        b = INIT_BUILDS.get(id_key)
        if b and b["status"] == "building":
            return {"status": "building", "ref": ref,
                    "log_tail": (b.get("log_tail") or "")[-2000:]}
        INIT_BUILDS[id_key] = {"status": "building", "start": time.time(),
                               "error": None, "log_tail": ""}
    threading.Thread(
        target=_do_init_build,
        args=(id_key, course, task, init_hash, image, deadline,
              list(readonly_paths or []), list(hidden_paths or []),
              list(folders or [])),
        daemon=True).start()
    return {"status": "building", "ref": ref}


def init_build_status(course: int, task: int, init_hash: str) -> dict:
    """Status: none (no init script) | ready | building | failed | idle."""
    if not task_has_init(course, task):
        return {"status": "none"}
    ref = task_image_ref(course, task, init_hash)
    id_key = _init_id(course, task, init_hash)
    if image_exists(ref) or task_image_alias(course, task, init_hash):
        # final log tail (if still in memory) — the UI keeps showing it
        # after the build as well.
        with INIT_BUILDS_LOCK:
            tail = (INIT_BUILDS.get(id_key) or {}).get("log_tail") or ""
        out = {"status": "ready", "ref": ref}
        if tail:
            out["log_tail"] = tail[-2000:]
        return out
    with INIT_BUILDS_LOCK:
        b = dict(INIT_BUILDS.get(id_key) or {})
    if b.get("status") == "building":
        return {"status": "building", "ref": ref,
                "log_tail": (b.get("log_tail") or "")[-2000:]}
    if b.get("status") == "failed":
        return {"status": "failed", "ref": ref,
                "error": b.get("error") or "Unbekannter Fehler"}
    return {"status": "idle", "ref": ref}


# Max. file size for reading from the agent region (5 MB, base64-
# encoded response ≈ 6.7 MB) — matches the editor limit.
_ARTIFACT_FILE_MAX_BYTES = 5 * 1024 * 1024


def init_artifacts(course: int, task: int, scope: str = "all") -> dict:
    """Init artifacts per scope (shared|seed|private|all) — from the
    manifest, sizes from disk.

    Paths are workspace-relative (the target path in the tutor/grading tree):
    shared → asset_dir/<path>, seed → .seeds/<path>, private → .private/<path>.
    Returns {files: [...], dirs: [...]} — dirs = folders that .init.sh
    created in the last build (manifest before/after diff, incl. empty ones).
    """
    if scope not in ("shared", "seed", "private", "all"):
        raise DockerError("scope muss shared|seed|private|all sein", 400)
    base = asset_dir(course, task)
    manifest = _read_init_manifest(base)
    scopes = ("shared", "seed", "private") if scope == "all" else (scope,)
    stores = {"shared": base, "seed": base / ".seeds",
              "private": base / ".private"}
    files = []
    dirs = []
    for sc in scopes:
        for rel in sorted(manifest.get(sc, set())):
            if any(x in ("", ".", "..") for x in rel.split("/")):
                continue
            p = stores[sc] / rel
            if not p.is_file():
                continue
            try:
                with open(p, "rb") as fh:
                    head = fh.read(1024)
            except OSError:
                continue
            files.append({
                "path": rel,
                "size": p.stat().st_size,
                "is_binary": b"\x00" in head,
                "scope": sc,
            })
        for rel in sorted(manifest.get(f"{sc}_dirs", set())):
            if any(x in ("", ".", "..") for x in rel.split("/")):
                continue
            p = stores[sc] / rel
            if not p.is_dir():
                continue
            dirs.append({"path": rel, "scope": sc})
    return {"files": files, "dirs": dirs}


def init_artifact_file(course: int, task: int, scope: str,
                       path: str) -> tuple[int, bytes]:
    """Content of an init artifact (binary-safe, 5 MB cap)."""
    if scope not in ("shared", "seed", "private"):
        raise DockerError("scope muss shared|seed|private sein", 400)
    p_rel = str(path).replace("\\", "/").lstrip("/")
    if not p_rel or any(x in ("", "..") for x in p_rel.split("/")):
        raise DockerError("Ungültiger Dateipfad", 400)
    base = asset_dir(course, task)
    if p_rel not in _read_init_manifest(base).get(scope, set()):
        raise DockerError("Datei nicht als Init-Artefakt gelistet", 404)
    target = ({"shared": base, "seed": base / ".seeds",
               "private": base / ".private"}[scope]) / p_rel
    _check_under(base, target)
    if not target.is_file():
        raise DockerError("Init-Artefakt nicht auf Disk gefunden", 404)
    size = target.stat().st_size
    if size > _ARTIFACT_FILE_MAX_BYTES:
        raise DockerError("Datei zu groß (max. 5 MB)", 413)
    return size, target.read_bytes()


def remove_init_artifact(course: int, task: int, relpath: str) -> dict:
    """Remove manifest entry (shared/seed/private) + file.

    Healing for disguised task files: an upload that was synced during a
    running init build wrongly landed in the manifest (the after snapshot
    captured the synced file). The next init build rewrites the manifest;
    files that .init.sh really produces are created again on rebuild
    (and listed anew).
    """
    p_rel = str(relpath or "").replace("\\", "/").lstrip("/")
    if not p_rel or any(x in ("", "..") for x in p_rel.split("/")):
        raise DockerError("Ungültiger Dateipfad", 400)
    base = asset_dir(course, task)
    m = base / INIT_MANIFEST_NAME
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    stores = {"shared": base, "seed": base / ".seeds",
              "private": base / ".private"}
    removed = []
    for scope, store in stores.items():
        entries = data.get(scope) or []
        if p_rel in entries:
            data[scope] = [x for x in entries if x != p_rel]
            target = store / p_rel
            _check_under(base, target)
            target.unlink(missing_ok=True)
            removed.append(scope)
    if not removed:
        raise DockerError("Pfad ist nicht als Init-Artefakt gelistet", 404)
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(json.dumps(data, indent=1, ensure_ascii=False),
                 encoding="utf-8")
    return {"ok": True, "removed": removed}


def seed_volume(key: str, course: int, task: int) -> int:
    """Fill a fresh student volume with the ✏️ init artifact seeds (.seeds/).

    Called on workspace_create BEFORE the starter files — on
    collision the starter files win (they are copied after the
    seeds). Returns the number of copied files.
    """
    base = asset_dir(course, task)
    manifest = _read_init_manifest(base)
    seed_paths = manifest.get("seed") or set()
    if not seed_paths:
        return 0
    with tempfile.TemporaryDirectory(prefix="aicampus-seeds-") as tmp:
        n = 0
        for rel in sorted(seed_paths):
            if any(x in ("", "..") for x in rel.split("/")):
                continue
            src = base / ".seeds" / rel
            if not src.is_file():
                continue
            target = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(src, target)
            n += 1
        if n == 0:
            return 0
        # All in one go: docker cp (source ending in / → copy contents)
        _docker("cp", tmp + "/.", f"{container_name(key)}:/workspace", timeout=300)
    return n


def stop_init_build(course: int, task: int, init_hash: str) -> dict:
    """Abort active init build (docker rm -f) + roll back init
    writes (shared/private diffs, temp dir, phase-1 image)."""
    id_key = _init_id(course, task, init_hash)
    with INIT_BUILDS_LOCK:
        b = INIT_BUILDS.get(id_key)
        building = bool(b and b["status"] == "building")
        before_shared = b.get("_before_shared") if b else None
        before_private = b.get("_before_private") if b else None
        tmp_s = b.get("_tmp") if b else None
        backup_s = b.get("_backup") if b else None
        old_manifest = b.get("_old_manifest") if b else None
        p1_created = bool(b and b.get("_p1_created"))
    if not building:
        return {"ok": False, "message": "Kein Init-Build aktiv"}
    base = asset_dir(course, task)
    _docker("rm", "-f", _init_container_name(course, task), check=False, timeout=60)
    if p1_created:
        _docker("rmi", "-f", task_image_ref(course, task, init_hash) + "-p1",
                check=False, timeout=60)
    if isinstance(before_shared, set) and isinstance(before_private, set):
        tmp = Path(tmp_s) if tmp_s else _init_tmp_dir(course, task, init_hash)
        _cleanup_init_writes(
            base, before_shared, before_private, tmp,
            backup=Path(backup_s) if backup_s else None,
            old_manifest=old_manifest)
    _set_init_status(id_key, "failed", error="Build manuell abgebrochen")
    return {"ok": True}


def remove_task_images(course: int, task: int,
                       keep: str | None = None) -> list[str]:
    """Delete all task images of the task (label filter + namespace,
    force) as well as old alias markers (image commit skip builds).
    `keep` (current task image ref) is kept — as is the marker
    of the corresponding hash."""
    proc = _docker("images", "--filter", f"label=aicampus.task={course}/{task}",
                   "--format", "{{.Repository}}:{{.Tag}}", check=False, timeout=30)
    refs = [l.strip() for l in proc.stdout.decode().splitlines() if l.strip()]
    # legacy: alias tags on the base image (before the marker switch)
    # do NOT inherit task labels — additionally catch via namespace (only
    # the tag is removed, the base image stays via its own tags).
    proc = _docker("images", "--filter",
                   f"reference=aicampus/task/{course}-{task}:*",
                   "--format", "{{.Repository}}:{{.Tag}}", check=False,
                   timeout=30)
    for l in proc.stdout.decode().splitlines():
        l = l.strip()
        if l and l not in refs:
            refs.append(l)
    removed = []
    for ref in refs:
        if keep and ref == keep:
            continue
        p = _docker("rmi", "-f", ref, check=False, timeout=120)
        err = p.stderr.decode(errors="replace")
        if p.returncode == 0 or "No such image" in err:
            removed.append(ref)
    # clean alias markers (reserved, hence not touched by the sync purge) with
    # the same lifecycle.
    keep_hash = keep.rsplit(":", 1)[-1] if keep else None
    alias_dir = asset_dir(course, task) / ".init_alias"
    try:
        if alias_dir.is_dir():
            for p in alias_dir.iterdir():
                if p.is_file() and p.name != keep_hash:
                    p.unlink(missing_ok=True)
    except OSError:
        pass
    return removed


def cull_deadline_images() -> int:
    """Clean task images with an expired deadline (lazy, reaper loop).

    Only images without (running or stopped) usage; the rest is checked again
    in the next pass. Errors are silently swallowed.
    """
    proc = _docker("images", "--filter", "label=aicampus.task.deadline",
                   "--format", "{{.Repository}}:{{.Tag}}", check=False, timeout=30)
    refs = [l.strip() for l in proc.stdout.decode().splitlines() if l.strip()]
    if not refs:
        return 0
    proc = _docker("image", "inspect",
                   "--format", '{{index .Config.Labels "aicampus.task.deadline"}}',
                   *refs, check=False, timeout=30)
    removed = 0
    now = time.time()
    for ref, line in zip(refs, proc.stdout.decode().splitlines()):
        deadline = line.strip()
        if not deadline or deadline == "<no value>":
            continue
        try:
            dl = datetime.fromisoformat(deadline)
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if dl.timestamp() > now:
            continue
        usage = _docker("ps", "-a", "--filter", f"ancestor={ref}",
                        "--format", "{{.ID}}", check=False, timeout=30)
        if usage.stdout.decode().strip():
            continue  # still in use → next pass
        if _docker("rmi", ref, check=False, timeout=60).returncode == 0:
            removed += 1
    return removed


def prune_after_spec_build() -> None:
    """Full cleanup after a successful spec build.

    Both build paths leave leftovers: BuildKit → build cache, legacy
    builder → untagged intermediate images. The new image is tagged, and
    artifacts still in use (containers, parallel builds) are
    automatically protected by Docker.
    """
    try:
        _docker("builder", "prune", "-f", check=False, timeout=300)
        _docker("image", "prune", "-f", check=False, timeout=300)
    except Exception:  # noqa: BLE001
        pass


def prune_build_artifacts() -> None:
    """Periodic (reaper) cleanup, deliberately moderate.

    - Build cache: only entries older than 24 h (fresh dev/compose
      rebuilds stay fast).
    - Dangling images: only older than 1 h (fresh, briefly
      untagged task commits stay untouched).
    """
    try:
        _docker("builder", "prune", "-f", "--filter", "until=24h",
                check=False, timeout=300)
        _docker("image", "prune", "-f", "--filter", "until=1h",
                check=False, timeout=300)
    except Exception:  # noqa: BLE001
        pass
