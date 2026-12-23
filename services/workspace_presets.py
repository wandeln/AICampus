"""
Workspace LLM output validation.

Since the script model (2026-09-19): there is NO YAML spec and NO
dataset spec anymore — a task consists of files (starter,
run.sh, test.sh, .solution/, .tests/) and flat environment fields
(workspace_timeout/cpu/memory/internet/main_file).

What remains: `validate_workspace_generation()` — validation of the
LLM output (untrusted input).
"""

import re
from services.i18n import tr

# z. B. "4g", "512m" — unit REQUIRED; matches _WS_MEM_RE (api/tutor.py)
_MEM_RE = re.compile(r"^\d+(\.\d+)?[bkmg]$")

# Keys of the engine/image selection — REQUIRED in the LLM output as soon as
# environment/files are generated (require_image_selection). The prompt call
# (services/llm_service.py) and validation (api/tutor.py) share the list.
IMAGE_SELECTION_FIELDS = (
    "workspace_image", "workspace_engines", "proposed_image_spec")


def validate_workspace_generation(
    data: dict, allowed: set[str] | None = None,
) -> dict:
    """Validates & sanitizes LLM output (untrusted input).

    Raises ValueError with a UI-suitable message. Returns a sanitized
    dict ONLY with the keys actually passed.
    allowed: set of permitted top-level keys (= "ALLOWED FIELDS"
    in the prompt). Passed keys outside of it are IGNORED
    (not validated, not in `out`); None = allow everything.
    """
    import json as _json

    # Defensive: LLMs sometimes nest the requested keys in a
    # shared object ("data") or deliver "env" as a JSON STRING.
    # Flatten both to top level before validation.
    inner = data.get("data")
    if isinstance(inner, dict):
        for k, v in inner.items():
            data.setdefault(k, v)
    if allowed is not None:
        # The LLM may only edit the listed fields — everything else is
        # silently ignored (also not validated, not returned).
        data = {k: v for k, v in data.items() if k in allowed}
    if isinstance(data.get("env"), str):
        try:
            data["env"] = _json.loads(data["env"])
        except (ValueError, TypeError) as e:
            raise ValueError(tr("env must be a JSON object")) from e

    out: dict = {}
    for field in ("title", "description", "model_solution"):
        if field in data:
            out[field] = str(data.get(field) or "").strip()[:50_000]

    if "env" in data:
        env = data.get("env")
        if env is None:
            out["env"] = None
        elif not isinstance(env, dict):
            raise ValueError(tr("env must be an object"))
        else:
            clean: dict = {}
            t = env.get("workspace_timeout")
            if t is not None:
                try:
                    t = int(t)
                except (TypeError, ValueError) as e:
                    raise ValueError(tr("workspace_timeout must be a number")) from e
                if not (1 <= t <= 7200):
                    raise ValueError(tr("workspace_timeout must be between 1 and 7200"))
                clean["workspace_timeout"] = t
            c = env.get("workspace_cpu")
            if c is not None:
                try:
                    c = float(c)
                except (TypeError, ValueError) as e:
                    raise ValueError(tr("workspace_cpu must be a number")) from e
                if not (0 < c <= 32):
                    raise ValueError(tr("workspace_cpu must be between 0.1 and 32"))
                clean["workspace_cpu"] = c
            m = env.get("workspace_memory")
            if m is not None:
                m = str(m).strip().lower().replace(" ", "")
                if re.match(r"^\d+(\.\d+)?$", m):
                    m += "g"  # GB number (LLM delivers 4 → "4g")
                if not _MEM_RE.match(m):
                    raise ValueError(tr("workspace_memory has an invalid format (number in GB, e.g. 4)"))
                clean["workspace_memory"] = m
            d = env.get("workspace_disk_quota")
            if d is not None:
                try:
                    d = float(d)
                except (TypeError, ValueError) as e:
                    raise ValueError(tr("workspace_disk_quota must be a number.")) from e
                if d < 0:
                    raise ValueError(tr("workspace_disk_quota must not be negative (empty/0 = no limit)."))
                clean["workspace_disk_quota"] = d
            i = env.get("workspace_internet")
            if i is not None:
                clean["workspace_internet"] = bool(i)
            mf = env.get("workspace_main_file")
            if mf is not None:
                mf = str(mf).strip()
                if mf and (mf.startswith("/") or ".." in mf.split("/")):
                    raise ValueError(tr("workspace_main_file must be a relative path"))
                clean["workspace_main_file"] = mf
            out["env"] = clean

    if "files" in data:
        files = data.get("files")
        if not isinstance(files, list):
            raise ValueError(tr("files must be a list"))
        if len(files) > 20:
            raise ValueError(tr("Too many files (max. 20)"))
        clean_files, seen, total = [], set(), 0
        for f in files:
            if not isinstance(f, dict):
                raise ValueError(tr("Each file must be {path, content|edits}"))
            path = str(f.get("path") or "").strip().replace("\\", "/").lstrip("/")
            if not path or ".." in path.split("/") or path.endswith("/"):
                raise ValueError(tr("Invalid file path: '{path}'", path=path))
            if path in seen:
                raise ValueError(tr("Duplicate file path: '{path}'", path=path))
            seen.add(path)
            access = f.get("access")
            if access is not None:
                access = str(access).strip().lower()
                if access not in ("readonly", "hidden", "edit"):
                    raise ValueError(
                        tr("Invalid access value: '{value}' (allowed: 'readonly' | 'hidden' | 'edit')", value=access))
            if "content" in f and "edits" in f:
                raise ValueError(
                    tr("\"{path}\": \"content\" and \"edits\" are mutually exclusive (exactly one per file)", path=path))
            if "edits" in f:
                # In-place edit of an EXISTING file
                edits = f.get("edits")
                if not isinstance(edits, list) or not edits:
                    raise ValueError(
                        tr("\"edits\" for \"{path}\" must be a non-empty list", path=path))
                if len(edits) > 20:
                    raise ValueError(tr("Too many edits for \"{path}\" (max. 20)", path=path))
                clean_edits = []
                for ed in edits:
                    if not isinstance(ed, dict):
                        raise ValueError(tr("Each edit for \"{path}\" must be an object", path=path))
                    if str(ed.get("op") or "") != "replace_span":
                        raise ValueError(
                            tr("Unknown edit op for \"{path}\": '{op}' (allowed: 'replace_span')",
                               path=path, op=ed.get('op')))
                    old = str(ed.get("old") or "")
                    new = str(ed.get("new") or "")
                    if not old.strip():
                        raise ValueError(tr("Edit for \"{path}\" needs \"old\"", path=path))
                    if len(old) > 20_000:
                        raise ValueError(tr("\"old\" for \"{path}\" too large (>20 KB)", path=path))
                    if len(new) > 100_000:
                        raise ValueError(tr("\"new\" for \"{path}\" too large (>100 KB)", path=path))
                    clean_edits.append({"op": "replace_span", "old": old, "new": new})
                total += sum(len(ed["new"]) for ed in clean_edits)
                if total > 1_000_000:
                    raise ValueError(tr("Total size of the files too large (>1 MB)"))
                clean_files.append({"path": path, "edits": clean_edits,
                                    **({"access": access} if access is not None else {})})
            elif "content" not in f and access is not None:
                # Access-only entry: change the class of an existing file
                # without touching its content (new path → empty file).
                clean_files.append({"path": path, "access": access})
            else:
                content = str(f.get("content") or "")
                if len(content) > 100_000:
                    raise ValueError(tr("File too large (>100 KB): '{path}'", path=path))
                total += len(content)
                if total > 1_000_000:
                    raise ValueError(tr("Total size of the files too large (>1 MB)"))
                clean_files.append({"path": path, "content": content,
                                    **({"access": access} if access is not None else {})})
        out["files"] = clean_files

    if "delete_files" in data:
        dels = data.get("delete_files")
        if not isinstance(dels, list):
            raise ValueError(tr("delete_files must be a list"))
        file_paths = {f["path"] for f in out.get("files") or []}
        clean_dels, seen_dels = [], set()
        for p in dels:
            p = str(p or "").strip().replace("\\", "/").lstrip("/")
            is_dir = p.endswith("/")  # "dir/" = folder incl. contents
            if any(x in ("", ".", "..") for x in p.removesuffix("/").split("/")):
                raise ValueError(tr("Invalid delete path: '{path}'", path=p))
            if p in seen_dels:
                continue
            if p in file_paths or (is_dir and any(f.startswith(p) for f in file_paths)):
                raise ValueError(
                    tr("\"{path}\" must not be in both \"files\" and \"delete_files\".", path=p))
            seen_dels.add(p)
            clean_dels.append(p)
        out["delete_files"] = clean_dels

    if "folders" in data:
        folders = data.get("folders")
        if folders is None:
            out["folders"] = None
        elif not isinstance(folders, dict):
            raise ValueError(tr("folders must be an object"))
        else:
            clean_folders: dict[str, str] = {}
            for p, a in folders.items():
                p = str(p).strip().replace("\\", "/").lstrip("/")
                if not p or p.endswith("/") or ".." in p.split("/"):
                    raise ValueError(tr("Invalid folder path: '{path}'", path=p))
                a = str(a).strip().lower()
                if a not in ("readonly", "hidden", "edit"):
                    raise ValueError(
                        tr("Invalid folder access: '{value}' (allowed: 'readonly' | 'hidden' | 'edit')", value=a))
                clean_folders[p] = a
            out["folders"] = clean_folders or None

    # Compute engine + image spec (phase 6):
    # Type checks here, existence checks in api/tutor.py (needs a DB session).
    if "workspace_image" in data:
        v = data.get("workspace_image")
        out["workspace_image"] = str(v).strip() if v else None

    if "workspace_engines" in data:
        v = data.get("workspace_engines")
        if v is None:
            out["workspace_engines"] = None
        else:
            if not isinstance(v, list):
                raise ValueError(tr("workspace_engines must be a list or null"))
            names = [str(x).strip() for x in v if str(x).strip()]
            out["workspace_engines"] = names or None

    if "proposed_image_spec" in data:
        v = data.get("proposed_image_spec")
        if v is None:
            out["proposed_image_spec"] = None
        else:
            if not isinstance(v, dict):
                raise ValueError(tr("proposed_image_spec must be null or an object"))
            name = str(v.get("name") or "").strip()
            dockerfile = str(v.get("dockerfile") or "").strip()
            if not name:
                raise ValueError(tr("proposed_image_spec needs a name (slug)"))
            if not dockerfile:
                raise ValueError(tr("proposed_image_spec needs a dockerfile"))
            # validation via the shared agent module (single source)
            from compute_agent.image_spec import (ImageSpecError, name_ok,
                                                  validate as _validate_img)
            if not name_ok(name):
                raise ValueError(
                    tr("proposed_image_spec.name invalid slug: '{name}'", name=name))
            try:
                _validate_img(dockerfile)
            except ImageSpecError as e:
                raise ValueError(tr("proposed_image_spec.dockerfile invalid: {error}", error=e)) from e
            out["proposed_image_spec"] = {"name": name, "dockerfile": dockerfile}
    return out
