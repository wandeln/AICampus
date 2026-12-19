"""
Image spec — a plain Dockerfile as the "recipe" for a workspace image
# (format change 2026-09-18).

The spec is a Dockerfile (DB column `dockerfile`); the name (slug)
lives next to it as its own DB column — no YAML wrapper anymore, no
variants, no GPU mode (GPU rules belong to the compute engine).

Key properties:
- The first instruction MUST be a FROM with a public base image.
- COPY/ADD forbidden (the build context is an empty temp directory).
- No-op specs (only FROM + comments) build nothing — the base image
  is referenced directly.
- Deterministic content hash over the NORMALIZED Dockerfile
  (comments/whitespace don't count) → identical tags on all
  engines, no re-tagging junk from comment changes.
"""

import hashlib
import re

__all__ = ["ImageSpecError", "name_ok", "validate", "base_image",
           "has_build_content", "normalize", "content_hash", "image_tags"]


class ImageSpecError(Exception):
    """Invalid image spec (message is suitable for the UI)."""


_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")
# Docker image reference (name, optional :tag, optional @digest)
_BASE_RE = re.compile(
    r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,255}"
    r"(:[a-zA-Z0-9._-]{1,128})?"
    r"(@sha256:[a-f0-9]{64})?$")
_FROM_RE = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)", re.IGNORECASE)
_MAX_LEN = 50_000
# Legacy: YAML spec with these top-level keys (old format before 2026-09-18)
_LEGACY_KEY_RE = re.compile(
    r"^\s*(name|base|description|packages|gpu|variants|extra_steps)\s*:",
    re.IGNORECASE)


def name_ok(name: str) -> bool:
    """Validate slug (a-z, 0-9, -, _; starts with a letter/digit)."""
    return bool(_NAME_RE.match(name or ""))


def _non_comment_lines(text: str) -> list[str]:
    """Non-empty, non-comment lines (stripped)."""
    return [l.strip() for l in (text or "").splitlines()
            if l.strip() and not l.strip().startswith("#")]


def validate(dockerfile: str) -> None:
    """Validate spec Dockerfile (UI-suitable errors)."""
    text = (dockerfile or "").strip()
    if not text:
        raise ImageSpecError("Dockerfile ist leer.")
    if len(text) > _MAX_LEN:
        raise ImageSpecError(f"Dockerfile zu lang (max. {_MAX_LEN} Zeichen).")
    for l in text.splitlines():
        if _LEGACY_KEY_RE.match(l):
            raise ImageSpecError(
                "Sieht nach dem alten Image-Spec-Format aus (YAML mit "
                "name:/base:/…). Specs sind jetzt reine Dockerfiles — "
                "übertragen: Base → FROM, Pakete → RUN pip/apt install.")
    lines = _non_comment_lines(text)
    if not lines:
        raise ImageSpecError("Dockerfile enthält keine FROM-Instruktion.")
    m = _FROM_RE.match(lines[0])
    if not m:
        raise ImageSpecError(
            "Die erste Instruktion muss FROM sein (z. B. FROM python:3.11-slim).")
    base = m.group(1)
    if ".." in base or any(c.isspace() for c in base):
        raise ImageSpecError(f"Base-Image {base!r} ungültig.")
    if not _BASE_RE.match(base):
        raise ImageSpecError(
            f"Base-Image {base!r} ist keine gültige Docker-Image-Referenz.")
    for l in lines:
        if re.match(r"^(COPY|ADD)\b", l, re.IGNORECASE):
            raise ImageSpecError(
                "COPY/ADD ist nicht erlaubt (Build-Kontext ist leer) — "
                "Pakete direkt per RUN installieren.")


def base_image(dockerfile: str) -> str:
    """Base image from the first FROM instruction (empty = none)."""
    for l in _non_comment_lines(dockerfile):
        m = _FROM_RE.match(l)
        if m:
            return m.group(1)
    return ""


def has_build_content(dockerfile: str) -> bool:
    """False = no-op spec (base image is referenced directly)."""
    lines = _non_comment_lines(dockerfile)
    return any(not _FROM_RE.match(l) for l in lines)


def normalize(dockerfile: str) -> str:
    """Hash normalization: drop comments/empty lines, trim lines.

    Prevents re-tagging when only comments or whitespace change.
    """
    return " ".join(l.strip() for l in (dockerfile or "").splitlines()
                    if l.strip() and not l.strip().startswith("#"))


def content_hash(dockerfile: str) -> str:
    """Stable content hash (SHA256[:12] over the normalized Dockerfile)."""
    return hashlib.sha256(normalize(dockerfile).encode()).hexdigest()[:12]


def image_tags(name: str, dockerfile: str) -> list[str]:
    """Concrete image reference(s) this spec occupies on a node.

    - No-op (only FROM + comments): just the base image itself.
    - otherwise: exactly ONE deterministic tag (name + content hash).
    """
    if not has_build_content(dockerfile):
        return [base_image(dockerfile)]
    return [f"aicampus/spec/{name}:{content_hash(dockerfile)}"]
