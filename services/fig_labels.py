r"""
Server-side detection of numbered figures and their {#fig:…}-labels.

Single source of truth for api/script.py (refmap, list of figures,
previews), api/slides.py (S-numbers of the slides) and services/content_edits.py
(LLM edit label warnings): detection must match exactly the figures that the
client renderer (static/js/markdown-renderer.js, steps 1e/1e0) also
numbers — otherwise the refmap drifts apart and the client falls back to the
per-render S-count (every slide then shows "Fig. S1").

Rules (mirror of the client):
- Alt text: arbitrary, up to TWO levels of nested brackets are
  allowed ([[x]] works, [[[x]]] does not) — parity with IMG_REF in the client.
- Simple figure: ![Alt](src) + token tail. Tail = consecutive
  {…} blocks, separated by whitespace or exactly one line break (no blank line).
  Token types (each at most once, in ANY order):
  {#fig:label}, {#fragment}/{#fragment:id} (also {#Fragment}), {#aaid:label},
  {.?height=X} (suffix ∅ or "px"), {.?zoom=X} (zoom only for simple
  figures/applets, NOT for subfigure complexes) and
  {.?autoplay=…}/{.?controls=…}/{.?loop=…}/{.?muted=…} (true/false, leading
  dot optional — only if the src is an internal mp4/webm video).
  Unknown token or duplicate → the figure stays literal (is not
  numbered, no label).
- Subfigure complex: ![Overall]( inner inner ) + same tail (without zoom,
  without video attributes).
  For each inner the client allows only {height=X} and/or {#fig:label} and — for
  video inners — the video playback attributes (each at most once, any
  order). Valid = inners AND tail valid; only then
  the complex counts as ONE figure (numbered with outer {#fig:label}
  OR at least one labeled inner), and the inner ![…](…) do not
  count as figures of their own. Invalid complex → stays literal: the inner
  figures are then parsed like normal images (and count as
  such, if applicable).
- Code blocks (fenced + inline) are removed beforehand — labels in them do not
  count. [\w-] ≈ JS [\p{L}0-9_-] (Unicode letters, digits, underscore,
  hyphen).
"""

import re
from typing import Optional

_CODE_FENCED_RE = re.compile(r"```[\s\S]*?```")
_CODE_INLINE_RE = re.compile(r"`[^`]+`")

# Whitespace between reference and token: space/tab or exactly ONE
# line break (no blank line) — identical to JS ATTR_BLOCK.
_GAP = r"[ \t]*(?:\r?\n[ \t]*)?"
_ATTR_BLOCK_RE = re.compile(_GAP + r"\{([^{}]*)\}")

# Token-Typen einer Abbildung (JS 1e), je max. einmal, beliebige Reihenfolge.
_TOK_FIG_RE = re.compile(r"#fig:([\w-]+)")
_TOK_FRAG_RE = re.compile(r"#([Ff])ragment(?::[\w-]+)?")
_TOK_AAID_RE = re.compile(r"#aaid:[\w-]+")
_TOK_HEIGHT_RE = re.compile(r"\.?height=([\d.]+)([a-z]*)")
_TOK_ZOOM_RE = re.compile(r"\.?zoom=([\d.]+)")
_TOK_VIDEO_RE = re.compile(r"\.?(autoplay|controls|loop|muted)=(true|false)", re.IGNORECASE)


def _is_video_src(src: str) -> bool:
    """Internal mp4/webm video (parity: isVideoSrc in markdown-renderer.js)."""
    return not re.match(r"https?://", src, re.IGNORECASE) and bool(
        re.search(r"\.(mp4|webm)$", re.split(r"[?#]", src)[0], re.IGNORECASE)
    )

# Alt text: [^\[\]] or up to TWO levels of bracketed groups — parity with
# IMG_REF in markdown-renderer.js. Without the brackets,
# ![…$(\phi = [\phi_0, \phi_1])$…] breaks at the first ] → figure not recognized
# (unnummeriert, Caption fehlt, {#fig:label} bleibt literal).
_ALT = r"((?:[^\[\]]|\[(?:[^\[\]]|\[[^\]]*\])*\])*)"

# Simple figure (JS IMG_REF): src = [^)\s]+ (deliberately also allows `!` —
# for unmasked invalid complexes the outer head thus matches the
# first inner; the client has the same case (src.startsWith('!') guard),
# both sides count exactly the same labels.
_IMG_RE = re.compile(r"!\[" + _ALT + r"\]\(([^)\s]+)\)")

