"""
Label-/Objekt-Scanner für Skript- und Folien-Markdown (fig/eq/code/box/tab/sec)
inkl. gekürzter Objekt-Previews (Hover-Tooltips, LLM-Label-Index).

Reine Funktionen ohne DB/HTTP — verschoben aus api/script.py, damit auch
services/ (z. B. Import, LLM-Kontext) sie nutzen können. api/script.py und
api/slides.py importieren die Namen unverändert weiter.
"""

import re
from typing import Optional, TypedDict

from services import fig_labels
from services.content_edits import mask_code_blocks

# Figuren-/Label-Scan: Single Source of Truth in services/fig_labels.py
# (Parität zum Client-Renderer s. dort) — underscore-Alias, damit die
# Imports in api/slides.py unverändert bleiben.
_scan_fig_labels = fig_labels.scan_fig_labels
_scan_figures = fig_labels.scan_figures

# Regexen identisch zu static/js/markdown-renderer.js:
# Labels werden nur außerhalb von Code-Blöcken gezählt (fenced + inline
# Code werden vorher entfernt). [\w-] ≈ JS [\p{L}0-9_-] (Unicode-Buchstaben,
# Ziffern, Unterstrich, Bindestrich).
_CODE_FENCED_RE = re.compile(r"```[\s\S]*?```")
_CODE_INLINE_RE = re.compile(r"`[^`]+`")
# Optionaler Custom-Tag: {#eq:label tag=Ex} bzw. {#eq:label tag="Vor 1"} →
# „(Ex)“ statt laufender Nummer (wie LaTeX \tag; verbraucht keine Nummer).
# Zeichen bewusst eingeschränkt (landet roh in HTML/LaTeX); Parität zu markdown-renderer.js.
_EQ_TAG = r'''(?:\s+tag=(?:"([\w '*+.-]+)"|([\w'*+.-]+)))?'''
_EQ_LABEL_RE = re.compile(r"\$\$[\s\S]*?\$\$\s*\{#eq:([\w-]+)" + _EQ_TAG + r"\}")


def _scan_eq_labels(content: str) -> list[tuple[str, Optional[str]]]:
    """(Label, Tag|None) der {#eq:…}-Marker in Reihenfolge des Vorkommens (Code-Blöcke ignoriert)."""
    return [
        (m.group(1), (m.group(2) or m.group(3) or "").strip() or None)
        for m in _EQ_LABEL_RE.finditer(fig_labels.strip_code(content))
    ]


def _scan_labels(content: str) -> tuple[list[str], list[str]]:
    """{#fig:…}/{#eq:…}-Labels aus Markdown in Reihenfolge des Vorkommens (Code-Blöcke ignoriert)."""
    figs = _scan_fig_labels(content)
    eqs = [label for label, _tag in _scan_eq_labels(content)]
    return figs, eqs


# Beschriftete Code-Blöcke: {#code:label} auf der ÖFFNENDEN Zeile eines
# Fenced-Blocks (``` …), optional mit Caption [text] auf derselben Zeile
# (Syntax {#code:label}[caption], s. parseFenceHead in markdown-renderer.js).
# Schließende Fences haben eine leere Kopfzeile → werden nicht erkannt.
# Caption-Zeichenkette [^\]]* ≈ JS-Token (bis zum ersten ]).
_CODE_FENCE_OPEN_RE = re.compile(r"^```([^\n]*)$", re.MULTILINE)
_CODE_LABEL_IN_HEAD_RE = re.compile(r"\{#code:([\w-]+)\}")
_CODE_CAPTION_IN_HEAD_RE = re.compile(r"\[([^\]]*)\]")
# Sektions-Label am Ende einer Heading-Zeile: ## Titel {#sec:label}
_SEC_LABEL_TAIL_RE = re.compile(r"\s*\{#sec:([\w-]+)\}\s*$")
# Kapitel-Label: {#sec:label} als EIGENE ZEILE = erste nicht-leere Zeile des Inhalts
_CHAPTER_LABEL_LINE_RE = re.compile(r"\{#sec:([\w-]+)\}")
_HEADING_NUM_LINE_RE = re.compile(r"^(#{2,6})\s+(.*\S)\s*$", re.MULTILINE)



