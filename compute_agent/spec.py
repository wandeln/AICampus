"""
Workspace spec (JSON dict) — parsing & validation.

Since the switch to the script model the spec is deliberately small
("slim spec"): run/test/verify commands, packages, environment vars and
additional mounts no longer exist — the task scripts handle that
(`run.sh`, `test.sh`, `.init.sh`), which live as files in the
task (🔒 scripts mounted read-only, 👤 scripts never in the
student container).

AICampus injects the concrete container IMAGE (from the task's image
spec) into `image` and — if the task has init scripts — the
task image reference into `task_image` (built by the agent via init-build).
GPU capability follows from the compute engine: AICampus injects the
engine rule into `gpus` ("all" | "none" | [int, …]).

`readonly_paths`: top-level paths of access class 🔒 (files or
folders) — each is mounted read-only from the shared asset directory to
/workspace/<path> (one copy for all students of the task).
"""

import re

from . import config


class SpecError(Exception):
    """Invalid workspace spec (message is suitable for the UI)."""


ALLOWED_KEYS = {
    "image", "task_image", "limits", "timeout", "gpus",
    "internet", "only_host", "idle_timeout", "main_file", "readonly_paths", "disk_quota_mb",
}

_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_MEM_RE = re.compile(r"^\d+(\.\d+)?[bkmg]?$", re.IGNORECASE)


