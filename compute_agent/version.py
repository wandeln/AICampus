"""Agent version: content hash of its own source files.

The AICampus backend computes the same hash with the same function
over its `compute_agent/` copy and compares it with the value from
the `/health` report — so it is visible at a glance which engines
run outdated agent code (e.g. after an update of
`compute_agent/` for which the agent image was not rebuilt).
The function deliberately lives here (and not in the backend) so both
sides always use exactly the same algorithm.
"""
from __future__ import annotations

import hashlib
import pathlib

_VERSION: str | None = None


def _hashed_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Source files that define the agent's behavior:
    Python modules, Go source of the relay (+ go.mod) and the
    Python dependencies. Build artifacts (relay binary, __pycache__)
    are deliberately excluded — they are deterministically derived from the
    sources."""
    out: list[pathlib.Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or "__pycache__" in p.parts:
            continue
        if p.suffix in (".py", ".go") or p.name in ("go.mod", "requirements.txt"):
            out.append(p)
    return out


def agent_version() -> str:
    """sha256 over (path, content) of all agent source files; 8 hex chars."""
    global _VERSION
    if _VERSION is None:
        root = pathlib.Path(__file__).resolve().parent
        h = hashlib.sha256()
        for p in _hashed_files(root):
            h.update(p.relative_to(root).as_posix().encode())
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
        _VERSION = h.hexdigest()[:8]
    return _VERSION
