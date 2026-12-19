"""
Server-side application of the LLM "content_edits" (in-place edits) to the
content of a script chapter (Markdown).

Used by the AI flow (api/script.py). Application is partial: each edit
is resolved independently; failed edits (anchor not
found/ambiguous, overlap, unknown op) are skipped and reported as a
warning, the remaining edits are applied anyway. On
overlap, the edit named first in the list wins. Raises
ContentEditError if no edit is applicable at all — then the content stays
unchanged.

Ops:
- {"op": "replace_section", "heading": "### 3.2 Beispiel", "content": "..."}
  replace section body (heading is kept)
- {"op": "insert_after", "heading": "## 3.1 Grundlagen", "content": "..."}
  insert new content directly after the section
- {"op": "delete_section", "heading": "### Altes Beispiel"}
  delete the entire section (heading + content)
- {"op": "replace_span", "old": "...", "new": "..."}
  replace a short, uniquely occurring snippet
"""

import re
from typing import TypedDict

from services import fig_labels
from services.i18n import tr


class ContentEditError(ValueError):
    """Edit invalid or unclear (user-facing message)."""


# Markdown heading line (ATX, ## … ######); code blocks are masked beforehand.
_HEADING_LINE_RE = re.compile(r"^#{1,6}\s+(\S.*?)\s*$", re.MULTILINE)
_CODE_FENCED_RE = re.compile(r"```[\s\S]*?```")
_CODE_INLINE_RE = re.compile(r"`[^`]+`")
_EQ_LABEL_RE = re.compile(r'''\$\$[\s\S]*?\$\$\s*\{#eq:([\w-]+)(?:\s+tag=(?:"[\w '*+.-]+"|[\w'*+.-]+))?\}''')  # optional tag=… (s. script_scan)


class _Heading(TypedDict):
    """A detected Markdown heading (positions refer to the original text)."""

    start: int
    end: int
    full: str
    text: str


def mask_code_blocks(text: str) -> str:
    """Masks the content of fenced code blocks (length and line structure are
    preserved) so that #-lines in code are not detected as Markdown headings."""
    def _mask(m: re.Match[str]) -> str:
        return "".join(ch if ch == "\n" else " " for ch in m.group(0))
    return _CODE_FENCED_RE.sub(_mask, text or "")


def _find_headings(content: str) -> list[_Heading]:
    """All Markdown headings (outside code blocks) with position, level and text."""
    masked = mask_code_blocks(content)
    return [
        {
            "start": m.start(),
            "end": m.end(),
            "full": m.group(0).strip(),
            "text": m.group(1).strip(),
        }
        for m in _HEADING_LINE_RE.finditer(masked)
    ]


def _section_span(content_len: int, headings: list[_Heading], idx: int) -> tuple[int, int]:
    """Span of a section: from the heading line to the next heading
    (of any level) or to the end of the document. Subsections do NOT belong
    to the section — so a replace_section on a ## heading leaves the ###
    sections below it untouched (no copy risk for the LLM)."""
    start = headings[idx]["start"]
    end = headings[idx + 1]["start"] if idx + 1 < len(headings) else content_len
    return start, end


def _resolve_single_edit(content: str, headings: list[_Heading], edit: object) -> tuple[int, int, str]:
    """Resolves a single edit to (start, end, replacement); raises
    ContentEditError if it is not applicable."""
    if not isinstance(edit, dict):
        raise ContentEditError(tr("LLM edit not applicable: edit is not an object."))
    op = str(edit.get("op") or "").strip()
    if op in ("replace_section", "insert_after", "delete_section"):
        heading = str(edit.get("heading") or "")
        idx = _resolve_heading(heading, headings)
        s, e = _section_span(len(content), headings, idx)
        new_body = str(edit.get("content") or "")
        if op == "replace_section":
            if not new_body.strip():
                raise ContentEditError(tr("LLM edit not applicable: „replace_section“ („{heading}“) without content.", heading=heading))
            # Heading is kept, only the section body is replaced.
            return headings[idx]["end"], e, "\n" + new_body.strip("\n") + "\n"
        if op == "delete_section":
            return s, e, ""
        if not new_body.strip():
            raise ContentEditError(tr("LLM edit not applicable: „insert_after“ („{heading}“) without content.", heading=heading))
        return e, e, "\n\n" + new_body.strip("\n") + "\n"
    if op == "replace_span":
        old = str(edit.get("old") or "")
        new = str(edit.get("new") or "")
        s, e = _resolve_span(content, old)
        return s, e, new
    raise ContentEditError(tr("LLM edit not applicable: unknown „op“ {op}.", op=repr(op)))


def _spans_overlap(a: tuple[int, int, str], b: tuple[int, int, str]) -> bool:
    """True if the two spans are mutually exclusive. Insertion points (zero width)
    conflict only if they lie STRICTLY inside another span."""
    a1, a2, _ = a
    b1, b2, _ = b
    if a1 == a2 or b1 == b2:
        p = a1 if a1 == a2 else b1
        lo, hi = (b1, b2) if a1 == a2 else (a1, a2)
        return lo < p < hi
    return a1 < b2 and b1 < a2


def _resolve_heading(heading: str, headings: list[_Heading]) -> int:
    """Index of the uniquely matching heading. Accepts the heading line with or
    without #-prefix (also with a differing number of #)."""
    want = " ".join((heading or "").split())
    want_title = " ".join(want.lstrip("#").split())  # comparison without #-prefix
    matches = [
        i
        for i, h in enumerate(headings)
        if want in (" ".join(h["full"].split()), " ".join(h["text"].split()))
        or (want_title and want_title in (" ".join(h["full"].split()), " ".join(h["text"].split())))
    ]
    if not matches:
        raise ContentEditError(tr("LLM edit not applicable: heading „{heading}“ was not found in the current content.", heading=heading))
    if len(matches) > 1:
        raise ContentEditError(tr("LLM edit not applicable: heading „{heading}“ is ambiguous ({n} matches).", heading=heading, n=len(matches)))
    return matches[0]


