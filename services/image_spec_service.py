"""
Image spec service: storage & resolution of the image "recipes".

Format since 2026-09-18: the spec is a PURE DOCKERFILE (DB column
`dockerfile`), the name (slug) sits next to it as its own DB column.
No YAML wrapper, no variants, no gpu_mode (GPU rules belong
to the compute engine).

- Scope: "global" (admin) or course (prof); (scope, name) is unique.
- Validation/hashing live in the shared module compute_agent.image_spec
  (same logic as in the agent — one source for both sides).
- resolve_task_image: task → concrete image reference injected into the
  workspace spec (no-op spec → base image directly).
"""

import json
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from compute_agent.image_spec import (
    ImageSpecError as _AgentImageSpecError,
    base_image as _df_base_image,
    image_tags as _df_image_tags,
    name_ok as _name_ok,
    validate as _df_validate,
)
from database.models import ImageSpec, Task
from services import notifications
from services.i18n import tr


class ImageSpecError(Exception):
    """Invalid/missing image spec (message is suitable for the UI)."""


# Curated global seed specs: examples for typical course environments,
# all derived from public base images (the complete environment
# is visible transparently in the Dockerfile).
SEED_GLOBAL_SPECS: list[tuple[str, str]] = [
    ("python-ml",
     "FROM python:3.11-slim\n"
     "\n"
     "ENV PYTHONUNBUFFERED=1 \\\n"
     "    PIP_NO_CACHE_DIR=1\n"
     "\n"
     "RUN pip install --no-cache-dir \\\n"
     "    numpy==1.26.4 \\\n"
     "    pandas==2.2.2 \\\n"
     "    scikit-learn==1.5.1 \\\n"
     "    matplotlib==3.9.2 \\\n"
     "    requests==2.32.3 \\\n"
     "    torch==2.4.1 \\\n"
     "    torchvision==0.19.1 \\\n"
     "    pytest==8.3.1\n"
     "\n"
     "WORKDIR /workspace\n"
     "\n"
     'CMD ["python"]\n'),
    ("cpp",
     "FROM debian:bookworm-slim\n"
     "\n"
     "ENV DEBIAN_FRONTEND=noninteractive \\\n"
     "    TZ=UTC\n"
     "\n"
     "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
     "        build-essential \\\n"
     "        gcc g++ \\\n"
     "        clang lld \\\n"
     "        make cmake ninja-build \\\n"
     "        gdb \\\n"
     "        pkg-config \\\n"
     "        # GL/X11 headers for graphics tasks (GLFW/SDL2/OpenGL)\n"
     "        libgl1-mesa-dev libglu1-mesa-dev \\\n"
     "        libx11-dev libxext-dev libxrandr-dev libxinerama-dev \\\n"
     "        libwayland-dev libegl-dev \\\n"
     "        libglfw3-dev libsdl2-dev \\\n"
     "        libasound2-dev \\\n"
     "        # Headless X for windowed tasks: xvfb-run ./solution\n"
     "        xvfb \\\n"
     "    && rm -rf /var/lib/apt/lists/*\n"
     "\n"
     "WORKDIR /workspace\n"
     "\n"
     'CMD ["bash"]\n'),
    ("asm",
     "FROM debian:bookworm-slim\n"
     "\n"
     "ENV DEBIAN_FRONTEND=noninteractive \\\n"
     "    TZ=UTC\n"
     "\n"
     "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
     "        nasm \\\n"
     "        yasm \\\n"
     "        binutils \\\n"
     "        gcc libc6-dev \\\n"
     "        make \\\n"
     "        gdb \\\n"
     "    && rm -rf /var/lib/apt/lists/*\n"
     "\n"
     "WORKDIR /workspace\n"
     "\n"
     'CMD ["bash"]\n'),
    ("server",
     "FROM debian:bookworm-slim\n"
     "\n"
     "ENV DEBIAN_FRONTEND=noninteractive \\\n"
     "    TZ=UTC\n"
     "\n"
     "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
     "        nginx \\\n"
     "        openssh-server \\\n"
     "        bind9 bind9utils \\\n"
     "        ufw \\\n"
     "        curl ca-certificates \\\n"
     "        net-tools iproute2 procps \\\n"
     "        dnsutils iputils-ping \\\n"
     "        openssl \\\n"
     "    && rm -rf /var/lib/apt/lists/* \\\n"
     "    && mkdir -p /run/sshd \\\n"
     "    # Host keys pre-generated so that `service ssh start` runs immediately\n"
     "    && ssh-keygen -A\n"
     "\n"
     "WORKDIR /workspace\n"
     "\n"
     'CMD ["bash"]\n'),
]


def seed_global_specs(session: Session) -> int:
    """Kuratierte globale Seed-Specs anlegen (idempotent)."""
    n = 0
    for name, dockerfile in SEED_GLOBAL_SPECS:
        exists = session.exec(
            select(ImageSpec).where(
                ImageSpec.scope == "global", ImageSpec.name == name
            )
        ).first()
        if exists:
            continue
        session.add(ImageSpec(
            scope="global",
            name=name,
            dockerfile=dockerfile,
            created_by=None,
        ))
        n += 1
    if n:
        session.commit()
    return n


