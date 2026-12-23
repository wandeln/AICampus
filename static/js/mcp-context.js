// MCP client context (get_user_focus):
// Reports the current UI state of the course pages to the backend so the
// MCP client (e.g. ChatGPT) can see where the user is currently working:
//
//   - URL (the server derives course + page from it)
//   - selected text + context (±120 characters, same normalization as
//     the "questions in the script" quote mechanics in script.html)
//   - current script chapter (data-section-id map)
//   - current slide (Reveal hook, incl. slide text)
//
// - Only on /courses/{id}/… pages; reports come only from the focused
//   window/tab (multi-tab/window: most recently active tab wins — tabs in the
//   background or in adjacent, unfocused windows never report,
//   e.g. follow mode or presentation on the projector)
// - Fire-and-forget: errors silent, no UI, no analytics, no content log
// - Slide hook (set up in slides_edit.html / slides_present.html AFTER
//   reveal.initialize()):
//       aicMcpWireReveal(reveal, slidesEl)
//   All other pages (tasks, Applet Studio, …) need no hook:
//   URL + selection are enough.
// Details: docs/LLM-plans/mcp-client-context.md
(function () {
  "use strict";

  if (!/^\/courses\/\d+/.test(location.pathname)) return;

  // ── Text extraction ─────────────────────────────────────────────────

  // Invisible/skipped texts (KaTeX MathML, SVG, speaker notes):
  // same filter for selection AND slide text extraction.
  const AUX_SELECTOR = ".katex-mathml, svg, aside.notes";
  function auxFilter(node) {
    if (node.nodeType !== Node.TEXT_NODE) return NodeFilter.FILTER_SKIP;
    const p = node.parentElement;
    if (p && p.closest(AUX_SELECTOR)) return NodeFilter.FILTER_REJECT;
    return NodeFilter.FILTER_ACCEPT;
  }

  // Plain text of a DOM subtree (whitespace collapsed), max. limit.
  function extractText(root, limit) {
    let out = "";
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, auxFilter);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      out += " " + n.nodeValue;
      if (out.length > limit + 200) break;
    }
    out = out.replace(/\s+/g, " ").trim();
    return out.slice(0, limit) || null;
  }

  // Normalized full text of the root + offsets map: as in script.html
  // (whitespace → single ' '); pos[i] = original index of norm[i].
  function textMap(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, auxFilter);
    const nodes = [];
    let full = "";
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      nodes.push(n);
      full += n.nodeValue;
    }
    if (!full.length) return null;
    let norm = "";
    const pos = [];
    for (let i = 0; i < full.length; i++) {
      const ch = full[i];
      if (/\s/.test(ch)) {
        if (norm && /\s/.test(norm[norm.length - 1])) continue;
        norm += " ";
      } else {
        norm += ch;
      }
      pos.push(i);
    }
    // Inverse map: original index → normalized index (further whitespace
    // characters of a run inherit the index of the first)
    const inv = new Array(full.length);
    for (let i = 0; i < pos.length; i++) inv[pos[i]] = i;
    for (let i = 1; i < full.length; i++) if (inv[i] === undefined) inv[i] = inv[i - 1];
    return { nodes, full, norm, inv };
  }

  // Is the range inverted (dragged right→left)? Same primitives
  // as in script.html (only compareDocumentPosition).
  function rangeInverted(r) {
    const sc = r.startContainer, so = r.startOffset;
    const ec = r.endContainer, eo = r.endOffset;
    if (sc === ec) return eo < so;
    const rel = ec.compareDocumentPosition(sc);
    if (rel & Node.DOCUMENT_POSITION_FOLLOWING) return true;
    if (rel & Node.DOCUMENT_POSITION_CONTAINS) {
      let c = sc;
      while (c.parentNode !== ec && c.parentNode) c = c.parentNode;
      let k = 0;
      for (let x = ec.firstChild; x && x !== c; x = x.nextSibling) k++;
      return eo <= k;
    }
    if (rel & Node.DOCUMENT_POSITION_CONTAINED_BY) {
      let c = ec;
      while (c.parentNode !== sc && c.parentNode) c = c.parentNode;
      let k = 0;
      for (let x = sc.firstChild; x && x !== c; x = x.nextSibling) k++;
      return so > k;
    }
    return false;
  }

  // Selection → quote (≤1000) + context (±120 in normalized space, omitted
  // for very long selections — the quote is then unambiguous) + offset
  // of the selection within the context. Logic as in sqSelectionInfo in script.html.
  function selectionInfo(root, range) {
    let sc = range.startContainer, so = range.startOffset;
    let ec = range.endContainer, eo = range.endOffset;
    if (rangeInverted(range)) [sc, so, ec, eo] = [ec, eo, sc, so];
    const nr = document.createRange();
    nr.setStart(sc, so);
    nr.setEnd(ec, eo);
    const map = textMap(root);
    if (!map) return null;
    let a = null, b = null, running = 0;
    for (const n of map.nodes) {
      if (nr.intersectsNode(n)) {
        let x = 0, y = n.nodeValue.length;
        if (nr.startContainer === n) x = nr.startOffset;
        if (nr.endContainer === n) y = nr.endOffset;
        if (y > x) {
          if (a === null) a = running + x;
          b = running + y;
        }
      }
      running += n.nodeValue.length;
    }
    if (a === null || b === null || b <= a) return null;
    let s = map.inv[a], e = map.inv[b - 1] + 1;
    while (s < e && map.norm[s] === " ") s++;
    while (e > s && map.norm[e - 1] === " ") e--;
    if (e <= s) return null;
    const quote = map.norm.slice(s, e).slice(0, 1000);
    const cStart = Math.max(0, s - 120);
    const cEnd = Math.min(map.norm.length, e + 120);
    let ctx = null, off = 0;
    if (cEnd - cStart <= 1990) {
      ctx = map.norm.slice(cStart, cEnd);
      off = s - cStart;
    }
    return { quote, ctx, off };
  }

  // Current selection → {quote, ctx, off, sectionId} or null.
  // Selection inside text fields (edit mode) does not count.
  function captureSelection() {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) return null;
    const range = sel.getRangeAt(0);
    const anc = range.commonAncestorContainer;
    if (anc.nodeType === Node.ELEMENT_NODE &&
        (anc.tagName === "TEXTAREA" || anc.tagName === "INPUT")) return null;
    let el = anc.nodeType === Node.TEXT_NODE ? anc.parentElement : anc;
    if (!el || !el.closest) return null;
    const card = el.closest("[data-section-id]");
    const sectionId = card ? (parseInt(card.getAttribute("data-section-id")) || null) : null;
    // Context root: slide section > markdown content (script chapter,
    // task description/solution, …)
    let root = null;
    if (el.closest(".reveal .slides")) root = el.closest("section");
    else root = el.closest(".markdown-preview");
    const info = root ? selectionInfo(root, range) : null;
    let quote = info ? info.quote : (sel.toString() || "").replace(/\s+/g, " ").trim();
    if (!quote) return null;
    return {
      quote: quote.slice(0, 1000),
      ctx: info ? info.ctx : null,
      off: info ? info.off : 0,
      sectionId,
    };
  }

  // Selection of the page. While the user works in the AI/DM panel, the last
  // selection made before still counts (clicking into the input field clears it).
  let pageSel = null, pageRange = null; // pageRange: its place in the DOM
  const inPanel = (n) => !!(n && (n.nodeType === Node.ELEMENT_NODE ? n : n.parentElement)?.closest("#ai-panel, #dm-panel"));
  function pageSelection() {
    const sel = window.getSelection();
    if (!inPanel(document.activeElement) && !inPanel(sel && sel.anchorNode)) {
      pageSel = captureSelection();
      pageRange = pageSel && sel.getRangeAt(0).cloneRange();
    }
    return pageSel;
  }
  document.addEventListener("pointerdown", (e) => { if (inPanel(e.target)) pageSelection(); }, true);

  // Current script chapter: with a selection → the card containing it;
  // without → the card covering the viewport center (otherwise the nearest).
  function currentSectionId(selInfo) {
    if (selInfo && selInfo.sectionId) return selInfo.sectionId;
    const cards = document.querySelectorAll("[data-section-id]");
    if (!cards.length) return null;
    const mid = window.innerHeight / 2;
    let best = null, bestDist = Infinity;
    for (const c of cards) {
      const r = c.getBoundingClientRect();
      if (!r.height) continue;
      if (r.top <= mid && r.bottom >= mid) {
        return parseInt(c.getAttribute("data-section-id")) || null;
      }
      const d = Math.min(Math.abs(r.top - mid), Math.abs(r.bottom - mid));
      if (d < bestDist) { bestDist = d; best = c; }
    }
    return best ? (parseInt(best.getAttribute("data-section-id")) || null) : null;
  }

  // ── Slide state (set by aicMcpWireReveal) ─────────────
  let slideState = null; // {index (1-based, flat), count}

  // Current slide section via Reveal's .present class; with
  // multiple previews (e.g. deck overview) the one at the viewport center.
  function currentSlideSection() {
    const sections = document.querySelectorAll(".reveal .slides section.present");
    if (!sections.length) return null;
    if (sections.length === 1) return sections[0];
    const mid = window.innerHeight / 2;
    let best = null, bestDist = Infinity;
    for (const s of sections) {
      const r = s.getBoundingClientRect();
      if (!r.height) continue;
      if (r.top <= mid && r.bottom >= mid) return s;
      const d = Math.min(Math.abs(r.top - mid), Math.abs(r.bottom - mid));
      if (d < bestDist) { bestDist = d; best = s; }
    }
    return best;
  }

  // Current slide → {index?, count?, text?} or null (no slide
  // visible → null, instead of reporting stale values).
  function currentSlide() {
    const section = currentSlideSection();
    if (!section) return null;
    const out = {};
    if (slideState) {
      out.index = slideState.index;
      out.count = slideState.count;
    }
    const text = extractText(section, 2000);
    if (text) out.text = text;
    return Object.keys(out).length ? out : null;
  }

  // ── Reporting ──────────────────────────────────────────────────────────

  function buildPayload() {
    const selInfo = pageSelection();
    const payload = { url: location.pathname };
    if (selInfo) {
      payload.selection = selInfo.quote;
      if (selInfo.ctx) {
        payload.selection_context = selInfo.ctx;
        payload.selection_offset = selInfo.off;
      }
    }
    if (/^\/courses\/\d+\/script\/?$/.test(location.pathname)) {
      const sectionId = currentSectionId(selInfo);
      if (sectionId) payload.section_id = sectionId;
    }
    const slide = currentSlide();
    if (slide) payload.slide = slide;
    return payload;
  }

  window.aicMcpContext = buildPayload; // AI panel: sent with every message

  // Active tab = visible AND focused (two side-by-side windows
  // are both "visible" — only hasFocus tells them apart).
  function isActive() {
    return document.visibilityState === "visible" && document.hasFocus();
  }

  // Without gating — callers check isActive() at event time (otherwise
  // a selection would be lost if the user switches to the chat window
  // right afterwards).
  function report() {
    fetch("/api/mcp/client-context", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(buildPayload()),
    }).catch(() => {}); // fire-and-forget
  }

  // Selection: 300 ms debounce (dragging should not flood with reports);
  // only on change — a collapsed selection reports selection: null once.
  let lastSelJson = "";
  let selTimer = null;
  function selectionChanged() {
    if (!isActive()) return;
    clearTimeout(selTimer);
    selTimer = setTimeout(() => {
      const json = JSON.stringify(pageSelection());
      if (json === lastSelJson) return;
      lastSelJson = json;
      report();
      window.dispatchEvent(new Event("aic-selection")); // AI panel: update the quote
    }, 300);
  }
  document.addEventListener("selectionchange", selectionChanged);
  // Click on the page while the selection was held for the panel → released,
  // even if the browser reports no selection change
  document.addEventListener("pointerup", (e) => { if (!inPanel(e.target)) selectionChanged(); });

  // AI panel open: keep the selection visible in purple (the browser's own
  // disappears on a click into the input). CSS highlight = the DOM stays
  // untouched, works on every page; older browsers just show no color.
  window.aicMcpHighlightSelection = function (on) {
    if (!window.CSS || !CSS.highlights) return;
    if (on && pageRange) CSS.highlights.set("ai-selection", new Highlight(pageRange));
    else CSS.highlights.delete("ai-selection");
  };

  // AI panel: ✕ on the quote / message sent
  window.aicMcpClearSelection = function () {
    pageSel = pageRange = null;
    const sel = window.getSelection();
    if (sel && !inPanel(sel.anchorNode)) sel.removeAllRanges();
    selectionChanged();
  };

  // Tab/window re-activated (tab switch, window switch, back from
  // bfcache) → immediately report own state (most recently active wins).
  const reportIfActive = () => { if (isActive()) report(); };
  document.addEventListener("visibilitychange", reportIfActive);
  window.addEventListener("focus", reportIfActive);
  window.addEventListener("pageshow", (e) => { if (e.persisted) reportIfActive(); });

  // Script: scrolling changes the current chapter → report debounced.
  if (/^\/courses\/\d+\/script\/?$/.test(location.pathname)) {
    let scrollTimer = null;
    window.addEventListener("scroll", () => {
      if (!isActive()) return;
      clearTimeout(scrollTimer);
      scrollTimer = setTimeout(report, 500);
    }, { passive: true });
  }

  // ── Slide hook (slides_edit.html / slides_present.html) ─────────────
  // aicMcpWireReveal(reveal, slidesEl): call AFTER reveal.initialize().
  // Flat count: stacks count their sub-slides (like Reveal's own
  // counter and the markdown source '---'/'--').

  window.aicMcpSetSlide = function (index, count) {
    slideState = count > 0 ? { index, count } : null;
    if (isActive()) report();
  };

  window.aicMcpWireReveal = function (reveal, slidesEl) {
    const update = () => {
      try {
        const idx = reveal.getIndices();
        let flat = 0;
        let count = 0;
        for (let i = 0; i < slidesEl.children.length; i++) {
          const el = slidesEl.children[i];
          const n = el.classList.contains("slides-stack") ? el.children.length : 1;
          count += n;
          if (i < idx.h) flat += n;
        }
        flat += idx.v || 0;
        if (count > 0) window.aicMcpSetSlide(flat + 1, count);
      } catch (e) { /* instance being rebuilt */ }
    };
    reveal.on("slidechanged", update);
    // Initial slide (incl. deep link): the first slidechanged fires
    // during initialize() — BEFORE the listener is registered → once directly.
    update();
  };

  // Page load → initial report (script at end of <body> → DOM ready).
  // Only check visibility: a freshly loaded page may (address bar)
  // still be without focus; background tabs (middle click) do not report.
  if (document.visibilityState === "visible") report();
})();