# Subfigure complex (JS SUBFIG_RE): per inner ![Alt](src) + up to six
# arbitrary {…} blocks (src excludes `!` so that the outer head
# ![Overall]( does not match the first inner). The validation of the inners
# (only height/fig allowed) happens in _subfig_inners() — as in the client
# (SUBFIG_RE matcht lose, _parseSubfigInners validiert streng).
# Inner alt: brackets like _ALT, but NOT capturing (the
# group numbers of _SUBFIG_ANY_RE stay stable: 1 = outer caption,
# 2 = Inner-Sequenz).
_INNER_SRC = r"!\[(?:[^\[\]]|\[(?:[^\[\]]|\[[^\]]*\])*\])*\]\([^)\s!]+\)(?:" + _GAP + r"\{[^{}]*\}){0,6}"
_SUBFIG_ANY_RE = re.compile(
    r"!\[" + _ALT + r"\]\([ \t]*(?:\r?\n[ \t]*)?("
    + _INNER_SRC
    + r"(?:[ \t\r\n]+"
    + _INNER_SRC
    + r")+"
    + r")[ \t]*(?:\r?\n[ \t]*)?\)"
)
_INNER_HEAD_RE = re.compile(r"!\[" + _ALT + r"\]\(([^)\s!]+)\)")
_INNER_WS_RE = re.compile(r"[ \t\r\n]+")


def strip_code(content: str) -> str:
    """Remove fenced + inline code blocks (labels in code do not count)."""
    text = _CODE_FENCED_RE.sub("", content or "")
    return _CODE_INLINE_RE.sub("", text)


def _parse_attr_tail(
    text: str, pos: int, allow_zoom: bool, video: bool = False
) -> tuple[bool, Optional[str], int, int]:
    """Consumes consecutive {…} tokens after a media reference
    (pos = position JUST after the closing ")" of the reference).

    Returns (valid, fig label or None, label pos, end pos). valid=False on
    unknown token or duplicate — the client then leaves the medium
    literal (no number, no label).
    """
    label: Optional[str] = None
    label_pos = -1
    seen: set[str] = set()
    end = pos
    while (bm := _ATTR_BLOCK_RE.match(text, end)):
        tok = bm.group(1).strip()
        kind: Optional[str] = None
        if _TOK_FIG_RE.fullmatch(tok):
            kind = "fig"
        elif _TOK_FRAG_RE.fullmatch(tok):
            kind = "frag"
        elif _TOK_AAID_RE.fullmatch(tok):
            kind = "aaid"
        elif (hm := _TOK_HEIGHT_RE.fullmatch(tok)) and hm.group(2) in ("", "px"):
            kind = "height"
        elif allow_zoom and _TOK_ZOOM_RE.fullmatch(tok):
            kind = "zoom"
        elif video and (vm := _TOK_VIDEO_RE.fullmatch(tok)):
            kind = "video:" + vm.group(1).lower()
        if kind is None or kind in seen:
            return False, None, -1, end
        if kind == "fig":
            label = tok[len("#fig:") :]
            label_pos = bm.start(1) + len("#fig:")
        seen.add(kind)
        end = bm.end()
    return True, label, label_pos, end


def _subfig_inners(inner_text: str) -> Optional[list[tuple[int, Optional[str], str]]]:
    """Resolve the inners of a subfigure complex (parity: JS _parseSubfigInners).

    Returns [(label pos, fig label or None, caption)] relative to inner_text,
    or None if the complex is invalid: inner with a token other than
    height/fig, duplicate, gap with non-whitespace or <2 inners. The client
    then leaves it literal (the inners are parsed as normal images).
    """
    inners: list[tuple[int, Optional[str], str]] = []
    rest = inner_text
    off = 0  # prefix already consumed (for absolute label positions)
    while True:
        hm = _INNER_HEAD_RE.match(rest)
        if not hm:
            return None
        caption = hm.group(1)
        rest = rest[hm.end() :]
        off += hm.end()
        label: Optional[str] = None
        label_pos = -1
        height_seen = False
        vid_seen: set[str] = set()
        video = _is_video_src(hm.group(2))
        for _ in range(6):
            am = _ATTR_BLOCK_RE.match(rest)
            if not am:
                break
            tok = am.group(1).strip()
            fm = _TOK_FIG_RE.fullmatch(tok)
            hm2 = _TOK_HEIGHT_RE.fullmatch(tok)
            if fm:
                if label is not None:
                    return None  # Duplikat-Label
                label = fm.group(1)
                label_pos = off + am.start(1) + len("#fig:")
            elif hm2:
                if hm2.group(2) not in ("", "px") or height_seen:
                    return None  # falscher Suffix bzw. Duplikat-Height
                height_seen = True
            elif video and (vm := _TOK_VIDEO_RE.fullmatch(tok)):
                name = vm.group(1).lower()
                if name in vid_seen:
                    return None  # Duplikat
                vid_seen.add(name)
            else:
                return None  # unbekanntes Token (z. B. {#fragment}, {zoom=…})
            rest = rest[am.end() :]
            off += am.end()
        inners.append((label_pos, label, caption))
        if not rest:
            break
        gm = _INNER_WS_RE.match(rest)
        if not gm:
            return None  # gap is not pure whitespace
        rest = rest[gm.end() :]
        off += gm.end()
    return inners if len(inners) >= 2 else None


