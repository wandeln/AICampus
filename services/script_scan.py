"""
Label/object scanner for script and slide Markdown (fig/eq/code/box/tab/sec)
incl. shortened object previews (hover tooltips, LLM label index).

Pure functions without DB/HTTP — moved from api/script.py so that
services/ (e.g. import, LLM context) can use them too. api/script.py and
api/slides.py keep importing the names unchanged.
"""

import re
from typing import Optional, TypedDict

from services import fig_labels
from services.content_edits import mask_code_blocks

# Figure/label scan: single source of truth in services/fig_labels.py
# (parity with the client renderer: see there) — underscore alias so the
# imports in api/slides.py stay unchanged.
_scan_fig_labels = fig_labels.scan_fig_labels
_scan_figures = fig_labels.scan_figures

# Regexes identical to static/js/markdown-renderer.js:
# Labels are only counted outside code blocks (fenced + inline
# code are removed beforehand). [\w-] ≈ JS [\p{L}0-9_-] (Unicode letters,
# digits, underscore, hyphen).
_CODE_FENCED_RE = re.compile(r"```[\s\S]*?```")
_CODE_INLINE_RE = re.compile(r"`[^`]+`")
# Optional custom tag: {#eq:label tag=Ex} or {#eq:label tag="Vor 1"} →
# "(Ex)" instead of a running number (like LaTeX \tag; consumes no number).
# Characters deliberately restricted (ends up raw in HTML/LaTeX); parity with markdown-renderer.js.
_EQ_TAG = r'''(?:\s+tag=(?:"([\w '*+.-]+)"|([\w'*+.-]+)))?'''
_EQ_LABEL_RE = re.compile(r"\$\$[\s\S]*?\$\$\s*\{#eq:([\w-]+)" + _EQ_TAG + r"\}")


def _scan_eq_labels(content: str) -> list[tuple[str, Optional[str]]]:
    """(Label, tag|None) of the {#eq:…} markers in order of occurrence (code blocks ignored)."""
    return [
        (m.group(1), (m.group(2) or m.group(3) or "").strip() or None)
        for m in _EQ_LABEL_RE.finditer(fig_labels.strip_code(content))
    ]


def _scan_labels(content: str) -> tuple[list[str], list[str]]:
    """{#fig:…}/{#eq:…} labels from Markdown in order of occurrence (code blocks ignored)."""
    figs = _scan_fig_labels(content)
    eqs = [label for label, _tag in _scan_eq_labels(content)]
    return figs, eqs


# Captioned code blocks: {#code:label} on the OPENING line of a
# fenced block (``` …), optionally with caption [text] on the same line
# (syntax {#code:label}[caption], see parseFenceHead in markdown-renderer.js).
# Closing fences have an empty head line → not recognized.
# Caption string [^\]]* ≈ JS token (up to the first ]).
_CODE_FENCE_OPEN_RE = re.compile(r"^```([^\n]*)$", re.MULTILINE)
_CODE_LABEL_IN_HEAD_RE = re.compile(r"\{#code:([\w-]+)\}")
_CODE_CAPTION_IN_HEAD_RE = re.compile(r"\[([^\]]*)\]")
# Section label at the end of a heading line: ## Title {#sec:label}
_SEC_LABEL_TAIL_RE = re.compile(r"\s*\{#sec:([\w-]+)\}\s*$")
# Chapter label: {#sec:label} on its OWN LINE = first non-empty line of the content
_CHAPTER_LABEL_LINE_RE = re.compile(r"\{#sec:([\w-]+)\}")
_HEADING_NUM_LINE_RE = re.compile(r"^(#{2,6})\s+(.*\S)\s*$", re.MULTILINE)



def _scan_code_labels(content: str) -> list[tuple[str, str]]:
    """(Label, caption) of captioned code blocks in order of occurrence.

    Unlike figures/equations, the search happens exactly inside the code blocks:
    {#code:label} is on the opening ``` line (tokens in
    any order, seamless or with spaces, see parseFenceHead).
    """
    out: list[tuple[str, str]] = []
    for m in _CODE_FENCE_OPEN_RE.finditer(content or ""):
        head = m.group(1)
        lm = _CODE_LABEL_IN_HEAD_RE.search(head)
        if not lm:
            continue
        cm = _CODE_CAPTION_IN_HEAD_RE.search(head)
        caption = cm.group(1).strip() if cm else ""
        out.append((lm.group(1), caption))
    return out