# ── Lesen ─────────────────────────────────────────────────────────


def spec_info(row: ImageSpec) -> dict:
    """UI-suitable info dict (base/tags derived from the Dockerfile)."""
    try:
        _df_validate(row.dockerfile)
        base = _df_base_image(row.dockerfile)
        tags = _df_image_tags(row.name, row.dockerfile)
    except _AgentImageSpecError:
        base, tags = "", []
    return {
        "id": row.id,
        "scope": row.scope,
        "name": row.name,
        "base": base,
        "dockerfile": row.dockerfile,
        "tags": tags,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def list_specs(session: Session, course_id: Optional[int] = None) -> list[dict]:
    """Globale Specs + (falls Kurs) Kurs-Specs — Kurs zuerst, dann global."""
    scopes = ["global"]
    if course_id is not None:
        scopes.insert(0, str(course_id))
    rows = session.exec(
        select(ImageSpec).where(ImageSpec.scope.in_(scopes))  # type: ignore[attr-defined]
    ).all()
    rows = sorted(rows, key=lambda r: (0 if r.scope != "global" else 1, r.name))
    return [spec_info(r) for r in rows]


def resolve_spec(session: Session, course_id: Optional[int],
                 name: str) -> Optional[ImageSpec]:
    """Course scope beats global (same name → course spec wins)."""
    if course_id is not None:
        row = session.exec(
            select(ImageSpec).where(
                ImageSpec.scope == str(course_id), ImageSpec.name == name
            )
        ).first()
        if row is not None:
            return row
    return session.exec(
        select(ImageSpec).where(
            ImageSpec.scope == "global", ImageSpec.name == name
        )
    ).first()


def get_by_id(session: Session, spec_id: int) -> Optional[ImageSpec]:
    return session.get(ImageSpec, spec_id)


# ── Schreiben (Admin global / Prof Kurs) ─────────────────────────


def save_spec(session: Session, scope: str, name: str, dockerfile: str,
              created_by: Optional[int] = None) -> ImageSpec:
    """Upsert spec (validated; name and Dockerfile are checked)."""
    name = str(name or "").strip()
    dockerfile = str(dockerfile or "").strip()
    if not _name_ok(name):
        raise ImageSpecError(
            tr("Name '{name}' invalid (allowed: a-z, 0-9, -, _; starts with a letter/digit)", name=name))
    try:
        _df_validate(dockerfile)
    except _AgentImageSpecError as e:
        raise ImageSpecError(str(e)) from e
    row = session.exec(
        select(ImageSpec).where(
            ImageSpec.scope == scope, ImageSpec.name == name
        )
    ).first()
    if row is None:
        row = ImageSpec(scope=scope, name=name)
    row.dockerfile = dockerfile
    row.created_by = created_by or row.created_by
    row.updated_at = datetime.now()
    session.add(row)
    session.commit()
    session.refresh(row)
    notifications.push_image_specs_updated(session, scope)
    return row


def tasks_using_spec(session: Session, row: ImageSpec) -> list[Task]:
    """Tasks whose workspace_image resolves to exactly this spec (incl. trash)."""
    return [t for t in session.exec(
                select(Task).where(Task.workspace_image == row.name)).all()
            if (r := resolve_spec(session, t.course_id, row.name)) and r.id == row.id]


def has_global_fallback(session: Session, row: ImageSpec) -> bool:
    """Course spec with a global spec of the same name → tasks switch to it."""
    return row.scope != "global" and resolve_spec(session, None, row.name) is not None


def delete_spec(session: Session, row: ImageSpec) -> tuple[list[Task], bool]:
    """Delete the spec. Tasks using it switch to the global spec of the same
    name, otherwise their image selection is cleared ("not set yet").
    Returns (affected tasks, switched to global?)."""
    tasks = tasks_using_spec(session, row)
    fallback = has_global_fallback(session, row)
    scope = row.scope
    if not fallback:
        for t in tasks:
            t.workspace_image = None
            session.add(t)
    session.delete(row)
    session.commit()
    notifications.push_image_specs_updated(session, scope)
    return tasks, fallback


# ── Task resolution (routing/image ref) ──────────────────────────


def task_engine_names(task: Task) -> Optional[list[str]]:
    """Ordered engine pool from task.workspace_engines (JSON).
    None = no pool → all registered agents."""
    if not task.workspace_engines:
        return None
    try:
        names = json.loads(task.workspace_engines)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(names, list):
        return None
    names = [str(n).strip() for n in names if str(n).strip()]
    return names or None


def resolve_task_image(session: Session, task: Task) -> Optional[dict]:
    """Task → concrete image reference of the image spec.

    Returns {"image", "spec_name"} or None (legacy task without
    workspace_image → workspace spec/preset decides).
    """
    if not task.workspace_image:
        return None
    row = resolve_spec(session, task.course_id, task.workspace_image)
    if row is None:
        return None
    try:
        _df_validate(row.dockerfile)
    except _AgentImageSpecError as e:
        raise ImageSpecError(tr("Image spec '{name}' invalid: {error}", name=row.name, error=e)) from e
    return {
        "image": _df_image_tags(row.name, row.dockerfile)[0],
        "spec_name": row.name,
    }