def _scan_code_labels(content: str) -> list[tuple[str, str]]:
    """(Label, Caption) beschrifteter Code-Blöcke in Reihenfolge des Vorkommens.

    Im Gegensatz zu Figuren/Gleichungen wird hier genau in den Code-Blöcken
    gesucht: {#code:label} steht auf der öffnenden ```-Zeile (Tokens in
    beliebiger Reihenfolge, nahtlos oder mit Leerzeichen, s. parseFenceHead).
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


# Beschriftete Boxen: {#box:label} und [Caption] je max. einmal auf der
# @startbox:{typ}-Zeile (oder legacy @box:{typ}), in beliebiger Reihenfolge,
# ansonsten nur Leerraum —
# Semantik identisch zum Box-Tokenizer in markdown-renderer.js. WICHTIG:
# JEDER der beiden Token-Typen ist einzeln zulässig (Label OHNE Caption =
# nummerierte Box ohne eigene Überschrift — der Normalfall!).
# Ungültige Schreibweise (weitere Zeilentexte) → Box bleibt literal dort,
# daher zählt sie hier auch nicht.
# Caption: . (greedy) = vom ERSTEN [ bis zum LETZTEN ] der Zeile (nicht bis
# zum ersten ]!): Formeln wie $[0,1]$ im Titel enthalten Klammerpaare.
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
    """Label aus einem _BOX_LABEL_RE/_BOX_HEAD_RE-Match (eine der drei Gruppen)."""
    return m["box_lbl1"] or m["box_lbl2"] or m["box_lbl3"] or ""


def _scan_box_labels(content: str) -> list[tuple[str, str]]:
    """(Label, Typ) beschrifteter Boxen in Reihenfolge des Vorkommens.

    {#box:label} steht auf der @startbox:{typ}-Zeile (optional mit [Caption]).
    Code-Blöcke werden ignoriert (@startbox:… in Code bleibt literal).
    """
    text = _CODE_FENCED_RE.sub("", content or "")
    text = _CODE_INLINE_RE.sub("", text)
    return [(_box_label_of(m), m["box_type"]) for m in _BOX_LABEL_RE.finditer(text)]


# Beschriftete Tabellen: Pipe-Tabellen-Block (Zeilen beginnend mit |) +
# Label-Zeile {#tab:label} direkt darunter, optional mit Caption [text] und
# Zoom {zoom=X} (Syntax {#tab:label}[caption]{zoom=X}, s. markdown-renderer.js;
# Zoom = Tabellenschrift ×X, clientseitig via --tab-zoom). Leerzeilen zwischen
# Tabelle und Label sind erlaubt (wie \s* bei eq/fig). Caption-Zeichenkette
# [^\]]* ≈ JS-Token (bis zum ersten ]). Text nach der Caption/Zoom → kein Match
# (Tippfehler bleiben literal, wie bei den Box-Labels).
_TAB_CAPTION_RE = re.compile(
    r"(?:^[ \t]*\|[^\n]*\r?\n)+[ \t]*(?:\r?\n[ \t]*)*\{#tab:([\w-]+)\}(?:[ \t]*\[([^\]]*)\])?(?:[ \t]*\{\.?zoom=[\d.]+\})?[ \t]*(?:\r?\n|$)",
    re.MULTILINE,
)


def _scan_tables(content: str) -> list[tuple[str, str]]:
    """(Caption, Label) beschrifteter Tabellen in Reihenfolge des Vorkommens (Code-Blöcke ignoriert)."""
    text = _CODE_FENCED_RE.sub("", content or "")
    text = _CODE_INLINE_RE.sub("", text)
    # Gruppen-Reihenfolge im Regex ist (Label, Caption) → hier auf (Caption, Label) drehen
    return [(m.group(2) or "", m.group(1)) for m in _TAB_CAPTION_RE.finditer(text)]


# ─── Hover-Previews für Referenz-Tooltips ─────────────────────────────────
# Label → gekürzter Objektinhalt (eq: LaTeX-Quelltext, code: Code, box:
# Box-Inhalt als Plain-Text, fig: Caption). Das Frontend rendert den Wert
# im Hover-Tooltip aufgelöster @fig:/@eq:/@code:/@box:-Referenzen (eq per
# KaTeX, code in <pre>, Rest als Text).
_PREVIEW_LIMIT = 320
# $$…$$-Block inkl. Label (wie _EQ_LABEL_RE, zusätzlich mit LaTeX-Gruppe).
# Die LaTeX-Gruppe darF keine $$-Grenze überschreiten (Tempered Token):
# sonst zwingt ein UNbeschrifteter Display-Block vor dem beschrifteten die
# Gruppe zu einem Span über beide Blöcke, und die Preview zeigt die falsche
# Gleichung. Nur der Block, dem das Label direkt (nur Whitespace) folgt,
# liefert die Preview — dieselbe Semantik wie der JS-Renderer (dort ist die
# Label-Gruppe optional, daher spannt es nie).
_EQ_PREVIEW_RE = re.compile(r'''\$\$((?:(?!\$\$)[\s\S])*?)\$\$\s*\{#eq:([\w-]+)(?:\s+tag=(?:"[\w '*+.-]+"|[\w'*+.-]+))?\}''')
# Fenced-Block inkl. Inhalt (Label auf der ÖFFNENDEN Zeile, s. _scan_code_labels).
_CODE_BLOCK_RE = re.compile(r"^```([^\n]*)\n?([\s\S]*?)^```[ \t]*$", re.MULTILINE)
# Box-Öffnung inkl. Head-Zeile (Label auf der @startbox:-Zeile, s. _BOX_LABEL_RE;
# Gruppen: box_type, box_lbl1/2/3, box_cap2/3). NICHT verankert (wie früher):
# eine mittelzeilige Öffnung (z. B. Bullet) zählt mit. Der Inhalt wird
# tiefenbasiert per _find_box_close ermittelt — Boxen sind NESTBAR
# (s. markdown-renderer.js); der alte Nicht-greedy-Regex brach beim innersten
# @endbox ab und verlor den Rest der äußeren Box.
_BOX_HEAD_RE = re.compile(r"@(?:start)?box:(?P<box_type>[\w-]+)" + _BOX_LABEL_HEAD + r"[ \t]*\r?\n")
# Start-/End-Events für die Tiefenzählung (Parität zu BOX_EVENT_RE in JS).
_BOX_EVENT_RE = re.compile(r"@startbox:[\w-]+|@endbox")


def _find_box_close(text: str, start: int) -> re.Match | None:
    """Zugehöriges @endbox (Zeilenanfang) zur bei start geöffneten Box —
    verschachtelte Boxen werden per Tiefenzählung gepaart; None = ungeschlossen."""
    depth = 1
    for m in _BOX_EVENT_RE.finditer(text, start):
        if m.group(0).startswith("@startbox"):
            depth += 1
            continue
        if m.start() != 0 and text[m.start() - 1] != "\n":
            continue  # nicht Zeilenanfang → literal (wie in JS)
        depth -= 1
        if depth == 0:
            return m
    return None
# Tabelle inkl. Block (Label-Zeile nach dem Block, s. _TAB_CAPTION_RE;
# {zoom=X} nicht erfasst — die Preview braucht nur Tabellen-Block + Label).
_TAB_CONTENT_RE = re.compile(
    r"((?:^[ \t]*\|[^\n]*\r?\n)+)[ \t]*(?:\r?\n[ \t]*)*\{#tab:([\w-]+)\}(?:[ \t]*\[([^\]]*)\])?(?:[ \t]*\{\.?zoom=[\d.]+\})?[ \t]*(?:\r?\n|$)",
    re.MULTILINE,
)
# Formel-Span ($$…$$-Block oder $…$ inline) — für math-bewusste Preview-Bearbeitung.
_MATH_SPAN_RE = re.compile(r"\$\$[\s\S]*?\$\$|\$[^$\n]+?\$")


def _truncate_preview(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    """Kürzt auf limit Zeichen — aber nie mitten in einer Formel (sonst
    bliebe ein offenes $ stehen, das das Frontend nicht rendern kann)."""
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    pos = limit
    for m in _MATH_SPAN_RE.finditer(t):
        if m.start() >= pos:
            break
        if m.end() > pos:  # Schnitt liegt im Formel-Span → vor ihn schieben
            pos = m.start()
    return t[:pos].rstrip() + " …"


def _preview_plain(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    """Markdown → grober Plain-Text (für Box-Previews im Tooltip).

    Formeln ($…$ / $$…$$) bleiben ERKÄNNBAR erhalten (das Frontend rendert
    sie im Tooltip per KaTeX); Emphasis-Marker werden nur AUSSERHALB von
    Formeln entfernt, damit z. B. $x_i^2$ nicht zu $xi^2$ wird.
    """
    t = _CODE_FENCED_RE.sub(" ", text or "")
    t = _CODE_INLINE_RE.sub(lambda m: m.group(0).strip("`"), t)
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r" [\1] ", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s+", "", t, flags=re.MULTILINE)
    # Label-Marker ({#eq:x}, {#fig:x}, …) sind im Rendering unsichtbar → raus.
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
    """Kind-prefixed Label → Preview-Text (gekürzt) der beschrifteten Objekte.

    Ergänzt die _scan_*-Funktionen um den INHALT (für Hover-Tooltips).
    Pro „kind:label“ gewinnt das erste Vorkommen. fig/eq/box/tab werden wie
    die jeweiligen _scan_* außerhalb von Code-Blöcken gesucht, code IN den
    Code-Blöcken (Label auf der öffnenden ```-Zeile). tab = Tabellen-Zeilen
    als Plain-Text (Formeln bleiben erkennbar, s. _preview_plain).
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
            continue  # ungeschlossene Box bleibt literal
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
    """Inline-Markdown (Code, Links, Betonung) aus einem Heading-Titel entfernen —
    für die Anzeige im Inhaltsverzeichnis. LaTeX ($…$) und Zitationen
    (@cite:/@citet:/@citep:) bleiben erhalten, damit der Renderer
    (renderCaptionRef) sie als KaTeX bzw. Zitations-Link rendern kann."""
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
    """Eine erkannte Markdown-Section (h2–h6) mit optionalem {#sec:label}."""

    level: int
    title: str
    label: Optional[str]


def _scan_headings(content: str) -> list[_ScannedHeading]:
    """Markdown-Sections h2–h6 (Code-Blöcke ignoriert): level, title, optionales {#sec:label}."""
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
    """Kapitellokale Nummerierung: h2 → N, h3 → N.M, h4 → N.M.K, h5 → N.M.K.L, h6 → N.M.K.L.M."""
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
    """Kapitel-Label = {#sec:label} als eigene Zeile = erste nicht-leere Zeile
    des Inhalts (sonst "").

    Die Label-Zeile selbst wird nicht gerendert (Renderer entfernt sie).
    @sec:label verweist aus anderen Kapiteln auf das Kapitel („Kap. N“).
    """
    for line in (content or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = _CHAPTER_LABEL_LINE_RE.fullmatch(line)
        return m.group(1) if m else ""
    return ""


# ─── LLM-Label-Index ──────────────────────────────────────────────────────
# Deterministischer Label-Index eines Kapitels/Decks für LLM-Prompts (statt
# Label-Listen in den LLM-Zusammenfassungen): Label + gekürzter Inhalt.
# Kürzung wie die Tooltips (math-sicher), nur mit kleineren Limits.
LLM_INDEX_LIMITS = {"eq": 200, "fig": 200, "tab": 200, "box": 80, "code": 80}


def label_index_lines(content: str) -> list[str]:
    """Zeilen „- @kind:label: Inhalt“ aller beschrifteten Objekte (+ @sec-Labels)."""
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
