"""
Slide decks & slide theme.

Format "Markdown plus":
- Markdown is the single source of truth.
- Slide separator = a line of its own ``---`` (fence-aware: code blocks are
  not split).
- Subslide separator = a line of its own ``--`` (fence-aware), ONLY inside
  a slide: splits it into vertically stacked subslides (Reveal nest
  <section><section>…</section></section>). Each segment is parsed like a
  normal slide (own directives/notes/background).
- Each slide may start (consecutive lines) with directives:
    layout: center | topleft | default   (default: default)
    transition: fade | slide | zoom | none | autoanimate   (default: autoanimate)
    class: [A-Za-z0-9_-]+
    notes: <one line>
    background: ![Title](/media/…/file.png) or ![Title](/media/…/file.html)
      (image or .html applet as a full-bleed slide background)
      optional {zoom=X} (dot optional, X > 0) — only for .html applets,
      scales the applet by factor X (the iframe itself is enlarged,
      the layout box is shrunk by 1/X so that the applet content is
      enlarged sharply instead of being cropped)
- Columns: renderer side (markdown-renderer.js) — ``@startcolumn[:weight]`` …
  ``@nextcolumn[:weight]`` … ``@endcolumn``, not part of the slide parser.

The theme (design) per course is a JSON object (one DB row per course):
    {
      "template": "light" | "dark" | "serif" | "simple",
      "colors": {"primary", "accent", "background", "text"},  # each #rrggbb
      "font_scale": 0.6–1.5,
      "padding_scale": 0.3–1.5,
      "footer": true/false,
      "logo_media_id": int | null,
      "aspect_ratio": "4:3" | "3:2" | "sqrt2" | "5:3" | "16:9" | "2:1" | "golden"
    }
"""

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from services.i18n import N_, tr

# "default" (standard): title on top, remaining content vertically centered;
# "topleft": content directly below the title (slides with a lot of text).
LAYOUTS = ("center", "topleft", "default")
# "autoanimate" is the default transition (Reveal auto-animate: contents
# animate into each other between slides); fade/slide/zoom/none are the
# classic Reveal transitions.
TRANSITIONS = ("fade", "slide", "zoom", "none", "autoanimate")
DEFAULT_TRANSITION = "autoanimate"
COLOR_KEYS = ("primary", "accent", "background", "text")

# Fixed aspect ratios (key → numeric width/height value).
# The key is stored in the theme; default is "16:9".
ASPECT_RATIOS: dict[str, float] = {
    "4:3": 4 / 3,
    "3:2": 3 / 2,
    "sqrt2": math.sqrt(2),
    "5:3": 5 / 3,
    "16:9": 16 / 9,
    "2:1": 2.0,
    "golden": (1 + math.sqrt(5)) / 2,
}
ASPECT_LABELS: dict[str, str] = {
    "4:3": N_("4:3 (classic)"),
    "3:2": "3:2",
    "sqrt2": N_("√2:1 (DIN A)"),
    "5:3": "5:3",
    "16:9": N_("16:9 (widescreen)"),
    "2:1": "2:1",
    "golden": N_("Golden ratio"),
}
DEFAULT_ASPECT = "16:9"
BOARD_THEMES = ("whiteboard", "chalkboard")
DEFAULT_BOARD = "whiteboard"

# Logo: corner of the slide (key) + scale (1.0 = default size 2.6em).
LOGO_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")
DEFAULT_LOGO_POSITION = "top-right"
LOGO_SCALE_MIN = 0.5
LOGO_SCALE_MAX = 2.0

# Template defaults (colors; font: serif fallback for the "serif" template)
THEME_TEMPLATES: dict[str, dict] = {
    "light": {"primary": "#1d4ed8", "accent": "#2563eb", "background": "#ffffff", "text": "#1f2937", "font": ""},
    "dark": {"primary": "#60a5fa", "accent": "#fbbf24", "background": "#0f172a", "text": "#e5e7eb", "font": ""},
    "serif": {"primary": "#7c2d12", "accent": "#b45309", "background": "#fffbf5", "text": "#292524", "font": "serif"},
    "simple": {"primary": "#111827", "accent": "#6b7280", "background": "#fafafa", "text": "#1f2937", "font": ""},
}

