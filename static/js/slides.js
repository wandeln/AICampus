/*
 * Slides: client mirror of services/slides_service.py.
 *
 * - parseSlides(content)   → lenient parsing (slide separator `---` and
 *                            sub-slide separator `--` fence-aware, directives,
 *                            column separator `||`). A block with ≥2 `--` seg-
 *                            ments becomes a stack: empty parent slide with
 *                            `children` (vertical sub-slides for Reveal).
 *                            Invalid directives stay as text (the
 *                            server reports the exact message on save).
 *                            (async) An auto sources slide is appended at
 *                            the end if citations (@cite:/@citet:/@citep:)
 *                            occur — analogous to options.bibliography in the script
 *                            (cited sources only, by course-wide number);
 *                            manually written "class: quellen" slides
 *                            (old import prompt format) are discarded.
 * - aicampusRegisterSlideReveal(rootEl, inst) → registers the Reveal
 *                            instance per .reveal root (WeakMap) so the
 *                            global citation click handler can navigate
 *                            embedded instances (tiles, editor preview):
 *                            @cite: links (data-refkey) jump to the
 *                            auto sources slide of the same deck and flash
 *                            the respective entry.
 * - countSlides(slides)    → number of displayable (leaf) slides: each stack
 *                            counts its sub-slides (like Reveal's counter).
 * - renderSlideInto(slide, el) → renders a slide (Markdown via
 *                            renderMarkdown, stays in .markdown-preview).
 * - renderSlideThumb(slide, thumbEl, themeClass) → tile preview:
 *                            render the slide at 960×(960/ratio) and scale it via
 *                            transform to the tile width.
 *                            (ratio = --slides-aspect of the theme.)
 *                            — no longer in use (tiles and
 *                            design preview use real Reveal instances).
 * - fitSlides(slidesEl, W, H) / fitSlideSection / aicampusRefitSlideOf →
 *                            auto-fit: the slide body (everything after the first
 *                            heading) is scaled via --slides-body-scale onto
 *                            the slide. One per-slide
 *                            fit cache (geometry + CSS mode + font epoch)
 *                            → unchanged slides cost 0 or 1 layout in refit
 *                            passes (details: comment in the
 *                            main part).
 * - buildSlideSection(slide, footerText, slidePos) → <section> for Reveal
 *                            (content + speaker note as <aside class="notes");
 *                            slidePos = { deckId, h } (slide block index) →
 *                            passed along with v (sub-slide index) to renderMarkdown
 *                            (S numbers of unlabeled
 *                            subfigure groups, see slides-refmap `figures`);
 *                            default transition is "autoanimate"
 *                            (data-auto-animate); "transition: fade|slide|
 *                            zoom|none" sets a classic transition.
 *                            Zoomed applets ({zoom=X}) skip
 *                            auto-animate via the autoAnimateMatcher config
 *                            (see aicampusAutoAnimateMatcher) — the
 *                            transform zoom is preserved.
 */

const SLIDE_LAYOUTS = new Set(["center", "topleft", "default"]);
const SLIDE_TRANSITIONS = new Set(["fade", "slide", "zoom", "none", "autoanimate"]);
const SLIDE_DEFAULT_TRANSITION = "autoanimate";

const SLIDE_FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/;
const SLIDE_DIRECTIVE = /^(layout|transition|class|notes|background):\s*(\S.*)$/;
const SLIDE_CLASS = /^[A-Za-z0-9_-]+$/;
// background: Markdown image/applet snippet ![Title](/media/…) without extras
// (no label/attributes) — the path must not contain whitespace or { (otherwise
// a misplaced {zoom=X} inside the brackets would be silently
//  swallowed as part of the path; the invalid line stays visible
//  literally instead). Parity with slides_service._BG_IMAGE.
// Optional {zoom=X} (leading dot optional) applies ONLY to applet/website
// (iframe) backgrounds — Reveal has no native bg zoom, see wireBgZoom.
const SLIDE_BG_IMAGE = /^!\[([^\]]*)\]\(([^)\s{]+)\)(?:[ \t]*\{\.?zoom=([\d.]+)\})?$/;
// ?print-pdf mode: there the slide bg is an element inside the slide (per
// PDF page, interactive before printing) — Reveal's native bg system
// (data-background-*) is hidden in print mode and does not work
// per page.
const SLIDES_IS_PRINT_PDF = /print-pdf/.test(window.location.search);

/**
 * Splits the content at lines with exactly `---` (slide separator) and exactly `--`
 * (sub-slide separator, only inside a slide) — both fence-aware.
 * Returns a list of slide blocks; each block is a list of
 * segment strings (1 segment = normal slide, ≥2 = vertically stacked
 * sub-slides). Exact line matching (trim === "--"/"---"), so that `--`
 * never matches the first two characters of `---`.
 */
function _splitSlideBlocks(content) {
  const blocks = [];
  let segments = [];
  let current = [];
  let fenceChar = "";
  let fenceLen = 0;

  // Invariant: `segments` = completed segments of the current block,
  // `current` = active lines (not yet part of segments).
  const newSegment = () => {
    segments.push(current);
    current = [];
  };
  const newBlock = () => {
    segments.push(current);
    blocks.push(segments);
    segments = [];
    current = [];
  };

  for (const line of (content || "").split(/\r?\n/)) {
    if (fenceChar) {
      current.push(line);
      const lead = line.length - line.trimStart().length;
      const rest = line.trim();
      if (
        lead <= 3 &&
        rest.length >= fenceLen &&
        rest.length > 0 &&
        new Set(rest).size === 1 &&
        rest[0] === fenceChar
      ) {
        fenceChar = "";
      }
    } else {
      const t = line.trim();
      if (t === "---") {
        newBlock();
        continue;
      }
      if (t === "--") {
        newSegment();
        continue;
      }
      const m = line.match(SLIDE_FENCE_OPEN);
      if (m) {
        fenceChar = m[1][0];
        fenceLen = m[1].length;
      }
      current.push(line);
    }
  }
  segments.push(current);
  blocks.push(segments);
  return blocks.map((segs) => segs.map((l) => l.join("\n")));
}

function _parseSlideBlock(block, index) {
  const slide = {
    layout: "default",
    transition: null,
    css_class: null,
    notes: null,
    background: null,
    columns: [""],
    children: [], // only filled for stacks (`--`)
  };
  const lines = block.split("\n");
  const seen = new Set();
  let i = 0;
  while (i < lines.length && !lines[i].trim()) i++;

  while (i < lines.length) {
    const m = lines[i].match(SLIDE_DIRECTIVE);
    if (!m) break;
    const key = m[1];
    const value = m[2].trim();
    let consumed = false;
    if (!seen.has(key)) {
      if (key === "layout" && SLIDE_LAYOUTS.has(value)) {
        slide.layout = value;
        consumed = true;
      } else if (key === "transition" && SLIDE_TRANSITIONS.has(value)) {
        slide.transition = value;
        consumed = true;
      } else if (key === "class" && SLIDE_CLASS.test(value)) {
        slide.css_class = value;
        consumed = true;
      } else if (key === "background") {
        const bm = value.match(SLIDE_BG_IMAGE);
        if (bm) {
          const zoom = bm[3] !== undefined ? parseFloat(bm[3]) : null;
          // Zoom only for applet/website (iframe) — for images the
          // line stays literal (so an invalid spelling is noticed, see 1e).
          if (zoom === null || isAppletSrc(bm[2])) {
            slide.background = { alt: bm[1], src: bm[2], zoom };
            consumed = true;
          }
        }
      } else if (key === "notes") {
        slide.notes = value;
        consumed = true;
      }
    }
    if (!consumed) break; // invalid/duplicate → leave as text
    seen.add(key);
    i++;
  }

  // Columns are NOT parsed here (the old twocol + "||" is gone):
  // the @startcolumn … @nextcolumn … @endcolumn markers are renderer-side
  // (markdown-renderer.js) — the slide text stays a single part.
  const body = lines.slice(i);
  slide.columns = [body.join("\n").trim()];
  return slide;
}

/** All citation keys of the deck (@cite:/@citet:/@citep:, fence-aware,
 *  unique, in order of first occurrence) — basis of the
 *  auto sources slide. The old manual sources slide format "[@cite:key] …"
 *  is caught by the same regex (the @cite: inside the brackets). */