def _normalize_ws(text: str) -> tuple[str, list[int]]:
    """Collapses whitespace runs to a single space.
    Returns (normalized string, original indices of the normalized characters)."""
    chars: list[str] = []
    pos: list[int] = []
    in_ws = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if not in_ws:
                chars.append(" ")
                pos.append(i)
            in_ws = True
        else:
            chars.append(ch)
            pos.append(i)
            in_ws = False
    return "".join(chars), pos


def _resolve_span(content: str, old: str) -> tuple[int, int]:
    """Span of a short snippet that occurs EXACTLY ONCE in the content.
    Exact search first; fallback is whitespace-insensitive search
    (line breaks/multiple spaces normalized)."""
    if not (old or "").strip():
        raise ContentEditError(tr("LLM edit not applicable: „replace_span“ without „old“."))
    idx = content.find(old)
    if idx >= 0:
        if content.find(old, idx + 1) >= 0:
            raise ContentEditError(tr("LLM edit not applicable: snippet „{snippet}…“ is ambiguous (multiple matches).", snippet=old[:60]))
        return idx, idx + len(old)
    n_content, pos = _normalize_ws(content)
    n_old, _ = _normalize_ws(old)
    if n_old:
        n_idx = n_content.find(n_old)
        if n_idx >= 0 and n_content.find(n_old, n_idx + 1) < 0:
            start = pos[n_idx]
            end = pos[n_idx + len(n_old) - 1] + 1
            if content[end - 1].isspace():
                while end < len(content) and content[end].isspace():
                    end += 1
            return start, end
    raise ContentEditError(tr("LLM edit not applicable: snippet „{snippet}…“ was not found (uniquely) in the current content.", snippet=old[:60]))


def _label_diff_warnings(old: str, new: str) -> list[str]:
    """Warnings if edits remove fig/eq labels or create fig duplicates.

    fig labels via the shared client-parity scan (services/fig_labels.py),
    so that exactly the labels are detected that numbering also uses.
    """
    labels = {
        "fig": (fig_labels.scan_fig_labels(old), fig_labels.scan_fig_labels(new)),
        "eq": (
            _EQ_LABEL_RE.findall(fig_labels.strip_code(old)),
            _EQ_LABEL_RE.findall(fig_labels.strip_code(new)),
        ),
    }
    warnings: list[str] = []
    for kind in ("fig", "eq"):
        old_labels, new_labels = labels[kind]
        for label in dict.fromkeys(set(old_labels) - set(new_labels)):
            warnings.append(tr("Label {label} was removed — it may be referenced in other chapters.", label=f"{kind}:{label}"))
        for label in dict.fromkeys(new_labels):
            # eq: gleiches Label = bewusst wiederholte Gleichung (gleiche Nummer) → erlaubt
            if kind == "fig" and new_labels.count(label) > 1:
                warnings.append(tr("Label {label} occurs more than once — labels must be unique in the lecture notes.", label=f"{kind}:{label}"))
    return warnings


def apply_content_edits(content: str, edits: object) -> tuple[str, int, list[str]]:
    """Applies the LLM edit list ("content_edits") to the existing content.

    Partial application: each edit is resolved independently; failed
    edits (anchor not found/ambiguous, overlap, unknown op) are
    skipped and reported as a warning, the remaining ones are applied
    anyway. On overlap, the edit named first in the list wins.

    Returns (new_content, applied_count, warnings). Raises ContentEditError
    if no edit is applicable at all — then the content stays unchanged."""
    if not isinstance(edits, list) or not edits:
        raise ContentEditError(tr("Invalid LLM response: „content_edits“ is not a (non-empty) list of edit objects."))
    headings = _find_headings(content)
    accepted: list[tuple[int, int, str]] = []  # (start, end, Ersetzung)
    failed: list[str] = []  # je „Edit N: <Meldung>“
    for i, edit in enumerate(edits):
        try:
            span = _resolve_single_edit(content, headings, edit)
        except ContentEditError as e:
            failed.append(tr("Edit {n}: {error}", n=i + 1, error=e))
            continue
        if any(_spans_overlap(span, acc) for acc in accepted):
            failed.append(tr("Edit {n}: overlaps with a previous edit — skipped.", n=i + 1))
            continue
        accepted.append(span)
    if not accepted:
        raise ContentEditError(tr("LLM edits not applicable: {errors}", errors="; ".join(failed)))
    accepted.sort(key=lambda sp: (sp[0], sp[1]))
    parts: list[str] = []
    pos = 0
    for s, e, repl in accepted:
        parts.append(content[pos:s])
        parts.append(repl)
        pos = e
    parts.append(content[pos:])
    new_content = "".join(parts)
    # Collapse multiple blank lines that edits may produce.
    new_content = re.sub(r"\n{3,}", "\n\n", new_content)
    warnings = _label_diff_warnings(content, new_content)
    if len(accepted) < len(edits):
        warnings.insert(
            0,
            tr("{n} of {m} LLM edits applied — {failed} failed: {errors}", n=len(accepted), m=len(edits), failed=len(edits) - len(accepted), errors="; ".join(failed)),
        )
    return new_content, len(accepted), warnings