FONT_SCALE_MIN = 0.6
FONT_SCALE_MAX = 1.5

# Slide padding (1.0 = default 1.5em/2.5em/2.4em).
PADDING_SCALE_MIN = 0.3
PADDING_SCALE_MAX = 2.0

# Footer font size (1.0 = default 0.5em).
FOOTER_SCALE_MIN = 0.5
FOOTER_SCALE_MAX = 2.0


class SlideError(ValueError):
    """Error while parsing/validating slides or themes (German message)."""


@dataclass
class Slide:
    """Parsed slide: directives + slide text.

    A block with ≥2 ``--`` segments becomes a stack: ``children`` is
    then the list of (vertical) subslides, the stack itself is an
    empty container (``columns == [""]``, no directives)."""

    layout: str = "default"  # default: title on top, rest vertically centered
    transition: Optional[str] = None
    css_class: Optional[str] = None
    notes: Optional[str] = None
    background: Optional[str] = None  # raw value of the background: directive (![Titel](…))
    # Always exactly 1 entry: the slide text (Markdown).
    # Columns (@startcolumn … @nextcolumn … @endcolumn) are renderer side
    # (markdown-renderer.js) and part of the text, not a parser concept of their own.
    columns: list[str] = field(default_factory=lambda: [""])
    children: list["Slide"] = field(default_factory=list)  # only for stacks (`--`)


# ═══════════════════════════════════════════════════════════════════
# Parser
# ═══════════════════════════════════════════════════════════════════

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_DIRECTIVE = re.compile(r"^(layout|transition|class|notes|background):\s*(\S.*)$")
_CLASS = re.compile(r"^[A-Za-z0-9_-]+$")
# background: Markdown image/applet snippet ![Title](/media/…) without extras
# (no label/attributes) — the path must not contain whitespace.
# Optional {zoom=X} at the end (dot optional) — on the server only checked for
# valid syntax; the effect (scaling the iframe) applies only to .html
# applets (client side, see slides.js/wireBgZoom).
# { excluded from the path: otherwise a misplaced {zoom=X}
# (inside the brackets) would be silently swallowed as part of the path.
_BG_IMAGE = re.compile(r"^!\[[^\]]*\]\([^)\s{]+\)(?:[ \t]*\{\.?zoom=[\d.]+\})?$")


def _split_slides(content: str) -> list[str]:
    """Splits the content at lines of exactly ``---`` (fence-aware)."""
    blocks: list[str] = []
    current: list[str] = []
    fence_char = ""
    fence_len = 0

    for line in content.splitlines():
        if fence_char:
            current.append(line)
            lead = len(line) - len(line.lstrip(" "))
            rest = line.strip()
            if lead <= 3 and len(rest) >= fence_len and set(rest) == {fence_char}:
                fence_char = ""
        else:
            if line.strip() == "---":
                blocks.append("\n".join(current))
                current = []
                continue
            m = _FENCE_OPEN.match(line)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
            current.append(line)

    blocks.append("\n".join(current))
    return blocks


def _split_vertical(block: str) -> list[str]:
    """Splits a slide block at lines of exactly ``--`` (fence-aware) into
    segments: 1 segment = normal slide, ≥2 = vertically stacked
    subslides. Exact line matching so that ``--`` never matches the first two
    characters of ``---`` (``_split_slides`` is responsible for that)."""
    segments: list[str] = []
    current: list[str] = []
    fence_char = ""
    fence_len = 0

    for line in block.splitlines():
        if fence_char:
            current.append(line)
            lead = len(line) - len(line.lstrip(" "))
            rest = line.strip()
            if lead <= 3 and len(rest) >= fence_len and set(rest) == {fence_char}:
                fence_char = ""
        else:
            if line.strip() == "--":
                segments.append("\n".join(current))
                current = []
                continue
            m = _FENCE_OPEN.match(line)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
            current.append(line)

    segments.append("\n".join(current))
    return segments


