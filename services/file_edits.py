"""
Server-side application of the LLM "file_edits" (in-place edits) to the
content of a workspace task file (any text/code file).

Unlike services/content_edits.py (Markdown chapters) there is NO
heading logic here (replace_section/insert_after/delete_section) — for
code/shell files #-lines (comments, shebangs) would be wrong anchors.
The only operation is the generic snippet replacement:
- {"op": "replace_span", "old": "...", "new": "..."}
  replace a short, uniquely occurring snippet (multiple lines allowed;
  "new" = "" deletes the snippet)

Used by the AI flow (api/tutor.py). Application is partial: each edit
is resolved independently against the EXISTING file content; failed
edits (anchor not found/ambiguous, overlap, unknown op) are
skipped and reported as a warning, the rest are applied
anyway. On overlap the edit named first in the list wins.
Raises FileEditError if no edit is applicable at all — then the
file stays unchanged.

Snippet resolution (exact + whitespace-insensitive fallback) is reused from
services/content_edits.py — exactly the same semantics as
for the script/slide edits.
"""

from services.i18n import tr
from services.content_edits import (
    ContentEditError,
    _resolve_span,
    _spans_overlap,
)


class FileEditError(ValueError):
    """Edit invalid or unclear (German message)."""


def _resolve_single_edit(content: str, edit: object) -> tuple[int, int, str]:
    """Resolves a single file edit to (start, end, replacement); raises
    FileEditError/ContentEditError if it is not applicable."""
    if not isinstance(edit, dict):
        raise FileEditError(tr("LLM file edit not applicable: edit is not an object."))
    op = str(edit.get("op") or "").strip()
    if op != "replace_span":
        raise FileEditError(
            tr("LLM file edit not applicable: unknown „op“ {op} (allowed: „replace_span“).", op=repr(op)))
    old = str(edit.get("old") or "")
    new = str(edit.get("new") or "")
    s, e = _resolve_span(content, old)
    return s, e, new


def apply_file_edits(content: str, edits: object) -> tuple[str, int, list[str]]:
    """Applies the LLM edit list ("file_edits") to the file content.

    Partial application: each edit is resolved independently; failed
    edits (anchor not found/ambiguous, overlap, unknown op) are
    skipped and reported as a warning, the rest are applied
    anyway. On overlap the edit named first in the list wins.

    Returns (new_content, applied_count, warnings). Raises FileEditError
    if no edit is applicable at all — then the file remains unchanged."""
    if not isinstance(edits, list) or not edits:
        raise FileEditError(
            tr("Invalid LLM response: „edits“ is not a (non-empty) list of edit objects."))
    accepted: list[tuple[int, int, str]] = []  # (start, end, Ersetzung)
    failed: list[str] = []  # je „Edit N: <Meldung>“
    for i, edit in enumerate(edits):
        try:
            span = _resolve_single_edit(content, edit)
        except (ContentEditError, FileEditError) as e:
            failed.append(tr("Edit {n}: {error}", n=i + 1, error=e))
            continue
        if any(_spans_overlap(span, acc) for acc in accepted):
            failed.append(
                tr("Edit {n}: overlaps with a previous edit — skipped.", n=i + 1))
            continue
        accepted.append(span)
    if not accepted:
        raise FileEditError(tr("LLM file edits not applicable: {errors}", errors="; ".join(failed)))
    accepted.sort(key=lambda sp: (sp[0], sp[1]))
    parts: list[str] = []
    pos = 0
    for s, e, repl in accepted:
        parts.append(content[pos:s])
        parts.append(repl)
        pos = e
    parts.append(content[pos:])
    warnings: list[str] = []
    if len(accepted) < len(edits):
        warnings.append(
            tr("{n} of {m} file edits applied — {failed} failed: {errors}", n=len(accepted), m=len(edits),
               failed=len(edits) - len(accepted), errors="; ".join(failed)))
    return "".join(parts), len(accepted), warnings