# Captioned boxes: {#box:label} and [caption] at most once each on the
# @startbox:{type} line (or legacy @box:{type}), in any order,
# otherwise only whitespace —
# semantics identical to the box tokenizer in markdown-renderer.js. IMPORTANT:
# EACH of the two token types is allowed on its own (label WITHOUT caption =
# numbered box without its own heading — the normal case!).
# Invalid spelling (further text on the line) → box stays literal there,
# so it is not counted here either.
# Caption: . (greedy) = from the FIRST [ to the LAST ] of the line (not to
# the first ]!): formulas like $[0,1]$ in the title contain bracket pairs.
_BOX_LABEL_HEAD = (
    r"(?:"
    r"[ \t]*\{#box:(?P<box_lbl1>[\w-]+)\}"
    r"|[ \t]*\{#box:(?P<box_lbl2>[\w-]+)\}[ \t]*\[(?P<box_cap2>.*)\]"
    r"|[ \t]*\[(?P<box_cap3>.*)\][ \t]*\{#box:(?P<box_lbl3>[\w-]+)\}"
    r")"
)
_BOX_LABEL_RE = re.compile(
    r"^@(?:start)?box:(?P<box_type>[\w-]+)" + _BOX_LABEL_HEAD + r"[ \t]*(?:\r\n|\n|$)", re.MULTILINE
)


def _box_label_of(m: re.Match) -> str:
    """Label from a _BOX_LABEL_RE/_BOX_HEAD_RE match (one of the three groups)."""
    return m["box_lbl1"] or m["box_lbl2"] or m["box_lbl3"] or ""


def _scan_box_labels(content: str) -> list[tuple[str, str]]:
    """(Label, type) of captioned boxes in order of occurrence.

    {#box:label} is on the @startbox:{type} line (optionally with [caption]).
    Code blocks are ignored (@startbox:… in code stays literal).
    """
    text = _CODE_FENCED_RE.sub("", content or "")
    text = _CODE_INLINE_RE.sub("", text)
    return [(_box_label_of(m), m["box_type"]) for m in _BOX_LABEL_RE.finditer(text)]


# Captioned tables: pipe table block (lines starting with |) +
# label line {#tab:label} directly below, optionally with caption [text] and
# zoom {zoom=X} (syntax {#tab:label}[caption]{zoom=X}, see markdown-renderer.js;
# zoom = table font ×X, client-side via --tab-zoom). Blank lines between
# table and label are allowed (like \s* for eq/fig). Caption string
# [^\]]* ≈ JS token (up to the first ]). Text after caption/zoom → no match
# (typos stay literal, as with the box labels).
_TAB_CAPTION_RE = re.compile(
    r"(?:^[ \t]*\|[^\n]*\r?\n)+[ \t]*(?:\r?\n[ \t]*)*\{#tab:([\w-]+)\}(?:[ \t]*\[([^\]]*)\])?(?:[ \t]*\{\.?zoom=[\d.]+\})?[ \t]*(?:\r?\n|$)",
    re.MULTILINE,
)


def _scan_tables(content: str) -> list[tuple[str, str]]:
    """(Caption, label) of captioned tables in order of occurrence (code blocks ignored)."""
    text = _CODE_FENCED_RE.sub("", content or "")
    text = _CODE_INLINE_RE.sub("", text)
    # group order in the regex is (label, caption) → swap to (caption, label) here
    return [(m.group(2) or "", m.group(1)) for m in _TAB_CAPTION_RE.finditer(text)]


# ─── Hover previews for reference tooltips ─────────────────────────────────
# Label → shortened object content (eq: LaTeX source, code: code, box:
# box content as plain text, fig: caption). The frontend renders the value
# in the hover tooltip of resolved @fig:/@eq:/@code:/@box: references (eq via
# KaTeX, code in <pre>, the rest as text).
_PREVIEW_LIMIT = 320
# $$…$$ block incl. label (like _EQ_LABEL_RE, additionally with LaTeX group).
# The LaTeX group must not cross a $$ boundary (tempered token):
# otherwise an UNlabeled display block before the labeled one forces the
# group to span both blocks, and the preview shows the wrong
# equation. Only the block directly followed by the label (whitespace only)
# yields the preview — same semantics as the JS renderer (there the
# label group is optional, so it never spans).
_EQ_PREVIEW_RE = re.compile(r'''\$\$((?:(?!\$\$)[\s\S])*?)\$\$\s*\{#eq:([\w-]+)(?:\s+tag=(?:"[\w '*+.-]+"|[\w'*+.-]+))?\}''')
# Fenced block incl. content (label on the OPENING line, see _scan_code_labels).
_CODE_BLOCK_RE = re.compile(r"^```([^\n]*)\n?([\s\S]*?)^```[ \t]*$", re.MULTILINE)
# Box opening incl. head line (label on the @startbox: line, see _BOX_LABEL_RE;
# groups: box_type, box_lbl1/2/3, box_cap2/3). NOT anchored (as before):
# a mid-line opening (e.g. bullet) counts. The content is determined
# depth-based via _find_box_close — boxes are NESTABLE
# (see markdown-renderer.js); the old non-greedy regex stopped at the innermost
# @endbox and lost the rest of the outer box.
_BOX_HEAD_RE = re.compile(r"@(?:start)?box:(?P<box_type>[\w-]+)" + _BOX_LABEL_HEAD + r"[ \t]*\r?\n")
# Start/end events for depth counting (parity with BOX_EVENT_RE in JS).
_BOX_EVENT_RE = re.compile(r"@startbox:[\w-]+|@endbox")