def _parse_block(block: str, index: int) -> Slide:
    """Strictly parses a slide block (directives + slide text)."""
    lines = block.splitlines()
    slide = Slide()
    seen: set[str] = set()
    i = 0
    n = len(lines)

    while i < n and not lines[i].strip():
        i += 1

    while i < n:
        m = _DIRECTIVE.match(lines[i])
        if not m:
            break
        key, value = m.group(1), m.group(2).strip()
        if key in seen:
            raise SlideError(tr("Slide {index}: directive '{key}' is specified twice.", index=index, key=key))
        seen.add(key)

        if key == "layout":
            if value not in LAYOUTS:
                raise SlideError(
                    tr("Slide {index}: unknown layout '{value}' (allowed: {allowed}).", index=index, value=value, allowed=", ".join(LAYOUTS))
                )
            slide.layout = value
        elif key == "transition":
            if value not in TRANSITIONS:
                raise SlideError(
                    tr("Slide {index}: unknown transition '{value}' (allowed: {allowed}).", index=index, value=value, allowed=", ".join(TRANSITIONS))
                )
            slide.transition = value
        elif key == "class":
            if not _CLASS.match(value):
                raise SlideError(
                    tr("Slide {index}: invalid class '{value}' (only letters, digits, '-' and '_' allowed).",
                       index=index, value=value)
                )
            slide.css_class = value
        elif key == "background":
            if not _BG_IMAGE.match(value):
                raise SlideError(
                    tr("Slide {index}: invalid background '{value}' (expected: “![Title](/media/…/file.png)” or “![Title](/media/…/file.html)”; for .html applets optionally appended: {zoom}).",  # noqa: E501
                       index=index, value=value, zoom="{zoom=2}")
                )
            slide.background = value
        else:  # notes
            slide.notes = value
        i += 1

    # Columns (@startcolumn … @nextcolumn … @endcolumn) are renderer side
    # (markdown-renderer.js) — the slide text remains a single part.
    slide.columns = ["\n".join(lines[i:]).strip()]
    return slide


def parse_slides(content: str) -> list[Slide]:
    """Parses a slide deck (strict). Empty content → empty list.

    A block with ≥2 ``--`` segments becomes a stack: empty
    parent slide with ``children`` (each segment = one subslide; the
    error number refers to the enclosing slide, i.e. the
    ``---`` block)."""
    if not content or not content.strip():
        return []
    slides: list[Slide] = []
    for i, block in enumerate(_split_slides(content), start=1):
        segments = _split_vertical(block)
        if len(segments) == 1:
            slides.append(_parse_block(segments[0], i))
        else:
            stack = _parse_block("", i)
            stack.children = [_parse_block(seg, i) for seg in segments]
            slides.append(stack)
    return slides


def slide_count(content: str) -> int:
    """Number of displayable (leaf) slides, error-tolerant — for
    tile badges & lists. A stack counts each ``--`` subslide
    (matches Reveal's slide counter)."""
    if not content or not content.strip():
        return 0
    return sum(len(_split_vertical(b)) for b in _split_slides(content))


def strip_slide_notes(content: str) -> str:
    """Removes the ``notes:`` directives from a slide deck (fence-aware).

    Speaker notes must not reach non-tutors (API response →
    not in the DOM). The directive is only removed in its valid position
    (directive chain at the start of a slide, consecutive lines);
    everything else stays unchanged — also ``notes: …`` in running text or
    in code blocks. ``--`` lines are also block boundaries (the
    directive chain of a subslide is thus recognized correctly).
    """
    if not content:
        return ""

    out_lines: list[str] = []
    block_lines: list[str] = []
    fence_char = ""
    fence_len = 0

    def flush_block() -> None:
        # Directive chain at the block start (like _parse_block): skip leading
        # blank lines, then consecutive "key: value" lines.
        n = len(block_lines)
        i = 0
        while i < n and not block_lines[i].strip():
            i += 1
        j = i
        while j < n and _DIRECTIVE.match(block_lines[j]):
            j += 1
        for k in range(i, j):
            m = _DIRECTIVE.match(block_lines[k])
            if m and m.group(1) == "notes":
                continue  # filter out speaker note
            out_lines.append(block_lines[k])
        out_lines.extend(block_lines[j:])
        block_lines.clear()

    for line in content.splitlines():
        if fence_char:
            block_lines.append(line)
            lead = len(line) - len(line.lstrip(" "))
            rest = line.strip()
            if lead <= 3 and len(rest) >= fence_len and set(rest) == {fence_char}:
                fence_char = ""
        else:
            if line.strip() == "---":
                flush_block()
                out_lines.append("---")
                continue
            if line.strip() == "--":
                flush_block()
                out_lines.append("--")
                continue
            m = _FENCE_OPEN.match(line)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
            block_lines.append(line)
    flush_block()

    return "\n".join(out_lines)