def _str(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{field} muss ein (nicht leerer) String sein")
    return value.strip()


def _bool(value, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0"):
        return value.strip().lower() in ("true", "1")
    raise SpecError(f"{field} muss true/false sein")


def _int(value, field: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpecError(f"{field} muss eine ganze Zahl sein")
    v = int(value)
    if not (lo <= v <= hi):
        raise SpecError(f"{field} muss zwischen {lo} und {hi} liegen")
    return v


def _gpus(value, field: str = "gpus") -> str | list[int] | None:
    """GPU mode of the engine: "all" | "none" | list of GPU numbers.

    None = not set (AICampus injects the engine rule; default without
    injection is "none" — no GPU).
    """
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("all", "none"):
            return s
        raise SpecError(f"{field}: String muss \u201eall\u201c oder \u201enone\u201c sein")
    if isinstance(value, list):
        out = []
        for v in value:
            if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= 128):
                raise SpecError(f"{field}: Einträge müssen GPU-Nummern (0..128) sein")
            out.append(v)
        return sorted(set(out))
    raise SpecError(f"{field}: muss \u201eall\u201c, \u201enone\u201c oder eine GPU-Nummern-Liste sein")


def _readonly_paths(value) -> list[str]:
    """Read-only access class paths (🔒, top-level): list of relative
    paths (files OR folders) — one ro bind mount each from the
    asset directory to /workspace/<path>."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 100:
        raise SpecError("readonly_paths muss eine String-Liste sein")
    out = []
    for v in value:
        if not isinstance(v, str):
            raise SpecError("readonly_paths: Einträge müssen Strings sein")
        p = v.strip().replace("\\", "/").lstrip("/")
        if not p or p == "." or any(x in ("", ".", "..") for x in p.split("/")):
            raise SpecError(f"readonly_paths: ungültiger Pfad {v!r}")
        if p not in out:
            out.append(p)
    return sorted(out)


def _limits(value, field: str = "limits") -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SpecError(f"{field} muss ein Mapping {{cpu, memory}} sein")
    out = {}
    cpu = value.get("cpu")
    if cpu is not None:
        if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not (0 < float(cpu) <= 32):
            raise SpecError(f"{field}.cpu muss eine Zahl > 0 (max. 32) sein")
        out["cpu"] = float(cpu)
    mem = value.get("memory")
    if mem is not None:
        if isinstance(mem, (int, float)) and not isinstance(mem, bool):
            mem = str(mem)
        mem = _str(mem, f"{field}.memory").lower().replace(" ", "")
        if not _MEM_RE.match(mem):
            raise SpecError(f"{field}.memory: Format z.B. '512m', '4g', '2g'")
        out["memory"] = mem
    return out


def parse_spec(spec) -> dict:
    """Validate & normalize slim spec (dict).

    Returns a dict with guaranteed present, clean keys:
    image, task_image, working_dir, limits, timeout, gpus, internet,
    only_host, idle_timeout, main_file, readonly_paths, disk_quota_mb. (`image` is required,
    `task_image`, `main_file` and `disk_quota_mb` optional — the image
    is injected by AICampus from the task's image spec.)
    """
    if spec is None:
        spec = {}
    if not isinstance(spec, dict):
        raise SpecError(
            "Spec muss ein JSON-Object sein (die alte YAML-Spec wird "
            "nicht mehr unterstützt)")

    # Removed with the subdomain preview (apps run on /) — old
    # instances may still send the key shortly after the update:
    # silently ignore instead of breaking all workspaces hard.
    spec = {k: v for k, v in spec.items() if k != "preview_root_ports"}

    unknown = set(spec) - ALLOWED_KEYS
    if unknown:
        raise SpecError(f"Unbekannte Key(s): {', '.join(sorted(unknown))}")

    image = spec.get("image")
    image = _str(image, "image") if image is not None else None
    if image is None:
        raise SpecError(
            "image fehlt (wird normalerweise von AICampus aus der "
            "Image-Spec der Aufgabe injiziert)")
    if image.startswith("/") or ".." in image:
        raise SpecError("image: Host-Pfade sind nicht erlaubt")

    task_image = spec.get("task_image")
    task_image = _str(task_image, "task_image") if task_image is not None else None
    if task_image is not None and (task_image.startswith("/") or ".." in task_image):
        raise SpecError("task_image: Host-Pfade sind nicht erlaubt")

    limits = _limits(spec.get("limits"))
    timeout = _int(spec.get("timeout", config.DEFAULT_TIMEOUT),
                   "timeout", 1, config.MAX_TIMEOUT)

    # GPU rule of the engine ("gpus", injected by AICampus). Without injection:
    # no GPU — the capability always follows from the compute engine.
    gpus = _gpus(spec.get("gpus"))
    if gpus is None:
        gpus = "none"

    # main_file: editor entry point (optional; relative to the workspace)
    main_file = spec.get("main_file")
    main_file = _str(main_file, "main_file") if main_file is not None else None
    if main_file is not None:
        if main_file.startswith("/") or ".." in main_file.split("/"):
            raise SpecError("main_file muss ein relativer Pfad sein (kein ..)")

    readonly_paths = _readonly_paths(spec.get("readonly_paths"))

    # only_host: the network reaches nothing but https://<only_host> (AI chat)
    only_host = spec.get("only_host")
    if only_host is not None:
        only_host = _str(only_host, "only_host").lower()
        if not _HOST_RE.match(only_host):
            raise SpecError("only_host muss ein Hostname sein")

    # Disk quota of the student volume in MB (0 = no limit → None).
    disk_quota_mb = None
    if spec.get("disk_quota_mb") is not None:
        disk_quota_mb = _int(spec["disk_quota_mb"], "disk_quota_mb",
                             0, 1 << 40)  # no practical upper bound
        if disk_quota_mb == 0:
            disk_quota_mb = None

    return {
        "image": image,
        "task_image": task_image,
        "working_dir": "/workspace",
        "limits": limits,
        "timeout": timeout,
        "gpus": gpus,
        "internet": _bool(spec.get("internet", False), "internet"),
        "only_host": only_host,
        # seconds without activity until the container is removed (None = IDLE_TIMEOUT)
        "idle_timeout": (_int(spec["idle_timeout"], "idle_timeout", 60, 86400)
                         if spec.get("idle_timeout") is not None else None),
        "main_file": main_file,
        "readonly_paths": readonly_paths,
        "disk_quota_mb": disk_quota_mb,
    }