def _find_box_close(text: str, start: int) -> re.Match | None:
    """Matching @endbox (line start) for the box opened at start —
    nested boxes are paired by depth counting; None = unclosed."""
    depth = 1
    for m in _BOX_EVENT_RE.finditer(text, start):
        if m.group(0).startswith("@startbox"):
            depth += 1
            continue
        if m.start() != 0 and text[m.start() - 1] != "\n":
            continue  # not at line start → literal (as in JS)
        depth -= 1
        if depth == 0:
            return m
    return None
# Table incl. block (label line after the block, see _TAB_CAPTION_RE;
# {zoom=X} not captured — the preview only needs the table block + label).
_TAB_CONTENT_RE = re.compile(
    r"((?:^[ \t]*\|[^\n]*\r?\n)+)[ \t]*(?:\r?\n[ \t]*)*\{#tab:([\w-]+)\}(?:[ \t]*\[([^\]]*)\])?(?:[ \t]*\{\.?zoom=[\d.]+\})?[ \t]*(?:\r?\n|$)",
    re.MULTILINE,
)
# Formula span ($$…$$ block or $…$ inline) — for math-aware preview editing.
_MATH_SPAN_RE = re.compile(r"\$\$[\s\S]*?\$\$|\$[^$\n]+?\$")


def _truncate_preview(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    """Truncate to limit characters — but never in the middle of a formula (otherwise
    an open $ would remain that the frontend cannot render)."""
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    pos = limit
    for m in _MATH_SPAN_RE.finditer(t):
        if m.start() >= pos:
            break
        if m.end() > pos:  # cut lies inside the formula span → move it before it
            pos = m.start()
    return t[:pos].rstrip() + " …"


def _preview_plain(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    """Markdown → rough plain text (for box previews in the tooltip).

    Formulas ($…$ / $$…$$) stay RECOGNIZABLE (the frontend renders
    them in the tooltip via KaTeX); emphasis markers are only removed OUTSIDE
    formulas so that e.g. $x_i^2$ does not become $xi^2$.
    """
    t = _CODE_FENCED_RE.sub(" ", text or "")
    t = _CODE_INLINE_RE.sub(lambda m: m.group(0).strip("`"), t)
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r" [\1] ", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s+", "", t, flags=re.MULTILINE)
    # Label markers ({#eq:x}, {#fig:x}, …) are invisible in rendering → remove.
    t = re.sub(r"[ \t]*\{#(?:eq|fig|tab|sec|code|box):[^}\n]*\}", "", t)
    parts: list[str] = []
    last = 0
    for m in _MATH_SPAN_RE.finditer(t):
        parts.append(re.sub(r"[*_~]+", "", t[last : m.start()]))
        parts.append(m.group(0))
        last = m.end()
    parts.append(re.sub(r"[*_~]+", "", t[last:]))
    t = "".join(parts)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return _truncate_preview(t, limit)


def _scan_previews(content: str, limits: Optional[dict[str, int]] = None) -> dict[str, str]:
    """Kind-prefixed label → preview text (shortened) of the labeled objects.

    Extends the _scan_* functions with the CONTENT (for hover tooltips).
    Per "kind:label" the first occurrence wins. fig/eq/box/tab are searched like
    the respective _scan_* outside code blocks, code INSIDE the
    code blocks (label on the opening ``` line). tab = table rows
    as plain text (formulas stay recognizable, see _preview_plain).
    """
    def lim(kind: str) -> int:
        return (limits or {}).get(kind, _PREVIEW_LIMIT)

    out: dict[str, str] = {}
    text = _CODE_FENCED_RE.sub("", content or "")
    text = _CODE_INLINE_RE.sub("", text)
    for cap, label, inners in _scan_figures(text):
        if label is not None:
            out.setdefault(f"fig:{label}", _truncate_preview(cap, lim("fig")))
        for sub_label, inner_cap in inners or []:
            if sub_label is not None:
                out.setdefault(f"fig:{sub_label}", _truncate_preview(inner_cap, lim("fig")))
    for m in _EQ_PREVIEW_RE.finditer(text):
        out.setdefault(f"eq:{m.group(2)}", _truncate_preview(m.group(1), lim("eq")))
    for m in _BOX_HEAD_RE.finditer(text):
        close = _find_box_close(text, m.end())
        if close is None:
            continue  # unclosed box stays literal
        body = text[m.end() : close.start()]
        if body.endswith("\r\n"):
            body = body[:-2]
        elif body.endswith("\n"):
            body = body[:-1]
        out.setdefault(f"box:{_box_label_of(m)}", _preview_plain(body, lim("box")))
    for m in _TAB_CONTENT_RE.finditer(text):
        out.setdefault(f"tab:{m.group(2)}", _preview_plain(m.group(1), lim("tab")))
    for m in _CODE_BLOCK_RE.finditer(content or ""):
        lm = _CODE_LABEL_IN_HEAD_RE.search(m.group(1))
        if lm:
            out.setdefault(f"code:{lm.group(1)}", _truncate_preview(m.group(2), lim("code")))
    return out


def _clean_heading_title(title: str) -> str:
    """Strip inline Markdown (code, links, emphasis) from a heading title —
    for display in the table of contents. LaTeX ($…$) and citations
    (@cite:/@citet:/@citep:) are kept so that the renderer
    (renderCaptionRef) can render them as KaTeX or citation link."""
    keep_parts: list[str] = []

    def _stash(m: re.Match) -> str:
        keep_parts.append(m.group(0))
        return f"\x00{len(keep_parts) - 1}\x00"

    t = re.sub(r"\$[^$\n]*\$|@(?:citep|citet|cite):[\w-]+", _stash, title)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"[*_~]+", "", t)
    t = " ".join(t.split())
    return re.sub(r"\x00(\d+)\x00", lambda m: keep_parts[int(m.group(1))], t)


class _ScannedHeading(TypedDict):
    """A detected Markdown section (h2–h6) with optional {#sec:label}."""

    level: int
    title: str
    label: Optional[str]


def _scan_headings(content: str) -> list[_ScannedHeading]:
    """Markdown sections h2–h6 (code blocks ignored): level, title, optional {#sec:label}."""
    masked = mask_code_blocks(content or "")
    out: list[_ScannedHeading] = []
    for m in _HEADING_NUM_LINE_RE.finditer(masked):
        title = m.group(2).strip()
        label: Optional[str] = None
        lm = _SEC_LABEL_TAIL_RE.search(title)
        if lm:
            label = lm.group(1)
            title = title[: lm.start()].rstrip()
        out.append({"level": len(m.group(1)), "title": title, "label": label})
    return out


def _local_section_numbers(headings: list[_ScannedHeading]) -> list[str]:
    """Chapter-local numbering: h2 → N, h3 → N.M, h4 → N.M.K, h5 → N.M.K.L, h6 → N.M.K.L.M."""
    n2 = n3 = n4 = n5 = n6 = 0
    nums = []
    for h in headings:
        lvl = h["level"]
        if lvl == 2:
            n2 += 1
            n3 = n4 = n5 = n6 = 0
            nums.append(str(n2))
        elif lvl == 3:
            n3 += 1
            n4 = n5 = n6 = 0
            nums.append(f"{n2}.{n3}")
        elif lvl == 4:
            n4 += 1
            n5 = n6 = 0
            nums.append(f"{n2}.{n3}.{n4}")
        elif lvl == 5:
            n5 += 1
            n6 = 0
            nums.append(f"{n2}.{n3}.{n4}.{n5}")
        else:
            n6 += 1
            nums.append(f"{n2}.{n3}.{n4}.{n5}.{n6}")
    return nums


def _chapter_label(content: str) -> str:
    """Chapter label = {#sec:label} as its own line = first non-empty line
    of the content (otherwise "").

    The label line itself is not rendered (the renderer removes it).
    @sec:label refers to the chapter from other chapters ("Ch. N").
    """
    for line in (content or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = _CHAPTER_LABEL_LINE_RE.fullmatch(line)
        return m.group(1) if m else ""
    return ""


# ─── LLM label index ──────────────────────────────────────────────────────
# Deterministic label index of a chapter/deck for LLM prompts (instead of
# label lists in the LLM summaries): label + shortened content.
# Truncation like the tooltips (math-safe), just with smaller limits.
LLM_INDEX_LIMITS = {"eq": 200, "fig": 200, "tab": 200, "box": 80, "code": 80}


def label_index_lines(content: str) -> list[str]:
    """Lines "- @kind:label: content" of all labeled objects (+ @sec labels)."""
    lines: list[str] = []
    ch = _chapter_label(content)
    if ch:
        lines.append(f"- @sec:{ch} (Kapitel)")
    lines += [f"- @sec:{h['label']}: {h['title']}" for h in _scan_headings(content) if h["label"] and h["label"] != ch]
    box_types = dict(_scan_box_labels(content))
    for key, preview in _scan_previews(content, LLM_INDEX_LIMITS).items():
        kind, label = key.split(":", 1)
        typ = f" ({box_types[label]})" if kind == "box" and label in box_types else ""
        lines.append(f"- @{key}{typ}: {' '.join(preview.split())}")
    return lines