function _collectCitedKeys(content) {
  const keys = [];
  const seen = new Set();
  let fenceChar = "";
  let fenceLen = 0;
  for (const line of (content || "").split(/\r?\n/)) {
    if (fenceChar) {
      const lead = line.length - line.trimStart().length;
      const rest = line.trim();
      if (
        lead <= 3 &&
        rest.length >= fenceLen &&
        rest.length > 0 &&
        new Set(rest).size === 1 &&
        rest[0] === fenceChar
      ) {
        fenceChar = "";
      }
      continue;
    }
    const m = line.match(SLIDE_FENCE_OPEN);
    if (m) {
      fenceChar = m[1][0];
      fenceLen = m[1].length;
      continue;
    }
    for (const cm of line.matchAll(/@(citep|citet|cite):([\p{L}0-9_-]+)/gu)) {
      if (!seen.has(cm[2])) {
        seen.add(cm[2]);
        keys.push(cm[2]);
      }
    }
  }
  return keys;
}

/** Super-title ("breadcrumbs"): if a slide starts with a heading of
 *  level L, it gets `crumbs` = titles of the most recently seen headings
 *  of levels < L (e.g. "H1 > H2" for an H3 slide). The renderer shows them
 *  small above the title (slides.css, .aicampus-crumbs). Slides without a leading
 *  heading change nothing. */