def _complex_info(
    text: str, m: "re.Match[str]"
) -> Optional[tuple[Optional[str], int, list[tuple[int, Optional[str], str]], int]]:
    """Valid subfigure complex (parity: JS 1e0) →
    (outer label or None, label pos,
    [(inner label pos, inner label, inner caption)], end of the valid
    outer token tail) — all absolute positions in text.

    None if inners or tail are invalid — the client then leaves the complex
    literal (the inners are parsed as normal images).
    """
    inners = _subfig_inners(m.group(2))
    if inners is None:
        return None
    valid, label, label_pos, tail_end = _parse_attr_tail(text, m.end(), allow_zoom=False)
    if not valid:
        return None
    base = m.start(2)
    return (label, label_pos, [(base + p, l, c) for p, l, c in inners], tail_end)


def mask_subfigs(text: str) -> str:
    """VALID subfigure complexes (incl. valid outer token tail)
    masked length-preserving — exactly the complexes that the client (JS 1e0)
    masks, so that the inner ![…](…) and their {#fig:}-labels are not
    collected as figures of their own. Invalid complexes stay in place:
    their inners are then counted via the simple-image path (parity).

    text must be code-cleaned (see strip_code).
    """

    def _sub(m: "re.Match[str]") -> str:
        info = _complex_info(text, m)
        if info is None:
            return m.group(0)
        return " " * (info[3] - m.start())

    return _SUBFIG_ANY_RE.sub(_sub, text)


def _numbered_figure_events(
    text: str,
) -> list[tuple[int, tuple[str, Optional[str], int, list[tuple[int, Optional[str], str]]]]]:
    """All figures that the client (JS 1e/1e0) numbers, as
    (position, (caption, label, label pos,
    [(inner label pos, inner label, inner caption)])) in text order.
    text must be code-cleaned (see strip_code).

    Numbered = simple figure with {#fig:label} in the (fully valid)
    token tail; subfigure complex with outer {#fig:label} OR at least
    one labeled inner (then the label may be None). Inners do not count
    as figures of their own (see mask_subfigs).
    """
    found: list[tuple[int, tuple[str, Optional[str], int, list[tuple[int, Optional[str], str]]]]] = []
    for m in _SUBFIG_ANY_RE.finditer(text):
        info = _complex_info(text, m)
        if info is None:
            continue  # invalid → literal; the inners count via the image path
        label, label_pos, inners, _tail_end = info
        if label is None and not any(l is not None for _p, l, _c in inners):
            continue  # no label anywhere → no number
        found.append((m.start(), (m.group(1), label, label_pos, inners)))
    masked = mask_subfigs(text)
    for m in _IMG_RE.finditer(masked):
        valid, label, label_pos, _end = _parse_attr_tail(
            masked, m.end(), allow_zoom=True, video=_is_video_src(m.group(2))
        )
        if valid and label is not None:
            found.append((m.start(), (m.group(1), label, label_pos, [])))
    found.sort(key=lambda e: e[0])
    return found


def scan_figures(
    content: str,
) -> list[tuple[str, Optional[str], Optional[list[tuple[Optional[str], str]]]]]:
    """(Caption, label, inners) of numbered figures in order of
    occurrence (code blocks ignored).

    Numbered = simple figure with {#fig:label} in the valid token tail
    (tokens in any order, see module docstring) or valid
    subfigure complex with outer {#fig:label} OR at least one labeled
    inner (then the label may be None — parity JS 1e0). Inners of a complex
    do not count as figures of their own (see mask_subfigs); inners =
    [(fig label or None, inner caption)], otherwise None.
    """
    out: list[tuple[str, Optional[str], Optional[list[tuple[Optional[str], str]]]]] = []
    for _pos, (cap, label, _label_pos, inners) in _numbered_figure_events(strip_code(content)):
        out.append((cap, label, [(l, c) for _p, l, c in inners] if inners else None))
    return out


def scan_fig_labels(content: str) -> list[str]:
    """All {#fig:…}-labels of numberable figures in order of
    occurrence (code blocks ignored): outer complex labels, labels of their
    inners (also fig labels) and labels of simple figures.
    Invalid token tails (duplicate/unknown token) yield no label —
    the client does not count them (refmap parity).
    """
    found: list[tuple[int, str]] = []
    for _pos, (_cap, label, label_pos, inners) in _numbered_figure_events(strip_code(content)):
        for pos, ilabel, _cap in inners:
            if ilabel is not None:
                found.append((pos, ilabel))
        if label is not None:
            found.append((label_pos, label))
    return [label for _pos, label in sorted(found)]