# ═══════════════════════════════════════════════════════════════════
# LLM edits: in-place changes to the existing deck
# ═══════════════════════════════════════════════════════════════════

def numbered_slide_content(content: str) -> str:
    """Deck with explicit slide numbers ("%% Folie N %%" markers) — for the
    LLM prompt so the LLM can reference slides without error in "content_edits".
    The markers are NOT part of the deck content.
    """
    if not content or not content.strip():
        return ""
    blocks = [b.strip() for b in _split_slides(content)]
    return "\n\n---\n\n".join(f"%% Folie {i} %%\n{b}" for i, b in enumerate(blocks, start=1))


def _validate_single_slide(block: str, edit_no: int, op: str) -> str:
    """Validates slide content for replace_slide/insert_slide_after:
    not empty, without slide separator (fence-aware), strictly parsable."""
    b = (block or "").strip()
    if not b:
        raise SlideError(tr("Edit {n} (“{op}”): slide content is empty.", n=edit_no, op=op))
    if len(_split_slides(b)) != 1:
        raise SlideError(
            tr("Edit {n} (“{op}”): slide content must not contain a slide separator (“---”).", n=edit_no, op=op)
        )
    parse_slides(b)
    return b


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


def _resolve_span(content: str, old: str, edit_no: int) -> tuple[int, int]:
    """Span of a short snippet that occurs EXACTLY ONCE in the content and
    stays within ONE (sub)slide (no slide or subslide
    separator, fence-aware). Exact search first; as a fallback
    whitespace-insensitive search (line breaks/multiple spaces
    normalized)."""
    if not (old or "").strip():
        raise SlideError(tr("Edit {n} (“replace_span”): “old” is empty.", n=edit_no))
    old_blocks = _split_slides(old)
    if len(old_blocks) > 1 or any(len(_split_vertical(b)) > 1 for b in old_blocks):
        raise SlideError(
            tr("Edit {n} (“replace_span”): “old” must not contain a separator (“---”/“--”).", n=edit_no)
        )
    idx = content.find(old)
    if idx >= 0:
        if content.find(old, idx + 1) >= 0:
            raise SlideError(tr("Edit {n}: snippet “{snippet}…” is ambiguous (multiple matches).", n=edit_no, snippet=old[:60]))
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
    raise SlideError(
        tr("Edit {n}: snippet “{snippet}…” was not found (unambiguously) in the current content.", n=edit_no, snippet=old[:60])
    )