function _assignCrumbs(slides) {
  const titles = []; // titles[level] = text of the last heading of this level
  const visit = (slide) => {
    if (slide.children.length) return slide.children.forEach(visit);
    const m = (slide.columns[0] || "").match(/^(#{1,6})[ \t]+(.+)/);
    if (!m) return;
    const level = m[1].length;
    const crumbs = titles.slice(1, level).filter(Boolean);
    if (crumbs.length) slide.crumbs = crumbs;
    // Short title: "# Long title {short: Short}" → following slides show "Short";
    // empty ("{short:}" / "{short: }") → the heading is missing from the super-title.
    let text = m[2].replace(/\s*\{#sec:[^}]*\}\s*$/, "");
    const sm = text.match(/\s*\{short:\s*(.*?)\}\s*$/);
    if (sm) text = sm[1];
    // Leave formulas ($…$) untouched (otherwise _ and * get lost).
    titles[level] = text
      .replace(/\s*\{[^}]*\}\s*$/, "") // remaining attribute/label suffix {#…}
      .split(/(\$[^$]+\$)/)
      .map((part, k) =>
        k % 2
          ? part
          : part
              .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1") // links → text
              .replace(/<br\s*\/?>/gi, " ")
              .replace(/<[^>]*>/g, "") // remaining HTML tags
              .replace(/[*_`]/g, "")
      )
      .join("")
      .replace(/\s+/g, " ")
      .trim();
    titles.length = level + 1; // discard deeper levels
  };
  slides.forEach(visit);
}

// Chevron like partials/icons.html (chevron 'right').
const _CRUMB_CHEVRON =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"></polyline></svg>';

function _crumbsEl(crumbs) {
  const el = document.createElement("span");
  el.className = "aicampus-crumbs";
  crumbs.forEach((t, i) => {
    if (i) el.insertAdjacentHTML("beforeend", _CRUMB_CHEVRON);
    const span = el.appendChild(document.createElement("span"));
    // Render inline formulas ($…$), rest as text.
    t.split(/(\$[^$]+\$)/).forEach((part) => {
      if (/^\$[^$]+\$$/.test(part) && typeof renderLatexInline === "function") {
        span.insertAdjacentHTML("beforeend", renderLatexInline(part.slice(1, -1)));
      } else {
        span.append(part);
      }
    });
  });
  return el;
}

async function parseSlides(content, slideUids) {
  if (!content || !content.trim()) return [];
  // Discard manually written sources slides (old import prompt format,
  // "class: quellen") — the auto sources slide below replaces them
  // (otherwise both would appear).
  // Live notes: slideUids = uids delivered by the server per leaf slide (in
  // block/segment order, BEFORE discarding old sources slides).
  // Length mismatch → no uids (notes off for this deck).
  const blocks = _splitSlideBlocks(content);
  const leafTotal = blocks.reduce((n, segs) => n + segs.length, 0);
  const uids = Array.isArray(slideUids) && slideUids.length === leafTotal ? slideUids : null;
  if (slideUids && !uids) console.warn("[slides] slide_uids passen nicht zum Deck — Live-Notizen deaktiviert.");
  let leaf = 0;
  let slides = blocks
    .map((segs, i) => {
      const s = segs.length === 1
        ? _parseSlideBlock(segs[0], i + 1)
        : _parseStackBlock(segs, i + 1);
      if (uids) {
        if (segs.length === 1) s.uid = uids[leaf];
        else s.children.forEach((c, j) => { c.uid = uids[leaf + j]; });
      }
      leaf += segs.length;
      return s;
    })
    .map((s) => {
      if (!s.children.length || s.css_class === "quellen") return s;
      const kept = s.children.filter((c) => c.css_class !== "quellen");
      return kept.length === s.children.length ? s : { ...s, children: kept };
    })
    .filter((s) => s.css_class !== "quellen");
  _assignCrumbs(slides);
  // Auto sources slide at the end of the deck (analogous to options.bibliography in the script):
  // only the actually cited sources, in course-wide number order;
  // the entries are rendered by @bibentry: in the design of the script bibliography.
  // Citation links point via click handler (below) to the respective
  // source on this slide — the sources tab is not reachable for students.
  const citedKeys = _collectCitedKeys(content);
  if (citedKeys.length) {
    const refMap = await getCourseRefMap();
    const refs = (refMap && refMap.references) || {};
    citedKeys.sort(
      (a, b) => ((refs[a] && refs[a].num) || 0) - ((refs[b] && refs[b].num) || 0)
    );
    slides.push({
      layout: "topleft",
      transition: null,
      css_class: "quellen",
      uid: uids ? "auto-sources" : undefined,
      notes: null,
      background: null,
      columns: ["# " + _c("References") + "\n\n" + citedKeys.map((k) => "- @bibentry:" + k).join("\n")],
      children: [],
    });
  }
  return slides;
}

/** Content signature of a slide for the incremental rebuild (editor
 *  preview): everything that goes into rendering. h is PART of the signature —
 *  position-dependent numbering (unlabeled figures, S numbers,
 *  cross-slide links) changes when slides are inserted/
 *  removed in between; a hit is therefore only valid for an unchanged position. */
function slideSignature(slide, h) {
  const parts = [
    h,
    slide.layout,
    slide.transition || "",
    slide.css_class || "",
    slide.notes || "",
    (slide.crumbs || []).join("\u0001"),
    slide.background ? slide.background.src + "|" + slide.background.alt + "|" + slide.background.zoom : "",
  ];
  if (slide.children && slide.children.length) {
    for (const c of slide.children) parts.push(slideSignature(c, h));
  } else {
    parts.push((slide.columns || []).join("\n"));
  }
  return parts.join("\u0000");
}

// ─── Citation links → auto sources slide ─────────────────────────────────
// The auto sources slide (parseSlides) carries the entries with id + data-refkey.
// Citation links (@cite: etc., data-refkey) navigate to the respective source
// within the same deck — the sources tab is not reachable for students and
// a cross-page anchor is unnecessary. Embedded Reveal instances (tile preview,
// editor, presentation) have no global Reveal access → instances per
// .reveal root in the WeakMap (aicampusRegisterSlideReveal on initialization).
const _slideReveals = new WeakMap();
function aicampusRegisterSlideReveal(rootEl, inst) {
  if (rootEl) _slideReveals.set(rootEl, inst);
}

document.addEventListener("click", (e) => {
  // Click on link text: e.target may be a text node → get the element.
  const t = e.target;
  const el = t instanceof Element ? t : (t && t.parentElement) || null;
  const a = el ? el.closest("a[data-refkey]") : null;
  if (!a) return;
  const revealEl = a.closest(".reveal");
  if (!revealEl) return; // no Reveal (e.g. tile canvas) → default anchor
  e.preventDefault();
  const slidesEl = revealEl.querySelector(".slides");
  if (!slidesEl) return;
  const tops = Array.from(slidesEl.children).filter((el) => el.tagName === "SECTION");
  const h = tops.findIndex((el) => el.classList.contains("quellen"));
  const key = a.getAttribute("data-refkey");
  if (h !== -1) {
    // Mini preview without sources slide (h === -1): do nothing — the full
    // deck (after the upgrade) contains it as the last slide.
    const inst = _slideReveals.get(revealEl);
    if (inst) {
      try { inst.slide(h, 0); } catch (err) { /* older instance */ }
    }
    // Lazy deck: render the sources slide first if necessary, then flash the entry
    const secs = [tops[h], ...tops[h].querySelectorAll("section")];
    Promise.all(secs.map(fillSlideSection)).then(() => _flashRefEntry(slidesEl, key));
    return;
  }
  _flashRefEntry(slidesEl, key);
});

function _flashRefEntry(slidesEl, key) {
  if (!key) return;
  const entry = slidesEl.querySelector('.aicampus-bibentry[data-refkey="' + key + '"]');
  if (!entry) return;
  entry.classList.remove("ref-flash");
  void entry.offsetWidth; // reflow, so that re-adding restarts the fade
  entry.classList.add("ref-flash");
  clearTimeout(entry._refFlashTimer);
  entry._refFlashTimer = setTimeout(() => entry.classList.remove("ref-flash"), 1500);
  entry.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

/** Block with ≥2 `--` segments → stack: pure (empty) container parent
 *  with `children` — each sub-slide is parsed like a normal slide
 *  (own directives, layout, note, background; mirror of parse_slides
 *  in slides_service.py). */
function _parseStackBlock(segments, index) {
  const stack = _parseSlideBlock("", index);
  stack.children = segments.map((seg) => _parseSlideBlock(seg, index));
  return stack;
}

/** Number of displayable (leaf) slides: a normal slide counts 1, a stack counts
 *  its sub-slides (matches Reveal's slide counter). */
function countSlides(slides) {
  return slides.reduce((n, s) => n + (s.children.length > 0 ? s.children.length : 1), 0);
}

/** Renders a slide into an element (<section> or .slides-canvas).
 *  slideMode: true → slide-own equation labels get (S1), (S2), …
 *  and script labels link to the equation in the script. */
async function renderSlideInto(slide, container, slidePos) {
  container.innerHTML = "";
  // Part index (p) parity with _slide_md_parts in api/slides.py: at most one
  // (non-empty) part → p = 0 (columns are renderer-side, see above).
  // Only relevant if slidePos is set (S numbers of unlabeled
  // subfigure groups from the slides-refmap).
  const md = slide.columns[0] || "";
  if (md) await renderMarkdown(md, container, { slideMode: true, slidePos: slidePos ? { ...slidePos, p: 0 } : null });
  if (md) {
    // Wrap the slide body in a flex container (.aicampus-slide-body,
    // see slides.css): layout "default" centers it in the remaining
    // slide space, and the auto-fit (fitSlideSection below) scales it
    // onto the slide via --slides-body-scale — for ALL layouts (center
    // stays centered, the centered block only gets smaller if needed).
    // Normal case: everything AFTER the first heading (the title stays at
    // full size). Without a leading heading: the WHOLE content is the
    // body (no title to preserve) → auto-fit applies there too.
    // Only a heading without further content: nothing to scale.
    const mp = container.querySelector(".markdown-preview");
    const first = mp && mp.children[0];
    if (mp && first) {
      const isHeading = /^H[1-6]$/.test(first.tagName);
      if (isHeading && slide.crumbs) first.prepend(_crumbsEl(slide.crumbs));
      if (isHeading && mp.children.length > 1) {
        const body = document.createElement("div");
        body.className = "aicampus-slide-body";
        while (mp.children.length > 1) body.appendChild(mp.children[1]);
        mp.appendChild(body);
      } else if (!isHeading) {
        const body = document.createElement("div");
        body.className = "aicampus-slide-body";
        while (mp.children.length > 0) body.appendChild(mp.children[0]);
        mp.appendChild(body);
      }
    }
  }
}

/* ─── Auto-fit: the slide body (everything after the first heading) scales
 *  automatically onto the slide — the title stays at full size.
 *
 *  Scaling via the body font size (--slides-body-scale): all typography
 *  and media caps in the body are em-based → they scale along, and the
 *  layout height REALLY shrinks (transform: scale() would not change
 *  it → Reveal's setupPDF would split the slide across several PDF pages).
 *
 *  The scale is NOT computed once from the scale-1 measurement — scaling
 *  changes line breaks (step function, SUPERlinear: smaller
 *  font fits more characters per line → fewer lines → the height drops
 *  faster than linearly). A linear correction (s·avail/h) would therefore land
 *  well below the optimum (text needlessly small). Instead:
 *  coarse search for a fitting upper bound (×0.8 steps), then
 *  bisection toward the largest fitting scale. The applied scale was
 *  always actually measured as fitting (or MIN clamp as last resort
 *  → fallback: on-screen safe-center, PDF overflows, see slides.css).
 *
 *  The whole loop is synchronous DOM (inline style + scrollHeight read =
 *  forced layout) → the browser only paints after the JS task: the
 *  user only sees the final, fitted state (no settle/pop).
 *  Inactive slides are display:none (Reveal) → not measurable in place:
 *  the measurement runs in a temporary offscreen box on the same
 *  element (visibility:hidden keeps the layout → measurable, is not
 *  painted; the !important inline styles beat Reveal's CSS).
 */
// Dense slides (large applet + multi-line title + many formulas)
// need much smaller scales to fit at all — last resort,
// before the content overflows the slide.
const SLIDE_FIT_MIN = 0.3;
// Bisection steps between "too big" and "fits". The bracket comes
// from the 2-point estimate (much tighter than the old coarse search from 1.0)
// → 4 steps suffice for ~1–2% scale accuracy. Each step = 1
// forced layout of a 960×540 box.
const SLIDE_FIT_BISECT = 4;
// Second measurement point of the 2-point height estimate (see fitSlideSection).
const SLIDE_FIT_S2 = 0.6;

// Fit epochs: a font-load batch (loadingdone) changes the glyph metrics
// → all measured content heights are potentially stale. The fit cache
// (per section element, see below) is keyed on this epoch among other things; image load
// and applet heights, in contrast, invalidate only the affected slide.
let slideFitFontEpoch = 0;

/** Invalidate the fit cache of a slide — on asynchronous content/height
 *  changes the cache does not know about (image load, applet height
 *  message). The next fitSlideSection then does a full fit. */
function aicampusInvalidateSlideFit(el) {
  const section = el && el.closest ? el.closest("section") : null;
  if (section) delete section.__aicampusFit;
}

function _slideFitAvailable(section, title) {
  const cs = getComputedStyle(section);
  let avail = section.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
  if (title) {
    const tcs = getComputedStyle(title);
    avail -= title.offsetHeight + parseFloat(tcs.marginTop) + parseFloat(tcs.marginBottom);
  }
  return avail;
}

/** Shrink code blocks (and display formulas, .katex-display) in the slide whose
 *  longest line is wider than the box via font size — until
 *  the line fits without x-scroll/clip.
 *  Applies identically to PRESENT and PRINT: this keeps the code view
 *  pixel-identical in both modes (chalkboard notations from the presentation
 *  carry over 1:1 into print) and the presentation loses the
 *  horizontal scroll for overwide code.
 *
 *  The font size is set in PX (absolute): the y-fit
 *  (--slides-body-scale) scales em sizes, px is unaffected →
 *  a subsequently growing y-scale does not cause renewed overflow.
 *
 *  Only for {.zoom=auto} (default): an explicit {.zoom=X} or, for
 *  formulas, {zoom=X} (inline font from the renderer) stays
 *  fixed in the presentation → x-scroll. In PRINT it is shrunk
 *  anyway (scrolling is impossible there).
 *
 *  Measuring (_widthRatio): presentation → the <pre> scrolls (slides.css: the
 *  <code> is max-content wide), print → the block-level <code> overflows.
 *
 *  Return: true if a font changed (→ caller re-fits the
 *  y-scale). */
/** Selector of the width-fit elements (see _shrinkWideCodeIn). */
const WIDTH_FIT_SEL = "pre, .katex-display";

/** Original inline font size of the <pre> (from the renderer, e.g. {.zoom})
 *  — remembered on first call, before a shrink
 *  overwrites it. */
function _codeFontOrig(pre) {
  if (pre.dataset.fsOrig === undefined) {
    pre.dataset.fsOrig = pre.style.getPropertyValue("font-size");
  }
  return pre.dataset.fsOrig;
}

/** Width ratio box/content (< 1 = too wide, else 1): code → pre
 *  OR code overflows, formula → the .katex-display itself. */
function _widthRatio(el) {
  for (const e of el.nodeName === "PRE" ? [el, el.querySelector("code")] : [el]) {
    if (e && e.clientWidth > 0 && e.scrollWidth > e.clientWidth + 1) return e.clientWidth / e.scrollWidth;
  }
  return 1;
}

function _shrinkWideCodeIn(section) {
  let shrank = false;
  const print = document.documentElement.classList.contains("print-pdf");
  section.querySelectorAll(WIDTH_FIT_SEL).forEach((el) => {
    // Always recompute from the ORIGINAL font (idempotent): a
    // previous shrink (possibly with fallback font, before the KaTeX webfont was active in
    // layout — the fallback glyphs are ~2× wider) would otherwise be
    // a one-way decision. Base = renderer inline font ({.zoom=X} →
    // "Xem"), NOT empty: otherwise the zoom would be lost.
    const orig = _codeFontOrig(el);
    const prev = el.style.getPropertyValue("font-size");
    const prevEff = parseFloat(getComputedStyle(el).fontSize);
    if (orig) el.style.setProperty("font-size", orig, "important");
    else el.style.removeProperty("font-size");
    // Return value "changed" = EFFECTIVE font size (at the current
    // slide scale) has changed — not the style string: a limit
    // that does not take effect at the current scale (min(…) picks the
    // natural size) does not change the layout → no further y-fit.
    // Unchanged → keep the previous style (= state of the y-fit).
    const done = () => {
      const nowEff = parseFloat(getComputedStyle(el).fontSize);
      if (Math.abs(nowEff - prevEff) <= 0.005 * prevEff) {
        if (prev) el.style.setProperty("font-size", prev, "important");
        else el.style.removeProperty("font-size");
      } else {
        shrank = true;
      }
      if (el.nodeName !== "PRE" && !orig) aicampusClipResidual(el);
    };
    if (orig && !print) return done(); // fixed zoom → x-scroll intended
    if (_widthRatio(el) >= 1) return done();
    // Determine the width limit (px) iteratively (max. 4×): not everything scales
    // with the font (px padding, y scrollbar) → a single ratio
    // step leaves residual overflow.
    const scale = parseFloat(getComputedStyle(section).getPropertyValue("--slides-body-scale")) || 1;
    const base = parseFloat(getComputedStyle(el).fontSize);
    let fs = base;
    // Step at least 1 %: glyph widths round (hinting, KaTeX px parts) →
    // tiny steps may not change the width at all (residual scroll of 1px).
    for (let i = 0, r; i < 6 && (r = _widthRatio(el)) < 1; i++) {
      fs = Math.floor(fs * Math.min(r, 0.99) * 100) / 100;
      el.style.setProperty("font-size", fs + "px", "important");
    }
    // Font = min(natural size × slide scale, width limit): the limit
    // does not depend on the y-scale (column width fixed) → the y-fit afterwards
    // does not make anything needlessly small (at a small scale the natural
    // size applies) and uses freed-up space. Stable without a loop.
    const nat1 = base / scale;
    el.style.setProperty("font-size",
      `min(calc(${nat1.toFixed(3)}px * var(--slides-body-scale, 1)), ${fs}px)`, "important");
    done();
  });
  return shrank;
}

/** Is there code in the slide whose longest line is wider than the box?
 *  (Cheap x-check for the fit-cache fast path — one forced
 *  layout per <pre>, only slides with code are affected.) */
function _hasWideCodeIn(section) {
  const print = document.documentElement.classList.contains("print-pdf");
  for (const pre of section.querySelectorAll(WIDTH_FIT_SEL)) {
    if (_codeFontOrig(pre) && !print) continue; // fixed zoom → x-scroll intended
    if (_widthRatio(pre) < 1) return true;
  }
  return false;
}

/** Auto-fit for ONE slide: set --slides-body-scale so that the
 *  slide body (incl. all hidden fragments — they stay in the
 *  layout) fits into the slide space below the title. Synchronous.
 *
 *  Fit cache (section.__aicampusFit): the fit is expensive (several
 *  forced layouts), and the mount procedure fits a deck several times
 *  (present: initial + after font batches; print: on class set +
 *  doPrint). As long as nothing has changed — geometry (W/H AND avail:
 *  in print the sections still move into the .pdf-page box before setupPDF,
 *  whose padding changes avail → a cache hit would be a too-large scale),
 *  CSS mode (print CSS changes all code heights) and font epoch — the
 *  result is valid → cache hit = 0 layouts. Only font batches (epoch bump)
 *  require more than nothing: a single measurement at the old scale —
 *  if it still fits (and no code became wider through new fonts) → keep the scale
 *  (font swap shifts heights only by a few px; re-bisecting
 *  would visibly gain nothing). Everything else = full fit.
 *
 *  Full fit, per round: shrink overwide code boxes (always anew from the
 *  original CSS font — idempotent, see _shrinkWideCodeIn), then y-fit
 *  — the shrink makes the body shorter (the scale may grow) and a
 *  growing scale can cause new width overflow with em code
 *  (the next round catches it). Max. 3 rounds.
 *
 *  Y-fit: 2-point line estimate (heights at scale 1 and 0.6) yields
 *  a tight bracket around the optimum — tighter than the old ×0.8 coarse search
 *  from 1.0, which needed 4+ measurements on dense slides. Height is
 *  only slightly superlinear due to text wrapping → the estimate is
 *  conservative (below the optimum); the bisection within the bracket finds
 *  the true maximum. Extremely dense slides (even 0.6 does not fit)
 *  fall back to the old coarse search. */
function fitSlideSection(section, W, H) {
  const mp = section.querySelector(":scope > .markdown-preview");
  const body = mp && mp.querySelector(":scope > .aicampus-slide-body");
  if (!body) {
    section.style.removeProperty("--slides-body-scale");
    return;
  }
  // First child IS the body (slide without a leading heading: whole
  // content scales, see renderSlideInto) → no title that
  // retains space.
  const title = mp.children[0] === body ? null : mp.children[0];
  const prevStyle = section.getAttribute("style");
  // Refit of an already laid-out slide (visible or within viewDistance):
  // measure IN PLACE — the slide has exactly W×H there (height:100% of the
  // Reveal canvas). The offscreen box would briefly hide/move the slide
  // and applets would flicker (visibility/relayout → new
  // height message → new refit → …). The initial fit (display:none)
  // still needs the offscreen box.
  const cs0 = getComputedStyle(section);
  const inPlace = cs0.display !== "none" &&
    Math.abs(section.clientHeight - H) <= 1 &&
    Math.abs(section.clientWidth - W) <= 1;
  const setImp = (p, v) => section.style.setProperty(p, v, "important");
  const mode = document.documentElement.classList.contains("print-pdf") ? 1 : 0;
  // "--" sub-slide: if the stack container is display:none (before initialize(),
  // outside viewDistance), display:block on the sub-slide
  // does not help — everything measures 0 → wrong scale. Also show the container
  // for the measurement (invisibly); restore in finally.
  const stack = section.parentElement && section.parentElement.tagName === "SECTION" &&
    getComputedStyle(section.parentElement).display === "none" ? section.parentElement : null;
  const stackPrevStyle = stack ? stack.getAttribute("style") : null;
  if (stack) {
    stack.style.setProperty("display", "block", "important");
    stack.style.setProperty("visibility", "hidden", "important");
  }
  if (!inPlace) {
    setImp("display", "block");
    setImp("visibility", "hidden");
    setImp("position", "fixed");
    section.style.setProperty("left", "-99999px");
    section.style.setProperty("top", "0");
    setImp("width", W + "px");
    setImp("height", H + "px");
    // PRINT: until setupPDF has moved the section into the .pdf-page box
    // (2 frames after class set) the rules ".pdf-page > section"
    // (padding, box-sizing, text-align) and the layout-center flex rule
    // do NOT match → force the final geometry here via inline styles (restore
    // happens below via prevStyle). Otherwise the fit runs on wrong
    // avail/width: the doPrint pass would have to re-fit everything, and applets
    // would report a too-small height for the wrong box width.
    const parent = section.parentElement;
    if (mode === 1 && !(parent && parent.classList.contains("pdf-page"))) {
      setImp("box-sizing", "border-box");
      setImp("padding", "calc(1.5em * var(--slides-padding-scale, 1)) calc(2.5em * var(--slides-padding-scale, 1)) calc(2.4em * var(--slides-padding-scale, 1))");
      if (section.classList.contains("layout-center")) {
        setImp("display", "flex");
        setImp("flex-direction", "column");
        setImp("justify-content", "center");
        setImp("align-items", "center");
        setImp("text-align", "center");
      } else {
        setImp("text-align", "left");
      }
    }
  }
  const avail = _slideFitAvailable(section, title);
  let best = null;
  let s = 1;
  // In place the body is a stretched flex child (flex:1 1 auto) →
  // scrollHeight = box height (≈ avail, ±1px subpixel rounding), NOT the
  // content height → fitting slides would be detected as 1px overflow and thrown down to
  // MIN. Neutralize the stretch for the measurement (synchronous,
  // restored before paint → no flicker, no applet refit).
  const flexSave = body.style.flex;
  body.style.flex = "0 0 auto";
  try {
    const fits = (sc) => {
      section.style.setProperty("--slides-body-scale", String(sc));
      return body.scrollHeight <= avail + 0.5; // +0.5px: subpixel rounding
    };
    const cached = section.__aicampusFit;
    // Cache hit: nothing changed (incl. avail — see below) → valid, 0 layouts.
    if (cached && cached.mode === mode && cached.w === W && cached.h === H &&
        cached.avail === Math.round(avail) && cached.epoch === slideFitFontEpoch) {
      return;
    }
    // Only the font epoch is new (same geometry/mode): one measurement
    // at the old scale suffices — if it still fits (and no overwide code,
    // and no already shrunk code) → keep. (A changed avail is
    // automatically covered here: fits() measures against the CURRENT avail.)
    // Shrunk code (inline font from an earlier shrink) does NOT count:
    // its px size applies to the font that existed at the time of that shrink — new
    // fonts → the shrink must be recomputed (full fit).
    if (cached && cached.mode === mode && cached.w === W && cached.h === H &&
        fits(cached.scale) && !_hasWideCodeIn(section) &&
        ![...section.querySelectorAll(WIDTH_FIT_SEL)].some(p => p.style.getPropertyValue("font-size") !== _codeFontOrig(p))) {
      section.__aicampusFit = { mode, w: W, h: H, avail: Math.round(avail), epoch: slideFitFontEpoch, scale: cached.scale };
      return;
    }
    // {.height=auto} blocks (height shrink see below; an earlier shrink is
    // reset to the original font by _shrinkWideCodeIn)
    const autoPres = [...section.querySelectorAll("pre.aicampus-code-hauto")];
    for (let round = 0; round < 3; round++) {
      // From round 2 on, check at the scale found in the previous round (see below):
      // if the width shrink changes nothing there, the y-fit holds → done.
      const shrank = _shrinkWideCodeIn(section);
      if (round > 0 && !shrank) break;
      const h1 = (section.style.setProperty("--slides-body-scale", "1"), body.scrollHeight);
      if (h1 <= avail + 0.5) {
        best = 1;
      } else {
        section.style.setProperty("--slides-body-scale", String(SLIDE_FIT_S2));
        const h2 = body.scrollHeight;
        if (h2 <= avail + 0.5) {
          // Scale 1 too big, S2 fits: 2-point estimate of the content height
          // (straight line through (1, h1) and (S2, h2)) → s0, then tight
          // bracket: if s0 fits → optimum in [s0, 1), otherwise in (S2, s0].
          const slope = (h1 - h2) / (1 - SLIDE_FIT_S2);
          const s0 = slope < 0.5
            ? SLIDE_FIT_S2
            : Math.min(0.999, Math.max(SLIDE_FIT_MIN, SLIDE_FIT_S2 + (avail - h2) / slope));
          let lo, hi;
          if (fits(s0)) { lo = 1; hi = s0; } else { lo = s0; hi = SLIDE_FIT_S2; }
          // Bisection: height is monotonically increasing in the scale →
          // "fits" is monotonic → converges toward the largest fitting
          // scale (lo = too big, hi = fits, always lo > hi).
          for (let i = 0; i < SLIDE_FIT_BISECT && lo - hi > 0.004; i++) {
            const mid = (lo + hi) / 2;
            if (fits(mid)) hi = mid; else lo = mid;
          }
          best = hi;
        } else {
          // Even S2 does not fit (very tall content, rare): coarse search
          // DOWNWARD from S2 (×0.8; lo = largest known too-big scale).
          let lo = SLIDE_FIT_S2;
          let hi = null;
          while (lo > SLIDE_FIT_MIN) {
            const sc = Math.max(SLIDE_FIT_MIN, lo * 0.8);
            if (fits(sc)) { hi = sc; break; }
            lo = sc;
          }
          if (hi !== null) {
            for (let i = 0; i < SLIDE_FIT_BISECT && lo - hi > 0.002; i++) {
              const mid = (lo + hi) / 2;
              if (fits(mid)) hi = mid; else lo = mid;
            }
            best = hi;
          }
          s = SLIDE_FIT_MIN; // even MIN too big → last resort MIN
        }
      }
      if (!shrank) break;
      if (best !== null) section.style.setProperty("--slides-body-scale", String(best));
    }
    // Slide does not fit even at the minimum scale: keep shrinking the "freely scalable"
    // elements — {.height=auto} code and display formulas without fixed zoom —
    // UNIFORMLY (factor from their total height incl.
    // margins) until the slide fits (no y overflow, also in print).
    // Iterative: not everything scales with the font (px padding, text).
    const shrinkable = [
      ...autoPres,
      ...[...section.querySelectorAll(".katex-display")].filter((k) => !_codeFontOrig(k)),
    ];
    if (best === null && shrinkable.length) {
      section.style.setProperty("--slides-body-scale", String(SLIDE_FIT_MIN));
      for (let i = 0; i < 4; i++) {
        const over = body.scrollHeight - avail;
        if (over <= 0.5) break;
        let total = 0;
        for (const el of shrinkable) {
          const cs = getComputedStyle(el);
          total += el.offsetHeight + parseFloat(cs.marginTop) + parseFloat(cs.marginBottom);
        }
        if (total <= 0) break;
        const f = Math.max(total - over, 1) / total;
        for (const el of shrinkable) {
          const fs = parseFloat(getComputedStyle(el).fontSize) * f;
          el.style.setProperty("font-size", Math.floor(fs * 100) / 100 + "px", "important");
        }
      }
    }
  } finally {
    body.style.flex = flexSave;
    if (prevStyle !== null) section.setAttribute("style", prevStyle);
    else section.removeAttribute("style");
    if (stack) {
      if (stackPrevStyle !== null) stack.setAttribute("style", stackPrevStyle);
      else stack.removeAttribute("style");
    }
  }
  // Write the style only if the scale changed (otherwise: reflow → applet relayout
  // → new height message → refit loop).
  const final = String(best !== null ? best : s);
  if (section.style.getPropertyValue("--slides-body-scale") !== final) {
    section.style.setProperty("--slides-body-scale", final);
  }
  section.__aicampusFit = { mode, w: W, h: H, avail: Math.round(avail), epoch: slideFitFontEpoch, scale: parseFloat(final) };
}

/** Macrotask yield: hand the event loop over to input/rendering — for
 *  chunked async pipelines that must not freeze the UI (e.g.
 *  editor preview). `await` on cached promises would only be a
 *  microtask → no event-loop handover. */
function yieldToMain() {
  return new Promise((r) => setTimeout(r, 0));
}

/** Auto-fit for ALL (leaf) slides of a .slides container — call before
 *  reveal.initialize() (see above). W/H = logical slide size
 *  (960 × 960/ratio), independent of the viewport size. */
function fitSlides(slidesEl, W, H) {
  slidesEl.dataset.slideFitW = String(W);
  slidesEl.dataset.slideFitH = String(H);
  slidesEl.querySelectorAll("section").forEach((s) => {
    if (s.querySelector(":scope > section")) return; // stack parents: no body of their own
    delete s.dataset.fitPending; // lazy marker (see fitSlidesLazy) — everything is fitted now
    fitSlideSection(s, W, H);
  });
}

/** Re-fit the slide containing `el` — for asynchronous height changes
 *  after the initial fit (image load, applet height message). W/H come
 *  from the dataset of fitSlides. Cache invalidation beforehand: the fit cache
 *  does not know about the change → full fit instead of a cache hit. */
function aicampusRefitSlideOf(el) {
  const section = el && el.closest ? el.closest("section") : null;
  const slidesEl = section ? section.closest(".slides") : null;
  if (!section || !slidesEl) return;
  if (section.querySelector(":scope > section")) return;
  // Not yet fitted (lazy fit, fitPending): the later fit measures the
  // new height anyway → no refit (with many images otherwise a full
  // fit per image load while loading).
  if (section.dataset.fitPending !== undefined) return;
  const W = parseFloat(slidesEl.dataset.slideFitW);
  const H = parseFloat(slidesEl.dataset.slideFitH);
  if (!isFinite(W) || !isFinite(H)) return;
  aicampusInvalidateSlideFit(section);
  fitSlideSection(section, W, H);
}

/** Lazy deck (presentation, large decks): instead of rendering + fitting ALL slides before the first
 *  paint, only the slides around the start slide — the rest
 *  initially exists as a shell (buildSlideShell, without content) or is
 *  marked fitPending (display:none, see slides.css) and is delivered later via
 *  lazySlidesInBackground by distance to the CURRENT slide.
 *  ensureSlidesNear (slidechanged) fits target ±1 synchronously BEFORE the paint
 *  (if already rendered) and renders missing ±2 immediately afterwards.
 *  onFilled(leaf): page hook after rendering a slide (Reveal sync,
 *  highlight, applets, question markers). */
function _slideLeaves(top) {
  return top.querySelector(":scope > section") ? [...top.querySelectorAll(":scope > section")] : [top];
}
function _slideTops(slidesEl) {
  return [...slidesEl.querySelectorAll(":scope > section")];
}
// Mark a slide (incl. sub-slides) as "still to be fitted" — already during
// construction (before mounting): marked slides are display:none (slides.css)
// → font loads/Reveal init do not lay out the whole deck.
function markSlideFitPending(top) {
  for (const leaf of _slideLeaves(top)) leaf.dataset.fitPending = "1";
}
function fitSlidesLazy(slidesEl, W, H, h) {
  slidesEl.dataset.slideFitW = String(W);
  slidesEl.dataset.slideFitH = String(H);
  _slideTops(slidesEl).forEach(markSlideFitPending);
  fitPendingSlidesNear(slidesEl, W, H, h);
}
function _fitIfPending(leaf, W, H) {
  if (leaf.dataset.fitPending === undefined || !slideIsFilled(leaf)) return;
  delete leaf.dataset.fitPending;
  fitSlideSection(leaf, W, H);
}
// Synchronous (before the paint): rendered, not yet fitted slides h±1.
function fitPendingSlidesNear(slidesEl, W, H, h) {
  const tops = _slideTops(slidesEl);
  for (let i = Math.max(0, h - 1); i <= Math.min(tops.length - 1, h + 1); i++) {
    _slideLeaves(tops[i]).forEach((leaf) => _fitIfPending(leaf, W, H));
  }
}
// Render slides h±r (fill shells) — without fit (before initialize()).
async function fillSlidesNear(slidesEl, h, r, onFilled) {
  const tops = _slideTops(slidesEl);
  for (let i = Math.max(0, h - r); i <= Math.min(tops.length - 1, h + r); i++) {
    for (const leaf of _slideLeaves(tops[i])) {
      if (slideIsFilled(leaf)) continue;
      await fillSlideSection(leaf);
      if (onFilled) onFilled(leaf);
    }
  }
}
// slidechanged: fit target ±1 immediately (rendered → synchronous before the paint),
// render missing ±2 (async; a jump to an unrendered slide shows it
// briefly empty), then fit ±1.
async function ensureSlidesNear(slidesEl, W, H, h, onFilled) {
  fitPendingSlidesNear(slidesEl, W, H, h);
  await fillSlidesNear(slidesEl, h, 2, onFilled);
  fitPendingSlidesNear(slidesEl, W, H, h);
}
/** Render + fit the remaining slides, the ones closest to the current slide
 *  (curH()) first; yield per step (page stays usable).
 *  alive() = false → abort (remount: other sections in the DOM). */
async function lazySlidesInBackground(slidesEl, W, H, curH, alive, onFilled) {
  const tops = _slideTops(slidesEl);
  while (alive()) {
    const h = curH();
    let next = null;
    let best = Infinity;
    tops.forEach((top, i) => {
      const d = Math.abs(i - h);
      if (d >= best) return;
      for (const leaf of _slideLeaves(top)) {
        if (!slideIsFilled(leaf) || leaf.dataset.fitPending !== undefined) { next = leaf; best = d; return; }
      }
    });
    if (!next) return;
    if (!slideIsFilled(next)) {
      await fillSlideSection(next);
      if (onFilled) onFilled(next);
    } else {
      _fitIfPending(next, W, H);
    }
    await yieldToMain();
  }
}

// Image load: the image height is only known after loading → re-fit
// the slide. "load" does not bubble → capture phase on document.
document.addEventListener("load", (e) => {
  if (e.target instanceof HTMLImageElement) aicampusRefitSlideOf(e.target);
}, true);

// Fonts: the initial fit runs BEFORE the KaTeX webfont load (the fonts are
// only requested by formula rendering) — font swap changes the
// formula heights (a few px) → without a refit dense slides no longer fit afterwards.
// "loadingdone" fires after EVERY font-load batch (fonts.ready would be a
// one-shot that may already have fired before KaTeX rendering).
// Bump the epoch: the fit caches are thereby "only fonts stale" → every
// refit costs a single measurement at the old scale (instead of a full
// bisection), unless the slide no longer fits / code is wider.
if (document.fonts && document.fonts.addEventListener) {
  document.fonts.addEventListener("loadingdone", () => {
    slideFitFontEpoch++;
    // Chunked (yield per slide): each refit is a forced layout —
    // synchronously over a large deck this would be a freeze stretch (esp.
    // on first render, when the KaTeX fonts load here).
    // Skip not-yet-fitted slides (fitPending): their later
    // lazy/background fit measures with the new fonts anyway.
    (async () => {
      for (const slidesEl of document.querySelectorAll(".slides[data-slide-fit-w]")) {
        const W = parseFloat(slidesEl.dataset.slideFitW);
        const H = parseFloat(slidesEl.dataset.slideFitH);
        if (!isFinite(W) || !isFinite(H)) continue;
        for (const s of slidesEl.querySelectorAll("section")) {
          if (s.querySelector(":scope > section")) continue;
          if (s.dataset.fitPending !== undefined) continue;
          fitSlideSection(s, W, H);
          await yieldToMain();
        }
      }
    })();
  });
}

/* Aspect ratio (width/height) from the theme — comes as CSS variable
 * --slides-aspect from :root (or inline for the design preview). */
function slideAspectRatio(el) {
  try {
    const v = getComputedStyle(el).getPropertyValue("--slides-aspect").trim();
    const n = parseFloat(v);
    if (isFinite(n) && n > 0) return n;
  } catch (e) { /* fall through */ }
  return 16 / 9;
}

/**
 * Tile preview: render the first slide at 960×(960/ratio), scale to the
 * tile width. thumbEl = .slides-thumb (aspect-ratio from theme).
 */
async function renderSlideThumb(slide, thumbEl, themeClass) {
  thumbEl.innerHTML = "";
  const ratio = slideAspectRatio(thumbEl);
  const W = 960;
  const H = Math.round(W / ratio);
  const s = (thumbEl.clientWidth / W) || 0.3;

  const scaler = document.createElement("div");
  scaler.className = "slides-thumb-scaler";
  scaler.style.width = W + "px";
  scaler.style.height = H + "px";
  scaler.style.transform = `scale(${s})`;

  const canvas = document.createElement("div");
  canvas.className = "slides-canvas layout-" + slide.layout + (themeClass ? " theme-" + themeClass : "");
  scaler.appendChild(canvas);
  thumbEl.appendChild(scaler);

  await renderSlideInto(slide, canvas);
}

/**
 * Builds a <section> for Reveal: layout class, transition, optional
 * footer text (data-footer), rendered slide + speaker note.
 *
 * The note is rendered as <aside class="notes"> (not the
 * data-notes attribute): the local Reveal NOTES plugin reads only the
 * aside.notes elements in its sendState() function — the
 * attribute would be overwritten there by the (empty) aside.notes branch
 * and never shown in the speaker view.
 */
async function buildSlideSection(slide, footerText, slidePos) {
  if (!(slide.children && slide.children.length > 0)) {
    const section = buildSlideShell(slide, footerText, slidePos);
    await fillSlideSection(section);
    return section;
  }
  // Vertical stack (`--` sub-slides): Reveal nest <section>
  // <section>…</section>…</section>. The parent section is a pure
  // (content-less) container without a layout class — Reveal recognizes the
  // stack by the <section> child; each sub-slide is built like a
  // normal slide (own transition/note/background).
  const stack = document.createElement("section");
  stack.className = "slides-stack";
  for (let v = 0; v < slide.children.length; v++) {
    // v = sub-slide index (parity with the slides-refmap iteration).
    const pos = slidePos ? { ...slidePos, v } : null;
    stack.appendChild(await buildSlideSection(slide.children[v], footerText, pos));
    // Yield: a large stack = one sync stretch per sub-slide (KaTeX) —
    // without yield the editor would stay frozen during the editor preview build.
    await yieldToMain();
  }
  return stack;
}

/** Slide shell WITHOUT content (lazy rendering, see fillSlideSection): all
 *  attributes (layout, footer, uid, background, transition) + speaker
 *  note — cheap, no renderMarkdown. Stacks: container + sub-slide shells. */
function buildSlideShell(slide, footerText, slidePos) {
  if (slide.children && slide.children.length > 0) {
    const stack = document.createElement("section");
    stack.className = "slides-stack";
    slide.children.forEach((child, v) => {
      stack.appendChild(buildSlideShell(child, footerText, slidePos ? { ...slidePos, v } : null));
    });
    return stack;
  }
  const section = document.createElement("section");
  section.className = "layout-" + slide.layout + (slide.css_class ? " " + slide.css_class : "");
  // Default transition: auto-animate (content animates between the
  // slides into each other). "transition: fade|slide|zoom|none" sets a
  // classic transition (and thus no data-auto-animate). Zoomed
  // applets ({zoom=X}) skip auto-animate via the
  // autoAnimateMatcher config (see aicampusAutoAnimateMatcher) — they
  // fade in/out, the inline transform zoom is preserved.
  const transition = slide.transition || SLIDE_DEFAULT_TRANSITION;
  if (footerText) section.setAttribute("data-footer", footerText);
  if (slide.uid) section.setAttribute("data-slide-uid", slide.uid); // live notes (slide_uid)
  const pos = slidePos ? { ...slidePos, v: 0 } : null;
  section.__aicSlide = slide; // content is rendered by fillSlideSection
  section.__aicPos = pos;
  // Slide background (background: ![Title](…)):
  // - Presentation/preview: Reveal's native background system
  //   (data-background-image / data-background-iframe) → covers the whole
  //   viewport, including the letterbox into which Reveal scales .slides.
  //   .html applets AND external websites stay clickable via
  //   data-background-interactive (Reveal design: then the
  //   slide content of this slide is not clickable).
  // - ?print-pdf: element INSIDE the slide (per PDF page; applet is
  //   interactive so that settings can be adjusted before
  //   printing) — Reveal's bg system is hidden in print mode.
  //   Build ONLY AFTER renderSlideInto — it sets innerHTML and would
  //   otherwise delete the element.
  if (slide.background) {
    // .html applet or external website (http(s) URL without image extension)
    // → iframe; detection/sandbox rules as in markdown-renderer.js.
    const isApplet = isAppletSrc(slide.background.src);
    if (SLIDES_IS_PRINT_PDF) {
      const bg = document.createElement(isApplet ? "iframe" : "img");
      bg.className = "aicampus-slide-bg";
      bg.src = slide.background.src;
      let appletZoom = null;
      if (isApplet) {
        bg.setAttribute("sandbox", appletSandboxAttr(slide.background.src));
        bg.title = slide.background.alt;
        bg.loading = "lazy";
        const z = slide.background.zoom;
        if (z) {
          // Zoom as in 6a (markdown-renderer.js): layout box 1/zoom +
          // transform scale — visible area unchanged, content ×z
          // (anchored top left). Inline beats the 100% rule for
          // .aicampus-slide-bg (slides.css). For z<1 the box is larger
          // than the slide → clip wrapper (see .aicampus-slide-bg-clip).
          bg.style.width = `calc(100% / ${z})`;
          bg.style.height = `calc(100% / ${z})`;
          bg.style.transform = `scale(${z})`;
          bg.style.transformOrigin = "0 0";
          appletZoom = z;
        }
      } else {
        bg.alt = slide.background.alt;
      }
      section.classList.add("slides-has-bg");
      if (appletZoom) {
        // Sections are overflow:visible in print-pdf mode → a
        // zoomed-out (larger box) bg would bleed into the neighboring PDF pages.
        // Clip in a slide-sized clip wrapper.
        const clip = document.createElement("div");
        clip.className = "aicampus-slide-bg-clip";
        clip.appendChild(bg);
        section.appendChild(clip);
      } else {
        section.appendChild(bg);
      }
    } else if (isApplet) {
      section.setAttribute("data-background-iframe", slide.background.src);
      section.setAttribute("data-background-interactive", "");
      // Reveal has no native bg iframe zoom → wireBgZoom reads the
      // factor from this attribute and scales the (lazily) created iframe.
      if (slide.background.zoom) {
        section.setAttribute("data-background-zoom", String(slide.background.zoom));
      }
    } else {
      section.setAttribute("data-background-image", slide.background.src);
    }
  }
  if (transition === "autoanimate") {
    section.setAttribute("data-auto-animate", "");
  } else {
    section.setAttribute("data-transition", transition);
  }
  if (slide.notes) {
    const aside = document.createElement("aside");
    aside.className = "notes";
    aside.textContent = slide.notes; // plain text → no HTML injection risk
    section.appendChild(aside);
  }
  return section;
}

/** Render the content of a leaf shell (once; parallel calls share
 *  the same promise). renderSlideInto sets innerHTML → re-append the shell
 *  children (print background, aside.notes) afterwards —
 *  same order as before (content, background, note). */
function fillSlideSection(section) {
  if (!section.__aicSlide) return Promise.resolve();
  if (!section.__aicFill) {
    section.__aicFill = (async () => {
      const keep = [...section.childNodes];
      keep.forEach((n) => n.remove());
      await renderSlideInto(section.__aicSlide, section, section.__aicPos);
      keep.forEach((n) => section.appendChild(n));
      section.__aicFilled = true;
    })();
  }
  return section.__aicFill;
}
function slideIsFilled(leaf) {
  return !leaf.__aicSlide || leaf.__aicFilled === true;
}

// transition values that reveal.css knows as wrapper class (see reveal.css:
// .reveal.slide / .reveal.fade / .reveal.none / …). More than we
// expose in SLIDE_TRANSITIONS, so that foreign data-transition values
// are also cleanly cleared/set.
const SLIDE_TRANSITION_CLASSES = ["none", "fade", "slide", "convex", "concave", "zoom", "linear"];

/**
 * Make the per-slide transition (transition: fade|slide|zoom|none) intuitive:
 * Reveal's data-transition acts CSS-wise ONLY on its own section —
 * the OUTGOING slide animates with its own transition or (for
 * default auto-animate slides without data-transition) with the GLOBAL
 * wrapper class (config.transition). Without correction: hybrid transitions
 * (outgoing global slide + incoming fade) and "transition: none" cuts
 * only the target slide while the outgoing slide still slides away.
 *
 * Correction: the explicit transition of the TARGET slide applies to the whole
 * change — on beforeslidechange (fires BEFORE updateSlides(), i.e. still
 * before the past/present class change → a single style recalc with the
 * final wrapper class) the wrapper class is set to the
 * target transition. Without an explicit target transition the
 * deck default transition (config.transition) applies. Auto-animate pairs (both
 * slides data-auto-animate) run via Reveal's AutoAnimate with
 * disable-slide-transitions and are independent of the wrapper class.
 *
 * Call per Reveal instance (editor: per renderPreview — configure()
 * clears only its own config transition, not leftovers of older
 * instances; therefore the start reset below actively resets
 * the wrapper class).
 */
function wirePerSlideTransitions(reveal, revealRootEl) {
  const global = reveal.getConfig().transition || "none";
  const setWrapper = (name) => {
    if (SLIDE_TRANSITION_CLASSES.indexOf(name) === -1) name = global;
    SLIDE_TRANSITION_CLASSES.forEach((c) => revealRootEl.classList.remove(c));
    revealRootEl.classList.add(name);
  };
  setWrapper(global);
  reveal.on("beforeslidechange", (ev) => {
    // Indices depending on Reveal version in the event itself or in ev.detail
    const h = ev.indexh ?? (ev.detail && ev.detail.indexh);
    const v = ev.indexv ?? (ev.detail && ev.detail.indexv);
    if (h == null) return;
    const slidesEl = revealRootEl.querySelector(".slides");
    if (!slidesEl) return;
    let dest = slidesEl.querySelectorAll(":scope > section")[h];
    if (!dest) return;
    // Vertical stack: target = the active sub-slide (index from the
    // event, clamped).
    const vSlides = dest.querySelectorAll(":scope > section");
    if (vSlides.length) {
      dest = vSlides[Math.max(0, Math.min(v | 0, vSlides.length - 1))] || dest;
    }
    const t = dest.getAttribute("data-transition");
    setWrapper(SLIDE_TRANSITION_CLASSES.indexOf(t) !== -1 ? t : global);
  });
}

/**
 * Slide background zoom ({zoom=X} for background: ![…](….html/website)):
 * Reveal creates the bg iframe at 100%×100% and does not scale it
 * (data-background-size only affects CSS background images) → we set the zoom
 * ourselves: layout box 1/zoom + transform scale(zoom) — exactly like
 * the applet zoom in 6a (markdown-renderer.js): visible area stays
 * the slide, the iframe content becomes ×zoom larger (anchored top left;
 * the applet lays out in the 1/zoom-sized box and is enlarged).
 *
 * MUST be called AFTER `await reveal.initialize()` (like
 * wireKatexFragmentResort): the initial slidechanged fires during
 * start(), i.e. BEFORE listener registration → the current slide is
 * applied directly. backgrounds.update() (lazy iframe creation) runs
 * synchronously AFTER the slidechanged dispatch → only in the next frame does
 * the iframe exist (requestAnimationFrame).
 */
function wireBgZoom(reveal) {
  const apply = (section) => {
    if (!section) return;
    const z = parseFloat(section.getAttribute("data-background-zoom"));
    const content = section.slideBackgroundContentElement;
    const iframe = content && content.querySelector ? content.querySelector("iframe") : null;
    if (!iframe) return;
    if (!z) return; // no zoom → Reveal's 100%×100% stays in effect
    // Reveal creates the bg iframe with max-width/max-height: 100% inline —
    // for z<1 the 1/zoom box would thus be capped to the slide size and
    // the content shrunk into the top-left corner. Remove the caps
    // (precedent: reveal.css removes exactly these caps for video bgs).
    iframe.style.maxWidth = "none";
    iframe.style.maxHeight = "none";
    iframe.style.width = `calc(100% / ${z})`;
    iframe.style.height = `calc(100% / ${z})`;
    iframe.style.transform = `scale(${z})`;
    iframe.style.transformOrigin = "0 0";
  };
  // Current slide (deep link #/n: the bg is loaded after initialize()).
  apply(reveal.getCurrentSlide());
  reveal.on("slidechanged", (e) => {
    requestAnimationFrame(() => apply(e.currentSlide));
  });
}

// Node types of Reveal's IMPLICIT auto-animate text matching
// (h1–h6, p, li, pre — key: nodeName + ":::" + innerText). Media
// (img, video, iframe) are matched by src and have no innerText.
const AUTOANIMATE_TEXT_NODES = /^(H[1-6]|P|LI|PRE)$/;

/**
 * Reveal config `autoAnimateMatcher`: filter auto-animate pairs and
 * skip zoomed applets (data-zoom) — otherwise AutoAnimate would animate/destroy
 * the inline transform (scale) of the iframe. Filtered-out
 * elements are treated by Reveal as non-matching (fade in/out),
 * their transform zoom stays untouched.
 *
 * Additionally: discard IMPLICIT text pairs with empty innerText.
 * innerText is empty for undiscovered fragments (visibility:hidden) and
 * display:none content (aside.notes) — such elements share the
 * degenerate key (e.g. "LI:::") and pair by index with the
 * empty elements of the neighboring slide → translate + font-size morph
 * ("drifting fade-in") without any author intent. Explicit
 * pairs (data-id) stay untouched; media pairs (src key) as well.
 *
 * Important: `this` is the AutoAnimate instance (Reveal calls the matcher via
 * matcher.call(this, fromSlide, toSlide)) → getAutoAnimatePairs is available
 * here as an instance method.
 */
function aicampusAutoAnimateMatcher(fromSlide, toSlide) {
  const pairs = this.getAutoAnimatePairs(fromSlide, toSlide);
  return pairs.filter((pair) => {
    if (pair.from.hasAttribute("data-zoom") || pair.to.hasAttribute("data-zoom")) return false;
    if (pair.from.hasAttribute("data-id") || pair.to.hasAttribute("data-id")) return true;
    if (AUTOANIMATE_TEXT_NODES.test(pair.from.nodeName) || AUTOANIMATE_TEXT_NODES.test(pair.to.nodeName)) {
      return (pair.from.innerText || "").trim() !== "" && (pair.to.innerText || "").trim() !== "";
    }
    return true;
  });
}

/**
 * Re-derive fragment steps as soon as a slide is laid out (see
 * aicampusResortFragments in markdown-renderer.js). During markdown render
 * the sections are still display:none (Reveal CSS), so the
 * visual fragment order (e.g. KaTeX underbraces) can only be sorted
 * correctly once the slide is visible — or in print mode,
 * before Reveal's setupPDF paginates the fragments onto PDF pages.
 *
 * MUST be called AFTER `await reveal.initialize()`: the call
 * then runs exactly at the moment Reveal's "ready" has just
 * fired — a `.on("ready")` listener would be registered too late
 * (Reveal fires it via setTimeout(1ms) from start(); the race with
 * setupPDF's first rAF turns out differently depending on the environment, see below).
 *
 * @param {object} reveal initialized Reveal instance
 * @param {HTMLElement} slidesEl element containing the sections (.slides)
 */
function wireKatexFragmentResort(reveal, slidesEl) {
  const resort = (slide, resync) => {
    if (!slide || !slide.querySelector(".markdown-preview")) return;
    aicampusResortFragments(slide);
    // Adjust visibility to the (possibly new) indices: without shown
    // fragments data-fragment=-1 (initial state); for a deep link
    // (#/2/1) the old index points to the corresponding visual step.
    // In print mode resync=false — Reveal's setupPDF manages the
    // fragment visibility state per PDF page itself (a previous
    // .visible would migrate into the pages cloned per fragment state).
    if (resync) {
      try {
        reveal.fragments.update(
          parseInt(slide.getAttribute("data-fragment") || "-1", 10)
        );
      } catch (e) { /* ignore */ }
    }
  };
  if (/print-pdf/.test(window.location.search)) {
    // The derivation must run BEFORE setupPDF's fragment pagination (which
    // happens 2 animation frames after html.print-pdf is set).
    // Two timing variants: under headless, setupPDF's first rAF can
    // come BEFORE Reveal's 1ms ready timer → the class is then already set at the
    // call (→ derive synchronously now; the sections
    // are laid out and the rects valid). Otherwise the
    // MutationObserver catches the class set synchronously (microtask) — likewise
    // before the pagination.
    const doPrintResort = () => {
      slidesEl.querySelectorAll("section").forEach((s) => {
        // NEVER re-sort stack parents (`--` stacks) as containers:
        // the [data-frag] collection would then run across ALL child slides
        // (flat, cross-slide list) and gates of earlier
        // sub-slides would "swallow" the content of later sub-slides
        // → wrong fragment steps + empty print pages. The children
        // are processed individually (correctly) in the same loop.
        if (s.querySelector(":scope > section")) return;
        resort(s, false);
      });
    };
    if (document.documentElement.classList.contains("print-pdf")) {
      doPrintResort();
    } else {
      const mo = new MutationObserver(() => {
        if (!document.documentElement.classList.contains("print-pdf")) return;
        mo.disconnect();
        doPrintResort();
      });
      mo.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["class"],
      });
    }
  } else {
    // Presentation/preview: "ready" has already fired at the call
    // (initialize() resolves exactly there) → derive directly for the current
    // slide; a .on("ready") listener would be registered too late. This
    // also covers deep links (#/2/1) — the initial slidechanged fires
    // during start(), i.e. BEFORE listener registration.
    resort(reveal.getCurrentSlide(), true);
    reveal.on("slidechanged", (e) => resort(e.currentSlide, true));
  }
}