def _slide_number(raw: object, edit_no: int, op: str) -> int:
    """Slide number from an edit ("slide") — int, integral float or
    digit string; all other values → SlideError."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise SlideError(tr("Edit {n} (“{op}”): “slide” must be a number.", n=edit_no, op=op))
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw.lstrip("-").isdigit():
            raise SlideError(tr("Edit {n} (“{op}”): “slide” must be a number.", n=edit_no, op=op))
        return int(raw)
    if isinstance(raw, float) and not raw.is_integer():
        raise SlideError(tr("Edit {n} (“{op}”): “slide” must be an integer.", n=edit_no, op=op))
    return int(raw)


def apply_slide_edits(content: str, edits: object) -> str:
    """Applies the LLM edit list ("content_edits") to an existing
    slide deck.

    Ops:
    - {"op": "replace_slide", "slide": N, "content": "..."}   replace slide N
    - {"op": "insert_slide_after", "slide": N, "content": "..."}
      new slide after N (0 = as first slide)
    - {"op": "delete_slide", "slide": N}                       delete slide N
    - {"op": "replace_span", "old": "...", "new": "..."}
      replace a short, uniquely occurring snippet within ONE (sub)slide
      (must span neither "---" nor "--")

    The slide numbers refer to the deck BEFORE editing. A
    slide can contain "--" subslides: replace_slide/delete_slide act
    on the whole slide (incl. all subslides); the "content" of
    replace_slide/insert_slide_after may itself contain "--" subslides.
    Returns the new content; raises SlideError if an edit is invalid
    or ambiguous (unknown op, slide number out of range,
    "old" not unique) — then nothing is applied.
    """
    if not isinstance(edits, list) or not edits:
        raise SlideError(tr("“content_edits” is not a (non-empty) list of edit objects."))
    if not content or not content.strip():
        raise SlideError(tr("There is no content the edits could be applied to."))

    blocks = [b.strip() for b in _split_slides(content)]
    n = len(blocks)

    replaced: dict[int, str] = {}
    deleted: set[int] = set()
    inserts: dict[int, list[str]] = {}
    span_edits: list[tuple[int, str, str]] = []
    touched: dict[int, str] = {}  # slide → op (conflict detection replace/delete)

    for i, edit in enumerate(edits):
        edit_no = i + 1
        if not isinstance(edit, dict):
            raise SlideError(tr("Edit {n} is not an object.", n=edit_no))
        op = str(edit.get("op") or "").strip()
        if op in ("replace_slide", "insert_slide_after", "delete_slide"):
            slide_no = _slide_number(edit.get("slide"), edit_no, op)
            if op == "insert_slide_after":
                if not 0 <= slide_no <= n:
                    raise SlideError(
                        tr("Edit {n} (“{op}”): slide number {slide} out of range ({lo} to {hi} allowed).",
                           n=edit_no, op=op, slide=slide_no, lo=0, hi=n)
                    )
            elif not 1 <= slide_no <= n:
                raise SlideError(
                    tr("Edit {n} (“{op}”): slide number {slide} out of range ({lo} to {hi} allowed).",
                       n=edit_no, op=op, slide=slide_no, lo=1, hi=n)
                )
            if op == "replace_slide":
                if slide_no in touched:
                    raise SlideError(
                        tr("Edit {n}: slide {slide} is already modified by another edit (“{other}”).",
                           n=edit_no, slide=slide_no, other=touched[slide_no])
                    )
                touched[slide_no] = op
                replaced[slide_no] = _validate_single_slide(str(edit.get("content") or ""), edit_no, op)
            elif op == "delete_slide":
                if slide_no in touched:
                    raise SlideError(
                        tr("Edit {n}: slide {slide} is already modified by another edit (“{other}”).",
                           n=edit_no, slide=slide_no, other=touched[slide_no])
                    )
                touched[slide_no] = op
                deleted.add(slide_no)
            else:  # insert_slide_after
                inserts.setdefault(slide_no, []).append(
                    _validate_single_slide(str(edit.get("content") or ""), edit_no, op)
                )
        elif op == "replace_span":
            span_edits.append((edit_no, str(edit.get("old") or ""), str(edit.get("new") or "")))
        else:
            raise SlideError(tr("Edit {n}: unknown “op” {op}.", n=edit_no, op=repr(op)))

    # Slide ops in one pass on the original blocks (insertion order
    # of the edits preserved); then snippet ops sequentially on the merged
    # content (fresh uniqueness check per edit).
    out_blocks: list[str] = list(inserts.get(0, []))
    for k in range(1, n + 1):
        if k not in deleted:
            out_blocks.append(replaced.get(k, blocks[k - 1]))
        out_blocks.extend(inserts.get(k, []))

    new_content = "\n\n---\n\n".join(out_blocks)

    for edit_no, old, new in span_edits:
        s, e = _resolve_span(new_content, old, edit_no)
        new_content = new_content[:s] + new + new_content[e:]

    # Collapse multiple blank lines that edits can produce.
    new_content = re.sub(r"\n{3,}", "\n\n", new_content)
    # Final strict validation (an empty deck after delete-all is valid).
    parse_slides(new_content)
    return new_content


# ═══════════════════════════════════════════════════════════════════
# Theme
# ═══════════════════════════════════════════════════════════════════

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def _clamp_font_scale_lenient(value) -> float:
    """Clamping for display (invalid values → 1.0, no error)."""
    try:
        return min(FONT_SCALE_MAX, max(FONT_SCALE_MIN, float(value)))
    except (TypeError, ValueError):
        return 1.0


def _clamp_font_scale(value) -> float:
    """Clamping for validation (PUT); invalid values → SlideError."""
    try:
        fs = float(value)
    except (TypeError, ValueError):
        raise SlideError(tr("'{field}' must be a number.", field="font_scale"))
    return min(FONT_SCALE_MAX, max(FONT_SCALE_MIN, fs))


def _clamp_padding_scale_lenient(value) -> float:
    """Clamping for display (invalid values → 1.0, no error)."""
    try:
        return min(PADDING_SCALE_MAX, max(PADDING_SCALE_MIN, float(value)))
    except (TypeError, ValueError):
        return 1.0


def _clamp_padding_scale(value) -> float:
    """Clamping for validation (PUT); invalid values → SlideError."""
    try:
        ps = float(value)
    except (TypeError, ValueError):
        raise SlideError(tr("'{field}' must be a number.", field="padding_scale"))
    return min(PADDING_SCALE_MAX, max(PADDING_SCALE_MIN, ps))


def _clamp_footer_scale_lenient(value) -> float:
    """Clamping for display (invalid values → 1.0, no error)."""
    try:
        return min(FOOTER_SCALE_MAX, max(FOOTER_SCALE_MIN, float(value)))
    except (TypeError, ValueError):
        return 1.0


def _clamp_footer_scale(value) -> float:
    """Clamping for validation (PUT); invalid values → SlideError."""
    try:
        fs = float(value)
    except (TypeError, ValueError):
        raise SlideError(tr("'{field}' must be a number.", field="footer_scale"))
    return min(FOOTER_SCALE_MAX, max(FOOTER_SCALE_MIN, fs))


def _clamp_logo_scale_lenient(value) -> float:
    """Clamping for display (invalid values → 1.0, no error)."""
    try:
        return min(LOGO_SCALE_MAX, max(LOGO_SCALE_MIN, float(value)))
    except (TypeError, ValueError):
        return 1.0


def _clamp_logo_scale(value) -> float:
    """Clamping for validation (PUT); invalid values → SlideError."""
    try:
        ls = float(value)
    except (TypeError, ValueError):
        raise SlideError(tr("'{field}' must be a number.", field="logo_scale"))
    return min(LOGO_SCALE_MAX, max(LOGO_SCALE_MIN, ls))


def resolve_theme(raw: Optional[dict]) -> dict:
    """Fills up a (possibly incomplete) theme with template defaults (lenient)."""
    raw = raw or {}
    template = raw.get("template") if raw.get("template") in THEME_TEMPLATES else "light"
    base = THEME_TEMPLATES[template]

    colors_in = raw.get("colors") or {}
    if not isinstance(colors_in, dict):
        colors_in = {}

    aspect = raw.get("aspect_ratio") if raw.get("aspect_ratio") in ASPECT_RATIOS else DEFAULT_ASPECT

    return {
        "template": template,
        "font": base["font"],
        "colors": {key: (colors_in.get(key) or base[key]) for key in COLOR_KEYS},
        "font_scale": _clamp_font_scale_lenient(raw.get("font_scale", 1.0)),
        "padding_scale": _clamp_padding_scale_lenient(raw.get("padding_scale", 1.0)),
        "footer": bool(raw.get("footer", True)),
        "footer_scale": _clamp_footer_scale_lenient(raw.get("footer_scale", 1.0)),
        "logo_media_id": raw.get("logo_media_id") or None,
        "logo_position": (
            raw.get("logo_position")
            if raw.get("logo_position") in LOGO_POSITIONS
            else DEFAULT_LOGO_POSITION
        ),
        "logo_scale": _clamp_logo_scale_lenient(raw.get("logo_scale", 1.0)),
        "aspect_ratio": aspect,
        "aspect_value": ASPECT_RATIOS[aspect],
        "board": raw.get("board") if raw.get("board") in BOARD_THEMES else DEFAULT_BOARD,
    }


def validate_theme(raw) -> dict:
    """Strictly validates a theme (PUT) and returns the normalized form."""
    if not isinstance(raw, dict):
        raise SlideError(tr("The theme must be a JSON object."))

    theme: dict = {
        "template": "light",
        "colors": {},
        "font_scale": 1.0,
        "padding_scale": 1.0,
        "footer": True,
        "footer_scale": 1.0,
        "logo_media_id": None,
        "logo_position": DEFAULT_LOGO_POSITION,
        "logo_scale": 1.0,
        "aspect_ratio": DEFAULT_ASPECT,
        "board": DEFAULT_BOARD,
    }

    if "template" in raw and raw["template"] is not None:
        t = str(raw["template"])
        if t not in THEME_TEMPLATES:
            raise SlideError(tr("Unknown template '{value}' (allowed: {allowed}).", value=t, allowed=", ".join(THEME_TEMPLATES)))
        theme["template"] = t

    if "colors" in raw and raw["colors"] is not None:
        colors = raw["colors"]
        if not isinstance(colors, dict):
            raise SlideError(tr("'colors' must be an object."))
        for key, value in colors.items():
            if key not in COLOR_KEYS:
                raise SlideError(tr("Unknown color '{value}' (allowed: {allowed}).", value=key, allowed=", ".join(COLOR_KEYS)))
            if not isinstance(value, str) or not _HEX.match(value):
                raise SlideError(tr("Color '{value}' must be in hex format #rrggbb.", value=key))
            theme["colors"][key] = value.lower()

    if "font_scale" in raw and raw["font_scale"] is not None:
        theme["font_scale"] = _clamp_font_scale(raw["font_scale"])

    if "padding_scale" in raw and raw["padding_scale"] is not None:
        theme["padding_scale"] = _clamp_padding_scale(raw["padding_scale"])

    if "footer" in raw and raw["footer"] is not None:
        theme["footer"] = bool(raw["footer"])

    if "footer_scale" in raw and raw["footer_scale"] is not None:
        theme["footer_scale"] = _clamp_footer_scale(raw["footer_scale"])

    if "logo_media_id" in raw:
        value = raw["logo_media_id"]
        if value is None:
            theme["logo_media_id"] = None
        elif isinstance(value, int) and value > 0:
            theme["logo_media_id"] = value
        else:
            raise SlideError(tr("'logo_media_id' must be a number or null."))

    if "logo_position" in raw and raw["logo_position"] is not None:
        pos = str(raw["logo_position"])
        if pos not in LOGO_POSITIONS:
            raise SlideError(
                tr("Unknown logo position '{value}' (allowed: {allowed}).", value=pos, allowed=", ".join(LOGO_POSITIONS))
            )
        theme["logo_position"] = pos

    if "logo_scale" in raw and raw["logo_scale"] is not None:
        theme["logo_scale"] = _clamp_logo_scale(raw["logo_scale"])

    if "aspect_ratio" in raw and raw["aspect_ratio"] is not None:
        a = str(raw["aspect_ratio"])
        if a not in ASPECT_RATIOS:
            raise SlideError(
                tr("Unknown aspect ratio '{value}' (allowed: {allowed}).", value=a, allowed=", ".join(ASPECT_RATIOS))
            )
        theme["aspect_ratio"] = a

    if "board" in raw and raw["board"] is not None:
        b = str(raw["board"])
        if b not in BOARD_THEMES:
            raise SlideError(tr("Unknown board '{value}' (allowed: {allowed}).", value=b, allowed=", ".join(BOARD_THEMES)))
        theme["board"] = b

    return theme
