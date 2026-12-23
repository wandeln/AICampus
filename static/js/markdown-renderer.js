/**
 * Markdown + LaTeX + Mermaid renderer for AICampus.
 *
 * Uses:
 * - marked.js (MIT) for the Markdown parser
 * - KaTeX (MIT) for LaTeX rendering
 * - Mermaid.js (MIT) for diagrams (flowchart, sequence, class, state, etc.)
 * - highlight.js (BSD-3) for Python syntax highlighting
 *
 * Inline-Latex:  $...$                            → Inline
 * Display-Latex: $$...$$                          → Block
 * Mermaid:       ```mermaid                       → SVG diagram;
 *                                                             opening line as for code blocks:
 *                                                             {#code:label}[Caption] (in any
 *                                                             order) → numbered figure
 *                                                             ("Code N: Caption", anchor code:label);
 *                                                             $$…$$ in node/edge texts → KaTeX
 *                                                             (rendered natively by Mermaid as MathML,
 *                                                             display mode; text inside via \text{…};
 *                                                             max. 1 block per text)
 * Escaped dollar: \$                              → literal $ (no LaTeX)
 * Numbered figure:  ![caption](src){#fig:label} → "Fig. N: caption" (anchor fig:label)
 * Numbered equation: $$...$$ {#eq:label}         → "(N)" next to the equation (anchor eq:label)
 *                     $$...$$ {#eq:label tag=Ex}  → "(Ex)" instead of number (not counted)
 * Numbered table: pipe table + line {#tab:label}[Caption]{zoom=X} below it
 *                                                             → "Tab. N: Caption" below the table
 *                                                             (anchor tab:label); {zoom=X} (leading dot
 *                                                             optional) = font size ×X (slides AND script)
 * Short title (slides): # Long title {short: Short}  → overtitle on following slides shows "Short";
 *                    the suffix is not shown in the heading (comes before an optional {#sec:label})
 * Numbered section: ## Title {#sec:label}      → "K.N[.M]" before the heading (h2–h6,
 *                                                             chapter-local; chapter number from the refmap);
 *                                                             anchor sec:label or sec:{sectionId}-{num}
  * Cross-references:       @fig:label / @eq:label / @tab:label / @sec:label
 *                                                             → clickable "Fig. N" / "Fig. N a)" (subfigure inner) /
 *                                                             "Eq. N" / "Tab. N" / "Sec. N.M"
 *                                                             (in-page or cross-chapter link; label from a
 *                                                             chapter that is not unlocked → "Ch./Fig./… + 👁" without
 *                                                             link, hover "content not yet released"; ❓ if unknown);
 *                                                             also allowed in figure captions (alt text) (renderCaptionRef)
 *                    @kap:label = legacy alias for @sec:label. Chapter label = {#sec:label}
 *                    on its OWN LINE (first non-empty line) at the chapter start → "Ch. N"
 *                    (links to #chapter-{id}); the label line itself is not rendered
 * Citations:        @cite:{key} / @citet:{key} / @citep:{key}
 *                                                             → "[N]" (superscript) / "Author (Year)" / "(Author, Year)"
 *                                                             N = course-wide stable number (script-refmap.references);
 *                                                             with options.bibliography: "Sources" list (only cited
 *                                                             entries) at the document end + in-page anchor to the
 *                                                             entry; slide mode: link to the auto sources slide of the
 *                                                             deck (parseSlides appends it, navigation/highlight via
 *                                                             slides.js click handler); otherwise: link to the sources tab;
 *                                                             ❓ if the key is unknown
 *                                                             Also allowed in figure captions (alt text) — resolved there
 *                                                             the same way (renderCaptionRef) and rendered in the TOC
 * Source entry:    @bibentry:{key}             → complete reference (number [N] WITHOUT
 *                                                             link, title in italics, DOI/link) in the design of the script
 *                                                             bibliography — entries of the auto sources slide
 *                                                             of the slide decks (carries id + data-refkey as
 *                                                             citation target); ❓ if the key is unknown
  * Task box:       @task:{id}                  → task box (student: points/medal like the
 *                                                             task overview, PROF/TUTOR: compact; not unlocked →
 *                                                             same card with 👁 + grayed out, hover "content not yet
 *                                                             released"; ❓ if unknown)
  * User references:      @{name}                     → name + 💬 inline (click opens DM panel;
 *                                                             unknown → stays text "@name")
  *                     @profile:{name}             → profile tile (avatar, name, click → profile, 💬)
 *                                                             data: static/js/user-mentions.js (lookup by username)
 * Hint boxes:      @startbox:{type}[Caption] {#box:label} … @endbox
 *                                                             → colored box (keypoint/hint/remark/
 *                                                             warning/example, math: definition/theorem/satz/
 *                                                             lemma/proposition/corollary/proof/question;
 *                                                             unknown types = neutral box). German
 *                                                             keywords (merksatz/hinweis/bemerkung/warnung/
 *                                                             beispiel/korollar/beweis/frage) = permanent
 *                                                             aliases (BOX_TYPE_ALIASES); titles + prefixes
 *                                                             (Abb./Fig., …) in the course language (_c)
 *                                                             [Caption] = box heading ("Definition N: Caption",
 *                                                             $…$ math allowed); caption/label in any
 *                                                             order (each at most once)
 *                                                             NESTABLE (any depth): @startbox inside a box,
 *                                                             each with its own @endbox (see step 1d)
 *                                                             highlight: box WITHOUT header (transparent + blur,
 *                                                             primary color), e.g. for titles on deck slides;
 *                                                             @boxcolor:<color> as FIRST line overrides
 *                                                             the box color (#hex/rgb()/CSS color name)
 *                                                             code: dark code box with 💻 header
 *                                                             (content = fenced code block)
 * Columns:             @startcolumn[:weight] … @nextcolumn[:weight] … @endcolumn
 *                                                             → column row (CSS grid; weight = positive number,
 *                                                             default 1 → fr width share; each marker on its own line
 *                                                             at line start; content BEFORE @startcolumn (e.g.
 *                                                             heading) stays full width above the row);
 *                                                             NESTABLE (any depth) — slides AND script
 * Code blocks:        ```<language> … ```           → syntax highlighting (hljs, all languages;
 *                                                             without language = auto-detection)
 *                                                             Opening line: language + optional tokens in
 *                                                             ANY order (parseFenceHead):
 *                                                             {#lines:1,3-5} → (slides) line numbers +
 *                                                             line highlight, "|" = further step
 *                                                             (per-line reveal, Reveal highlight plugin)
 *                                                             {#aaid:label} → (slides) auto-animate ID on the
 *                                                             <pre> (data-id): the same label on the next
 *                                                             slide → native line animation
 *                                                             {.zoom=X} → font size ×X, {.height=Y} →
 *                                                             max height Y px + internal scrolling (both:
 *                                                             slides AND script; leading dot optional,
 *                                                             as with applets; inline styles on the <pre>)
 *                                                             (unknown token → 1st line stays code text)
 *                                                             $…$ in code (e.g. pseudo-code) → inline formula
 *                                                             (only pairs that look like math; see applyCodeMath)
 * AutoAnimate IDs:    {#aaid:label}                → (slides only) explicit auto-animate element
 *                                                             matching: elements with the same label on
 *                                                             two slides animate into each other by ID
 *                                                             (Reveal 4.6: data-id; in Reveal 5 it is called
 *                                                             data-auto-animate-id). At the line end (after
 *                                                             bullet/paragraph/formula/figure) or as a token
 *                                                             after $$…$$ {#eq:…} or image snippets.
 * LaTeX fragments:    \fragment{…}                 → (slides) the wrapped part of the formula
 *                                                             (short form of \htmlClass{fragment}{…})
 *                                                             appears with an extra click;
 *                                                             \fragment{id}{…} = ID group
 *                                                             (simultaneously, = \htmlClass{fragment:id}{…}).
 *                                                             Other trust commands
 *                                                             (\href, \includegraphics, …) remain
 *                                                             rejected (security).
 * Applet figure:   ![caption](src.html)         → interactive (sandboxed) iframe;
 *                    ![caption](https://…)          → same for external websites
 *                                                             (http(s) URL without image extension);
 *                                                             numbered with {#fig:label} like images
 * Subfigures:         ![Total](![…](u1){height=…}{#fig:a} ![…](u2){#fig:b}){#fig:label}
 *                                                             → ONE figure with several media in one
 *                                                             flex row (each with its own caption; inner
 *                                                             {height=X} and optional {#fig:label}, each at most once,
 *                                                             see 1e0/6a4)
 *                                                             As soon as at least one inner carries a {#fig:label},
 *                                                             the COMPLEX is numbered as "Fig. N" (even
 *                                                             WITHOUT its own complex {#fig:label}!) and ALL inners
 *                                                             are automatically given a), b), c), … (letter =
 *                                                             position in the complex; prefix in the caption). Labeled
 *                                                             inners can be referenced via @fig:label → "Fig. N a)".
 *                                                             Without any label the row stays unnumbered.
 * Labels may contain (Unicode) letters, e.g. umlauts: {#fig:verteilung_überblick}
 *
 * Code blocks (```...``` and `...`) are protected from LaTeX extraction.
 *
 * usage:
 *   await renderMarkdown(text, element)
 *   await renderMarkdown(text, element, { preview: true })  // editor preview
 */

// Initialize Mermaid on first load
if (typeof mermaid !== 'undefined') {
  mermaid.initialize({
    startOnLoad: false,
    theme: 'default',
    securityLevel: 'loose',
    // Do not render error SVGs into the DOM (Mermaid would otherwise attach them to
    // document.body, see renderMermaid below).
    suppressErrorRendering: true,
  });
}

// ─── Cross-chapter reference map ─────────────────────────────────────
// GET /api/courses/{courseId}/script-refmap: live-computed global
// numbering of all fig:/eq: labels of the script (without DB). Fetched once
// per page and cached. The global `courseId` is defined on course pages
// (course/base.html or directly in task_detail/task_solve);
// if missing → null.
let _refMapPromise = null;
let _refMapStale = false;   // task/source changed → refetch on next render
let _refMapBefore = null;   // state before the invalidation (basis for refreshCourseRefMapChanged)
function _getCourseId() {
  try {
    const cid = (typeof courseId !== 'undefined') ? courseId : null;
    return (cid === null || cid === undefined) ? null : cid;
  } catch (e) {
    return null; // TDZ: courseId is declared on the page but not yet initialized
  }
}

function getCourseRefMap() {
  const cid = _getCourseId();
  if (cid === null) {
    return Promise.resolve(null); // deliberately without caching → next render tries again
  }
  if (_refMapStale) {
    _refMapStale = false;
    _refMapPromise = null;
  }
  if (!_refMapPromise) {
    _refMapPromise = fetch(`/api/courses/${cid}/script-refmap`, {
      credentials: 'same-origin',
      cache: 'no-store',
    })
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null)
      .then((data) => {
        // Error (5xx, timeout, server restart, …): do NOT cache the failure
        // result permanently — otherwise all following renders of the
        // page use fallback numbers (counter "jumps to 1") until a
        // reload. The next getCourseRefMap() tries again.
        if (data === null) _refMapPromise = null;
        return data;
      });
  }
  return _refMapPromise;
}

// Discard cached refmap (after chapter changes: save/delete/
// move) and reload — otherwise numbers/TOC only change on reload.
function refreshCourseRefMap() {
  _refMapPromise = null;
  return getCourseRefMap();
}

// Live update: task/source changed somewhere in the course (content-live.js) →
// only mark the refmap as stale, NO fetch/re-render. The next
// render (e.g. newly typed @task:, saved deck) fetches it fresh.
function invalidateCourseRefMap() {
  if (!_refMapBefore) _refMapBefore = _refMapPromise;
  _refMapStale = true;
}

// Live update (embedded task/source): reload refmap; true if
// task/source data changed (auto-saves without visible
// change → no re-render). One change produces one event per
// affected chapter/deck (almost simultaneously) → they share one result.
let _refMapChange = null;
function refreshCourseRefMapChanged() {
  if (_refMapChange && Date.now() - _refMapChange.t < 1000) return _refMapChange.promise;
  const sig = (m) => (m ? JSON.stringify([m.tasks, m.hiddenTasks, m.references]) : null);
  const promise = (async () => {
    const base = _refMapBefore || _refMapPromise;
    _refMapBefore = null;
    const before = sig(await (base || Promise.resolve(null)));
    return sig(await refreshCourseRefMap()) !== before;
  })();
  _refMapChange = { t: Date.now(), promise };
  return promise;
}

// ─── Live refmap while editing (unsaved content) ──────────────────
// The cached refmap mirrors the DB state; new/changed labels of the
// chapter being edited are still missing → cross-references render ❓
// until save + reopen (especially visible in the internal
// summary, which contains no labels itself). syncRefMapChapter()
// has the server compute the numbering for the draft content
// (POST script-refmap-chapter, dry run) and merges the result INTO the
// cached refmap: the chapter entries are replaced, the numbers of the
// following chapters shifted by the counter delta. After saving,
// refreshCourseRefMap() replaces the whole state with the server state.
// Calls are serialized (promise chain) — with fast typing the
// newest content always wins; a refresh in between is harmless (the
// merge then only hits the orphaned object).
let _refMapSyncChain = Promise.resolve();
function syncRefMapChapter(sectionId, content, title) {
  const cid = _getCourseId();
  if (cid === null) return Promise.resolve(null);
  const run = _refMapSyncChain.then(() => _syncRefMapChapterImpl(cid, sectionId, content, title));
  _refMapSyncChain = run.then(() => {}, () => {});
  return run;
}

async function _syncRefMapChapterImpl(cid, sectionId, content, title) {
  const refMap = await getCourseRefMap();
  if (!refMap || !refMap.labels) return null;
  let data;
  try {
    const r = await fetch(`/api/courses/${cid}/script-refmap-chapter`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ section_id: sectionId, content, title }),
    });
    if (!r.ok) return null;
    data = await r.json();
  } catch (e) {
    return null;
  }
  _mergeRefMapChapter(refMap, sectionId, data);
  return data;
}

function _mergeRefMapChapter(refMap, sectionId, d) {
  const key = String(sectionId);
  // 1) Replace label entries of this chapter
  for (const k of Object.keys(refMap.labels)) {
    const e = refMap.labels[k];
    if (e && String(e.sectionId) === key) delete refMap.labels[k];
  }
  for (const [k, v] of Object.entries(d.labels || {})) refMap.labels[k] = v;
  // 2) Following chapters: shift numbers per kind by the counter delta
  const order = Array.isArray(refMap.chapterOrder) ? refMap.chapterOrder : [];
  const idx = order.indexOf(key);
  const later = new Set(idx >= 0 ? order.slice(idx + 1) : []);
  const old = (refMap.chapters && refMap.chapters[key]) || {};
  const maxKeys = { fig: 'maxFig', eq: 'maxEq', code: 'maxCode', box: 'maxBox', tab: 'maxTab' };
  const tocLists = { fig: 'figures', code: 'codes', tab: 'tables' };
  for (const kind of Object.keys(maxKeys)) {
    const delta = (d[maxKeys[kind]] || 0) - (old[maxKeys[kind]] || 0);
    if (!delta) continue;
    for (const k of Object.keys(refMap.labels)) {
      const e = refMap.labels[k];
      if (k.startsWith(kind + ':') && e && later.has(String(e.sectionId))) e.num += delta;
    }
    const listName = tocLists[kind];
    if (listName && Array.isArray(refMap[listName])) {
      for (const f of refMap[listName]) {
        if (later.has(String(f.sectionId))) f.num += delta;
      }
    }
  }
  // 3) Chapter entry: max values, chapter label, sections (TOC)
  // (Saved chapters only — a new chapter has no ID yet and
  // no refmap entry; the content preview does not need it.)
  if (sectionId !== null && sectionId !== undefined && refMap.chapters) {
    const ch = refMap.chapters[key] || (refMap.chapters[key] = {});
    ch.maxFig = d.maxFig || 0;
    ch.maxEq = d.maxEq || 0;
    ch.maxCode = d.maxCode || 0;
    ch.maxBox = d.maxBox || 0;
    ch.maxTab = d.maxTab || 0;
    if (d.label !== undefined) ch.label = d.label;
    if (d.sections) ch.sections = d.sections;
  }
  // 4) TOC lists (figures/codes/tables): replace entries of this chapter
  for (const listName of Object.values(tocLists)) {
    const fresh = d[listName];
    if (!Array.isArray(fresh) || !Array.isArray(refMap[listName])) continue;
    const list = refMap[listName];
    for (let i = list.length - 1; i >= 0; i--) {
      if (String(list[i].sectionId) === key) list.splice(i, 1);
    }
    let pos = list.length;
    if (idx >= 0) {
      pos = list.findIndex((f) => later.has(String(f.sectionId)));
      if (pos < 0) pos = list.length;
    }
    list.splice(pos, 0, ...fresh);
  }
}

// ─── Slide refmap (S numbers) ─────────────────────────────────────────────
// GET /api/courses/{courseId}/slides-refmap: slide-specific labels (those not
// present in the script) with consecutive S numbers across ALL slide decks
// (own counter per type fig/eq/code, canonical deck order from the DB)
// + Reveal coordinates (deckId, h, v) for linking. Own cached
// promise, independent of the script refmap.
let _slidesRefMapPromise = null;
function getCourseSlidesRefMap() {
  const cid = _getCourseId();
  if (cid === null) {
    return Promise.resolve(null); // deliberately without caching → next render tries again
  }
  if (!_slidesRefMapPromise) {
    _slidesRefMapPromise = fetch(`/api/courses/${cid}/slides-refmap`, {
      credentials: 'same-origin',
      cache: 'no-store',
    })
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null)
      .then((data) => {
        // Like script-refmap: do not cache failures permanently (see there).
        if (data === null) _slidesRefMapPromise = null;
        return data;
      });
  }
  return _slidesRefMapPromise;
}

function refreshCourseSlidesRefMap() {
  _slidesRefMapPromise = null;
  return getCourseSlidesRefMap();
}

function _chapterRef(refMap, sectionId) {
  if (!refMap || !refMap.chapters || sectionId === null || sectionId === undefined) return null;
  return refMap.chapters[String(sectionId)] || null;
}

// ─── Source line tracking (preview→editor scroll sync) ────────────────
// renderMarkdown(sourceLines) maintains during the extraction stages
// lines[i] = original line (0-based) of the i-th pipeline line and
// marks the top-level blocks of the preview with data-src-line (see
// _insertSrcLineMarkers/_applySrcLineMarkers at the end). Use:
// script edit mode — preview scroll scrolls the editor to the
// corresponding source line.
function _nlPrefix(text) {
  // prefix[i] = number of \n in text[0..i) → line index for each offset
  const p = new Array(text.length + 1);
  p[0] = 0;
  for (let i = 0; i < text.length; i++) p[i + 1] = p[i] + (text[i] === '\n' ? 1 : 0);
  return p;
}

// [start, end) → repl in line tracking: all lines of repl (and the
// line carrying them) get the line number of the region's start line.
function _replLines(lines, prefix, start, end, repl) {
  const sl = prefix[start];
  const el = prefix[end - 1];
  const line0 = lines[sl];
  lines.splice(sl, el - sl + 1, ...repl.split('\n').map(() => line0));
}

// lines section for the text slice [a, b) (b = end if omitted);
// a may be mid-line (the partial line takes the number of its line).
function _sliceLines(text, lines, a, b) {
  const end = b === undefined ? text.length : b;
  if (end <= a) return [];
  const p = _nlPrefix(text);
  return lines.slice(p[a], p[end - 1] + 1);
}

// Number of lines removed by a leading trim() (pure whitespace lines).
function _leadTrimLines(s) {
  let m = 0;
  while (m < s.length && /\s/.test(s[m])) m++;
  return (s.slice(0, m).match(/\n/g) || []).length;
}

// Line assignments for wrapper text (boxes/columns) assembled from
// segment texts: a line gets the assignment of the segment that
// first fills it with (non-whitespace) content;
// empty lines → line0.
function _segLineAssign(line0, segs) {
  const out = [];
  let cur = null;
  for (const seg of segs) {
    let k = 0;
    for (let i = 0; i < seg.t.length; i++) {
      const c = seg.t[i];
      if (c === '\n') {
        out.push(cur === null ? line0 : cur);
        cur = null;
        k += 1;
      } else if (cur === null && c !== ' ' && c !== '\t' && c !== '\r') {
        cur = seg.f(k);
      }
    }
  }
  if (cur !== null) out.push(cur);
  return out;
}

// .replace + line tracking in one go: per match the
// replacement (offsets in the pre-replacement text) is collected and applied
// backwards after the replace. fn signature as usual (match, groups, …).
function _trackedReplace(text, lines, re, fn) {
  const prefix = _nlPrefix(text);
  const pend = [];
  const out = text.replace(re, (...args) => {
    const m = args[0];
    const off = args[args.length - 2];
    const repl = fn(...args);
    if (typeof repl === 'string' && repl !== m) pend.push([off, off + m.length, repl]);
    return repl;
  });
  for (let i = pend.length - 1; i >= 0; i--) _replLines(lines, prefix, pend[i][0], pend[i][1], pend[i][2]);
  return out;
}

// ─── Hint/key-point/math boxes: @startbox:{type} … @endbox ─────────
// Known types with icon & heading. Unknown types are rendered as a neutral
// box with the raw type as title (content is not lost).
// [Caption] on the @startbox: line (any order with {#box:label})
// extends the header: "Definition N: Caption" (math: see renderCaptionMath).
// Math types (definition, satz, …): references to labeled boxes
// ({#box:label}) show the type title ("Theorem N"), see xref resolution below.
// NESTABLE (any depth, see step 1d / _convertBoxBlocks): a valid
// @startbox:{type} opens, an @endbox at line start closes — the
// matching markers are paired by depth counting (BOX_EVENT_RE).
// Type keywords are English; the German keywords remain permanent
// aliases (BOX_TYPE_ALIASES → boxType()). `satz` is its OWN type next to
// `theorem` (de "Satz"/"Theorem", en both "Theorem", icon differs).
// Titles in the COURSE LANGUAGE (_c); CSS class = canonical type
// (.aicampus-callbox-hint, …, main.css).
const BOX_TYPE_ALIASES = {
  merksatz: 'keypoint', hinweis: 'hint', bemerkung: 'remark', warnung: 'warning',
  beispiel: 'example', korollar: 'corollary', beweis: 'proof', frage: 'question',
};
const boxType = (t) => (Object.hasOwn(BOX_TYPE_ALIASES, t) ? BOX_TYPE_ALIASES[t] : t);
const CALLOUT_TYPES = {
  keypoint: { icon: '📌', get title() { return _c('Key point'); } },
  hint: { icon: '💡', get title() { return _c('Hint'); } },
  remark: { icon: 'ℹ️', get title() { return _c('Remark'); } },
  warning: { icon: '⚠️', get title() { return _c('Warning'); } },
  example: { icon: '📎', get title() { return _c('Example'); } },
  code: { icon: '💻', get title() { return _c('Code'); } },
  definition: { icon: '📖', get title() { return _c('Definition'); } },
  satz: { icon: '📜', get title() { return _c('Theorem (satz)'); } },
  theorem: { icon: '⭐', get title() { return _c('Theorem'); } },
  lemma: { icon: '🧩', get title() { return _c('Lemma'); } },
  proposition: { icon: '📃', get title() { return _c('Proposition'); } },
  corollary: { icon: '🌟', get title() { return _c('Corollary'); } },
  proof: { icon: '🧮', get title() { return _c('Proof'); } },
  question: { icon: '❔', get title() { return _c('Question'); } },
};
// Box title for cross-references (type from refmap/markdown, possibly German alias)
const boxTitle = (t) => (t && CALLOUT_TYPES[boxType(t)] ? CALLOUT_TYPES[boxType(t)].title : 'Box');
// Prefix for cross-references/captions (course language): Fig./Eq./Code/Tab./Sec.
const kindPrefix = (kind) =>
  kind === 'fig' ? _c('Fig.') : kind === 'eq' ? _c('Eq.') : kind === 'code' ? _c('Code')
    : kind === 'tab' ? _c('Tab.') : _c('Sec.');

// Closed eye (like sqEyeIcon in script.html): lock marker for
// cross-references to labels that exist but lie in a chapter that is
// not yet unlocked for the current role (script-refmap
// hiddenLabels) — "Ch. 👁"/"Fig. 👁", without link, title on hover.
const XREF_LOCKED_EYE = '<svg xmlns="http://www.w3.org/2000/svg" class="aicampus-xref-locked-eye" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
  + ((window.AICAMPUS_ICONS || {}).eyeOff || '') + '</svg>';  // paths: partials/icons.html (eye_paths)

// Lock text for hiddenLabels (see XREF_LOCKED_EYE): box type title (CALLOUT_
// TYPES), chapter label → "Ch.", otherwise the kind prefix text.
function xrefLockedText(kind, h) {
  if (kind === 'box') {
    return boxTitle(h && h.type);
  }
  if (kind === 'sec' && h && h.chapter) {
    return _c('Ch.');
  }
  return kindPrefix(kind);
}

// Tutor/Prof: task still hidden for students → closed eye
// as button (click unlocks, handler see _bindTaskUnhide).
function taskUnhideBtn(taskId) {
  return `<button type="button" class="aicampus-task-unhide" data-task-id="${taskId}"` +
    ` title="${_('Not yet visible to students — click to release')}">${XREF_LOCKED_EYE}</button>`;
}

// @task:{id} card (student): layout like the task overview (points,
// medal, attempts, deadline). locked = task exists but is NOT unlocked
// for this role (script-refmap hiddenTasks): closed
// eye + grayed-out title, no link, hover "content not yet released".
function _taskCardHtml(t, taskCid, locked) {
  const pct = t.maxPoints > 0 ? t.myPoints / t.maxPoints : 0;
  let pointColor = 'text-gray-400';
  if (pct >= 0.8) pointColor = 'text-green-600';
  else if (pct >= 0.5) pointColor = 'text-yellow-600';
  else if (t.myPoints > 0) pointColor = 'text-orange-600';
  let medalBadge = '';
  if (pct >= 1.0) medalBadge = '<span class="badge-tier badge-platinum">💎</span>';
  else if (pct >= 0.9) medalBadge = '<span class="badge-tier badge-gold">🥇</span>';
  else if (pct >= 0.8) medalBadge = '<span class="badge-tier badge-silver">🥈</span>';
  else if (pct >= 0.7) medalBadge = '<span class="badge-tier badge-bronze">🥉</span>';
  let deadlineHtml = '';
  if (t.deadline) {
    const dl = new Date(t.deadline).toLocaleDateString(courseLang);
    deadlineHtml = ` · ⏰ ${_c('Deadline {date}', { date: dl })}`;
  }
  const typeBadge = { text: '📄 ' + _c('Text'), workspace: '💻 ' + _c('Workspace'), mc: '🎯 ' + _c('Multiple choice') }[t.taskType] || '📄 ' + _c('Text');
  const typeBadgeClass = { text: 'bg-gray-100 text-gray-600', workspace: 'bg-indigo-100 text-indigo-700', mc: 'bg-emerald-100 text-emerald-700' }[t.taskType] || 'bg-gray-100 text-gray-600';
  const titleHtml = locked
    ? `<span class="aicampus-taskbox-title-locked tex-title text-base font-semibold">${XREF_LOCKED_EYE}${escapeHtml(t.title)}</span>`
    : `<a href="/courses/${taskCid}/tasks/${t.id}" class="aicampus-xref tex-title text-base font-semibold">${escapeHtml(t.title)}</a>`;
  return `<div class="aicampus-taskbox${locked ? ' aicampus-taskbox-locked' : ''}"${locked ? ` title="${_('Content not yet released')}"` : ''}>` +
    `<span class="aicampus-taskbox-icon" aria-hidden="true">📝</span>` +
    `<div class="flex-1 min-w-0">` +
    titleHtml +
    `<div class="text-sm text-gray-500 mt-1">` +
    `${t.attemptsUsed}${t.maxAttempts != null ? '/' + t.maxAttempts : ''} ${_c('attempts')}${deadlineHtml}&nbsp;<span class="px-2 py-0.5 rounded text-xs font-medium ${typeBadgeClass}">${typeBadge}</span>${medalBadge ? '&nbsp;&nbsp;&nbsp;&nbsp;' + medalBadge : ''}` +
    `</div></div>` +
    `<div class="text-right flex-shrink-0">` +
    `<div class="text-lg font-bold ${pointColor}">${t.myPoints}/${t.maxPoints}</div>` +
    `<div class="text-xs text-gray-400">${_c('Points')}</div>` +
    `</div></div>`;
}

// Box events for pairing/nesting (step 1d): valid @startbox:{type}
// (type directly after the colon) OPENS, @endbox CLOSES (only effective at
// line start — the check is done by _findBoxClose; parity with the old
// 1d regex \r?\n@endbox).
const BOX_EVENT_RE = /@startbox:([\p{L}0-9_-]+)|@endbox/gu;

// ─── Columns: @startcolumn … @nextcolumn … @endcolumn ──────────────────
// Column row as CSS grid (styling: main.css .aicampus-cols/.aicampus-col).
// @startcolumn opens the row (1st column), each @nextcolumn starts the
// next column, @endcolumn (only at line start) closes the row.
// Weight = positive number after ":" (default 1) → fr width share (e.g.
// @startcolumn:2 … @nextcolumn:1 = 2:1). NESTABLE (any depth).
// The markers work ONLY at line start; after the marker only an
// optional :weight + whitespace is allowed (otherwise the line stays literal).
// Code blocks are already extracted at this point (1a–1c) →
// markers stay literal in code. Unpaired/unclosed markers
// stay visible (typos stand out).
const COLUMN_EVENT_RE = /@startcolumn(?::([0-9]+(?:\.[0-9]+)?))?|@nextcolumn(?::([0-9]+(?:\.[0-9]+)?))?|@endcolumn/gu;

// Head after a column marker (index right after the matched marker +
// optional :weight): only whitespace allowed, weight (if present)
// must be > 0 → weight or null (marker stays literal).
function _columnHeadWeight(text, markerEnd, weightRaw) {
  const nl = text.indexOf('\n', markerEnd);
  const head = nl === -1 ? '' : text.slice(markerEnd, nl);
  if (!/^[ \t]*\r?$/.test(head)) return null;
  const weight = weightRaw === undefined ? 1 : parseFloat(weightRaw);
  return Number.isFinite(weight) && weight > 0 ? weight : null;
}

// Next valid @startcolumn (line start, valid head line) from pos
// → { start, end (index after the head line), weight } or null.
function _nextColumnOpen(text, pos) {
  const re = /@startcolumn(?::([0-9]+(?:\.[0-9]+)?))?/gu;
  re.lastIndex = pos;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > 0 && text[m.index - 1] !== '\n') continue; // line start only
    const weight = _columnHeadWeight(text, m.index + m[0].length, m[1]);
    if (weight === null) continue;
    const nl = text.indexOf('\n', m.index + m[0].length);
    return { start: m.index, end: nl === -1 ? text.length : nl + 1, weight };
  }
  return null;
}

// Scan line from `from` (index AFTER the @startcolumn head line) with depth
// counting (1 = outer row open): valid @startcolumn (line start)
// opens a nested row (depth+1), @endcolumn (line start)
// closes (depth−1; at 0 = end of the outer row). @nextcolumn counts
// ONLY at depth 1 (split of the outer row) — deeper @nextcolumn belong
// to nested rows. → { close, closeEnd, splits } or null
// (unclosed).
function _scanColumnBlock(text, from) {
  COLUMN_EVENT_RE.lastIndex = from;
  let depth = 1;
  const splits = []; // @nextcolumn at depth 1: { start, weight, headEnd }
  let m;
  while ((m = COLUMN_EVENT_RE.exec(text)) !== null) {
    if (m.index > 0 && text[m.index - 1] !== '\n') continue; // line start only
    const isNext = m[0].startsWith('@nextcolumn');
    const weight = _columnHeadWeight(text, m.index + m[0].length, isNext ? m[2] : m[1]);
    if (isNext) {
      if (weight !== null && depth === 1) {
        const nl = text.indexOf('\n', m.index + m[0].length);
        splits.push({ start: m.index, weight, headEnd: nl === -1 ? text.length : nl + 1 });
      }
      continue;
    }
    if (m[0].startsWith('@startcolumn')) {
      if (weight !== null) depth += 1;
      continue;
    }
    // @endcolumn — like @endbox: without head check (parity); a
    // MISSPELLED marker does not match the regex and keeps the
    // row open → stays visibly literal (typo stands out).
    depth -= 1;
    if (depth === 0) return { close: m.index, closeEnd: m.index + '@endcolumn'.length, splits };
  }
  return null;
}

function _convertColumnBlocks(text, lines) {
  const open = _nextColumnOpen(text, 0);
  if (open === null) return [text, lines];
  const scan = _scanColumnBlock(text, open.end);
  if (scan === null) {
    // unclosed row → stays literal, continue after the head line
    const p = _nlPrefix(text);
    const res = _convertColumnBlocks(text.slice(open.end), _sliceLines(text, lines, open.end));
    return [text.slice(0, open.end) + res[0], lines.slice(0, p[open.end]).concat(res[1])];
  }
  const weights = [open.weight];
  // Cell boundaries pairwise: [open, @nextcolumn start), [@nextcolumn end,
  // @nextcolumn start), … — the @nextcolumn lines belong to NO cell
  // (marker text is discarded, only the weight counts).
  const bounds = [open.end];
  for (const s of scan.splits) { bounds.push(s.start, s.headEnd); weights.push(s.weight); }
  bounds.push(scan.close);
  const p = _nlPrefix(text);
  const line0 = lines[p[open.start]];
  const gridOpen = '\n\n<div class="aicampus-cols" style="grid-template-columns:' +
    weights.map((w) => w + 'fr').join(' ') + '">';
  const cellOpen = '\n<div class="aicampus-col">\n\n';
  const cellClose = '\n\n</div>';
  const gridClose = '\n</div>\n\n';
  let html = gridOpen;
  const segs = [{ t: gridOpen, f: () => line0 }];
  for (let i = 0; i < weights.length; i++) {
    const cell = _convertColumnBlocks(
      text.slice(bounds[i * 2], bounds[i * 2 + 1]),
      _sliceLines(text, lines, bounds[i * 2], bounds[i * 2 + 1])
    );
    const cellTrimmed = cell[0].trim();
    const lead = _leadTrimLines(cell[0]);
    html += cellOpen + cellTrimmed + cellClose;
    segs.push(
      { t: cellOpen, f: () => line0 },
      { t: cellTrimmed, f: (k) => cell[1][k + lead] },
      { t: cellClose, f: () => line0 },
    );
  }
  html += gridClose;
  segs.push({ t: gridClose, f: () => line0 });
  const tailRes = _convertColumnBlocks(text.slice(scan.closeEnd), _sliceLines(text, lines, scan.closeEnd));
  segs.push({ t: tailRes[0], f: (k) => tailRes[1][k] });
  return [
    text.slice(0, open.start) + html + tailRes[0],
    lines.slice(0, p[open.start]).concat(_segLineAssign(line0, segs)),
  ];
}

// ─── Highlight box: @boxcolor:<color> ───────────────────────────────────
// @startbox:highlight is the headless variant of the hint boxes (no
// icon/heading header, styling in slides.css). As the FIRST line of the
// box content @boxcolor:<color> may override the box color
// (#rgb/#rrggbb, rgb()/rgba(), classic CSS color names). The renderer
// emits a normalized rgba() line as inline style (survives
// DOMPurify, see applet styling); invalid values → CSS default
// (primary color with HIGHLIGHT_BOX_ALPHA).
const HIGHLIGHT_BOX_ALPHA = 0.3;
const BOX_COLOR_NAMES = {
  white: [255, 255, 255], black: [0, 0, 0], red: [220, 38, 38], green: [22, 163, 74],
  blue: [37, 99, 235], yellow: [234, 179, 8], orange: [249, 115, 22], purple: [147, 51, 234],
  pink: [236, 72, 153], brown: [146, 64, 14], gray: [107, 114, 128], grey: [107, 114, 128],
  cyan: [6, 182, 212], magenta: [233, 30, 99], lime: [132, 204, 22], teal: [13, 148, 136],
  navy: [30, 58, 138], maroon: [127, 29, 29], olive: [113, 99, 41],
};

function _boxColorToRgba(value) {
  // → normalized "rgba(r, g, b, a)" line or null (→ CSS default).
  // Only valid values are accepted → no way to smuggle arbitrary
  // CSS text into the inline style.
  value = String(value).trim().replace(/^["']+|["']+$/g, '');
  if (!value) return null;

  let m = /^#([\da-f]{3}|[\da-f]{6})$/i.exec(value);
  if (m) {
    let h = value.slice(1);
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    return 'rgba(' + parseInt(h.slice(0, 2), 16) + ', ' + parseInt(h.slice(2, 4), 16) +
      ', ' + parseInt(h.slice(4, 6), 16) + ', ' + HIGHLIGHT_BOX_ALPHA + ')';
  }

  m = /^rgba?\(\s*(0|[1-9]\d{0,2})\s*,\s*(0|[1-9]\d{0,2})\s*,\s*(0|[1-9]\d{0,2})\s*(?:,\s*([0-9]*\.?[0-9]+))?\s*\)$/i.exec(value);
  if (m) {
    let alpha = HIGHLIGHT_BOX_ALPHA;
    if (m[4] !== undefined) {
      alpha = parseFloat(m[4]);
      if (alpha < 0 || alpha > 1) return null;
    }
    return 'rgba(' + m[1] + ', ' + m[2] + ', ' + m[3] + ', ' + alpha + ')';
  }

  const rgb = BOX_COLOR_NAMES[value.toLowerCase()];
  if (rgb) return 'rgba(' + rgb[0] + ', ' + rgb[1] + ', ' + rgb[2] + ', ' + HIGHLIGHT_BOX_ALPHA + ')';
  return null;
}

// ─── Applet/website detection ──────────────────────────────────────────
// An "applet" is an .html medium (own /media applets) OR an
// external website (http(s) URL without image extension) — both are rendered
// as iframe. The sandbox differs:
// - own applets: allow-scripts WITHOUT allow-same-origin — they run
//   under their own (app) origin; with same-origin compromised
//   applets could access the parent DOM via window.parent;
// - external websites: + allow-same-origin — without storage/subresource
//   access hardly any real site works; they have a foreign origin
//   and thus cannot reach the parent DOM.
const APPLET_IMAGE_EXT = /\.(?:png|jpe?g|gif|webp|svg|bmp|avif|ico)(?:[?#].*)?$/i;
function isAppletSrc(src) {
  // pass through ?v= suffix (live-update cache buster, see _mediaBustPass)
  const path = src.split(/[?#]/)[0];
  return /\.html?$/i.test(path) ||
    (/^https?:\/\//i.test(src) && !APPLET_IMAGE_EXT.test(path));
}
// Internal mp4 video (own /media URL) → native <video> element with
// controls (play/seek). External http(s) videos use the applet logic
// (iframe, see isAppletSrc — mp4 is not an image extension).
function isVideoSrc(src) {
  const path = src.split(/[?#]/)[0];
  return !/^https?:\/\//i.test(src) && /\.(mp4|webm)$/i.test(path);
}
// <video> playback attributes from the attribute tokens (see 1e). Defaults:
// controls=true, autoplay/loop/muted=false; explicit {controls=false}
// without explicit {autoplay=…} ⇒ autoplay=true (otherwise the video
// cannot be started).
function videoAttrs(f) {
  let s = f.controls !== false ? ' controls' : '';
  if (f.autoplay !== null ? f.autoplay : f.controls === false) s += ' autoplay';
  if (f.loop === true) s += ' loop';
  if (f.muted === true) s += ' muted';
  return s;
}
// Live-update cache bust: applet media changed in this page via live event
// (origin_media) have a timestamp in window.aicampusMediaBusts. On render
// the file name is replaced by <name>?v=<ts>.
// Necessary because the browser memory cache for images keys per URL and reuses
// the already loaded file on in-place re-render without a request
// (even no-cache/no-store headers do not change that) → silent stale content.
// The raw markdown source remains untouched (only the rendered HTML is
// busted) → no ?v= leaks in saved content.
function _mediaBustPass(html) {
  const busts = window.aicampusMediaBusts || {};
  for (const [fname, ts] of Object.entries(busts)) {
    if (!html.includes(fname)) continue;
    html = html.split(fname + "?v=").join(fname); // old bust → idempotent
    html = html.split(fname).join(fname + "?v=" + ts);
  }
  return html;
}
// AI chat (option noExternal): nothing may load from other servers — a URL could
// carry data out without a click. Media become links; the parser document is
// inert, so nothing loads here either.
const _CSS_EXTERNAL = /https?:|\/\/|\\|@import/i;
const _MERMAID_EXTERNAL = /https?:|\/\/|\\[xu/]|<(?!br\s*\/?>|[-|.=<]|\w+>>)|url\s*\(|themeCSS/i;
function _stripExternal(html) {
  const doc = new DOMParser().parseFromString(`<body>${html}`, 'text/html');
  const external = (v) => {
    try {
      const u = new URL(v, location.href);
      return !['data:', 'blob:'].includes(u.protocol) && u.origin !== location.origin;
    } catch { return true; }
  };
  doc.querySelectorAll('style').forEach((s) => { if (_CSS_EXTERNAL.test(s.textContent)) s.remove(); });
  doc.body.querySelectorAll('*').forEach((el) => {
    if (_CSS_EXTERNAL.test(el.getAttribute('style') || '')) el.removeAttribute('style');
    el.removeAttribute('srcset');
    el.removeAttribute('srcdoc');
    const isLink = el.localName === 'a';
    for (const { name, value } of [...el.attributes]) {
      if (/url\s*\(/i.test(value) && _CSS_EXTERNAL.test(value)) el.removeAttribute(name); // fill, filter, …
      if (!(/^(src|poster|background|data)$/.test(name) || (/^(xlink:)?href$/.test(name) && !isLink))) continue;
      if (!external(value)) continue;
      el.removeAttribute(name);
      if (name === 'src' && /^https?:/i.test(value.trim())) {
        const a = doc.createElement('a');
        a.href = value; a.target = '_blank'; a.rel = 'noopener noreferrer';
        a.textContent = el.getAttribute('alt') || value;
        el.replaceWith(a);
      }
    }
  });
  return doc.body.innerHTML;
}
// Camera/microphone for applets (host page). Chrome blocks getUserMedia in the
// sandboxed applet iframe ("Invalid security origin") → the injected
// static/js/applet-media-frame.js replaces getUserMedia and asks here.
// Granted only for internal applets with <meta name="aicampus-permissions"
// content="camera microphone">; the page opens the device itself and
// sends video frames (ImageBitmap, with ack) or audio samples into the iframe.
function appletDeclaredPermissions(html) {
  // evaluate all matching tags (the injected platform script might mention the
  // tag name, e.g. in comments)
  const words = [];
  for (const tag of String(html || '').match(/<meta\b[^>]*\baicampus-permissions\b[^>]*>/gi) || []) {
    const m = tag.match(/content\s*=\s*["']([^"']*)["']/i);
    if (m) words.push(...m[1].toLowerCase().split(/[\s,]+/));
  }
  return ['camera', 'microphone'].filter((p) => words.includes(p));
}

async function _appletMediaPerms(f) {
  if (f.hasAttribute('srcdoc')) return appletDeclaredPermissions(f.srcdoc);   // Studio preview
  const url = new URL(f.src, location.href);
  if (url.origin !== location.origin || !/^\/(?:gallery\/)?media\//.test(url.pathname)) return [];
  const res = await fetch(url.pathname, { credentials: 'same-origin', cache: 'no-store' });
  return res.ok ? appletDeclaredPermissions(await res.text()) : [];
}

function _appletMediaStop(f, id, kind) {
  const s = f.__media && f.__media[id];
  if (!s) return;
  if (!kind || kind === 'video') {
    s.stream.getVideoTracks().forEach((t) => t.stop());
    if (s.video) s.video.srcObject = null;
    s.video = null;
  }
  if (!kind || kind === 'audio') {
    s.stream.getAudioTracks().forEach((t) => t.stop());
    if (s.ac) s.ac.close().catch(() => {});
    s.ac = null;
  }
  if (!s.video && !s.ac) delete f.__media[id];
}

window.addEventListener('message', async (event) => {
  const d = event.data;
  if (!d || typeof d.source !== 'string' || !d.source.startsWith('aicampus-media-')) return;
  const f = [...document.querySelectorAll('iframe')].find((x) => x.contentWindow === event.source);
  if (!f) return;
  const win = event.source;
  const post = (m, transfer) => { try { win.postMessage(m, '*', transfer || []); } catch (e) { /* gone */ } };
  const id = d.id;
  const media = f.__media || (f.__media = {});
  if (d.source === 'aicampus-media-ack') { if (media[id]) media[id].pending--; return; }
  if (d.source === 'aicampus-media-stop') { _appletMediaStop(f, id, d.kind); return; }
  if (d.source !== 'aicampus-media-start' || media[id]) return;
  const fail = (name, message) => {
    console.warn('[Applet-Media] Zugriff verweigert:', name, message);
    post({ source: 'aicampus-media-error', id, name, message });
  };
  let stream;
  try {
    const perms = await _appletMediaPerms(f);
    if ((d.video && !perms.includes('camera')) || (d.audio && !perms.includes('microphone'))) {
      return fail('NotAllowedError', 'Applet hat Kamera/Mikrofon nicht per <meta name="aicampus-permissions" content="camera microphone"> deklariert.');
    }
    stream = await navigator.mediaDevices.getUserMedia({ video: d.video || false, audio: d.audio || false });
  } catch (e) {
    return fail(e.name || 'NotAllowedError', e.message || String(e));
  }
  const s = media[id] = { stream, pending: 0, video: null, ac: null };
  const alive = () => f.isConnected && f.contentWindow === win && media[id] === s;
  const ready = { source: 'aicampus-media-ready', id };
  stream.getTracks().forEach((t) => t.addEventListener('ended', () => {
    if (media[id] === s) { post({ source: 'aicampus-media-ended', id }); _appletMediaStop(f, id); }
  }));
  if (stream.getVideoTracks().length) {
    const v = s.video = document.createElement('video');
    v.muted = true;
    v.playsInline = true;
    v.srcObject = new MediaStream(stream.getVideoTracks());
    await v.play().catch(() => {});
    const next = () => (v.requestVideoFrameCallback ? v.requestVideoFrameCallback(tick) : setTimeout(tick, 33));
    const tick = async () => {
      if (s.video !== v) return;
      if (!alive()) { _appletMediaStop(f, id); return; }
      if (s.pending < 2 && v.readyState >= 2 && v.videoWidth) {
        s.pending++;
        try {
          const bitmap = await createImageBitmap(v);
          post({ source: 'aicampus-media-frame', id, bitmap }, [bitmap]);
        } catch (e) { s.pending--; }
      }
      next();
    };
    next();
    ready.video = true;
  }
  if (stream.getAudioTracks().length) {
    const ac = s.ac = new AudioContext();
    const src = ac.createMediaStreamSource(new MediaStream(stream.getAudioTracks()));
    const node = ac.createScriptProcessor(1024, 1, 1);
    node.onaudioprocess = (e) => {
      if (!alive()) { _appletMediaStop(f, id); return; }
      const data = new Float32Array(e.inputBuffer.getChannelData(0));
      post({ source: 'aicampus-media-audio', id, data }, [data.buffer]);
    };
    src.connect(node);
    node.connect(ac.destination); // output stays silent (only so that the node runs)
    ac.resume().catch(() => {});
    ready.rate = ac.sampleRate;
  }
  post(ready);
});

function appletSandboxAttr(src) {
  if (!/^https?:\/\//i.test(src)) return "allow-scripts";
  // YouTube player: the "To YouTube" link needs allow-popups. Fullscreen is
  // disabled via embed param fs=0 (button hidden), because fullscreen from
  // the cross-origin frame is blocked in Chrome despite permissions-policy delegation
  // → allow-fullscreen no longer needed.
  if (/youtube(?:-nocookie)?\.com/i.test(src)) {
    return "allow-scripts allow-same-origin allow-popups";
  }
  return "allow-scripts allow-same-origin";
}

// YouTube URL (watch?v=…, youtu.be/…, shorts/…, embed/…; youtube.com and
// youtube-nocookie.com) → embed URL of the player. This way YouTube
// links are embedded like any other medium (iframe player instead of the
// whole watch page). Non-YouTube URLs → null.
function youtubeEmbedSrc(src) {
  let m;
  if ((m = /^https?:\/\/(?:www\.|m\.)?youtube(?:-nocookie)?\.com\/(?:watch\?(?:[^#]*&)?v=|embed\/|shorts\/)([A-Za-z0-9_-]+)(?:[?&#]|$)/i.exec(src)) ||
      (m = /^https?:\/\/(?:www\.)?youtu\.be\/([A-Za-z0-9_-]+)(?:[?&#]|$)/i.exec(src))) {
    // fs=0: hide the fullscreen button in the player — fullscreen from the
    // cross-origin frame is unusable anyway (see appletSandboxAttr).
    return `https://www.youtube.com/embed/${m[1]}?fs=0`;
  }
  return null;
}

// ─── Applet auto-sizing ───────────────────────────────────────────────
// Own applets (.html media) report their content height via postMessage — the
// boilerplate is injected server-side into every applet delivery (see
// serve_media in main.py). The iframe adapts (150–600 px);
// beyond that the applet scrolls internally within the iframe.
// Desired height (wishH): applets with <meta name="aicampus-height" content="450">
// fill the iframe flexibly — the height is then NOT measured but
// set to min(wish, {.height}/default max) (no feedback loop). Old
// vh/innerHeight applets are detected by the injected script by growing along
// and it reports the current height as a (frozen) desired height.
// External websites send no such message → default height stays.
const APPLET_MIN_H = 150;
const APPLET_MAX_H = 600;
window.addEventListener('message', (event) => {
  const d = event.data;
  if (!d || d.source !== 'aicampus-applet' || typeof d.height !== 'number' || !isFinite(d.height)) return;
  document.querySelectorAll('iframe.aicampus-applet').forEach((f) => {
    if (f.contentWindow === event.source) {
      if (f.__appletExpanded) return; // maximized: height applies again only afterwards
      if (f.classList.contains('aicampus-teaser')) return; // course teaser: fixed 16:9 (main.css)
      // Freeze the webfont phase: the applet only reports HEIGHTS once its
      // own webfonts are loaded AND the height has been stable for 500 ms
      // (server-side injected script) — earlier fallback/reflow heights
      // never arrive. Here only 1 s of confirmation remains: the same height
      // 4× in a row (250 ms heartbeat); every new value resets,
      // so a late convergence passes through invisibly. Cap: 6 s after
      // the first message (height-animating applets do not freeze);
      // afterwards changes go through immediately (interactivity). On the
      // VISIBLE slide this blocks the refits until SETTLED — every
      // height change would otherwise be a visible body-scale step.
      // Background slides and script are unaffected (auto-scale runs
      // invisibly there anyway).
      const wish = typeof d.wishH === 'number' && d.wishH > 0 ? d.wishH : 0;
      if (wish) f.__appletSettled = true; // static → no webfont phase needed
      if (d.fontsReady && !f.__appletSettled) {
        const st = f.__appletStab || (f.__appletStab = { lastH: null, count: 0, t0: Date.now() });
        if (d.height === st.lastH) st.count++; else { st.lastH = d.height; st.count = 1; }
        if (st.count >= 4 || Date.now() - st.t0 > 6000) f.__appletSettled = true;
      }
      if (!f.__appletSettled && f.closest("section.present")) return;
      const prevAppletH = f.style.height;
      const inSlides = !!(f.closest(".reveal") || f.closest(".slides-canvas"));
      // In slides the height is LOCKED after the first setting (from SETTLED, i.e.
      // after the webfont phase): interactive content in the applet
      // (e.g. a parameter switch) changes the content height, but the
      // iframe must not rescale — every height change would trigger
      // a renewed auto-scale (refit) of the whole slide.
      // The applet scrolls internally instead (see injected script).
      // New iframe (remount, different URL) → new instance → new height.
      if (inSlides && f.__appletHLocked) return;
      // Zoomed applets ({.zoom=X}): clamp zoom-corrected so that the
      // VISIBLE height (reported height × zoom) stays in the same range.
      const zoom = parseFloat(f.getAttribute('data-zoom')) || 1;
      // Explicit max height ({.height=X} → data-max-h, visible px):
      // beyond that the applet scrolls internally within the iframe. It then also
      // replaces the general max clamp (the author wants it taller).
      const maxH = parseFloat(f.getAttribute('data-max-h')) || 0;
      // The applet reports its natural CONTENT height (viewport-independent,
      // see injected script in main.py). In slides this is the stable
      // target size (box echo would cause a feedback loop). Outside
      // (media preview, script, tasks) the box has its context default
      // (420 px) and height:100% applets fill it anyway — there NEVER
      // squash down to the (smaller) content height, only GROW if
      // the content is taller. (Zoomed script applets: old rule.)
      // Flexible applet in slides WITHOUT {.height}: no px height, but
      // fill the remaining body/column height — the figure carries the
      // class .aicampus-applet-fill and slides.css stretches it via
      // flex:1 (:has()-gated). No refit: the fill change does not touch
      // the (neutralized) fit measurement.
      // Flex basis = reported content height (with the body scale): the auto-fit
      // thus reserves at least its natural height for the applet (instead of only the
      // 150 px minimum height), free space is added on top via flex-grow.
      // Basis changed → refit (the fit measures the basis too).
      const fig = f.closest("figure");
      if (inSlides && (d.fillsBox || wish) && !maxH && fig) {
        f.__appletHApplied = true; // print: doPrint waits for this
        fig.classList.add("aicampus-applet-fill");
        f.style.height = "";
        const zwrap = f.parentElement && f.parentElement.classList.contains("aicampus-applet-zoom")
          ? f.parentElement : null;
        if (zwrap) zwrap.style.height = "";
        const item = zwrap || f;
        const prevBasis = item.style.flexBasis;
        const bh = Math.round(Math.min(Math.max(wish || d.height + 8, APPLET_MIN_H / zoom), APPLET_MAX_H / zoom) * (zwrap ? zoom : 1));
        item.style.flexBasis = `calc(${bh}px * var(--slides-body-scale, 1))`;
        if (f.__appletSettled) f.__appletHLocked = true;
        if (prevBasis !== item.style.flexBasis && window.aicampusRefitSlideOf) window.aicampusRefitSlideOf(f);
        return;
      }
      let srcH = wish || d.height;
      if (!wish && !inSlides && !f.getAttribute('data-zoom')) srcH = Math.max(d.height, f.clientHeight || 0);
      // Flexible (height:100%) applet IN SLIDES with explicit {.height}:
      // FILL the box up to the given (max) HEIGHT — {.height} stays
      // a max height (content-driven applets scroll internally beyond it),
      // but flexible applets should fully use the provided height
      // instead of sitting at their content minimum. "Flexible"
      // is reported by the applet itself (fillsBox: scrollHeight > contentH, see
      // injected script in main.py) — a box-width comparison
      // heuristic would, after the first refit,
      // wrongly feed content-driven applets.
      if (!wish && inSlides && maxH > 0 && d.fillsBox) srcH = maxH;
      let h = Math.round(
        Math.min(Math.max(srcH + (inSlides && !wish ? 8 : 0), APPLET_MIN_H / zoom), (maxH > 0 ? maxH : APPLET_MAX_H) / zoom)
      );
      // In slides scale along with the auto-fit (--slides-body-scale,
      // set inline per slide on the <section>, see fitPxExpr): absolute px
      // would stick out of the slide at every body scale and the fit could
      // no longer calibrate them. Outside, script fallback 1 → px
      // unchanged (stays fixed px here anyway).
      f.style.height = inSlides
        ? `calc(${h}px * var(--slides-body-scale, 1))`
        : `${h}px`;
      f.__appletHApplied = true; // print: doPrint waits for this
      // Zoomed applets sit in an .aicampus-applet-zoom wrapper whose
      // height must follow the visible (scaled) height (transform does
      // not change the iframe layout box). Also variable-based: if an
      // absolute px height were set here, the wrapper would stay at the old size
      // on every body-scale change (refit).
      const wrap = f.parentElement && f.parentElement.classList.contains('aicampus-applet-zoom')
        ? f.parentElement
        : null;
      if (wrap) wrap.style.height = `calc(${Math.round(h * zoom)}px * var(--slides-body-scale, 1))`;
      if (inSlides && f.__appletSettled) f.__appletHLocked = true;
      // Auto-fit (slides.js, only on slide pages): the applet height changes
      // the slide content height → fit the slide again. Only if the
      // iframe height actually changed — an identical message
      // would otherwise cause refit → (minimal) relayout → message → … → flicker.
      if (prevAppletH !== f.style.height && window.aicampusRefitSlideOf) window.aicampusRefitSlideOf(f);
    }
  });
});

// ─── Maximize applet ────────────────────────────────────────────────
// Applets ask via AICampus.setExpanded(true|false) (injected API, see
// main.py) to fill the whole browser window. For this the iframe is
// NOT re-parented (that would reload it), but lifted into the top layer
// via popover: there neither Reveal transforms nor clipping of the
// ancestors apply. A placeholder keeps its place free in the layout so that nothing
// shifts. Inline styles (zoom transform, heights) are saved and
// restored afterwards.
const APPLET_EXPANDED_STYLE = [
  'position:fixed', 'inset:0', 'width:100vw', 'height:100dvh', 'max-width:none',
  'max-height:none', 'min-width:0', 'min-height:0', 'margin:0', 'padding:0',
  'border:0', 'transform:none', 'background:#fff',
].map((d) => d + ' !important').join(';');

function setAppletExpanded(f, on) {
  on = !!on && typeof f.showPopover === 'function';
  if (!!f.__appletExpanded !== on) {
    if (on) {
      const ph = document.createElement('span');
      ph.className = 'aicampus-applet-placeholder';
      ph.style.cssText = `display:inline-block;vertical-align:top;flex:none;width:${f.offsetWidth}px;height:${f.offsetHeight}px`;
      f.before(ph);
      f.__appletPlaceholder = ph;
      f.__appletSavedStyle = f.getAttribute('style');
      f.setAttribute('style', APPLET_EXPANDED_STYLE);
      f.setAttribute('popover', 'manual');
      f.showPopover();
    } else {
      try { f.hidePopover(); } catch (e) { /* already closed */ }
      f.removeAttribute('popover');
      if (f.__appletSavedStyle != null) f.setAttribute('style', f.__appletSavedStyle);
      else f.removeAttribute('style');
      if (f.__appletPlaceholder) f.__appletPlaceholder.remove();
      f.__appletPlaceholder = null;
    }
    f.__appletExpanded = on;
  }
  try { f.contentWindow.postMessage({ source: 'aicampus-expanded', expanded: on }, '*'); } catch (e) { /* gone */ }
}

window.addEventListener('message', (event) => {
  const d = event.data;
  if (!d || d.source !== 'aicampus-expand') return;
  document.querySelectorAll('iframe.aicampus-applet').forEach((f) => {
    if (f.contentWindow === event.source) setAppletExpanded(f, d.expand);
  });
});

// Esc with focus OUTSIDE the applet (inside the applet the API catches it).
// Capture phase: before Reveal (Esc = overview).
window.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const f = [...document.querySelectorAll('iframe.aicampus-applet')].find((x) => x.__appletExpanded);
  if (!f) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  setAppletExpanded(f, false);
}, true);

// Explicit media/code heights ({.height=X}, px): in slide context scale along with the
// auto-fit (--slides-body-scale, set inline by slides.js
// per slide on the <section>) — otherwise a fixed px height would stick out of the slide at every
// body scale. In the script (and everywhere without the variable)
// the fallback 1 applies → px value unchanged.
function fitPxExpr(px) {
  return `calc(${px}px * var(--slides-body-scale, 1))`;
}

// ─── Fenced code block head ──────────────────────────────────────────
// Opening line of a ```-block: optional language (bare word at
// first position) + optional tokens in any order —
// separated by whitespace OR directly adjacent:
//   {#lines:1,3-5}   line numbers + highlight steps (slides)
//   {#aaid:label}    auto-animate ID (slides)
//   {#code:label}    code label (numbered "Code N", codes table in the
//                    table of contents, reference into the script)
//   [caption]        code caption (ONLY in combination with {#code:label};
//                    without label the line stays code text, so that e.g.
//                    ```python [1,2,3] remains a code array)
//   {.zoom=X}        font size ×X (fixed: code that is too wide scrolls in x)
//   {.zoom=auto}     default: ×1, code that is too wide is automatically
//                    shrunk until it fits the width
//   {.height=Y}      max height Y px (suffix ∅ or "px", like applets)
//   {.height=auto}   full height (default; slides: the auto-fit
//                    shrinks the slide)
// (Zoom/height: leading dot optional, like applets; effective in
// slides AND script — inline styles on the <pre>, no context CSS needed.)
// Unknown token or duplicate → null (fallback: 1st line = code text,
// typos stand out visibly — like the applet attribute parser).
function parseFenceHead(head) {
  const out = { language: '', lines: null, aaid: null, zoom: null, height: null, codeLabel: null, caption: null };
  let matchedAny = false;
  let i = 0;
  const n = head.length;
  const isWS = (ch) => ch === ' ' || ch === '\t';
  while (i < n) {
    if (isWS(head[i])) { i += 1; continue; }
    // Token = {…} (up to the next }), […] (up to the next ]) or
    // bare word (up to the next whitespace/{/[) → seamless tokens are
    // thus automatically possible.
    let tok, isBare = false;
    if (head[i] === '{') {
      const end = head.indexOf('}', i);
      if (end === -1) return null;
      tok = head.slice(i, end + 1);
      i = end + 1;
    } else if (head[i] === '[') {
      const end = head.indexOf(']', i);
      if (end === -1) return null;
      tok = head.slice(i, end + 1);
      i = end + 1;
    } else {
      let j = i;
      while (j < n && !isWS(head[j]) && head[j] !== '{' && head[j] !== '[') j += 1;
      tok = head.slice(i, j);
      i = j;
      isBare = true;
    }
    let m;
    if (isBare) {
      // Language: bare word only at first position (before any token)
      if (matchedAny) return null;
      if (!/^[a-zA-Z][a-zA-Z0-9+-]*$/.test(tok)) return null;
      out.language = tok;
      matchedAny = true;
      continue;
    }
    if ((m = tok.match(/^\{#lines:([\d,| -]+)\}$/u))) {
      if (out.lines !== null) return null; // duplicate
      out.lines = m[1];
      matchedAny = true;
    } else if ((m = tok.match(/^\{#aaid:([\p{L}0-9_-]+)\}$/u))) {
      if (out.aaid !== null) return null; // duplicate
      out.aaid = m[1];
      matchedAny = true;
    } else if ((m = tok.match(/^\{#code:([\p{L}0-9_-]+)\}$/u))) {
      if (out.codeLabel !== null) return null; // duplicate
      out.codeLabel = m[1];
      matchedAny = true;
    } else if (tok[0] === '[') {
      // Caption only after {#code:label} (and only once); empty → invalid.
      if (out.codeLabel === null) return null;
      if (out.caption !== null) return null; // duplicate
      const cap = tok.slice(1, -1).trim();
      if (!cap) return null;
      out.caption = cap;
      matchedAny = true;
    } else if ((m = tok.match(/^\{\.?zoom=([\d.]+|auto)\}$/))) {
      if (out.zoom !== null) return null; // duplicate
      out.zoom = m[1] === 'auto' ? 'auto' : parseFloat(m[1]);
      matchedAny = true;
    } else if ((m = tok.match(/^\{\.?height=auto\}$/))) {
      if (out.height !== null) return null; // duplicate
      out.height = 'auto';
      matchedAny = true;
    } else if ((m = tok.match(/^\{\.?height=([\d.]+)([a-z]*)\}$/))) {
      if (m[2] !== '' && m[2] !== 'px') return null; // suffix: ∅ or "px"
      if (out.height !== null) return null; // duplicate
      out.height = parseFloat(m[1]); // px
      matchedAny = true;
    } else {
      return null; // unknown token → fallback
    }
  }
  return matchedAny ? out : null;
}

// Bibliography entry: "[N] Authors (Year). <em>Title</em>. Venue, detail. DOI link" —
// shared basis for the bibliography at the document end (6b) and the
// @bibentry: entries of the auto sources slide (slide decks). The number [N] is
// deliberately NOT a link: the sources tab in the course navigation is not
// reachable for students; DOI/URL stay clickable.
function _bibEntryHtml(r) {
  let entry = '';
  const authors = (r.authors || []).join(' & ');
  if (authors) entry += escapeHtml(authors);
  if (r.year) entry += ' (' + escapeHtml(r.year) + ')';
  if (entry) entry += '.';
  if (r.title) entry += ' <em>' + escapeHtml(r.title) + '</em>.';
  const tail = [r.venue, r.detail].filter(Boolean).join(', ');
  if (tail) entry += ' ' + escapeHtml(tail) + '.';
  // always show DOI and/or link as clickable, if present
  const links = [];
  if (r.doi) links.push(
    `<a href="https://doi.org/${escapeHtml(r.doi)}" target="_blank" rel="noopener" class="text-blue-600 hover:underline">DOI</a>`);
  if (r.url) links.push(
    `<a href="${escapeHtml(r.url)}" target="_blank" rel="noopener" class="text-blue-600 hover:underline">Link</a>`);
  if (links.length) entry += ' ' + links.join(' ');
  return `<span class="aicampus-bibnum text-gray-400 font-mono">[${r.num}]</span> ` + entry;
}

// Tables: contentless header row (all <th> empty) → remove <thead>.
// GFM tables ALWAYS have a first row as <thead> (gray
// highlighted); if it has no content, it would be an empty gray bar
// above the table → then it is not rendered.
function _stripEmptyTableHead(html) {
  return html.replace(/<table[^>]*>([\s\S]*?)<\/table>/g, (m, inner) => {
    const tm = inner.match(/<thead>\s*<tr[^>]*>([\s\S]*?)<\/tr>\s*<\/thead>/);
    if (!tm) return m;
    const cells = tm[1].match(/<th[^>]*>[\s\S]*?<\/th>/g) || [];
    const allEmpty = cells.every((c) =>
      c.replace(/<[^>]+>/g, '').replace(/&nbsp;/gi, '').trim() === '');
    return allEmpty ? m.replace(tm[0], '') : m;
  });
}

async function renderMarkdown(text, targetElement, options = {}) {
  if (!text || typeof text !== 'string') {
    targetElement.innerHTML = '';
    return;
  }

  const { preview = false, sectionId = null, slideMode = false, slidePos = null, sourceLines = false, breaks = false, noExternal = false } = options;

  // Global label map for cross-references (cached; null on non-course pages).
  // Keys are kind-prefixed ("eq:test" ≠ "box:test"), see script-refmap.
  // Load both refmaps in parallel (instead of sequentially → one round trip less).
  // options.refMap: own map instead of the page's course (AI chat: tasks of several courses).
  const [refMap, slidesRefMap] = options.refMap
    ? [options.refMap, null]
    : await Promise.all([getCourseRefMap(), getCourseSlidesRefMap()]);
  const globalLabels = (refMap && refMap.labels) || {};
  const chapterRef = _chapterRef(refMap, sectionId);
  // Slide refmap: slide-specific labels → S numbers (consecutive across all
  // decks) + link targets (deckId/h/v). Always fetch (cached) — script/task
  // pages may also reference slide objects via @fig:/@eq:/@code:.
  //
  const slidesLabels = (slidesRefMap && slidesRefMap.labels) || {};
  const slidesMaxSFig = (slidesRefMap && slidesRefMap.maxSFig) || 0;
  const slidesMaxSEq = (slidesRefMap && slidesRefMap.maxSEq) || 0;
  const slidesMaxSCode = (slidesRefMap && slidesRefMap.maxSCode) || 0;
  const slidesMaxSBox = (slidesRefMap && slidesRefMap.maxSBox) || 0;
  const slidesMaxSTab = (slidesRefMap && slidesRefMap.maxSTab) || 0;

  // For the bibliography (only cited entries) — caption
  // citations (renderCaptionRef) fill it too, so that citations in figure
  // captions appear in the bibliography.
  const citedRefs = [];
  // In-deck anchors to the auto sources slide (parseSlides appends it): deck-
  // scoped (ref-{deckId}-…) so that several decks on one page (slide
  // overview with tiles) do not get duplicate IDs; script: ref-{key}
  // (chapter page, unique there).
  const refAnchorId = (key) =>
    slideMode && slidePos && slidePos.deckId != null ? `ref-${slidePos.deckId}-${key}` : `ref-${key}`;
  // Caption context for renderCaptionRef (figure captions + TOC): same
  // link target rule as the running-text citations (step 6b).
  const captionCtx = {
    refMap,
    citedRefs,
    hrefFor: (label) =>
      options.bibliography || slideMode
        ? `#${refAnchorId(label)}`
        : `/courses/${(refMap && refMap.courseId) || ''}/references#ref-${label}`,
  };

  // 0. Chapter label ({#sec:label} as first non-empty line) → no content, remove
  let lineOffset = 0; // (sourceLines) lines removed by step 0
  {
    const m0 = /^(?:[ \t]*\n)*[ \t]*\{#sec:[\p{L}0-9_-]+\}[ \t]*(?:\r?\n|$)/u.exec(text);
    if (m0) {
      lineOffset = (m0[0].match(/\n/g) || []).length + (m0[0].endsWith('\n') ? 0 : 1);
      text = text.slice(m0[0].length);
    }
  }
  // (sourceLines) lines[i] = original line (0-based) of the i-th
  // pipeline line; every extraction stage below maintains it.
  let lines = text.split('\n').map((_, i) => i);

  // ── Pre-extraction phase ──────────────────────────────────────────
  // Order matters: extract code blocks FIRST so LaTeX extraction never
  // sees $ signs inside them.

  // 1a. Extract ```mermaid ... ``` blocks.
  //     Opening fence line: optional {#code:label} and/or [Caption]
  //     (any order, each at most once) → the diagram gets, like
  //     code blocks, a numbered caption ("Code N: Caption", see step 11).
  //     Any other token → block falls through to normal code (1b).
  const mermaidBlocks = [];
  let processed = _trackedReplace(text, lines, /```mermaid([^\n]*)\n([\s\S]*?)```/g, (match, head, diagram) => {
    head = head.trim();
    let mLabel = null;
    let mCaption = null;
    let mZoom = null;
    let mHeight = null;
    if (head) {
      let valid = true;
      let last = 0;
      const tokRe = /\{#code:([\p{L}0-9_-]+)\}|\[([^\]]*)\]|\{\.?zoom=([\d.]+)\}|\{\.?height=(auto|[\d.]+(?:px)?)\}/gu;
      let tm;
      while ((tm = tokRe.exec(head)) !== null) {
        if (head.slice(last, tm.index).trim()) { valid = false; break; }
        if (tm[3] !== undefined) {
          if (mZoom !== null || !(parseFloat(tm[3]) > 0)) { valid = false; break; }
          mZoom = parseFloat(tm[3]);
        } else if (tm[4] !== undefined) {
          if (mHeight !== null) { valid = false; break; }
          mHeight = tm[4] === 'auto' ? 'auto' : parseFloat(tm[4]);
        } else if (tm[1] !== undefined) {
          if (mLabel !== null) { valid = false; break; }
          mLabel = tm[1];
        } else {
          if (mCaption !== null) { valid = false; break; }
          const cap = tm[2].trim();
          if (!cap) { valid = false; break; }
          mCaption = cap;
        }
        last = tm.index + tm[0].length;
      }
      if (valid && head.slice(last).trim()) valid = false;
      if (!valid) return match; // unknown token → 1b renders as code block
    }
    mermaidBlocks.push({ diagram: diagram.trim(), label: mLabel, caption: mCaption, zoom: mZoom, height: mHeight });
    return `%%MERmaid_BLOCK_${mermaidBlocks.length - 1}%%`;
  });

  // 1b. Extract remaining fenced code blocks (``` ... ```)
  const fencedCodeBlocks = [];
  processed = _trackedReplace(processed, lines, /```([\s\S]*?)```/g, (match, content) => {
      fencedCodeBlocks.push(content);
    return `%%FC${fencedCodeBlocks.length - 1}%%`;
  });

  // 1c. Extract inline code spans (`...`)
  const inlineCodeSpans = [];
  processed = _trackedReplace(processed, lines, /`([^`]+?)`/g, (match, content) => {
    inlineCodeSpans.push(content);
    return `%%IC${inlineCodeSpans.length - 1}%%`;
  });

  // 1d. Convert callout boxes: @startbox:{type} … @endbox — NESTABLE
  //     (any depth, e.g. proof box in theorem box; see _convertBoxBlocks).
  //     → static HTML wrapper (marked passes HTML blocks through unchanged,
  //     DOMPurify keeps the divs). The CONTENT stays in the running text →
  //     $...$/{#fig:…}/@fig:/@box:/@task:… inside are extracted as usual.
  //     Code blocks are already extracted at this point →
  //     inside code @startbox:… stays literal.
  //     Pairing (nesting): valid @startbox:{type} (type directly after the
  //     colon) OPENS, @endbox at line start CLOSES — the
  //     depth counting (BOX_EVENT_RE / _findBoxClose) finds the matching
  //     closing marker. A startbox without matching @endbox (or with
  //     invalid head line) stays literal, the boxes contained in it
  //     are still converted (typos stand out that way).
  //     Tokens on the @startbox: line (any order, each at most once,
  //     only whitespace in between, otherwise the box stays literal — typos
  //     stand out):
  //     {#box:label}: numbered box ("Theorem N", "Definition N", …) with anchor
  //     — number like for figures/equations/code (label saved in the script →
  //     script number, in slides: own labels → S1, S2, …). In
  //     slides the number of a script label is clickable (→ script).
  //     [Caption]: box heading → header "Type N: Caption" ($…$ is
  //     rendered, see renderCaptionMath); ] inside (e.g. $[0,1]$) ok —
  //     caption = first [ to last ] of the line.
  const boxLabelNumbers = {};
  const boxLabelTypes = {};
  const boxFallbackBase = chapterRef ? (chapterRef.maxBox || 0) : 0;
  let boxFallbackCount = 0;
  // Slide decks: slide-specific box labels → S1, S2, … (like eq/fig/code).
  let slideBoxCount = 0;
  const boxRes = _convertBoxBlocks(processed, lines);
  processed = boxRes[0];
  lines = boxRes[1];
  // 1d2. Convert columns: @startcolumn … @nextcolumn … @endcolumn →
  //      column grid (see _convertColumnBlocks). Runs AFTER the boxes:
  //      boxes in columns are then already converted, columns in boxes
  //      (the markers survive the box conversion as literal) are
  //      converted here in the box body.
  const colRes = _convertColumnBlocks(processed, lines);
  processed = colRes[0];
  lines = colRes[1];

  // First box opening from pos: valid @startbox:{type} (type directly after the
  // colon, see BOX_EVENT_RE) → { start, type, typeEnd } or null.
  function _nextBoxOpen(text, pos) {
    const re = /@startbox:([\p{L}0-9_-]+)/gu;
    re.lastIndex = pos;
    const m = re.exec(text);
    if (m === null) return null;
    return { start: m.index, type: m[1], typeEnd: m.index + m[0].length };
  }

  // Matching @endbox for the already opened box (depth 1; from = index directly after its
  // head line) → { start, end } or null (unclosed).
  // @endbox counts only at line start (semantics of the old 1d regex \r?\n@endbox).
  function _findBoxClose(text, from) {
    BOX_EVENT_RE.lastIndex = from;
    let depth = 1;
    let m;
    while ((m = BOX_EVENT_RE.exec(text)) !== null) {
      if (m[1] !== undefined) {
        depth += 1; // nested opening
        continue;
      }
      if (m.index > 0 && text[m.index - 1] !== '\n') continue; // not line start → literal
      depth -= 1;
      if (depth === 0) return { start: m.index, end: m.index + '@endbox'.length };
    }
    return null;
  }

  // Tokenize head line: [Caption] and {#box:label}, each at most once, only
  // whitespace between/after the tokens (CRLF: strip trailing \r first) →
  // { valid, caption, label } (null = not present). Deviation (e.g.
  // further text) → valid = false (box stays literal).
  // Extract label first (strict format, at most once); the rest must be
  // empty or ONE caption spanning from the FIRST [ to the LAST ] —
  // not to the first ]! Formulas like $[0,1]$ in the title contain
  // bracket pairs (semantics identical to Python _BOX_LABEL_HEAD).
  function _parseBoxHead(headLine) {
    let caption = null;
    let label = null;
    const line = headLine.replace(/\r$/, '');
    const labelRe = /\{#box:([\p{L}0-9_-]+)\}/gu;
    let m;
    let labelStart = -1;
    let labelEnd = -1;
    while ((m = labelRe.exec(line)) !== null) {
      if (label !== null) return { valid: false, caption: null, label: null }; // duplicate
      label = m[1];
      labelStart = m.index;
      labelEnd = m.index + m[0].length;
    }
    const rest = label === null
      ? line
      : line.slice(0, labelStart) + line.slice(labelEnd);
    const t = rest.trim();
    if (t !== '' && (t.charAt(0) !== '[' || t.charAt(t.length - 1) !== ']')) {
      return { valid: false, caption: null, label: null };
    }
    if (t !== '') caption = t.slice(1, -1);
    return { valid: true, caption, label };
  }

  function _convertBoxBlocks(text, lines) {
    const open = _nextBoxOpen(text, 0);
    if (open === null) return [text, lines];
    const nl = text.indexOf('\n', open.typeEnd);
    if (nl === -1) return [text, lines]; // no end of the head line → stays literal
    const close = _findBoxClose(text, nl + 1);
    const head = _parseBoxHead(text.slice(open.typeEnd, nl));
    const p = _nlPrefix(text);
    if (close === null || !head.valid) {
      // Opening stays literal (unclosed/invalid head line); continue processing
      // after the head line so that nested boxes
      // are still converted.
      const res = _convertBoxBlocks(text.slice(nl + 1), _sliceLines(text, lines, nl + 1));
      return [text.slice(0, nl + 1) + res[0], lines.slice(0, p[nl + 1]).concat(res[1])];
    }
    const type = boxType(open.type);
    const label = head.label;
    const caption = head.caption;
    let boxNum = null;
    if (label) {
      if (label in boxLabelNumbers) {
        boxNum = boxLabelNumbers[label]; // duplicate → first occurrence wins
      } else {
        const g = globalLabels['box:' + label];
        if (g && g.kind === 'box') {
          boxNum = g.num; // saved label → exact global number
        } else if (slideMode) {
          const sl = slidesLabels['box:' + label]; // type-qualified (see slides-refmap)
          if (sl && sl.kind === 'box') {
            boxNum = 'S' + sl.num; // slide-specific label → S number
          } else {
            slideBoxCount += 1;
            boxNum = 'S' + (slidesMaxSBox + slideBoxCount); // unsaved
          }
        } else {
          boxFallbackCount += 1;
          boxNum = boxFallbackBase + boxFallbackCount; // new (unsaved) label
        }
        boxLabelNumbers[label] = boxNum;
        boxLabelTypes[label] = type;
      }
    }
    const rawContent = text.slice(nl + 1, close.start);
    const line0 = lines[p[open.start]];
    const tailRes = _convertBoxBlocks(text.slice(close.end), _sliceLines(text, lines, close.end));
    // (sourceLines) partial line before @startbox (if mid-line)
    const headPartial = (() => {
      let lo = 0;
      for (let L = 0; L < p[open.start]; L++) lo = text.indexOf('\n', lo) + 1;
      return text.slice(lo, open.start);
    })();
    let bodyStart = nl + 1;
    let wo, wc;
    if (type === 'highlight') {
      // Headless box (no header). Optional: FIRST line @boxcolor:<color>
      // → normalized inline style (invalid → CSS default, primary color);
      // the @boxcolor line is always removed on a match. A label
      // is allowed (anchor + numbering, but without visible header).
      const idAttr = label ? ` id="box:${label}"` : '';
      const m = /^@boxcolor:\s*(.+?)\s*\r?\n([\s\S]*)$/u.exec(rawContent);
      let rgba = null;
      if (m) {
        rgba = _boxColorToRgba(m[1]);
        bodyStart += m[0].length - m[2].length;
      }
      const styleAttr = rgba ? ' style="background-color:' + rgba + '"' : '';
      wo = '\n\n<div class="aicampus-callbox aicampus-callbox-highlight"' + idAttr + styleAttr + '>\n\n';
      wc = '\n\n</div>\n\n';
    } else {
      const info = CALLOUT_TYPES[type] || { icon: '📄', title: type.charAt(0).toUpperCase() + type.slice(1) };
      const idAttr = label ? ` id="box:${label}"` : '';
      // Number in the header: in slides a label present in the script carries the
      // script number as a link to the box in the script (like eq/fig/code).
      let headTitle;
      if (boxNum !== null) {
        const g = globalLabels['box:' + label];
        if (slideMode && g && g.kind === 'box') {
          const cid = (refMap && refMap.courseId) || _getCourseId() || '';
          headTitle =
            escapeHtml(info.title) +
            ` <a class="aicampus-callbox-num-link" href="/courses/${cid}/script#box:${label}"` +
            ` title="${_('Go to the box in the lecture notes')}">${boxNum}</a>`;
        } else {
          headTitle = escapeHtml(info.title) + ' ' + boxNum;
        }
      } else {
        headTitle = escapeHtml(info.title);
      }
      if (caption !== null && caption.trim() !== '') {
        headTitle += ': ' + renderCaptionRef(caption.trim());
      }
      // Title (text + number + possibly inline math/links) as ONE span: the
      // header is display:flex — without a wrapper, text and formula would be separate
      // flex items (gap + centering → formula looks like its own block).
      wo = '\n\n<div class="aicampus-callbox aicampus-callbox-' + type + '"' + idAttr + '>\n' +
        '<div class="aicampus-callbox-head">' +
        '<span class="aicampus-callbox-icon" aria-hidden="true">' + info.icon + '</span>' +
        '<span class="aicampus-callbox-title">' + headTitle + '</span></div>\n' +
        '<div class="aicampus-callbox-body">\n\n';
      wc = '\n\n</div>\n</div>\n\n';
    }
    const bodyRes = _convertBoxBlocks(
      text.slice(bodyStart, close.start),
      _sliceLines(text, lines, bodyStart, close.start)
    );
    const bodyTrimmed = bodyRes[0].trim();
    const lead = _leadTrimLines(bodyRes[0]);
    const segs = [
      { t: headPartial, f: () => line0 },
      { t: wo, f: () => line0 },
      { t: bodyTrimmed, f: (k) => bodyRes[1][k + lead] },
      { t: wc, f: () => line0 },
      { t: tailRes[0], f: (k) => tailRes[1][k] },
    ];
    return [
      text.slice(0, open.start) + wo + bodyTrimmed + wc + tailRes[0],
      lines.slice(0, p[open.start]).concat(_segLineAssign(line0, segs)),
    ];
  }

  // 1e. Extract figures (labeled + unlabeled) with attribute tokens.
  //     → labeled {#fig:label} = numbered figure ("Fig. N") with anchor,
  //       linkable LaTeX-style; unlabeled .html = applet (iframe); unlabeled
  //       image + {.height=X} = image with max height.
  //     Numbering: global (course-wide) via refmap; new (not yet saved)
  //     labels get S numbers in slides (S1, S2, …) or fallback numbers in the script
  //     after the last known one of the chapter.
  //     Attribute tokens after the image (in ANY order, same line
  //     or line break without blank line):
  //       {#fig:label}, {#fragment}, {#fragment:id}, {#Fragment},
  //       {.height=X} (max height in px, optional suffix "px"),
  //       {.zoom=X} (iframes: zoom factor of the applet content),
  //       {autoplay=…}/{controls=…}/{loop=…}/{muted=…} (true/false, leading
  //       dot optional — ONLY for internal videos, see isVideoSrc).
  //     height/zoom work in slides AND script. Unlabeled media optionally
  //     accept their attributes (applet: {.zoom=X} and/or {.height=X},
  //     image: only {.height=X}, video: {.height=X} + playback attributes);
  //     without attribute an applet stays a normal iframe. Media with
  //     alt text get it displayed as caption below them
  //     (unlabeled: without number; labeled: "Fig. N: Caption").
  //     Everything else (including unknown tokens) → match is aborted, the
  //     text stays literal (typos stand out that way).
  const figures = [];
  const appletFigures = [];
  const plainFigures = [];
  const subfigures = [];
  const figLabelNumbers = {};
  // Labeled subfigure inners of the DOCUMENT: label → { num, letter }
  // (num = number of the associated complex, letter = position of the inner in the
  // complex; "first occurrence wins").
  const figInnerLocal = {};
  const figFallbackBase = chapterRef ? (chapterRef.maxFig || 0) : 0;
  let figFallbackCount = 0;
  // Unlabeled-but-numbered subfigure complexes (labeled inners, no
  // outer label): number NOT from maxFig+Count (that would be the chapter max
  // instead of the document position) → from the server list via position zip in
  // order of occurrence. Script: refMap.figures, filtered to this
  // chapter + label==null. Slides: slidesRefMap.figures (only unlabeled
  // complexes), filtered to the exact slide position (deckId/h/v/p —
  // p = part index, see renderSlideInto; the renderer knows only ONE part).
  // Fallback (maxFig+Count or maxSFig+Count) only for new, not yet
  // saved complexes.
  const figUnlabeledNums = [];
  if (!slideMode && refMap && Array.isArray(refMap.figures) && sectionId != null) {
    for (const f of refMap.figures) {
      if (String(f.sectionId) === String(sectionId) && f.label == null) {
        figUnlabeledNums.push(f.num);
      }
    }
  } else if (slideMode && slidePos && slidesRefMap && Array.isArray(slidesRefMap.figures)) {
    for (const f of slidesRefMap.figures) {
      if (
        String(f.deckId) === String(slidePos.deckId) &&
        f.h === slidePos.h && f.v === slidePos.v && f.p === slidePos.p
      ) {
        figUnlabeledNums.push(f.num);
      }
    }
  }
  let figUnlabeledIdx = 0;
  // Slide decks: own labels (not contained in the script) get their own
  // numbering (S1), (S2), … — set apart from the script numbering
  // (like for the formulas, see 1g).
  let slideFigCount = 0;
  // One attribute block: {…} directly after the reference, only whitespace or
  // a line break (without blank line) in between.
  const ATTR_BLOCK = /^[ \t]*(?:\r?\n[ \t]*)?\{([^{}]*)\}/;
  // Figure number of a label (simple figures see 1e AND subfigure
  // complexes see 1e0): saved label → exact global number;
  // slide-specific label → S number; unsaved → fallback after the
  // last known one of the chapter. Duplicate → first occurrence wins.
  const figNumberForLabel = (label) => {
    if (label in figLabelNumbers) return figLabelNumbers[label];
    const g = globalLabels['fig:' + label];
    let num;
    if (g && g.kind === 'fig') {
      num = g.num; // saved label → exact global number
    } else if (slideMode) {
      const sl = slidesLabels['fig:' + label]; // type-qualified (see slides-refmap)
      if (sl && sl.kind === 'fig') {
        num = 'S' + sl.num; // slide-specific label → S number from the slide refmap
      } else {
        slideFigCount += 1;
        num = 'S' + (slidesMaxSFig + slideFigCount); // unsaved → keep counting
      }
    } else {
      figFallbackCount += 1;
      num = figFallbackBase + figFallbackCount; // new (unsaved) label
    }
    figLabelNumbers[label] = num;
    return num;
  };
  // Two simple regexes instead of one nested monster:
  // Alt text: [^\[\]] or up to TWO levels of bracketed groups
  // (e.g. $\log[\mathbb{E}[y]]$) — parity with _IMG_RE in services/fig_labels.py.
  // Without the brackets ![…$(\phi = [\phi_0, \phi_1])$…] would abort at the first ]
  // → figure not recognized (unnumbered, caption missing,
  // {#fig:label} stays literal).
  const IMG_REF = /!\[((?:[^\[\]]|\[(?:[^\[\]]|\[[^\]]*\])*\])*)\]\(([^)\s]+)\)/g;
  // Literal tails (unknown/invalid tokens, plain <img>): are taken out of the text
  // before the following steps (1f–1k), so that e.g.
  // {#fragment} in the tail is not interpreted as a real fragment sentinel,
  // and are restored directly before marked.parse (step 2).
  const imgLiteralTails = [];
  // 1e0. Subfigure complexes:
  //       ![Gesamt](![Caption 1](u1){height=300}{#fig:teil1} ![Caption 2](u2){#fig:teil2}){#fig:label}
  //      → ONE (labeled =) numbered figure ("Fig. N: Total") with
  //      several media in one flex row (each with its own caption),
  //      see restore step 6a4. As soon as at least one inner carries a {#fig:label},
  //      the COMPLEX is numbered — even without its own
  //      {#fig:label} — and ALL inners get a), b), c), … (see 6a4);
  //      without any label it stays unnumbered.
  //      Mask BEFORE the IMG_REF loop (placeholder), so that the inner
  //      ![…](…) are not counted/rendered as single figures.
  //      Inners allow ONLY {height=X} and/or a {#fig:label}
  //      (each at most once, any order; no fragments). The
  //      server regex (api/script.py) is exactly this strict so that both
  //      sides recognize the same complexes (refmap ↔ numbering).
  //      Invalid (other tokens, <2 inners, …) → stays literal
  //      (typos stand out); the inners are then possibly parsed as normal
  //      images (see guard in the IMG_REF loop).
  {
    // CAUTION: exclude `!` in src ([^)\s!]+) — otherwise the outer
    // complex head ![Total]( matches the first INNER as src (see _SF_INNER).
    // Inner alt: brackets like IMG_REF (see there), non-
    // capturing (group numbers of SUBFIG_RE stay stable).
    const SUBFIG_INNER_SRC =
      /!\[(?:[^\[\]]|\[(?:[^\[\]]|\[[^\]]*\])*\])*\]\([^)\s!]+\)(?:[ \t]*(?:\r?\n[ \t]*)?\{[^{}]*\}){0,6}/.source;
    const SUBFIG_RE = new RegExp(
      String.raw`!\[((?:[^\[\]]|\[(?:[^\[\]]|\[[^\]]*\])*\])*)\]\([ \t]*(?:\r?\n[ \t]*)?` +
        String.raw`(` + SUBFIG_INNER_SRC + String.raw`(?:\s+` + SUBFIG_INNER_SRC + String.raw`)+)` +
        String.raw`[ \t]*(?:\r?\n[ \t]*)?\)`,
      'g'
    );
    let out = '';
    let last = 0;
    let m;
    const pend = [];
    while ((m = SUBFIG_RE.exec(processed)) !== null) {
      const inners = _parseSubfigInners(m[2]);
      if (inners === null) continue; // invalid → literal (regex advances by itself)
      // Attribute tokens of the complex after the closing ) — as with
      // single figures (see 1e): {#fig:label}, {#fragment…}, {#aaid:…},
      // {height=X}; each token at most once, otherwise the complex stays literal.
      const tokens = [];
      let pos = m.index + m[0].length;
      for (;;) {
        const bm = ATTR_BLOCK.exec(processed.slice(pos));
        if (!bm) break;
        tokens.push(bm[1].trim());
        pos += bm[0].length;
      }
      const a = { label: null, frag: null, height: null, aaid: null };
      let valid = true;
      for (const inner of tokens) {
        let t;
        if ((t = inner.match(/^#fig:([\p{L}0-9_-]+)$/u))) {
          if (a.label !== null) { valid = false; break; }
          a.label = t[1];
        } else if ((t = inner.match(/^#([Ff])ragment(?::([\p{L}0-9_-]+))?$/u))) {
          if (a.frag) { valid = false; break; }
          a.frag = { type: _fragType(t[1], t[2]), id: t[2] || null };
        } else if ((t = inner.match(/^#aaid:([\p{L}0-9_-]+)$/u))) {
          if (a.aaid !== null) { valid = false; break; }
          a.aaid = t[1];
        } else if ((t = inner.match(/^\.?height=([\d.]+)([a-z]*)$/))) {
          if (t[2] !== '' && t[2] !== 'px') { valid = false; break; }
          if (a.height !== null) { valid = false; break; }
          a.height = parseFloat(t[1]); // px
        } else {
          valid = false; break;
        }
      }
      if (!valid) continue;
      // Number: own {#fig:label} → like other figures (see figNumberForLabel);
      // otherwise: labeled inners → complex number (fallback/S counting),
      // otherwise no number at all.
      const hasInnerLabel = inners.some((x) => x.label !== null);
      const num = a.label !== null
        ? figNumberForLabel(a.label)
        : hasInnerLabel
          ? // Saved unlabeled complexes: exact server number via
            // position zip (see figUnlabeledNums); unsaved: fallback
            // (script: continue counting after chapter max, slides: after maxSFig).
            (slideMode
              ? 'S' + (figUnlabeledNums[figUnlabeledIdx++] ?? (slidesMaxSFig + ++slideFigCount))
              : figUnlabeledNums[figUnlabeledIdx++] ?? (figFallbackBase + ++figFallbackCount))
          : null;
      subfigures.push({
        alt: m[1],
        inners,
        label: a.label,
        num,
        frag: a.frag,
        height: a.height,
        aaid: a.aaid,
      });
      inners.forEach((inner, i) => {
        if (inner.label && !(inner.label in figInnerLocal)) {
          figInnerLocal[inner.label] = { num, letter: String.fromCharCode(97 + i) };
        }
      });
      out += processed.slice(last, m.index) + `%%SUBFIG_${subfigures.length - 1}%%`;
      pend.push([m.index, pos, `%%SUBFIG_${subfigures.length - 1}%%`]);
      last = pos;
      SUBFIG_RE.lastIndex = pos;
    }
    if (subfigures.length) {
      const prefix = _nlPrefix(processed);
      for (let i = pend.length - 1; i >= 0; i--) _replLines(lines, prefix, pend[i][0], pend[i][1], pend[i][2]);
      processed = out + processed.slice(last);
    }
  }
  {
    let out = '';
    let last = 0;
    let m;
    const prefix1 = _nlPrefix(processed);
    const pend = [];
    while ((m = IMG_REF.exec(processed)) !== null) {
      const alt = m[1];
      const src = m[2];
      // Subfigure complex that was NOT masked in 1e0 (invalid →
      // literal): as "source" only the fragment "![a" would be valid →
      // catch: the outer head "![Alt](" stays literal, from here (the
      // inner "![…](…)" snippet) parsing continues normally (the inners
      // then become normal images if applicable — the complex degrades visibly).
      if (src.startsWith('!')) {
        const innerStart = m.index + alt.length + 4; // "![<alt>(" = 2 + alt + 2
        out += processed.slice(last, innerStart);
        last = innerStart;
        IMG_REF.lastIndex = innerStart;
        continue;
      }
      // Consume consecutive attribute blocks after the reference.
      const tokens = [];
      let pos = m.index + m[0].length;
      for (;;) {
        const bm = ATTR_BLOCK.exec(processed.slice(pos));
        if (!bm) break;
        tokens.push(bm[1].trim());
        pos += bm[0].length;
      }
      // Validate tokens: only known types, each attribute at most once.
      const a = { label: null, frag: null, height: null, zoom: null, aaid: null,
                  autoplay: null, controls: null, loop: null, muted: null };
      let valid = true;
      for (const inner of tokens) {
        let t;
        if ((t = inner.match(/^#fig:([\p{L}0-9_-]+)$/u))) {
          if (a.label !== null) { valid = false; break; } // duplicate label
          a.label = t[1];
        } else if ((t = inner.match(/^#([Ff])ragment(?::([\p{L}0-9_-]+))?$/u))) {
          if (a.frag) { valid = false; break; } // Duplikat-Fragment
          a.frag = { type: _fragType(t[1], t[2]), id: t[2] || null };
        } else if ((t = inner.match(/^#aaid:([\p{L}0-9_-]+)$/u))) {
          // Auto-animate element ID (slides only; Reveal 4.6: data-id)
          if (a.aaid !== null) { valid = false; break; } // Duplikat
          a.aaid = t[1];
        } else if ((t = inner.match(/^\.?height=([\d.]+)([a-z]*)$/))) {
          // Leading dot optional (both forms valid): {height=X} /
          // {.height=X}. Suffix check separate (simpler than `px?` in the regex
          // itself — robust against V8/Chrome rule-3 changes):
          // allowed: no suffix or exactly "px".
          if (t[2] !== '' && t[2] !== 'px') { valid = false; break; }
          if (a.height !== null) { valid = false; break; } // Duplikat
          a.height = parseFloat(t[1]); // px
        } else if ((t = inner.match(/^\.?zoom=([\d.]+)$/))) {
          if (a.zoom !== null) { valid = false; break; } // Duplikat
          a.zoom = parseFloat(t[1]);
        } else if (isVideoSrc(src) &&
                   (t = inner.match(/^\.?(autoplay|controls|loop|muted)=(true|false)$/i))) {
          // Playback attributes only for internal videos (otherwise = unknown
          // token → literal, typos stand out).
          if (a[t[1]] !== null) { valid = false; break; } // Duplikat
          a[t[1]] = t[2].toLowerCase() === 'true';
        } else {
          valid = false; break; // unknown attribute → literal
        }
      }
      // Unlabeled: applet takes (no) {.zoom=X} and/or (no) {.height=X},
      // image (no) {.height=X} (zoom only for applets). Media with alt text
      // get their caption below them (unlabeled without number).
      // Invalid combinations stay literal (typos stand out).
      let repl = null;
      if (valid) {
        if (a.label !== null) {
          const num = figNumberForLabel(a.label);
          figures.push({ alt, src, label: a.label, num, frag: a.frag, height: a.height, zoom: a.zoom, aaid: a.aaid,
                         autoplay: a.autoplay, controls: a.controls, loop: a.loop, muted: a.muted });
          repl = `%%FIG_${figures.length - 1}%%`;
        } else if (isAppletSrc(src)) {
          appletFigures.push({ alt, src, zoom: a.zoom, height: a.height, frag: a.frag, aaid: a.aaid });
          repl = `%%APPLETFIG_${appletFigures.length - 1}%%`;
        } else if (!isAppletSrc(src) && a.zoom === null &&
                   (a.height !== null || alt.trim() !== '' || isVideoSrc(src) || a.frag || a.aaid)) {
          // Image with max height and/or caption (= alt text, without number).
          // Without attribute AND without alt text the image stays literal
          // (normal marked <img>), as before — videos always need
          // a render path (<video>, no <img>).
          plainFigures.push({ alt, src, height: a.height, frag: a.frag, aaid: a.aaid,
                              autoplay: a.autoplay, controls: a.controls, loop: a.loop, muted: a.muted });
          repl = `%%PLAINFIG_${plainFigures.length - 1}%%`;
        }
      }
      // repl = null (incl. image without attributes) → reference + tail stay
      // literal (via placeholder, see imgLiteralTails); assign = lines of the
      // tail lines (for the 1l restore).
      const litIdx = repl === null
        ? imgLiteralTails.push({
            text: processed.slice(m.index, pos),
            assign: lines.slice(prefix1[m.index], prefix1[pos - 1] + 1),
          }) - 1
        : null;
      const litRepl = repl !== null ? repl : `%%IMGLIT_${litIdx}%%`;
      out += processed.slice(last, m.index) + litRepl;
      pend.push([m.index, pos, litRepl]);
      last = pos;
      IMG_REF.lastIndex = pos;
    }
    {
      const prefix = _nlPrefix(processed);
      for (let i = pend.length - 1; i >= 0; i--) _replLines(lines, prefix, pend[i][0], pend[i][1], pend[i][2]);
    }
    processed = out + processed.slice(last);
  }

  // 1f. Handle escaped dollar signs: \$ → placeholder
  const escapedDollar = '%%ED%%';
  processed = _trackedReplace(processed, lines, /\\\$/g, () => escapedDollar);

  // 1g. Extract $$...$$ display blocks (optional trailing {#eq:label}
  //     → numbered equation "(N)" with anchor, linkable LaTeX-style)
  const latexBlocks = [];
  const latexLabels = [];
  const latexAaids = [];
  const latexZooms = [];
  const eqLabelNumbers = {};
  const eqFallbackBase = chapterRef ? (chapterRef.maxEq || 0) : 0;
  let eqFallbackCount = 0;
  // Slide decks: own labels (not contained in the script) get their own
  // numbering (S1), (S2), … — set apart from the script numbering.
  let slideEqCount = 0;
  const latexFragments = [];
  processed = _trackedReplace(processed, lines,
    /\$\$([\s\S]*?)\$\$(?:\s*\{#eq:([\p{L}0-9_-]+)(?:\s+tag=(?:"([\p{L}0-9_ '*+.-]+)"|([\p{L}0-9_'*+.-]+)))?\})?(?:\s*\{#([Ff])ragment(?::([\p{L}0-9_-]+))?\})?(?:\s*\{#aaid:([\p{L}0-9_-]+)\})?(?:\s*\{\.?zoom=([\d.]+|auto)\})?/gu,
    (match, latex, label, tagQ, tagU, fchar, id, aaid, zoom) => {
      latexBlocks.push(latex.trim());
      // {zoom=X} (at the end): fixed formula size ×X (too wide → x scroll);
      // auto/none = default: too wide formula is shrunk (like code).
      latexZooms.push(zoom && zoom !== 'auto' ? parseFloat(zoom) : null);
      // Custom tag ({#eq:x tag=Ex}): replaces the number, not counted
      // (like LaTeX \tag). Same label again = repeated equation →
      // first occurrence determines the number.
      const tag = ((tagQ || tagU) || '').trim();
      if (label && !(label in eqLabelNumbers)) {
        const g = globalLabels['eq:' + label];
        if (tag) {
          eqLabelNumbers[label] = tag;
        } else if (g && g.kind === 'eq') {
          eqLabelNumbers[label] = g.num; // saved label → exact global number
        } else if (slideMode) {
          const sl = slidesLabels['eq:' + label]; // typ-qualifiziert (s. slides-refmap)
          if (sl && sl.kind === 'eq') {
            // slide-specific label → S number (tag string: without "S")
            eqLabelNumbers[label] = (typeof sl.num === 'number' ? 'S' : '') + sl.num;
          } else {
            slideEqCount += 1;
            eqLabelNumbers[label] = 'S' + (slidesMaxSEq + slideEqCount); // unsaved
          }
        } else {
          eqFallbackCount += 1;
          eqLabelNumbers[label] = eqFallbackBase + eqFallbackCount; // new (unsaved) label
        }
      }
      latexLabels.push(label || null);
      latexFragments.push(fchar !== undefined ? { type: _fragType(fchar, id), id: id || null } : null);
      latexAaids.push(aaid || null);
      return `%%LATEX_BLOCK_${latexBlocks.length - 1}%%`;
    }
  );

  // 1h. Extract $...$ inline math (no newlines allowed)
  const latexInlines = [];
  processed = _trackedReplace(processed, lines, /\$([^$\n]+?)\$/g, (match, latex) => {
    latexInlines.push(latex.trim());
    return `%%LATEX_INLINE_${latexInlines.length - 1}%%`;
  });

  // 1i. Extract cross-references: @fig:label / @eq:label / @code:label / @box:label / @tab:label / @sec:label / @kap:label
  //     + citations @cite:{key} / @citet:{key} / @citep:{key} (BibTeX keys; longer
  //     alternatives first, so that @citet:/@citep: are not shortened to @cite:)
  //     + @bibentry:{key} = complete reference (auto sources slide of the slide decks)
  // Old sources slide format from already generated decks "[@cite:key] Authors …":
  // the manually written rest of the line is redundant (the details are now rendered
  // by the renderer in the design of the script bibliography) → rewrite to
  // @bibentry:{key}; this also removes the links to the sources tab,
  // which is unreachable for students.
  processed = _trackedReplace(processed, lines, /\[@cite:([\p{L}0-9_-]+)\][^\n]*/gu, (m, key) => '@bibentry:' + key);
  const xrefs = [];
  processed = _trackedReplace(processed, lines, /@(fig|eq|sec|kap|code|box|tab|bibentry|citep|citet|cite):([\p{L}0-9_-]+)/gu, (match, kind, label) => {
    xrefs.push({ kind, label });
    return `%%XREF_${xrefs.length - 1}%%`;
  });

  // 1j. Extract task references: @task:{id}
  //     → task box (data via refmap.tasks; code blocks are at
  //     this point already extracted → in code it stays literal).
  const taskRefs = [];
  processed = _trackedReplace(processed, lines, /@task:(\d+)/g, (match, id) => {
    taskRefs.push(id);
    return `%%TASKREF_${taskRefs.length - 1}%%`;
  });
  // @task_mc:{id} → interactive MC widget (static/js/task-mc.js hydrates
  // it after the render; without JS/print/export the normal task box stays).
  const taskMcRefs = [];
  processed = _trackedReplace(processed, lines, /@task_mc:(\d+)/g, (match, id) => {
    taskMcRefs.push(id);
    return `%%TASKMC_${taskMcRefs.length - 1}%%`;
  });
  // @task_applet:{id} → applet task directly in the text (static/js/task-applet.js)
  const taskAppletRefs = [];
  processed = _trackedReplace(processed, lines, /@task_applet:(\d+)/g, (match, id) => {
    taskAppletRefs.push(id);
    return `%%TASKAPPLET_${taskAppletRefs.length - 1}%%`;
  });

  // User references: @profile:name → profile tile, @name → name inline
  //     (static/js/user-mentions.js fills in name/avatar/DM icon afterwards; without JS
  //     or for an unknown user "@name" stays as normal text).
  //     Runs AFTER all @kind: extractions (xrefs/tasks/boxes/columns are
  //     already placeholders). '.'/'-' at the end does not belong to the name (sentence end);
  //     no match in e-mails, URLs (…/@name), @kind:label (`:` + character;
  //     "@max: …" in chat stays a mention) and colon-less commands.
  const userRefs = [];
  const userRef = (block) => (m, name) => {
    if (!block && /^(?:startbox|endbox|startcolumn|nextcolumn|endcolumn)/i.test(name)) return m;
    userRefs.push({ name, block });
    return `%%USERREF_${userRefs.length - 1}%%`;
  };
  processed = _trackedReplace(processed, lines, /(?<![\w@./])@profile:([A-Za-z0-9_.-]*[A-Za-z0-9_])/g, userRef(true));
  processed = _trackedReplace(processed, lines, /(?<![\w@./])@([A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?)(?![\w@-]|\.\w|:\S)/g, userRef(false));

  // 1j2. Extract labeled tables: pipe table block + label line
  //      {#tab:label} (optionally with [caption], optionally with {zoom=X})
  //      directly below → numbered table ("Tab. N: caption") with
  //      anchor — number like for figures/equations/code/boxes (label saved in the
  //      script → script number, in slides: own labels → S1, S2, …). {zoom=X} (leading dot optional)
  //      scales the table font (×X, slides AND script) via --tab-zoom on the
  //      figure (see 4b + CSS: main.css/slides.css).
  //      The table markdown text is rendered via marked.parse at restore;
  //      placeholders contained in it (%%IC%%/%%LATEX_*%%/
  //      %%XREF%%/%%TASKREF%% — extraction happened before this step)
  //      are filled by the subsequent restore steps in the table.
  //      Unlabeled tables stay in the running text (native GFM table).
  //      Invalid notation (text after the caption, label without
  //      table) → stays literal
  //      (typos stand out that way).
  const tables = [];
  const tabLabelNumbers = {};
  const tabFallbackBase = chapterRef ? (chapterRef.maxTab || 0) : 0;
  let tabFallbackCount = 0;
  // Slide decks: slide-specific table labels → S1, S2, … (like eq/fig/code).
  let slideTabCount = 0;
  // Regex end as lookahead (no \n consumption!): if the match ate the \n of the
  // label line, the next line would merge with the placeholder line
  // and lines[] would keep a dead entry → all following lines off by 1.
  processed = _trackedReplace(processed, lines,
    /((?:^[ \t]*\|[^\n]*\r?\n)+)[ \t]*(?:\r?\n[ \t]*)*\{#tab:([\p{L}0-9_-]+)\}(?:[ \t]*\[([^\]]*)\])?(?:[ \t]*\{\.?zoom=([\d.]+)\})?[ \t]*(?=\r?\n|$)/gmu,
    (match, tableMd, label, caption, zoom, off, src) => {
      let num;
      if (label in tabLabelNumbers) {
        num = tabLabelNumbers[label]; // duplicate → first occurrence wins
      } else {
        const g = globalLabels['tab:' + label];
        if (g && g.kind === 'tab') {
          num = g.num; // saved label → exact global number
        } else if (slideMode) {
          const sl = slidesLabels['tab:' + label]; // typ-qualifiziert (s. slides-refmap)
          if (sl && sl.kind === 'tab') {
            num = 'S' + sl.num; // slide-specific label → S number
          } else {
            slideTabCount += 1;
            num = 'S' + (slidesMaxSTab + slideTabCount); // unsaved
          }
        } else {
          tabFallbackCount += 1;
          num = tabFallbackBase + tabFallbackCount; // new (unsaved) label
        }
        tabLabelNumbers[label] = num;
      }
      // (sourceLines) capture the original lines of the table rows NOW:
      // the _trackedReplace splice replaces the whole match region with
      // ONE pipeline line — the per-line mapping would be gone afterwards.
      // l0 = pipeline line of the header row (match starts at line start).
      const l0 = src.slice(0, off).split('\n').length - 1;
      const nRows = tableMd.split('\n').length - 1; // md ends with \n
      tables.push({
        md: tableMd,
        label,
        caption: caption || '',
        num,
        zoom: zoom !== undefined ? parseFloat(zoom) : null, // font ×X (see 4b)
        rows: lines.slice(l0, l0 + nRows),
      });
      return `%%TAB_${tables.length - 1}%%`;
    }
  );

  // 1k. Slide fragments → invisible sentinel (type/ID as data attributes,
  //     survive the DOMPurify sanitize). Forms (details:
  //     _applyFragmentMarkers at the end of renderMarkdown):
  //       {#fragment}      → normal fragment (own reveal step)
  //       {#fragment:id}   → ID group (same ID → same step)
  //       {#Fragment}      → gate (capitalized, without ID): element + all FOLLOWING
  //                           content of the slide appear in one step
  //     eq/fig have already extracted their marker themselves above.
  if (slideMode) {
    processed = _trackedReplace(processed, lines,
      /\{#([Ff])ragment(?::([\p{L}0-9_-]+))?\}/gu,
      (m, fchar, id) => {
        const idAttr = id ? ` data-frag-id="${id}"` : '';
        return `<span class="aicampus-frag-marker" data-frag="${_fragType(fchar, id)}"${idAttr}></span>`;
      }
    );
    // {#aaid:label} → sentinel: _applyFragmentMarkers sets data-id on the
    // surrounding block element (Reveal 4.6: explicit auto-animate element
    // matching via data-id; in Reveal 5 the attribute is called
    // data-auto-animate-id). eq/fig already take {#aaid:…} directly above.
    processed = _trackedReplace(processed, lines,
      /\{#aaid:([\p{L}0-9_-]+)\}/gu,
      (m, label) => `<span class="aicampus-aaid-marker" data-aaid="${label}"></span>`
    );
  }

  // 1l. Restore literal image tails (after 1k, so that contained
  //     {#fragment} tokens stay visible text and do NOT become a sentinel)
  imgLiteralTails.forEach((item, idx) => {
    const ph = `%%IMGLIT_${idx}%%`;
    const off = processed.indexOf(ph);
    if (off === -1) return;
    const prefix = _nlPrefix(processed);
    lines.splice(prefix[off], 1, ...item.assign);
    processed = processed.slice(0, off) + item.text + processed.slice(off + ph.length);
  });

  // 2. Render markdown (marked) — with sourceLines first insert line markers
  //    (1m), so that data-src-line can be set at the end.
  let html = marked.parse(sourceLines ? _insertSrcLineMarkers(processed, lines, lineOffset, tables) : processed, {
    breaks,
    gfm: true,
    headerIds: false,
    mangle: false,
  });

  // 3. Restore fenced code blocks
  //    Opening line (parseFenceHead): optional language + optional
  //    tokens in any order, seamless or with spaces:
  //    {#lines:…} (slides: line numbers + per-line reveal, Reveal
  //    highlight plugin; "|" = further step),
  //    {#aaid:label} (slides: auto-animate ID → <pre data-id=…>; blocks
  //    with the same label on consecutive slides are animated by Reveal
  //    natively line by line, see Reveal code example),
  //    {#code:label} (+ optional [caption] directly after, without
  //    space): numbered code block ("Code N") with anchor —
  //    number like for figures/formulas (label saved in the script →
  //    script number, in slides: own labels → S1, S2, …); in slides
  //    the number is clickable (→ script). Captioned blocks appear in a
  //    "codes table" in the table of contents (via refmap).
  //    {.zoom=X} / {.height=Y} (font size / max height + internal
  //    scrolling; slides AND script — inline styles on the <pre>, which are also
  //    inherited by the hljs clones).
  //    Unknown token/duplicate → fallback: the first line is the language
  //    ONLY if pure (otherwise code part).
  const codeLabelNumbers = {};
  const codeFallbackBase = chapterRef ? (chapterRef.maxCode || 0) : 0;
  let codeFallbackCount = 0;
  // Slide decks: slide-specific code labels → S1, S2, … (like eq/fig).
  let slideCodeCount = 0;
  fencedCodeBlocks.forEach((content, idx) => {
    const safe = content.replace(escapedDollar, '$');
    const lines = safe.split('\n');
    let language = '';
    let lineNumbers = null;
    let blockAaid = null;
    let codeZoom = null;
    let codeHeight = null;
    let codeLabel = null;
    let codeCaption = null;
    let codeNum = null;
    let codeBody;
    if (lines.length > 1) {
      const parsed = parseFenceHead(lines[0].trim());
      if (parsed) {
        language = parsed.language;
        lineNumbers = parsed.lines;
        blockAaid = parsed.aaid;
        codeZoom = parsed.zoom;
        codeHeight = parsed.height;
        codeLabel = parsed.codeLabel;
        codeCaption = parsed.caption;
        codeBody = lines.slice(1).join('\n');
      }
    }
    if (codeBody === undefined) codeBody = safe;
    const escaped = codeBody.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\$\$/g, '$$$$$$$$');
    const langAttr = language ? ` class="language-${language}"` : '';
    // Slides without {#lines}: bare data-line-numbers → the Reveal highlight
    // plugin builds the hljs-ln table (line numbers) WITHOUT highlight
    // steps (also needed for {#aaid}: native AutoAnimate needs the
    // .hljs-ln-code cells for line matching).
    const linesAttr = lineNumbers
      ? ` data-line-numbers="${escapeHtml(lineNumbers.trim())}"`
      : (slideMode || blockAaid ? ' data-line-numbers' : '');
    const aaidAttr = blockAaid ? ` data-id="${blockAaid}"` : '';
    // {.zoom=X} → font-size in em (text stays sharp; the theme padding
    // 1em on code scales proportionally), {.height=Y} → max-height +
    // internal scrolling (the hljs clones are absolute children → they
    // scroll WITH the container, the line alignment is preserved).
    // !important: must also beat the !important rules of main.css (script
    // view/thumbnails: pre font-size 0.825rem) — inline
    // !important wins against stylesheet !important.
    let preStyle = '';
    // {.zoom=auto} = default (no inline font → width auto-fit applies:
    // slides.js _shrinkWideCodeIn or script _fitWidths).
    if (codeZoom !== null && codeZoom !== 'auto') {
      preStyle += `font-size:${codeZoom}em !important;`;
    }
    // {.height}: scalable with the auto-fit (fitPxExpr, see above) — in the
    // script fallback 1 → px unchanged.
    // {.height=auto} (also default in slides): class instead of inline style —
    // slides.css: full height, slides.js shrinks the code font in an emergency (slide does not fit
    // even at minimal scale) (see fitSlideSection).
    if (codeHeight !== null && codeHeight !== 'auto') preStyle += `max-height:${fitPxExpr(codeHeight)} !important;overflow:auto !important;`;
    const preStyleAttr = preStyle ? ` style="${preStyle}"` : '';
    const preClassAttr = (codeHeight === 'auto' || (codeHeight === null && slideMode)) ? ' class="aicampus-code-hauto"' : '';
    let blockHtml = `<pre${aaidAttr}${preClassAttr}${preStyleAttr}><code${langAttr}${linesAttr}>${escaped}</code></pre>`;
    // {#code:label} and/or [caption] → code figure with caption
    // ("Code N: caption"), like for figures.
    if (codeLabel !== null || codeCaption !== null) {
      if (codeLabel !== null) {
        if (codeLabel in codeLabelNumbers) {
          codeNum = codeLabelNumbers[codeLabel]; // duplicate → first occurrence
        } else {
          const g = globalLabels['code:' + codeLabel];
          if (g && g.kind === 'code') {
            codeNum = g.num; // saved label → exact global number
          } else if (slideMode) {
            const sl = slidesLabels['code:' + codeLabel]; // typ-qualifiziert (s. slides-refmap)
            if (sl && sl.kind === 'code') {
              codeNum = 'S' + sl.num; // slide-specific label → S number
            } else {
              slideCodeCount += 1;
              codeNum = 'S' + (slidesMaxSCode + slideCodeCount); // unsaved
            }
          } else {
            codeFallbackCount += 1;
            codeNum = codeFallbackBase + codeFallbackCount;
          }
          codeLabelNumbers[codeLabel] = codeNum;
        }
      }
      let numHtml = '';
      if (codeNum !== null) {
        const g = globalLabels['code:' + codeLabel];
        if (slideMode && g && g.kind === 'code') {
          const cid = (refMap && refMap.courseId) || _getCourseId() || '';
          numHtml =
            `<a class="aicampus-code-num-link" href="/courses/${cid}/script#code:${codeLabel}"` +
            ` title="${_('Go to the code in the lecture notes')}">${_c('Code')} ${codeNum}</a>`;
        } else {
          numHtml = `${_c('Code')} ${codeNum}`;
        }
      }
      const capParts = [];
      if (numHtml) capParts.push(numHtml);
      if (codeCaption) capParts.push(renderCaptionRef(codeCaption));
      const idAttr = codeLabel !== null ? ` id="code:${codeLabel}"` : '';
      blockHtml = `<figure class="aicampus-code-figure"${idAttr}>${blockHtml}` +
        `<figcaption>${capParts.join(': ')}</figcaption></figure>`;
    }
    html = html.replace(`%%FC${idx}%%`, blockHtml.replace(/\$/g, '$$$$'));
  });

  // 4. Restore inline code spans
  inlineCodeSpans.forEach((content, idx) => {
    const safe = content.replace(escapedDollar, '$');
    const escaped = safe.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\$\$/g, '$$$$$$$$');
    html = html.replace(`%%IC${idx}%%`, `<code>${escaped}</code>`);
  });

  // 4b. Restore labeled tables: table markdown via marked.parse → <table>,
  //     in <figure class="aicampus-table-figure"> with caption "Tab. N: caption"
  //     + anchor tab:label (like figures/code). MUST come before step 6
  //     (inline math): the cell placeholders (%%LATEX_INLINE%%/
  //     %%XREF%%/%%TASKREF%%) are filled by the subsequent html.replace directly
  //     in the table. Number: label saved in the script → in slides
  //     clickable (→ script), like for eq/fig/code.
  tables.forEach((t, idx) => {
    // Also restore image literal tails that lie IN the table here
    // (1l handled only the main text — the table is at that point
    // already extracted).
    let tableMd = t.md;
    imgLiteralTails.forEach((item, i) => {
      tableMd = tableMd.split(`%%IMGLIT_${i}%%`).join(item.text);
    });
    const tableHtml = marked.parse(tableMd, { breaks: false, gfm: true, headerIds: false, mangle: false });
    const g = globalLabels['tab:' + t.label];
    const numHtml = (slideMode && g && g.kind === 'tab')
      ? (() => {
        const cid = (refMap && refMap.courseId) || _getCourseId() || '';
        return `<a class="aicampus-tab-num-link" href="/courses/${cid}/script#tab:${t.label}" title="${_('Go to the table in the lecture notes')}">${_c('Tab.')} ${t.num}</a>`;
      })()
      : `${_c('Tab.')} ${t.num}`;
    // {zoom=X}: --tab-zoom on the figure (inherited by the table) → font ×X
    // (CSS: calc(… * var(--tab-zoom, 1)) in main.css/slides.css); the
    // caption (figcaption) stays at normal size, as with code zoom.
    const zoomAttr = t.zoom != null ? ` style="--tab-zoom: ${t.zoom}"` : '';
    const figHtml =
      `<figure id="tab:${t.label}" class="aicampus-table-figure"${zoomAttr}>${tableHtml}` +
      `<figcaption>${numHtml}${t.caption ? `: ${renderCaptionRef(t.caption)}` : ''}</figcaption></figure>`;
    html = html.replace(`%%TAB_${idx}%%`, figHtml.replace(/\$/g, '$$$$'));
  });

  // 6a0. Heading numbering (h2–h6) + {#sec:label} anchors — BEFORE the
  //      figures (6a), so that figure captions (renderCaptionRef) can resolve local
  //      @sec: numbers (secLabelNumbers); the rest of the
  //      xref resolution (6b) keeps working unchanged.
  //      Chapter number from the refmap (role-dependent: student = published
  //      numbering). Without chapter context (task pages, answer previews)
  //      → no number; labeled sections still get their anchor.
  const chapterNum = chapterRef && chapterRef.num != null ? chapterRef.num : null;
  const secLabelNumbers = {};
  {
    // inert document: images must not load during this intermediate step
    const frag = document.implementation.createHTMLDocument('').createElement('div');
    frag.innerHTML = html;
    // {short: Short title} (slides: short form for the overtitles, see slides.js) is
    // not displayed; stands at the line end, possibly before {#sec:label}.
    frag.querySelectorAll('h1, h2, h3, h4, h5, h6').forEach((h) => {
      const sm = /\s*\{short:[\s\S]*?\}(?=\s*(?:\{#sec:[\p{L}0-9_-]+\})?\s*$)/u.exec(h.innerHTML);
      if (sm) h.innerHTML = h.innerHTML.slice(0, sm.index) + h.innerHTML.slice(sm.index + sm[0].length);
    });
    let n2 = 0;
    let n3 = 0;
    let n4 = 0;
    let n5 = 0;
    let n6 = 0;
    frag.querySelectorAll('h2, h3, h4, h5, h6').forEach((h) => {
      let num = null;
      const lvl = Number(h.tagName.charAt(1));
      if (lvl === 2) {
        n2 += 1; n3 = n4 = n5 = n6 = 0;
      } else if (lvl === 3) {
        n3 += 1; n4 = n5 = n6 = 0;
      } else if (lvl === 4) {
        n4 += 1; n5 = n6 = 0;
      } else if (lvl === 5) {
        n5 += 1; n6 = 0;
      } else {
        n6 += 1;
      }
      if (chapterNum != null) {
        num = [chapterNum, n2, n3, n4, n5, n6].slice(0, lvl).join('.');
      }
      let label = null;
      const lm = h.innerHTML.match(/\s*\{#sec:([\p{L}0-9_-]+)\}\s*$/u);
      if (lm) {
        label = lm[1];
        h.innerHTML = h.innerHTML.slice(0, lm.index).replace(/\s+$/, '');
        if (num != null) secLabelNumbers[label] = num;
      }
      if (label) {
        h.id = `sec:${label}`;
      } else if (num != null && sectionId != null) {
        h.id = `sec:${sectionId}-${num}`;
      }
      if (num != null) {
        const span = document.createElement('span');
        span.className = 'aicampus-sec-num';
        span.textContent = num;
        const space = document.createTextNode('\u00a0');
        h.insertBefore(span, h.firstChild);
        h.insertBefore(space, span.nextSibling);
      }
    });
    html = frag.innerHTML;
  }

  // Xref resolution for running text (6b) AND figure captions (renderCaptionRef,
  // via captionCtx.xrefFor):
  // 1) in this document (only outside slides; there Reveal would read the
  //    in-page hash as a slide transition) → in-page anchor,
  // 2) script refmap → direct link to the object in the script (chapter labels
  //    (chapter: true) link to #chapter-{id}, display "Ch. N"),
  // 3) slide refmap → link to the slide in the slide deck ("… S{n}"),
  // 4) current slide (slides only): defined in the slide but NOT yet in
  //    the refmap (e.g. unsaved in the editor) → local S fallback number,
  //    link to the current slide,
  // 5) unknown → ❓.
  // @box: shows the box type title (CALLOUT_TYPES; type source:
  // script refmap → slide refmap → local).
  // tipDollarEsc = $ escape of the data-xref-tip JSON (inserted LITERALLY
  // via callback): running text (6b) gives '$$', because there
  // html.replace(ph, refHtml) eats one escape level ($$ → $); captions give
  // '$', because the figHtml level (6a: figHtml.replace(/\$/g, '$$$$')) takes over the same
  // level.
  // resolveXref returns the data {kind, href, text, tipPreview, html?}
  // (also for links IN formulas, see _mathXrefsToLatex); html = finished
  // lock/❓ marker if there is no link.
  const resolveXref = (kindRaw, label) => {
    const kind = kindRaw === 'kap' ? 'sec' : kindRaw;
    const local =
      kind === 'fig' ? figLabelNumbers[label]
      : kind === 'eq' ? eqLabelNumbers[label]
      : kind === 'code' ? codeLabelNumbers[label]
      : kind === 'box' ? boxLabelNumbers[label]
      : kind === 'tab' ? tabLabelNumbers[label]
      : secLabelNumbers[label];
    const g = globalLabels[kind + ':' + label]; // kind-prefixed (s. script-refmap)
    const sl = slidesLabels[kind + ':' + label]; // typ-qualifiziert (s. slides-refmap)
    // Hover preview (refmap "preview"): shows the target object on hover.
    const tipPreview =
      (g && g.kind === kind && g.preview) ||
      (sl && sl.kind === kind && sl.preview) ||
      null;
    let kindText;
    if (kind === 'box') {
      const bType =
        (g && g.kind === 'box' && g.type) ||
        (sl && sl.kind === 'box' && sl.type) ||
        boxLabelTypes[label] || null;
      kindText = boxTitle(bType);
    } else {
      kindText = kindPrefix(kind);
    }
    const res = { kind, href: null, text: null, tipPreview };
    const useLocalAnchor = kind === 'sec' || !slideMode;
    const figInner = kind === 'fig' && useLocalAnchor ? figInnerLocal[label] : null;
    if (useLocalAnchor && figInner && figInner.num != null) {
      // Subfigure inner: "Fig. N a)" = complex number + letter, in-page anchor.
      res.href = `#fig:${label}`;
      res.text = `${_c('Fig.')} ${figInner.num} ${figInner.letter})`;
    } else if (useLocalAnchor && local) {
      res.href = `#${kind}:${label}`;
      res.text = `${kindText} ${local}`;
    } else if (g && g.kind === kind) {
      const cid = (refMap && refMap.courseId) || '';
      const text = g.chapter ? _c('Ch.') : kindText;
      const anchor = g.chapter ? `chapter-${g.sectionId}` : `${kind}:${label}`;
      const subSuffix = kind === 'fig' && g.sub ? ` ${g.sub})` : '';
      res.href = `/courses/${cid}/script#${anchor}`;
      res.text = `${text} ${g.num}${subSuffix}`;
    } else if (sl && sl.kind === kind) {
      // Slide-specific object (no script label): link to the slide.
      const cid = (slidesRefMap && slidesRefMap.courseId) || (refMap && refMap.courseId) || '';
      const subSuffix = kind === 'fig' && sl.sub ? ` ${sl.sub})` : '';
      res.href = `/courses/${cid}/slides/${sl.deckId}/present#/${sl.h}/${sl.v}`;
      const sPrefix = typeof sl.num === 'number' ? 'S' : ''; // tag (string) without "S"
      res.text = `${kindText} ${sPrefix}${sl.num}${subSuffix}`;
    } else if (slideMode && (local || (kind === 'fig' && figInnerLocal[label]))) {
      // Defined in the current slide but not yet in the refmap
      // (e.g. just created in the editor and unsaved): number
      // from the local extraction (S fallback, same counting as the
      // refmap), link to the current slide — in-page anchors are not usable in
      // slides (Reveal reads them as slide transition).
      const inner = kind === 'fig' ? figInnerLocal[label] : null;
      const num = inner && inner.num != null ? inner.num : local;
      const subSuffix = inner && inner.letter ? ` ${inner.letter})` : '';
      const href = slidePos ? `#/${slidePos.h}/${slidePos.v}` : null;
      res.href = href;
      res.text = `${kindText} ${num}${subSuffix}`;
    } else {
      // Label exists but lies in a chapter that is NOT unlocked
      // for this role (hiddenLabels): no ❓ error, but
      // lock marker without link ("Ch./Fig./… + closed eye",
      // hover: "content not yet released").
      const hl = (refMap && refMap.hiddenLabels) || {};
      const h = hl[kind + ':' + label];
      if (h !== undefined) {
        res.text = xrefLockedText(kind, h);
        res.html = `<span class="aicampus-xref-locked" title="${_('Content not yet released')}">${res.text} ${XREF_LOCKED_EYE}</span>`;
      } else {
        res.html = `<span class="aicampus-xref-broken" title="${_('Unknown label — the referenced object is missing')}">❓ ${kindRaw}:${label}</span>`;
      }
    }
    return res;
  };
  const resolveXrefHtml = (kindRaw, label, tipDollarEsc) => {
    const x = resolveXref(kindRaw, label);
    if (x.html) return x.html;
    const tipAttr = x.tipPreview
      ? ` data-xref-tip="${JSON.stringify({ k: x.kind, p: x.tipPreview })
          .replace(/&/g, '&amp;')
          .replace(/"/g, '&quot;')
          .replace(/\$/g, () => tipDollarEsc)}"`
      : '';
    return x.href
      ? `<a href="${x.href}" class="aicampus-xref"${tipAttr}>${x.text}</a>`
      : `<span class="aicampus-xref"${tipAttr}>${x.text}</span>`;
  };
  // Caption path (figure captions + TOC): the $ escape is handled by the
  // figHtml level (see above) → here only one $ level.
  captionCtx.xrefFor = (kind, label) => resolveXrefHtml(kind, label, '$');

  // Xref/citation tokens IN formulas (all running-text kinds except
  // @task:/@bibentry:) → KaTeX \href links (upright, clickable) — only here,
  // in the restore (after 6a0 + resolveXref), because label numbers/refmaps are
  // still incomplete at extraction time (1g/1h) (forward references!).
  // Resolution = resolveXref (identical to running text 6b); citations =
  // course-wide number + same href rule as 6b. Cited entries additionally end up
  // in citedRefs (→ bibliography / auto sources slide). IN MATH MODE
  // the link is wrapped in \text{…} (valid upright atom, also in
  // aligned/\frac); in KaTeX text modes (\text/\mbox/\textrm/…) the bare
  // \href inherits the surrounding font. Unknown labels → literal
  // "? kind:label" (no KaTeX error). refs = [{url, key?, tip?}] for
  // _injectMathRefKeys (key = citation key → data-refkey,
  // tip = hover preview {k, p} as in running text → data-xref-tip).
  const _mathXrefsToLatex = (latex) => {
    const refs = [];
    const out = latex.replace(
      /@(fig|eq|sec|kap|code|box|tab|citep|citet|cite):([\p{L}0-9_-]+)/gu,
      (m, kind, label, offset) => {
        const wrap = (s) => (_mathXrefInText(latex, offset) ? s : `\\text{${s}}`);
        if (kind === 'cite' || kind === 'citet' || kind === 'citep') {
          const r = ((refMap && refMap.references) || {})[label];
          if (!r) return wrap('? ' + _texSafeText(kind + ':' + label));
          citedRefs.push(r);
          const a0 = (r.authors && r.authors.length)
            ? r.authors[0] + (r.authors.length > 3 ? ' et al.' : '')
            : '';
          const y = r.year || '';
          const text = kind === 'cite'
            ? '[' + r.num + ']'
            : kind === 'citet'
              ? a0 + (y ? ' (' + y + ')' : '')
              : '(' + a0 + (y ? ', ' + y : '') + ')';
          const cid = (refMap && refMap.courseId) || '';
          const url = options.bibliography || slideMode
            ? '#' + refAnchorId(label)
            : `/courses/${cid}/references#ref-${label}`;
          const p = r.entry || r.title;
          refs.push({ url, key: label, tip: p ? { k: kind, p } : null });
          return wrap(`\\href{${url}}{${_texSafeText(text)}}`);
        }
        // fig/eq/sec/kap/code/box/tab: same resolution as in running text.
        const x = resolveXref(kind, label);
        if (x.href) {
          refs.push({ url: x.href, tip: x.tipPreview ? { k: x.kind, p: x.tipPreview } : null });
          return wrap(`\\href{${x.href}}{${_texSafeText(x.text)}}`);
        }
        return wrap(_texSafeText(x.text || ('? ' + kind + ':' + label)));
      },
    );
    return { latex: out, refs };
  };

  // 5. Restore LaTeX blocks (labeled ones as numbered equation "(N)")
  //    Slide mode: number of a label present in the script is clickable and
  //    links to the equation in the script; slide-specific labels show (S1), …
  //    Performance: first collect all replacements, then ONE regex pass
  //    (one html.replace per formula would be quadratic — chapter with ~1000
  //    formulas → several MB HTML × 1000 copies). Callback → $ stays literal.
  const latexBlockHtml = [];
  latexBlocks.forEach((latex, idx) => {
    const mx = _mathXrefsToLatex(latex);
    let rendered = _injectMathRefKeys(renderLatexBlock(mx.latex), mx.refs);
    if (latexZooms[idx]) {
      rendered = rendered.replace('<span class="katex-display"',
        `<span class="katex-display" style="font-size:${latexZooms[idx]}em !important"`);
    }
    const label = latexLabels[idx];
    const frag = latexFragments[idx];
    const aaid = latexAaids[idx];
    const fragAttrs = frag
      ? ` data-frag="${frag.type}"${frag.id ? ` data-frag-id="${frag.id}"` : ''}`
      : '';
    // Auto-animate element ID (Reveal 4.6: data-id, see {#aaid:…})
    const aaidAttr = aaid ? ` data-id="${aaid}"` : '';
    if (label) {
      const num = eqLabelNumbers[label];
      const g = globalLabels['eq:' + label];
      let numHtml;
      if (slideMode && g && g.kind === 'eq') {
        const cid = (refMap && refMap.courseId) || _getCourseId() || '';
        numHtml =
          `<a class="aicampus-eq-num aicampus-eq-num-link" href="/courses/${cid}/script#eq:${label}"` +
          ` title="${_('Go to the equation in the lecture notes')}">(${num})</a>`;
      } else {
        numHtml = `<span class="aicampus-eq-num">(${num})</span>`;
      }
      const wrapped =
        `<div id="eq:${label}" class="aicampus-equation"${fragAttrs}${aaidAttr}>${rendered}${numHtml}</div>`;
      latexBlockHtml[idx] = wrapped;
    } else if (frag || aaid) {
      // Unlabeled + fragment: wrap KaTeX's <span class="katex-display"> in a
      // fragmentable block element (is hoisted out of the surrounding <p> during the innerHTML parse,
      // like in the labeled case). The
      // Reveal class + index is assigned by _applyFragmentMarkers (slideMode).
      latexBlockHtml[idx] = `<div${fragAttrs}${aaidAttr}>${rendered}</div>`;
    } else {
      latexBlockHtml[idx] = rendered;
    }
  });
  // Insert only AFTER DOMPurify (step 10b) — see there.

  // 6. Restore inline LaTeX (incl. in-formula xrefs, see _mathXrefsToLatex)
  //    One regex pass instead of html.replace per formula (see step 5).
  const latexInlineHtml = latexInlines.map((latex) => {
    const mx = _mathXrefsToLatex(latex);
    return _injectMathRefKeys(renderLatexInline(mx.latex), mx.refs);
  });
  // Insert only AFTER DOMPurify (step 10b) — see there.


  // 6a. Restore numbered figures (.html media as interactive iframe)
  //     {.height=X} (px, max height) / {.zoom=X} work in slides AND script.
  //     !important: beats the generic img/applet rules from
  //     slides.css/main.css (height:auto, max-height, width:100% — all with
  //     !important; inline !important wins).
  //     Height = max-height (not exact): media use the available width
  //     while preserving the ratio until the max height is reached ("contain" effect
  //     via the base CSS max-width:100% + height:auto). Applets: full
  //     width, internal scrollbar when the max height is exceeded.
  figures.forEach((f, idx) => {
    const safeAlt = escapeHtml(f.alt);
    const isApplet = isAppletSrc(f.src);
    // External website/YouTube (http(s)): no auto-sizing messages →
    // {.height=Y} sets the REAL height (height, not max-height) —
    // otherwise the iframe would stay at the browser default height (150 px) and
    // the setting would have no effect. YouTube watch links → embed player.
    const isExternalApplet = isApplet && /^https?:\/\//i.test(f.src);
    const isVideo = youtubeEmbedSrc(f.src) !== null;
    const effSrc = youtubeEmbedSrc(f.src) || f.src;
    const parts = [];
    let dataZoom = '';
    if (isVideo && f.height != null) {
      // YouTube: fixed height + proportional width (16:9), centered in
      // the figure (text-align:center). Inline !important beats the
      // width:100% rule (slides.css) and the 9em default max height.
      // Heights scalable with the auto-fit (fitPxExpr, see above).
      const hExpr = f.zoom != null ? `calc(${fitPxExpr(f.height)} / ${f.zoom})` : fitPxExpr(f.height);
      const wExpr = f.zoom != null
        ? `calc(${fitPxExpr(f.height)} * 16 / 9 / ${f.zoom})`
        : `calc(${fitPxExpr(f.height)} * 16 / 9)`;
      parts.push(`height: ${hExpr} !important`);
      parts.push(`max-height: ${hExpr} !important`);
      parts.push(`width: ${wExpr} !important`);
    } else if (f.height != null) {
      // Height in visible px. Zoomed applet: divided by the
      // zoom factor, since the transform scales the iframe layout box.
      parts.push(f.zoom != null
        ? `${isExternalApplet ? 'height' : 'max-height'}: calc(${fitPxExpr(f.height)} / ${f.zoom}) !important`
        : `${isExternalApplet ? 'height' : 'max-height'}: ${fitPxExpr(f.height)} !important`);
      // External website: the 9em default max height (slides.css, stylesheet
      // !important) must not cap the explicit height → same
      // max height inline (inline !important wins).
      if (isExternalApplet) {
        parts.push(f.zoom != null
          ? `max-height: calc(${fitPxExpr(f.height)} / ${f.zoom}) !important`
          : `max-height: ${fitPxExpr(f.height)} !important`);
      }
    }
    if (f.zoom != null) {
      // Zoom via transform (universally supported, unlike the
      // zoom property): width compensation + scaling fill exactly the
      // column width; the wrapper takes over the visible (scaled) height.
      // (Video with explicit {.height} already carries the 16:9 width above.)
      if (!(isVideo && f.height != null)) parts.push(`width: calc(100% / ${f.zoom}) !important`);
      parts.push(`transform: scale(${f.zoom})`);
      parts.push('transform-origin: 0 0');
      // Without explicit {.height} the default max height (9em in slides) applies
      // also to zoomed applets — the slides.css rule divides it by
      // --tz (transform enlarges the layout box), so that the visible
      // height matches the zoomless default height. Set --tz so that it applies
      // without data-max-h. (Images with zoom keep none: zoom is
      // applet semantics, the 7em image cap should not apply there.)
      if (isApplet) parts.push(`--tz: ${f.zoom}`);
      else if (f.height == null) parts.push('max-height: none !important');
      dataZoom = ` data-zoom="${f.zoom}"`; // auto-sizing: clamp zoom-corrected
    }
    const mediaStyle = parts.length ? ` style="${parts.join('; ')}"` : '';
    const dataMaxH = isApplet && !isExternalApplet && f.height != null ? ` data-max-h="${f.height}"` : '';
    const mediaTag = isApplet
      ? `<iframe src="${escapeHtml(effSrc)}" class="aicampus-applet${isVideo ? ' aicampus-video' : ''}" sandbox="${appletSandboxAttr(effSrc)}" loading="lazy" title="${safeAlt}"${dataZoom}${dataMaxH}${mediaStyle}></iframe>`
      : isVideoSrc(f.src)
      ? `<video src="${escapeHtml(f.src)}" preload="metadata"${videoAttrs(f)}${mediaStyle}></video>`
      : `<img src="${escapeHtml(f.src)}" alt="${safeAlt}"${mediaStyle}>`;
    // Zoomed applets into an overflow:hidden wrapper (visible =
    // scaled height; transform does not change the iframe layout box). Initial
    // height: applets = auto-sizing default (150 px × zoom), possibly limited to the
    // max height (the auto-sizing listener clamps afterwards as well);
    // external websites = exactly the given height (iframe height is fixed);
    // videos without {.height} = column width × 9/16 (16:9, CSS aspect-ratio).
    // IMPORTANT: <span>, not <div> — a div would close the surrounding <p>
    // (HTML parsing, independent of CSS display) and move the iframe
    // into a different font-size context (p = 0.95em); the
    // em-based default max height would then no longer have to match the zoomless
    // default height at the same place. A span with
    // display:inline-block + width:100% stays in the <p> (see CSS).
    const zoomInitH = f.height != null
      ? (isExternalApplet
        ? fitPxExpr(f.height)
        : `min(calc(150px * ${f.zoom} * var(--slides-body-scale, 1)), ${fitPxExpr(f.height)})`)
      : (isVideo
        ? 'calc(100% * 0.5625)'
        : `calc(150px * ${f.zoom})`);
    const innerMedia = (isApplet && f.zoom != null)
      ? `<span class="aicampus-applet-zoom" style="height: ${zoomInitH}">${mediaTag}</span>`
      : mediaTag;
    const figFragAttrs = f.frag
      ? ` data-frag="${f.frag.type}"${f.frag.id ? ` data-frag-id="${f.frag.id}"` : ''}`
      : '';
    const figAaidAttr = f.aaid ? ` data-id="${f.aaid}"` : '';
    // Number: label saved in the script → clickable in slides (→ script),
    // like for the formulas; otherwise (also slide-specific S numbers) plain.
    const g = globalLabels['fig:' + f.label];
    const numHtml = (slideMode && g && g.kind === 'fig')
      ? (() => {
        const cid = (refMap && refMap.courseId) || _getCourseId() || '';
        return `<a class="aicampus-fig-num-link" href="/courses/${cid}/script#fig:${f.label}" title="${_('Go to the figure in the lecture notes')}">${_c('Fig.')} ${f.num}</a>`;
      })()
      : `${_c('Fig.')} ${f.num}`;
    const figHtml =
      `<figure id="fig:${f.label}" class="aicampus-figure"${figFragAttrs}${figAaidAttr}>` +
      innerMedia +
      `<figcaption>${numHtml}${f.alt ? `: ${renderCaptionRef(f.alt, captionCtx)}` : ''}</figcaption></figure>`;
    html = html.replace(`%%FIG_${idx}%%`, figHtml.replace(/\$/g, '$$$$'));
  });

  // 6a2. Restore unlabeled HTML figures (interactive applet/YouTube, without
  //      number) — media with alt text get the caption below them.
  //      {.height=X} / {.zoom=X}: semantics like for labeled figures (see 6a).
  appletFigures.forEach((f, idx) => {
    const isExternal = /^https?:\/\//i.test(f.src);
    const isVideo = youtubeEmbedSrc(f.src) !== null;
    const effSrc = youtubeEmbedSrc(f.src) || f.src;
    const parts = [];
    let dataZoom = '';
    if (isVideo && f.height != null) {
      // YouTube: fixed height + proportional width (16:9) — see labeled
      // figures above (heights scalable with the auto-fit, see fitPxExpr).
      const hExpr = f.zoom != null ? `calc(${fitPxExpr(f.height)} / ${f.zoom})` : fitPxExpr(f.height);
      const wExpr = f.zoom != null
        ? `calc(${fitPxExpr(f.height)} * 16 / 9 / ${f.zoom})`
        : `calc(${fitPxExpr(f.height)} * 16 / 9)`;
      parts.push(`height: ${hExpr} !important`);
      parts.push(`max-height: ${hExpr} !important`);
      parts.push(`width: ${wExpr} !important`);
    } else if (f.height != null) {
      parts.push(f.zoom != null
        ? `${isExternal ? 'height' : 'max-height'}: calc(${fitPxExpr(f.height)} / ${f.zoom}) !important`
        : `${isExternal ? 'height' : 'max-height'}: ${fitPxExpr(f.height)} !important`);
      // Do not allow external website 9em default max height (see 6a).
      if (isExternal) {
        parts.push(f.zoom != null
          ? `max-height: calc(${fitPxExpr(f.height)} / ${f.zoom}) !important`
          : `max-height: ${fitPxExpr(f.height)} !important`);
      }
    }
    if (f.zoom != null) {
      // (Video with explicit {.height} already carries the 16:9 width.)
      if (!(isVideo && f.height != null)) parts.push(`width: calc(100% / ${f.zoom}) !important`);
      parts.push(`transform: scale(${f.zoom})`);
      parts.push('transform-origin: 0 0');
      // Without {.height} the default max height (9em in slides) applies — the
      // slides.css rule divides it by --tz (see labeled figures above).
      parts.push(`--tz: ${f.zoom}`);
      dataZoom = ` data-zoom="${f.zoom}"`;
    }
    const mediaStyle = parts.length ? ` style="${parts.join('; ')}"` : '';
    const dataMaxH = !isExternal && f.height != null ? ` data-max-h="${f.height}"` : '';
    const iframeTag =
      `<iframe src="${escapeHtml(effSrc)}" class="aicampus-applet${isVideo ? ' aicampus-video' : ''}" sandbox="${appletSandboxAttr(effSrc)}" loading="lazy" title="${escapeHtml(f.alt)}"${dataZoom}${dataMaxH}${mediaStyle}></iframe>`;
    const zoomInitH = f.height != null
      ? (isExternal ? fitPxExpr(f.height) : `min(calc(150px * ${f.zoom} * var(--slides-body-scale, 1)), ${fitPxExpr(f.height)})`)
      : (isVideo ? 'calc(100% * 0.5625)' : `calc(150px * ${f.zoom})`);
    // <span> wrapper (no <div>): must stay in the surrounding <p> so that
    // the iframe inherits the same font-size as in the zoomless case (see 6a).
    const iframeHtml = (f.zoom != null)
      ? `<span class="aicampus-applet-zoom" style="height: ${zoomInitH}">${iframeTag}</span>`
      : iframeTag;
    // Caption below the medium: alt text (unlabeled → without number).
    const figHtml = f.alt.trim()
      ? `<figure class="aicampus-figure">${iframeHtml}<figcaption>${renderCaptionRef(f.alt.trim(), captionCtx)}</figcaption></figure>`
      : iframeHtml;
    html = html.replace(`%%APPLETFIG_${idx}%%`, _withFragAttrs(figHtml, f).replace(/\$/g, '$$$$'));
  });

  // 6a3. Restore unlabeled plain images — with max height ({.height=X}, see 6a)
  //      and/or caption (= alt text, without number) → <figure>;
  //      otherwise simple <img> (like a normal marked image).
  plainFigures.forEach((f, idx) => {
    const isVid = isVideoSrc(f.src);
    const imgStyle = f.height != null ? ` style="max-height: ${fitPxExpr(f.height)} !important"` : '';
    const imgTag = isVid
      ? `<video src="${escapeHtml(f.src)}" preload="metadata"${videoAttrs(f)}${imgStyle}></video>`
      : `<img src="${escapeHtml(f.src)}" alt="${escapeHtml(f.alt)}"${imgStyle}>`;
    // Videos always in the <figure> wrapper (centering/margins), even without
    // caption/height.
    const imgHtml = (isVid || f.height != null || f.alt.trim())
      ? `<figure class="aicampus-figure">${imgTag}` +
        (f.alt.trim() ? `<figcaption>${renderCaptionRef(f.alt.trim(), captionCtx)}</figcaption>` : '') +
        `</figure>`
      : imgTag;
    html = html.replace(`%%PLAINFIG_${idx}%%`, _withFragAttrs(imgHtml, f).replace(/\$/g, '$$$$'));
  });

  // 6a4. Restore subfigure complexes (see 1e0): ONE (labeled =) numbered
  //      figure with flex row (wrap, space-between) of media — each with its
  //      own caption (math ok), below it the overall caption. Number/link
  //      like for simple figures (see 6a); {height=X} = max height of the row,
  //      inner {height=X} = max height of the single medium. As soon as
  //      at least one inner carries a {#fig:label}, ALL inners get
  //      the letter prefix ("a) ", "b) ", … by position in the complex) in the
  //      caption; labeled inners additionally get the anchor id="fig:label"
  //      (target of @fig: references → "Fig. N a)").
  subfigures.forEach((f, idx) => {
    const hasInnerLabel = f.inners.some((x) => x.label !== null);
    const items = f.inners.map((inner, i) => {
      const safeAlt = escapeHtml(inner.alt);
      // SVGs without width/height attribute (only viewBox) have no intrinsic width
      // → the flex item collapses to 0 px (only the caption remains, word by
      // word stacked). A fixed height gives them a width via the aspect ratio
      // (object-fit in main.css). !important against
      // `.markdown-preview img { height: auto !important }`. Not in slides:
      // there the items have a fixed width (slides.css), SVGs fill it.
      const svgH = !slideMode && /\.svg$/i.test(inner.src.split(/[?#]/)[0]) ? (inner.height ?? f.height ?? 300) : null;
      const styleParts = [];
      if (inner.height != null) styleParts.push(`max-height: ${fitPxExpr(inner.height)} !important`);
      if (svgH != null) styleParts.push(`height: ${fitPxExpr(svgH)} !important`);
      const style = styleParts.length ? ` style="${styleParts.join('; ')}"` : '';
      const mediaTag = isAppletSrc(inner.src)
        ? `<iframe src="${escapeHtml(inner.src)}" class="aicampus-applet" sandbox="${appletSandboxAttr(inner.src)}" loading="lazy" title="${safeAlt}"${style}></iframe>`
        : isVideoSrc(inner.src)
        ? `<video src="${escapeHtml(inner.src)}" preload="metadata"${videoAttrs(inner)}${style}></video>`
        : `<img src="${escapeHtml(inner.src)}" alt="${safeAlt}"${style}>`;
      const innerId = inner.label ? ` id="fig:${inner.label}"` : '';
      const letterPrefix = hasInnerLabel ? `${String.fromCharCode(97 + i)}) ` : '';
      const capText = (letterPrefix + inner.alt.trim()).trim();
      return `<figure class="aicampus-subfig-item"${innerId}>${mediaTag}` +
        (capText ? `<figcaption>${renderCaptionRef(capText, captionCtx)}</figcaption>` : '') +
        `</figure>`;
    }).join('');
    const rowStyle = f.height != null ? ` style="max-height: ${fitPxExpr(f.height)}"` : '';
    const fragAttrs = f.frag
      ? ` data-frag="${f.frag.type}"${f.frag.id ? ` data-frag-id="${f.frag.id}"` : ''}`
      : '';
    const aaidAttr = f.aaid ? ` data-id="${f.aaid}"` : '';
    const idAttr = f.label !== null ? ` id="fig:${f.label}"` : '';
    let numHtml = '';
    if (f.num !== null) {
      const g = globalLabels['fig:' + f.label];
      numHtml = (slideMode && g && g.kind === 'fig')
        ? (() => {
          const cid = (refMap && refMap.courseId) || _getCourseId() || '';
          return `<a class="aicampus-fig-num-link" href="/courses/${cid}/script#fig:${f.label}" title="${_('Go to the figure in the lecture notes')}">${_c('Fig.')} ${f.num}</a>`;
        })()
        : `${_c('Fig.')} ${f.num}`;
    }
    const capParts = [];
    if (numHtml) capParts.push(numHtml);
    if (f.alt.trim()) capParts.push(renderCaptionRef(f.alt.trim(), captionCtx));
    const figHtml =
      `<figure${idAttr} class="aicampus-figure aicampus-subfig"${fragAttrs}${aaidAttr}>` +
      `<div class="aicampus-subfig-row"${rowStyle}>${items}</div>` +
      (capParts.length ? `<figcaption>${capParts.join(': ')}</figcaption>` : '') +
      `</figure>`;
    html = html.replace(`%%SUBFIG_${idx}%%`, figHtml.replace(/\$/g, '$$$$'));
  });

  // 6b. Restore cross-references (@fig:label / @eq:label / @code:label /
  //     @box:label / @tab:label / @sec:label; @kap:label = legacy alias for @sec:label)
  //     Resolution: 1) in this document (only outside slides: there
  //                  Reveal would read the in-page hash as a slide transition)
  //                  → in-page anchor,
  //               2) script refmap → direct link to the object
  //                  (#fig:label / #eq:label / #code:label / #box:label / #sec:label) on
  //                  the script page (all roles; the chapter is
  //                  expanded there); chapter labels (chapter: true) link to
  //                  #chapter-{id} and are displayed as "Ch. N",
  //               3) slide refmap → link to the slide in the slide deck
  //                  (/slides/{deckId}/present#/{h}/{v}, display "… S{n}"),
  //               4) current slide (slides only): defined in the slide but
  //                  NOT yet in the refmap (e.g. unsaved in the editor) →
  //                  local S fallback number, link to the current slide
  //                  (in-page anchor would not work: Reveal reads them as a
   //                  slide transition — hence also 1. disabled),
   //               5) not unlocked (hiddenLabels) → lock marker without
   //                  link ("Ch./Fig./… + 👁", hover "content not yet
   //                  released"), otherwise unknown → ❓
   //     @box: references show the box type title (e.g. "Theorem N" —
   //     CALLOUT_TYPES; type source: script refmap → slide refmap → local).
  xrefs.forEach((x, idx) => {
    const kind = x.kind === 'kap' ? 'sec' : x.kind;
    if (kind === 'bibentry') {
      // Complete reference (auto sources slide of the slide decks): design like the
      // bibliography at the chapter end in the script — number [N] WITHOUT link (the
      // sources tab is unreachable for students), DOI/link stay clickable.
      // id + data-refkey = target of the citation links (slides.js navigates + flashes).
      const r = ((refMap && refMap.references) || {})[x.label];
      const refHtml = r
        ? `<span id="${refAnchorId(x.label)}" data-refkey="${x.label}" class="aicampus-bibentry">${_bibEntryHtml(r)}</span>`
        : `<span class="aicampus-xref-broken" title="${_('Unknown reference key — there is no such reference in the course')}">❓ bibentry:${x.label}</span>`;
      html = html.replace(`%%XREF_${idx}%%`, refHtml);
      return;
    }
    if (kind === 'cite' || kind === 'citet' || kind === 'citep') {
      // Citations: @cite → "[N]", @citet → "Author (Year)", @citep → "(Author, Year)".
      // N = course-wide stable number (script-refmap.references, display_order) —
      // the same source carries the same number across the whole course (script/tasks/slides).
      const r = ((refMap && refMap.references) || {})[x.label];
      if (r) citedRefs.push(r);
      // Preview: complete bibliography line (authors, year, title, …)
      const tipPreview = r ? (r.entry || r.title) : null;
      const tipAttr = tipPreview
        ? ` data-xref-tip="${JSON.stringify({ k: kind, p: tipPreview })
            .replace(/&/g, '&amp;')
            .replace(/"/g, '&quot;')
            .replace(/\$/g, '$$$$')}"`
        : '';
      // With bibliography (script): in-page anchor to the list entry;
      // slide mode: anchor to the entry of the auto sources slide in the deck
      // (navigation/highlight handled by the slides.js click handler, data-refkey);
      // otherwise: link to the sources tab.
      const cid = (refMap && refMap.courseId) || '';
      const href = options.bibliography || slideMode ? `#${refAnchorId(x.label)}` : `/courses/${cid}/references#ref-${x.label}`;
      const refHtml = _citeHtml(kind, x.label, r, href, tipAttr);
      html = html.replace(`%%XREF_${idx}%%`, refHtml);
      return;
    }
    // Resolution + hover preview: resolveXrefHtml (same logic as
    // figure captions, see there). '$$' = one $ escape level that this
    // html.replace eats (data-xref-tip convention: $$ per formula $).
    html = html.replace(`%%XREF_${idx}%%`, resolveXrefHtml(x.kind, x.label, '$$'));
  });

  // 6b. Bibliography: "Sources" list at the document end (only with options.bibliography
  //     and without slideMode — per-slide rendering would fragment numbering/list;
  //     in slides the auto sources slide takes over the same role: parseSlides appends
  //     it to the deck end, the entries are rendered by @bibentry:). Only the
  //     actually cited entries are listed, with their course-wide stable number.
  if (options.bibliography && !slideMode && citedRefs.length) {
    const seen = new Map();
    citedRefs.forEach((r) => { if (!seen.has(r.key)) seen.set(r.key, r); });
    const items = Array.from(seen.values())
      .sort((a, b) => (a.num || 0) - (b.num || 0))  // by source number, not text occurrence
      .map((r) =>
        `<li id="ref-${escapeHtml(r.key)}" class="text-sm text-gray-700 leading-relaxed">${_bibEntryHtml(r)}</li>`
      ).join('');
    html += `<div class="aicampus-bibliography mt-6">`
      + `<h3 class="text-base font-semibold text-gray-800 mb-2">${_c('References')}</h3>`
      + `<ul class="aicampus-bibliography list-none space-y-1.5">${items}</ul></div>`;
  }

  // 6c. Restore task references (@task:{id})
  //     Data via refmap.tasks: student (mode "reading") → only unlocked
  //     tasks incl. own points/medal (like the task overview);
  //     PROF/TUTOR/admin (mode "edit") → all tasks, compact box with link.
  //     Locked tasks (refmap.hiddenTasks, student only):
  //     same card, but closed (eye + grayed-out title, no
  //     link, hover "content not yet released") — instead of ❓.
  const refTasks = (refMap && refMap.tasks) || {};
  const hiddenRefTasks = (refMap && refMap.hiddenTasks) || {};
  const taskBoxHtml = (id, typeHint) => {
    const t = refTasks[id];
    const own = t || hiddenRefTasks[id] || {}; // AI chat: courseId/mode per task
    const taskCid = own.courseId || (refMap && refMap.courseId) || '';
    if (t && (own.mode || refMap.mode) === 'edit') {
      // PROF/TUTOR/admin: compact box with link to the task page
      const hidden = t.visible === false;
      return `<div class="aicampus-taskbox${hidden ? ' aicampus-taskbox-hidden' : ''}">` +
        `<span class="aicampus-taskbox-icon" aria-hidden="true">📝</span>` +
        `<div class="flex-1 min-w-0">` +
        (hidden ? taskUnhideBtn(t.id) : '') +
        `<a href="/courses/${taskCid}/tasks/${t.id}" class="aicampus-xref tex-title font-semibold">${escapeHtml(t.title)}</a>` +
        `<div class="text-sm text-gray-500 mt-0.5">${_c('{n} points', { n: t.maxPoints })} · ${( { text: '📄 ' + _c('Text task'), workspace: '💻 ' + _c('Workspace task'), mc: '🎯 ' + _c('Multiple choice'), applet: '🎮 ' + _c('Applet task') } ) [t.taskType] || '📄 ' + _c('Text task')}</div>` +
        (typeHint ? `<div class="text-xs text-amber-700 mt-0.5">⚠️ ${typeHint}</div>` : '') +
        `</div></div>`;
    }
    // Student: unlocked task (card see _taskCardHtml)
    if (t) return _taskCardHtml(t, taskCid, false);
    // Student: task exists but is not yet unlocked
    if (hiddenRefTasks[id] !== undefined) return _taskCardHtml(hiddenRefTasks[id], taskCid, true);
    return `<span class="aicampus-xref-broken" title="${_('Unknown task — does not exist (anymore) or is not released')}">❓ ${_c('Task {n}', { n: escapeHtml(id) })}</span>`;
  };
  // Escape $ in the replacement string (String.replace backrefs), like for figures/LaTeX
  taskRefs.forEach((id, idx) => {
    html = html.replace(`%%TASKREF_${idx}%%`, taskBoxHtml(id).replace(/\$/g, '$$$$$$$$'));
  });
  // @task_mc:{id}: MC task → widget wrapper around the normal box (fallback);
  // other types → normal box (tutor/prof with hint).
  taskMcRefs.forEach((id, idx) => {
    const t = refTasks[id];
    let boxHtml = taskBoxHtml(id, t && t.taskType !== 'mc' && _('@task_mc: only works with multiple-choice tasks'));
    if (t && t.taskType === 'mc') {
      boxHtml = `<div class="aicampus-taskmc" data-task-id="${t.id}">${boxHtml}</div>`;
    }
    html = html.replace(`%%TASKMC_${idx}%%`, boxHtml.replace(/\$/g, '$$$$$$$$'));
  });
  // @task_applet:{id}: analogous for applet tasks
  taskAppletRefs.forEach((id, idx) => {
    const t = refTasks[id];
    let boxHtml = taskBoxHtml(id, t && t.taskType !== 'applet' && _('@task_applet: only works with applet tasks'));
    if (t && t.taskType === 'applet') {
      boxHtml = `<div class="aicampus-taskapplet" data-task-id="${t.id}">${boxHtml}</div>`;
    }
    html = html.replace(`%%TASKAPPLET_${idx}%%`, boxHtml.replace(/\$/g, '$$$$$$$$'));
  });

  // @name / @profile:name → static fallback (user-mentions.js hydrates)
  userRefs.forEach((r, idx) => {
    const n = escapeHtml(r.name);
    html = html.replace(`%%USERREF_${idx}%%`, r.block
      ? `<div class="aicampus-usercard" data-username="${n}"><span class="aicampus-usercard-fallback">@${n}</span></div>`
      : `<span class="aicampus-user" data-username="${n}">@${n}</span>`);
  });

  // 7. Decode escaped dollar signs back to literal $
  html = html.replace(new RegExp(escapedDollar, 'g'), '$');

  // 8. Apply syntax highlighting
  html = highlightCodeBlocks(html);

  // 9a. Tables: do not render empty (gray-highlighted) header rows
  html = _stripEmptyTableHead(html);

  // 9. Decode HTML entities in non-code text
  html = decodeTextEntities(html);

  // 10. Sanitize with DOMPurify
  //     (ADD_TAGS/ADD_ATTR: applet iframes would otherwise be removed completely —
  //     iframe is not in the default DOMPurify allow list)
  if (typeof DOMPurify !== 'undefined') {
    html = DOMPurify.sanitize(html, { ADD_TAGS: ['iframe'], ADD_ATTR: ['sandbox'] });
    // Safety net: applet iframes may ALWAYS run only sandboxed
    // (allow-scripts, without allow-same-origin). If DOMPurify removes the sandbox
    // attribute, it is re-inserted.
    html = html.replace(/<iframe(?![^>]*\bsandbox=)([^>]*)>/g, (_m, attrs) => {
      return '<iframe sandbox="allow-scripts"' + attrs.replace(/\/\s*$/, '') + '>';
    });
  }

  // 10b. Insert KaTeX HTML (steps 5/6) only NOW: DOMPurify over the
  //      KaTeX DOM (tens of thousands of nodes) was the most expensive step of long
  //      chapters. Safe, because KaTeX escapes itself and _katexTrust only
  //      allows our fragment classes/internal xref hrefs (wrapper
  //      attributes: label/frag/aaid via regex, zoom numeric).
  //      Text placeholders → KaTeX HTML; placeholders IN tags (e.g. $…$ in the
  //      alt text of an image) → LaTeX source (escaped), no HTML in the
  //      attribute (DOMPurify output: attributes always in "…", text < as &lt;).
  //      Callback → $ stays literal; decode \$ placeholders like step 7.
  const latexPh = /%%LATEX_(BLOCK|INLINE)_(\d+)%%/g;
  html = html.replace(/<(?:[^>"]|"[^"]*")*>|%%LATEX_(BLOCK|INLINE)_(\d+)%%/g, (m, kind, i) => {
    if (!kind) {
      return m.includes('%%LATEX_') ? m.replace(latexPh, (ph, k, j) => {
        const src = k === 'BLOCK' ? latexBlocks[+j] : latexInlines[+j];
        const d = k === 'BLOCK' ? '$$' : '$';
        return src == null ? ph : escapeHtml(d + src + d).split(escapedDollar).join('\\$');
      }) : m;
    }
    const r = (kind === 'BLOCK' ? latexBlockHtml : latexInlineHtml)[+i];
    return r == null ? m : r.split(escapedDollar).join('$');
  });

  // 11. Render Mermaid diagrams.
  //     Labeled/captioned blocks (```mermaid {#code:label}[Caption], see 1a):
  //     numbered like code blocks ("Code N: Caption") — the code label
  //     numbering (globalLabels/fallback counter from step 3) is reused —
  //     in a figure with anchor code:label.
  if (mermaidBlocks.length > 0) {
    const renderedDiagrams = await Promise.all(mermaidBlocks.map((b) => {
      // Mermaid renders into the live page → external content must not get that far
      if (noExternal && _MERMAID_EXTERNAL.test(b.diagram)) {
        return `<pre>${escapeHtml(b.diagram)}</pre>`;
      }
      return renderMermaid(b.diagram, b.zoom, b.height);
    }));
    renderedDiagrams.forEach((svg, idx) => {
      const b = mermaidBlocks[idx];
      let blockHtml = svg;
      if (b.label !== null || b.caption !== null) {
        let merNum = null;
        if (b.label !== null) {
          if (b.label in codeLabelNumbers) {
            merNum = codeLabelNumbers[b.label]; // duplicate → first occurrence
          } else {
            const g = globalLabels['code:' + b.label];
            if (g && g.kind === 'code') {
              merNum = g.num; // saved label → exact global number
            } else if (slideMode) {
              const sl = slidesLabels['code:' + b.label]; // typ-qualifiziert (s. slides-refmap)
              if (sl && sl.kind === 'code') {
                merNum = 'S' + sl.num; // slide-specific label → S number
              } else {
                slideCodeCount += 1;
                merNum = 'S' + (slidesMaxSCode + slideCodeCount); // unsaved
              }
            } else {
              codeFallbackCount += 1;
              merNum = codeFallbackBase + codeFallbackCount;
            }
            codeLabelNumbers[b.label] = merNum;
          }
        }
        let numHtml = '';
        if (merNum !== null) {
          const g = globalLabels['code:' + b.label];
          if (slideMode && g && g.kind === 'code') {
            const cid = (refMap && refMap.courseId) || _getCourseId() || '';
            numHtml =
              `<a class="aicampus-code-num-link" href="/courses/${cid}/script#code:${b.label}"` +
              ` title="${_('Go to the code in the lecture notes')}">${_c('Code')} ${merNum}</a>`;
          } else {
            numHtml = `${_c('Code')} ${merNum}`;
          }
        }
        const capParts = [];
        if (numHtml) capParts.push(numHtml);
        if (b.caption) capParts.push(renderCaptionRef(b.caption));
        const idAttr = b.label !== null ? ` id="code:${b.label}"` : '';
        blockHtml = `<figure class="aicampus-code-figure"${idAttr}>${blockHtml}` +
          `<figcaption>${capParts.join(': ')}</figcaption></figure>`;
      }
      html = html.replace(`%%MERmaid_BLOCK_${idx}%%`, blockHtml.replace(/\$/g, '$$$$'));
    });
  }

  // Live-update cache bust (see _mediaBustPass): changed applet → ?v=<ts>
  html = _mediaBustPass(html);
  if (noExternal) html = _stripExternal(html);
  targetElement.innerHTML = `<div class="markdown-preview">${html}</div>`;
  // Over-wide tables (many columns): horizontal scroll area with a
  // subtle, narrow scrollbar (CSS .aicampus-table-scroll, main.css) —
  // the table scrolls in x (trackpad/mouse wheel/touch), instead of sticking out of the
  // container/slide edge. hljs-ln (code line numbers)
  // table excluded: it belongs to the <pre> layout.
  targetElement.querySelectorAll('.markdown-preview table:not(.hljs-ln)').forEach((tbl) => {
    const wrap = document.createElement('div');
    wrap.className = 'aicampus-table-scroll';
    tbl.parentNode.insertBefore(wrap, tbl);
    wrap.appendChild(tbl);
  });
  _cleanupBlockArtifacts(targetElement);
  if (slideMode) _applyFragmentMarkers(targetElement);
  // Code LaTeX (e.g. pseudo-code): in the script apply directly to the final DOM;
  // in slides only AFTER Reveal's highlight pass (see aicampusWireCodeMath).
  // Script: line numbers + width auto-fit like in slides (there
  // the Reveal highlight plugin or slides.js takes over). Before
  // applyCodeMath: lineNumbersBlock rebuilds innerHTML.
  if (!slideMode) {
    targetElement.querySelectorAll('.markdown-preview pre > code.hljs').forEach((code) => {
      if (typeof hljs !== 'undefined' && typeof hljs.lineNumbersBlock === 'function' && code.textContent.trim()) {
        hljs.lineNumbersBlock(code, { singleLine: true });
      }
    });
    applyCodeMath(targetElement);
    // Width auto-fit (zoom=auto): code blocks + display formulas without
    // fixed zoom (= without inline font from the renderer)
    if (_widthFitObserver) {
      targetElement.querySelectorAll('.markdown-preview :is(pre, .katex-display)').forEach((el) => {
        if (!el.style.getPropertyValue('font-size')) _widthFitObserver.observe(el);
      });
    }
  }
  if (sourceLines) _applySrcLineMarkers(targetElement);
  if (taskMcRefs.length && window.aicampusTaskMc) window.aicampusTaskMc.hydrate(targetElement);
  if (taskAppletRefs.length && window.aicampusTaskApplet) window.aicampusTaskApplet.hydrate(targetElement);
  if (userRefs.length && window.aicampusUserMentions) window.aicampusUserMentions.hydrate(targetElement);
}

// {zoom=auto} in the script: shrink too-wide code (the <pre> scrolls, the <code>
// is max-content wide) or too-wide display formulas (.katex-display,
// overflow-x) via font size until they fit. The
// ResizeObserver also fires when a collapsed chapter becomes visible
// (0 → width) and on window resize; only width changes count
// (the own font change only changes the height → no loop).
// Batch over all elements: first all reads, then all writes per round →
// one layout per round instead of one per element (chapter with hundreds of
// display formulas: otherwise layout thrashing).
function _fitWidths(els) {
  els.forEach((el) => el.style.removeProperty('font-size'));
  // Step at least 1 % (glyph widths round → mini steps ineffective)
  let todo = els;
  for (let i = 0; i < 6 && todo.length; i++) {
    const m = todo
      .map((el) => [el, el.clientWidth, el.scrollWidth])
      .filter(([, cw, sw]) => cw > 0 && sw > cw + 1)
      .map(([el, cw, sw]) => [el, Math.floor(parseFloat(getComputedStyle(el).fontSize) * Math.min(cw / sw, 0.99) * 100) / 100]);
    m.forEach(([el, fs]) => el.style.setProperty('font-size', fs + 'px', 'important'));
    todo = m.map(([el]) => el);
  }
  const fits = els.filter((el) => el.nodeName !== 'PRE').map((el) => [el, el.clientWidth > 0 && el.scrollWidth <= el.clientWidth + 1]);
  fits.forEach(([el, ok]) => {
    if (ok) el.style.setProperty('overflow-x', 'hidden', 'important');
    else el.style.removeProperty('overflow-x');
  });
}
// Formula with zoom=auto fits (up to ≤1px remainder): turn off x scroll. KaTeX
// boxes often overhang subpixel (scrollWidth rounds that away) → otherwise a
// scrollbar for a fraction of a pixel stays. Also from slides.js.
function aicampusClipResidual(el) {
  if (el.clientWidth > 0 && el.scrollWidth <= el.clientWidth + 1) el.style.setProperty('overflow-x', 'hidden', 'important');
  else el.style.removeProperty('overflow-x');
}
const _widthFitObserver = typeof ResizeObserver !== 'undefined'
  ? new ResizeObserver((entries) => _fitWidths(entries
      .filter((e) => {
        const w = Math.round(e.contentRect.width);
        if (e.target.__fitW === w) return false;
        e.target.__fitW = w;
        return true;
      })
      .map((e) => e.target)))
  : null;
// KaTeX/code webfonts often load only AFTER the first fit (requested by the
// rendering) → different glyph widths, but same box width → the
// ResizeObserver does not fire. Therefore refit everything after every font load.
if (_widthFitObserver && document.fonts && document.fonts.addEventListener) {
  document.fonts.addEventListener('loadingdone', () => {
    _fitWidths([...document.querySelectorAll('.markdown-preview :is(pre, .katex-display)')]
      .filter((el) => el.__fitW !== undefined));
  });
}

// (sourceLines) Insert line markers before every top-level block:
// marked tokens have no line info (no token.map in v14), but are
// gapless source substrings (token.raw; lexer: src = src.substring(raw.length))
// → position walk over the token stream. norm = text with the same
// normalization as marked (_Lexer.lex: \r\n|\r→\n; blockTokens: leading tabs
// → 4 spaces); norm line k = original line k (the normalization changes
// no line count). Marker = <div> on its own line (1st line ends with
// ">" + line break → marked HTML block), separated from the following block by a blank line.
// Continuation lines of multi-line paragraphs (list items,
// normal paragraphs) additionally get an empty inline span (sq-subline):
// the block marker covers only the first block line.
// → _applySrcLineMarkers at the end.
function _insertSrcLineMarkers(text, lines, lineOffset, tables) {
  const tokens = marked.lexer(text, { breaks: false, gfm: true });
  const norm = text.replace(/\r\n|\r/g, '\n')
                   .replace(/^( *)(\t+)/gm, (m, l, t) => l + '    '.repeat(t.length));
  const lineOff = [0];
  for (let i = 0; i < norm.length; i++) if (norm[i] === '\n') lineOff.push(i + 1);
  const subLine = (l) => (lines[l] != null ? lines[l] : 0) + lineOffset;
  const lineAt = (pos) => {
    let l = 0;
    while (lineOff[l + 1] !== undefined && lineOff[l + 1] <= pos) l++;
    return l;
  };
  // Pass 1: collect marker positions — block markers (first line of each
  // block) + line markers (continuation lines of multi-line paragraphs,
  // e.g. list item across two source lines): without them
  // double-click/scroll sync would only reach the first line of the block.
  const marks = []; // { pos, html }
  const addLineMarks = (start, end, firstLine) => {
    for (let j = firstLine + 1; j <= lineAt(end - 1); j++) {
      let p = lineOff[j];
      const e2 = lineOff[j + 1] !== undefined && lineOff[j + 1] <= end
        ? lineOff[j + 1] - 1 : end;
      while (p < e2 && norm[p] === ' ') p++; // indentation stays before the marker
      if (p < e2) marks.push({
        pos: p,
        // Empty, zero-width span (do NOT wrap content: marked does not parse
        // markdown inside inline HTML → **bold** would break
        // apart). Top = position of the line; that is enough for the scroll sync.
        // _applySrcLineMarkers sets data-src-line on the DOM.
        html: `\u003cspan class="sq-subline" data-line="${subLine(j)}"\u003e\u003c/span\u003e`,
      });
    }
  };
  let cursor = 0;
  let line = 0;
  // -1 (not 0): a block at position 0 (first line) must also
  // get a marker — with 0 the guard "off > lastPos" fails.
  let lastPos = -1;
  for (const tok of tokens) {
    const raw = tok.raw;
    // Contiguity check: if it fails, our norm deviates from
    // marked's internal one → to be safe, no markers at all.
    if (typeof raw !== 'string' || !norm.startsWith(raw, cursor)) return text;
    if (tok.type !== 'space') {
      while (lineOff[line + 1] !== undefined && lineOff[line + 1] <= cursor) line++;
      const off = lineOff[line];
      if (off > lastPos) {
        const n = subLine(line);
        // Finer lines within a block (data-sub): marked lexes
        // a whole list/table as ONE token — without sub-lines
        // double-click/scroll sync would always hit only the block's first
        // line. Format "l1,l2,..." (same numbering as data-line);
        // _applySrcLineMarkers distributes them to <li> or <tr>.
        let sub = '';
        if (tok.type === 'list' && tok.items && tok.items.length) {
          // Item raws tile list.raw gaplessly (only the last item
          // is trimEnd'ed — its start position stays exact) →
          // prefix sum over the item raws = start line per item.
          const parts = [];
          let o = cursor;
          for (const it of tok.items) {
            const l = lineAt(o);
            parts.push(subLine(l));
            // Multi-line item (pure single paragraph) → continuation lines
            // addressable. Items with embedded blocks (nested
            // lists, code …) stay unmarked — first line counts.
            // (marked: item content is token type "text", not "paragraph".)
            if (it.tokens && it.tokens.length === 1 &&
                (it.tokens[0].type === 'text' || it.tokens[0].type === 'paragraph')) {
              addLineMarks(o, o + it.raw.length, l);
            }
            o += it.raw.length;
          }
          sub = parts.join(',');
        } else if (tok.type === 'table') {
          // GFM: header row, separator row, then exactly one
          // source line per row → header = line, row i = line+2+i.
          const parts = [subLine(line)];
          for (let i = 0; i < tok.rows.length; i++) parts.push(subLine(line + 2 + i));
          sub = parts.join(',');
        } else if (tok.type === 'paragraph' && tables && tables.length) {
          // Captioned table: the pipeline has already extracted "table blocks +
          // label line" into %%TAB_N%% (one line)
          // → marked sees NO table token. Per-line mapping was captured in 1j2
          // as tbl.rows (original lines: header, separator, data).
          const t = /^%%TAB_(\d+)%%$/.exec(tok.text.trim());
          const tbl = t && tables[t[1]];
          if (tbl && tbl.rows && tbl.rows.length) {
            // sub format like the native table token: [header, data…] —
            // the separator row (index 1) has no <tr> → omit.
            const parts = [tbl.rows[0]];
            for (let i = 2; i < tbl.rows.length; i++) parts.push(tbl.rows[i]);
            sub = parts.map((r) => r + lineOffset).join(',');
          }
        } else if (tok.type === 'paragraph') {
          // Multi-line paragraph → continuation lines addressable
          // (like for list items).
          addLineMarks(cursor, cursor + raw.length, line);
        }
        marks.push({
          pos: off,
          html: `\u003cdiv class="sq-slm" data-line="${n}"${sub ? ` data-sub="${sub}"` : ''}\u003e\n\u003c/div\u003e\n\n`,
        });
        lastPos = off;
      }
    }
    cursor += raw.length;
  }
  marks.sort((a, b) => a.pos - b.pos);
  // Pass 2: copy norm and insert markers at the positions.
  let out = '';
  let i = 0;
  for (const mk of marks) {
    if (mk.pos < i) return text; // defensive: order broken → without markers
    out += norm.slice(i, mk.pos) + mk.html;
    i = mk.pos;
  }
  return out + norm.slice(i);
}

// (sourceLines) Marker → data-src-line: every marker sits directly before the
// block whose start line it carries — also nested (e.g. in
// box bodies; the block in between is placed by the HTML parser as
// sibling of the marker). Runs at the VERY end, after
// _cleanupBlockArtifacts (empty <p> fragments are gone by then).
function _applySrcLineMarkers(root) {
  for (const m of root.querySelectorAll('.sq-slm')) {
    const el = m.nextElementSibling;
    if (el) {
      el.dataset.srcLine = m.dataset.line;
      // Distribute sub-lines (list items / table rows) onto the children,
      // so that double-click/scroll sync can
      // resolve finely within the block.
      const sub = m.dataset.sub;
      if (sub) {
        const subLines = sub.split(',').map(Number);
        if (el.tagName === 'UL' || el.tagName === 'OL') {
          const lis = el.children; // only <li>
          for (let i = 0; i < subLines.length; i++) {
            if (!lis[i]) break;
            lis[i].dataset.srcLine = subLines[i];
          }
        } else {
          // Table (possibly wrapped in .aicampus-table-scroll).
          // subLines[0] = header row, subLines[1+i] = data row i; empty
          // theads are removed (_stripEmptyTableHead) — the tbody
          // indexing (i+1) is correct in both cases.
          const tbl = el.tagName === 'TABLE' ? el : el.querySelector('table');
          if (tbl) {
            const theadTr = tbl.querySelector('thead > tr');
            if (theadTr) theadTr.dataset.srcLine = subLines[0];
            const bodyTrs = tbl.querySelectorAll('tbody > tr');
            for (let i = 0; i + 1 < subLines.length; i++) {
              if (!bodyTrs[i]) break;
              bodyTrs[i].dataset.srcLine = subLines[i + 1];
            }
          }
        }
      }
    }
    m.remove();
  }
  // Line markers (continuation lines of multi-line paragraphs/list items):
  // empty span stays as inline target for the scroll sync (top =
  // position of the line).
  for (const s of root.querySelectorAll('.sq-subline')) {
    s.dataset.srcLine = s.dataset.line;
    s.removeAttribute('data-line');
    s.classList.remove('sq-subline');
  }
}

// Clean up byproducts: figure/applet/code/taskbox/table placeholders
// are inline tokens. marked renders with standard markdown (breaks:false):
// a line break in the source without a blank line just becomes whitespace, i.e.
// a token in the middle of text lines sits INLINE in the same <p> as the
// surrounding text. On restore the block HTML of the token replaces the token
// in the <p>; when parsing innerHTML, <figure>/<pre>/<div> close the surrounding
// <p> IMPLICITLY (HTML parser rule), so that (a) a <p> remainder with text before the
// block remains and (b) the following text (incl. inline elements like
// <code>/KaTeX spans) ends up as direct children of .markdown-preview.
// Cleanup:
//   (1) remove top-level <br>,
//   (2) wrap running inline runs (text + inline rendered elements) in
//       ONE <p> — if every text node got its own <p>,
//       the sentence would break at the inline elements (wrong
//       line breaks around formulas/`<code>`),
//   (3) remove empty top-level <p>,
//   (4) remove trailing <br> at the end of a <p> if a block element follows (across
//       whitespace) (e.g. manual
//       line break via 2 spaces directly before the token line).
// Legitimate <br> (e.g. in lists or between two lines of the same
// paragraph) never sit as direct child of the preview and are kept.
function _cleanupBlockArtifacts(root) {
  const clean = (mp) => {
    // (1) Remove top-level <br>
    for (const br of Array.from(mp.querySelectorAll(':scope > br'))) br.remove();

    // (2) Group top-level inline runs into <p>.
    // Tag-based instead of getComputedStyle: at render time the
    // Reveal sections are still detached (or display:none) — for non-
    // attached elements getComputedStyle returns no resolved
    // values (display="" → no "inline") → inline elements stayed
    // ungrouped and paragraphs fell apart (only in the script, where the container
    // is in the DOM, did the computed-style variant work).
    const isBlockTag = /^(?:P|DIV|PRE|FIGURE|TABLE|UL|OL|BLOCKQUOTE|H[1-6]|HR|SECTION|ARTICLE|ASIDE|DETAILS|FORM|FIELDSET|BR|VIDEO|AUDIO|IFRAME)$/;
    const isInlineEl = (node) =>
      node.nodeType === Node.ELEMENT_NODE && !isBlockTag.test(node.tagName);
    let run = [];
    const flush = () => {
      if (!run.length) return;
      const p = document.createElement('p');
      mp.insertBefore(p, run[0]);
      for (const n of run) p.appendChild(n);
      run = [];
    };
    for (const node of Array.from(mp.childNodes)) {
      if (node.nodeType === Node.TEXT_NODE) {
        // Whitespace text without active run: invisible → leave alone.
        if (node.textContent.trim() || run.length) run.push(node);
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        if (isInlineEl(node)) run.push(node);
        else flush();
      }
    }
    flush();

    // (3) Remove empty top-level <p>
    for (const p of Array.from(mp.querySelectorAll(':scope > p'))) {
      if (!p.childElementCount && !p.textContent.trim()) p.remove();
    }

    // (4) Remove trailing <br> at the <p> end if a block element
    // follows (e.g. manual line break via 2 spaces directly before
    // the token line — no intentional spacing).
    const isBlockEl = (el) => !!(el && isBlockTag.test(el.tagName));
    for (const p of Array.from(mp.querySelectorAll(':scope > p'))) {
      let sib = p.nextSibling;
      while (sib && sib.nodeType === Node.TEXT_NODE && !sib.textContent.trim()) {
        sib = sib.nextSibling;
      }
      if (!sib || sib.nodeType !== Node.ELEMENT_NODE || !isBlockEl(sib)) continue;
      while (p.lastChild) {
        const n = p.lastChild;
        if (n.nodeType === Node.ELEMENT_NODE && n.tagName === 'BR') {
          n.remove();
        } else if (n.nodeType === Node.TEXT_NODE && !n.textContent.trim()) {
          n.remove();
        } else {
          break;
        }
      }
    }
  };
  root.querySelectorAll('.markdown-preview').forEach(clean);
}

// Unlabeled media (6a2/6a3): {#fragment…}/{#aaid:…} as attributes on the
// outermost element (<figure> or <img>/<video>/<iframe>/zoom <span>) —
// no additional wrapper, the layout stays as without fragment.
function _withFragAttrs(html, f) {
  let at = '';
  if (f.frag) at += ` data-frag="${f.frag.type}"${f.frag.id ? ` data-frag-id="${f.frag.id}"` : ''}`;
  if (f.aaid) at += ` data-id="${f.aaid}"`;
  return at ? html.replace(/^<(\w+)/, (m) => m + at) : html;
}

// Resolve fragment markers (Reveal): {#fragment}, {#fragment:id} (ID group),
// {#Fragment} (gate), {#aaid:label} (auto-animate element ID → data-id) and
// \htmlClass{fragment…} in formulas (see _katexFragRewrite). The sentinel is
// an inline <span> that marked embeds into the next block element;
// eq/fig already carry data-frag/data-id from the restore phase. Phases:
//   1: sentinel → surrounding block element (p/li/h*/pre/…) as host
//      (data-frag/data-frag-id or data-id copied from the span to the host;
//      special cases: empty <p> after code block, marker directly in the wrapper).
//   1b: mark \htmlClass{fragment…} spans in rendered formulas as fragment
//      hosts (group/normal from the ID class) — the inert
//      aicampus-katex-frag* classes are removed, "enclosing" stays.
//   2: collect all [data-frag] elements + top-level elements of the slide (direct
//      children of the .markdown-preview wrappers, for boxes/column rows the
//      wrapper <div>) in document order.
//   3: assign Reveal data-fragment-index (same index = shown
//      simultaneously): ID groups share the step of the first
//      occurrence; a gate ("reveal") gets a new step, and
//      ALL subsequent content of the slide (document order) without
//      its own fragment before it gets the same step — explicit
//      fragments after the gate are thus "swallowed" by the gate
//      (a later gate trumps an earlier one).
//   4: remove data-frag* attributes ("fragment" class + index stay;
//      data-id stays — it is Reveal's auto-animate matching key).
function _applyFragmentMarkers(container) {
  const blockRe = /^(P|LI|H[1-6]|PRE|BLOCKQUOTE|FIGURE|TABLE|DIV)$/;
  const isPreviewWrap = (el) => el && el.classList && el.classList.contains('markdown-preview');

  // Phase 1: resolve sentinel (fragments + auto-animate IDs)
  container.querySelectorAll('span.aicampus-frag-marker, span.aicampus-aaid-marker').forEach((span) => {
    const isAaid = span.classList.contains('aicampus-aaid-marker');
    const fragType = span.getAttribute('data-frag') || 'normal';
    const fragId = span.getAttribute('data-frag-id');
    const aaid = span.getAttribute('data-aaid');
    let el = span.parentElement;
    while (
      el &&
      el !== container &&
      !isPreviewWrap(el) &&
      !blockRe.test(el.tagName) &&
      !el.classList.contains('aicampus-equation')
    ) {
      el = el.parentElement;
    }
    let host = el && el !== container && !isPreviewWrap(el) ? el : null;
    // Empty <p> directly after a block (e.g. code block): marker → block before it
    if (host && host.tagName === 'P' && !host.textContent.trim() && host.previousElementSibling) {
      host = host.previousElementSibling;
    }
    // Loose list (blank lines between bullets): marked wraps the text in
    // <li><p>…</p>. Marker in the first paragraph → the <li> itself is the host,
    // otherwise the bullet (::marker) would be visible prematurely.
    if (host && host.tagName === 'P' && host.parentElement &&
        host.parentElement.tagName === 'LI' && host.parentElement.firstElementChild === host) {
      host = host.parentElement;
    }
    if (!host) {
      // Marker sits directly in the wrapper (code block without blank line): take the previous
      // block element, possibly skipping an intervening <br>.
      let sib = span.previousElementSibling;
      while (sib && sib.tagName === 'BR') sib = sib.previousElementSibling;
      host = sib && blockRe.test(sib.tagName) ? sib : null;
    }
    if (host) {
      if (isAaid) {
        // Auto-animate element ID (stays permanently, see phase 4 comment)
        host.setAttribute('data-id', aaid);
      } else {
        host.setAttribute('data-frag', fragType);
        if (fragId) host.setAttribute('data-frag-id', fragId);
      }
    }
    // Remove again a <br> (manual line break) separated from the sentinel
    if (span.previousElementSibling && span.previousElementSibling.tagName === 'BR') {
      span.previousElementSibling.remove();
    }
    span.remove();
  });

  // Phase 1b: \htmlClass{fragment…} in formulas (rewritten via _katexFragRewrite to
  // aicampus-katex-frag(-id-<label>), see renderLatex*): mark the
  // spans as fragment hosts (ID → group), remove inert classes
  // — from phase 2 on they behave like any [data-frag] element.
  container.querySelectorAll('span.aicampus-katex-frag').forEach((span) => {
    let fragId = null;
    for (const c of span.classList) {
      if (c.startsWith('aicampus-katex-fragid-')) fragId = c.slice('aicampus-katex-fragid-'.length);
    }
    span.classList.remove('aicampus-katex-frag');
    if (fragId) span.classList.remove('aicampus-katex-fragid-' + fragId);
    span.setAttribute('data-frag', fragId ? 'group' : 'normal');
    if (fragId) span.setAttribute('data-frag-id', fragId);
    // Marker for phase 2b (visual reading order within the
    // equation), removed again in phase 4.
    span.setAttribute('data-aicampus-katexfrag', '');
  });

  // Phase 2: fragment elements + top-level elements, document order
  const fragEls = Array.from(container.querySelectorAll('[data-frag]'));
  if (fragEls.length === 0) return;
  const allEls = _collectFragmentEls(container, fragEls);

  // Phase 2b: KaTeX fragments in visual reading order (see helper).
  // On first render the Reveal sections are still display:none (rects=0)
  // → no-op; aicampusResortFragments() does it once more later.
  _visualKatexRunSort(allEls);

  // Phase 3: step indices
  _assignFragmentSteps(allEls);

  // Phase 4: the markers data-frag/data-frag-id/data-aicampus-katexfrag
  // deliberately stay: aicampusResortFragments() (slides.js calls it
  // on ready/slidechanged or with ?print-pdf) runs the same
  // derivation again once the slide is laid out, and needs them.
}

// Collect fragment elements + top-level elements of the .markdown-preview blocks in
// document order (the gate logic in _assignFragmentSteps
// needs the top-level elements).
//
// Two extensions of the stream:
// - .aicampus-slide-body (renderSlideInto wraps everything after the heading
//   in it) is replaced by its CHILDREN — otherwise every "following
//   element" would sit in a single wrapper that a gate can never swallow
//   (it contains [data-frag]).
// - UL/OL contribute their LI elements to the stream: a gate on a
//   bullet ({#Fragment}) swallows the following bullets of the list.
function _collectFragmentEls(container, fragEls) {
  const topLevel = [];
  container.querySelectorAll('.markdown-preview').forEach((mp) => {
    Array.from(mp.children).forEach((c) => {
      if (c.classList && c.classList.contains('aicampus-slide-body')) {
        Array.from(c.children).forEach((k) => topLevel.push(k));
      } else {
        topLevel.push(c);
      }
    });
  });
  const stream = [];
  topLevel.forEach((el) => {
    stream.push(el);
    if (el.tagName === 'UL' || el.tagName === 'OL') {
      Array.from(el.children).forEach((li) => {
        if (li.tagName === 'LI') stream.push(li);
      });
    }
  });
  const allEls = [...new Set([...fragEls, ...stream])];
  allEls.sort((a, b) => {
    const pos = a.compareDocumentPosition(b);
    if (pos & Node.DOCUMENT_POSITION_FOLLOWING) return -1;
    if (pos & Node.DOCUMENT_POSITION_PRECEDING) return 1;
    return 0;
  });
  return allEls;
}

// Sort KaTeX fragment elements in visual reading order.
// KaTeX renders e.g. \underbrace{a+b}_{c} as munder vlist in which the
// subscript cell comes BEFORE the main cell in the DOM — the step numbers
// would otherwise be assigned c→a→b instead of a→b→c. Therefore ONLY consecutive
// katex-frag elements of the same equation (same .katex root) are re-sorted by
// bounding box (top, then left; tolerance 2px). Stable sort
// keeps DOM order on ties. Not globally visual: would e.g.
// break the column order of a column row. Unlaid-out slides
// (rects=0) → no-op.
function _visualKatexRunSort(allEls) {
  for (let i = 0; i < allEls.length; ) {
    const first = allEls[i];
    if (!first.hasAttribute('data-aicampus-katexfrag')) { i++; continue; }
    const root = first.closest ? first.closest('.katex') : null;
    let j = i + 1;
    while (
      j < allEls.length &&
      allEls[j].hasAttribute('data-aicampus-katexfrag') &&
      root && allEls[j].closest && allEls[j].closest('.katex') === root
    ) j++;
    if (j - i > 1) {
      const run = allEls.slice(i, j).map((el) => ({ el, r: el.getBoundingClientRect() }));
      run.sort((x, y) => {
        const dTop = x.r.top - y.r.top;
        if (Math.abs(dTop) > 2) return dTop; // first by row
        const dLeft = x.r.left - y.r.left;
        if (Math.abs(dLeft) > 2) return dLeft; // then by column
        return 0; // Tie → DOM-Order (stabil)
      });
      run.forEach((item, k) => { allEls[i + k] = item.el; });
    }
    i = j;
  }
  return allEls;
}

// Assign fragment step indices (gate logic + ID groups).
function _assignFragmentSteps(allEls) {
  let nextStep = 0;
  let activeGateStep = null;
  const idToStep = {};
  for (const el of allEls) {
    const fragType = el.getAttribute('data-frag');
    const fragId = el.getAttribute('data-frag-id');
    // A top-level element WITHOUT marker is only fragmented if the
    // gate swallows it and NO fragment element inside it determines its own
    // (earlier) step.
    const becomesFrag = fragType !== null ||
      (activeGateStep !== null && !el.querySelector('[data-frag]'));
    if (!becomesFrag) continue;

    let step;
    if (fragType === 'reveal') {
      step = nextStep++; // gate: own new step
      activeGateStep = step;
    } else if (activeGateStep !== null) {
      step = activeGateStep; // swallowed by the gate (also with own marker)
    } else if (fragId && fragId in idToStep) {
      step = idToStep[fragId]; // ID group: step of the first occurrence
    } else {
      step = nextStep++;
    }
    if (fragId && !(fragId in idToStep)) idToStep[fragId] = step;
    el.setAttribute('data-fragment-index', String(step));
    el.classList.add('fragment');
  }
}

// Re-derive fragment steps once the container (slide) is laid out.
// On first render the Reveal sections are still display:none
// (Reveal CSS), so the visual run sorting (KaTeX underbraces)
// can only be a no-op there. slides.js (wireKatexFragmentResort) calls this
// on Reveal's ready/slidechanged (presentation/preview) and — in ?print-pdf
// mode — synchronously as soon as html.print-pdf is set (even before
// Reveal's setupPDF fragment pagination). Sets the same attributes/classes
// as the first pass (idempotent).
function aicampusResortFragments(container) {
  if (!container || !container.querySelectorAll) return;
  const fragEls = Array.from(container.querySelectorAll('[data-frag]'));
  if (fragEls.length === 0) return;
  _assignFragmentSteps(_visualKatexRunSort(_collectFragmentEls(container, fragEls)));
}

// Fragment type from the marker syntax: {#Fragment} / {#Fragment:id} (capitalized) =
// gate (all following content is shown with the gate; the
// ID allows further elements {#fragment:id} to share the same step),
// {#fragment:id} = ID group, {#fragment} = normal.
function _fragType(fchar, id) {
  if (fchar === 'F') return 'reveal';
  return id ? 'group' : 'normal';
}

// Escape HTML special characters to prevent XSS in error messages
function escapeHtml(str) {
  return str
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ─── Xref/citations IN formulas (restore steps 5/6 of renderMarkdown) ──
// KaTeX text-mode special characters → escape commands (single pass; sources
// are only plain link texts, no double escape). Only needed for the
// link TEXT — the URL group of \href is parsed raw by KaTeX.
const _TEX_TEXT_ESCAPES = {
  '\\': '\\textbackslash', '&': '\\&', '%': '\\%', '$': '\\$', '#': '\\#',
  '_': '\\_', '{': '\\{', '}': '\\}', '~': '\\textasciitilde',
  '^': '\\textasciicircum', "'": '\\textquotesingle', '"': '\\textquotedbl',
};
const _texSafeText = (s) =>
  String(s).replace(/[\\&%$#_{}~^"']/g, (c) => _TEX_TEXT_ESCAPES[c]);

// KaTeX commands whose {} argument is parsed in TEXT mode: there
// the \href link is emitted bare (allowedInText) and thus inherits the
// surrounding font (bold caption stays bold).
const _MATH_TEXT_CMDS = new Set([
  'text', 'mbox', 'textrm', 'textit', 'textbf', 'textsc', 'texttt',
  'xleftarrow', 'xrightarrow',
]);

// Is position pos in the LaTeX string in TEXT mode? Backward
// scan: inner open group = FIRST non-escaped { at bracket depth
// 0 (previously closed groups cancel out via depth), the command
// name before the { decides the mode (_MATH_TEXT_CMDS); everything
// else (no group, math groups like x_{…}) = math mode.
function _mathXrefInText(latex, pos) {
  let depth = 0;
  for (let i = pos - 1; i >= 0; i -= 1) {
    const c = latex[i];
    const escaped = i > 0 && latex[i - 1] === '\\';
    if (c === '}' && !escaped) {
      depth += 1;
    } else if (c === '{' && !escaped) {
      if (depth > 0) { depth -= 1; continue; }
      let j = i - 1;
      while (j >= 0 && /[ \t]/.test(latex[j])) j -= 1;
      if (j >= 0 && /[a-zA-Z]/.test(latex[j])) {
        let k = j;
        while (k >= 0 && /[a-zA-Z]/.test(latex[k])) k -= 1;
        return _MATH_TEXT_CMDS.has(latex.slice(k + 1, j + 1));
      }
      return false;
    }
  }
  return false;
}

// Inject xref attributes into ALL \href anchors of the KaTeX HTML (the same
// URL may occur multiple times in a formula → all occurrences, each URL only
// once): class="aicampus-xref" (style + hover preview as in running text),
// data-xref-tip (preview) and for citations data-refkey (slides.js:
// click → auto sources slide + flash).
function _injectMathRefKeys(texHtml, refs) {
  let out = texHtml;
  const done = new Set();
  for (const r of refs) {
    if (done.has(r.url)) continue;
    done.add(r.url);
    let attrs = '';
    if (r.key) attrs += ` data-refkey="${r.key}"`;
    if (r.tip) {
      attrs += ` data-xref-tip="${JSON.stringify(r.tip).replace(/&/g, '&amp;').replace(/"/g, '&quot;')}"`;
    }
    // KaTeX may already set class (e.g. "mtight" in sub-/superscripts)
    // BEFORE href → merge, otherwise the browser ignores the second class.
    const esc = r.url.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    out = out.replace(
      new RegExp(`<a(?: class="([^"]*)")? href="${esc}"`, 'g'),
      (m, cls) => `<a class="${cls ? cls + ' ' : ''}aicampus-xref" href="${r.url}"${attrs}`,
    );
  }
  return out;
}

// Sanitize LaTeX input to prevent HTML/JS injection.
function sanitizeLatex(latex) {
  let prev = '';
  while (prev !== latex) {
    prev = latex;
    latex = latex.replace(/\[HTML\][\s\S]*?\[TeX\]/gi, '');
  }
  latex = latex.replace(/\[HTML\]/gi, '').replace(/\[TeX\]/gi, '');
  latex = latex.replace(/<\/?script[\s>][^>]*>/gi, '');
  latex = latex.replace(/<\s*[a-zA-Z][^>=]*=[^>]*>/gi, '');
  // @ xref/citation tokens in formulas on render paths WITHOUT refmap
  // (hover tooltips, code formulas): → literal "? kind:label" as upright
  // text instead of KaTeX error (@ is undefined). The main path (steps 5/6)
  // converts the tokens into \href links beforehand → no effect there.
  latex = latex.replace(
    /@(eq|fig|code|box|tab|sec|kap|bibentry|citep|citet|cite|task|profile):([\p{L}0-9_-]+)/gu,
    (m, kind, label) => `\\text{? ${_texSafeText(kind + ':' + label)}}`,
  );
  return latex;
}

function renderLatexBlock(latex) {
  try {
    return katex.renderToString(_katexFragRewrite(sanitizeLatex(latex)), {
      displayMode: true,
      throwOnError: false,
      trust: _katexTrust,
    });
  } catch (e) {
    return `<pre class="text-red-500 bg-red-50 p-2 rounded">KaTeX Error: ${escapeHtml(e.message)}</pre>`;
  }
}

function renderLatexInline(latex) {
  try {
    return katex.renderToString(_katexFragRewrite(sanitizeLatex(latex)), {
      displayMode: false,
      throwOnError: false,
      trust: _katexTrust,
    });
  } catch (e) {
    return `<span class="text-red-500">\(${escapeHtml(latex)}\)</span>`;
  }
}

// ─── Caption/code math & subfigure helpers ──────────────────────────────
// Render $…$ pairs in captions (figure/code/table/subfigure/box).
// Captions are short texts → here (unlike in running text) ALL
// $ pairs are rendered as formulas; the rest is HTML-escaped.
// Citation link HTML (running text AND figure captions, see renderCaptionRef):
// @cite → superscript "[N]", @citet → "Author (Year)", @citep → "(Author, Year)";
// unknown key → ❓ marker (as in running text). tipAttr = optional
// data-xref-tip attribute: the running-text path (6b) includes the $$ escape in the
// tip JSON itself (its html.replace eats one level); the caption path
// leaves the escaping to the figHtml level (6a: figHtml.replace(/\$/g,
// '$$$$')).
function _citeHtml(kind, label, r, href, tipAttr) {
  if (!r) {
    return `<span class="aicampus-xref-broken" title="${_('Unknown reference key — there is no such reference in the course')}">❓ ${kind}:${label}</span>`;
  }
  const a0 = (r.authors && r.authors.length)
    ? r.authors[0] + (r.authors.length > 3 ? ' et al.' : '')
    : '';
  const y = r.year || '';
  if (kind === 'cite') {
    return `<sup><a href="${href}" data-refkey="${label}" class="aicampus-xref aicampus-cite"${tipAttr}>[${r.num}]</a></sup>`;
  }
  if (kind === 'citet') {
    return `<a href="${href}" data-refkey="${label}" class="aicampus-xref"${tipAttr}>${escapeHtml(a0)}${y ? ' (' + escapeHtml(y) + ')' : ''}</a>`;
  }
  return `<a href="${href}" data-refkey="${label}" class="aicampus-xref"${tipAttr}>(${escapeHtml(a0)}${y ? ', ' + escapeHtml(y) : ''})</a>`;
}

function renderCaptionMath(text) {
  let out = '';
  let last = 0;
  const re = /\$([^$\n]+?)\$/g;
  let m;
  while ((m = re.exec(text)) !== null) {
    out += escapeHtml(text.slice(last, m.index)) + renderLatexInline(m[1].trim());
    last = m.index + m[0].length;
  }
  return out + escapeHtml(text.slice(last));
}

// Render caption text (ALL captions: figure/code/table/box + TOC):
// inline markdown (`code`, $…$ math, [text](URL), **bold**, *italic* /
// _italic_, ~~strikethrough~~) + with ctx additionally citations (@cite /
// @citet / @citep) and cross-references (@fig:/@eq:/@code:/@box:/@tab:/@sec:
// — and the legacy alias @kap:), as in running text (see resolveXrefHtml).
// Code/math/links/refs are first replaced by placeholders so that the
// emphasis regexes touch neither KaTeX HTML nor URLs (and *a $x$ b* works).
// ctx = captionCtx from renderMarkdown: { refMap, citedRefs, hrefFor,
// xrefFor, plainLinks }; without ctx no refs (box/code/table
// captions). Cited sources end up in ctx.citedRefs → bibliography
// (or auto sources slide in slides, which scans the raw alt text itself).
// xrefFor(kind, label) renders the xref HTML; if missing, the token
// stays as escaped text. Links: only http(s)/mailto/relative; with
// ctx.plainLinks (TOC lines are an <a> themselves) only the text — analogous to
// the xrefs (xrefTextHtml).
function renderCaptionRef(text, ctx) {
  if (text == null) return '';
  text = String(text);
  const parts = [];
  const ph = (html) => '\u0000' + (parts.push(html) - 1) + '\u0000';
  const restore = (str) => str.replace(/\u0000(\d+)\u0000/g, (_, i) => restore(parts[+i]));
  const md = (str) => _captionInlineMd(escapeHtml(str));
  const refs = (ctx && ctx.refMap && ctx.refMap.references) || {};
  text = text
    .replace(/`([^`\n]+)`/g, (_, c) => ph(`<code>${escapeHtml(c)}</code>`))
    .replace(/\$([^$\n]+?)\$/g, (_, l) => ph(renderLatexInline(l.trim())))
    .replace(/\[([^\[\]\n]+)\]\(([^()\s]+)\)/g, (_, lt, href) =>
      ph(!(ctx && ctx.plainLinks) && /^(https?:|mailto:|\/|#)/i.test(href)
        ? `<a href="${escapeHtml(href)}">${md(lt)}</a>`
        : md(lt)));
  if (ctx) {
    text = text.replace(/@(citep|citet|cite|fig|eq|code|box|tab|sec|kap):([\p{L}0-9_-]+)/gu, (all, kind, label) => {
      if (kind === 'cite' || kind === 'citet' || kind === 'citep') {
        const r = refs[label];
        if (r && ctx.citedRefs) ctx.citedRefs.push(r);
        return ph(_citeHtml(kind, label, r, ctx.hrefFor ? ctx.hrefFor(label) : '#', ''));
      }
      return ph(typeof ctx.xrefFor === 'function' ? ctx.xrefFor(kind, label) : escapeHtml(all));
    });
  }
  return restore(md(text));
}

// Emphasis on already HTML-escaped caption text (see renderCaptionRef).
// _italic_ only at word boundaries (snake_case stays literal).
function _captionInlineMd(s) {
  return s
    .replace(/\*\*(?=\S)(.+?)(?<=\S)\*\*/g, '<strong>$1</strong>')
    .replace(/~~(?=\S)(.+?)(?<=\S)~~/g, '<del>$1</del>')
    .replace(/\*(?=\S)([^*]+?)(?<=\S)\*/g, '<em>$1</em>')
    .replace(/(^|[^\p{L}0-9_])_(?=\S)([^_]+?)(?<=\S)_(?![\p{L}0-9_])/gu, '$1<em>$2</em>');
}

// Resolve xref as TEXT (without link) against the global refmap — for
// TOC lines, where the caption text itself sits in an <a> and an xref
// link would be a nested <a>. Shows exactly the same text as
// resolveXrefHtml (Eq. N / Fig. N a) / Ch. N / box type N / lock marker /
// ❓), only without anchor tag. labels = script-refmap.labels (kind-prefixed,
// see there); hiddenLabels = script-refmap.hiddenLabels (see there) → lock
// marker instead of ❓ for chapters that are not unlocked.
function xrefTextHtml(kindRaw, label, labels, hiddenLabels) {
  const kind = kindRaw === 'kap' ? 'sec' : kindRaw;
  const g = (labels || {})[kind + ':' + label];
  if (!g || g.kind !== kind) {
    const h = (hiddenLabels || {})[kind + ':' + label];
    if (h !== undefined) {
      return `<span class="aicampus-xref-locked" title="${_('Content not yet released')}">${escapeHtml(xrefLockedText(kind, h))} ${XREF_LOCKED_EYE}</span>`;
    }
    return `<span class="aicampus-xref-broken" title="${_('Unknown label — the referenced object is missing')}">❓ ${escapeHtml(kindRaw + ':' + label)}</span>`;
  }
  let text;
  if (kind === 'box') {
    text = boxTitle(g.type) + ' ' + g.num;
  } else if (g.chapter) {
    text = _c('Ch.') + ' ' + g.num;
  } else {
    text = kindPrefix(kind) + ' ' + g.num + (kind === 'fig' && g.sub ? ' ' + g.sub + ')' : '');
  }
  return escapeHtml(text);
}

// Code LaTeX heuristic: does a $…$ pair in code look like math?
// (backslash or math symbol) — otherwise shell variables like
// $HOME $USER stay literal (single letters like $i$ are ambiguous →
// are NOT rendered).
function _codeMathLooksLikeMath(latex) {
  return /\\|[{}^_()=+\-*\/<>≤≥≠∞∑∫√]/.test(latex);
}

// Resolve subfigure inner text (see 1e0) into [ {alt, src, height, label, …} ]:
// per medium ![Caption](src) + optionally UP TO SIX
// attribute blocks that contain ONLY {height=X} and/or {#fig:label} and — for
// videos — the playback attributes {autoplay=…}/{controls=…}/{loop=…}/
// {muted=…} (each token at most once, any order);
// gaps between the inners pure whitespace; ≥2 inners. Otherwise null
// (complex stays literal — mirrors the server side exactly, see
// _subfig_inners in services/fig_labels.py).
function _parseSubfigInners(innerText) {
  const inners = [];
  let rest = innerText;
  for (;;) {
    // Alt: up to two levels of brackets (parity: IMG_REF, see step 1e).
    const m = /^!\[((?:[^\[\]]|\[(?:[^\[\]]|\[[^\]]*\])*\])*)\]\(([^)\s!]+)\)/.exec(rest);
    if (!m) return null;
    rest = rest.slice(m[0].length);
    let height = null;
    let label = null;
    const vid = { autoplay: null, controls: null, loop: null, muted: null };
    for (let ti = 0; ti < 6; ti++) {
      const am = /^[ \t]*(?:\r?\n[ \t]*)?\{([^{}]*)\}/.exec(rest);
      if (!am) break;
      const tok = am[1].trim();
      rest = rest.slice(am[0].length);
      const sm = tok.match(/^#fig:([\p{L}0-9_-]+)$/u);
      const hm = tok.match(/^\.?height=([\d.]+)([a-z]*)$/);
      const vm = tok.match(/^\.?(autoplay|controls|loop|muted)=(true|false)$/i);
      if (sm) {
        if (label !== null) return null; // duplicate label
        label = sm[1];
      } else if (hm) {
        if (hm[2] !== '' && hm[2] !== 'px') return null;
        if (height !== null) return null; // Duplikat-Height
        height = parseFloat(hm[1]);
      } else if (vm && isVideoSrc(m[2])) {
        if (vid[vm[1]] !== null) return null; // Duplikat
        vid[vm[1]] = vm[2].toLowerCase() === 'true';
      } else {
        return null; // unbekanntes Token
      }
    }
    inners.push({ alt: m[1], src: m[2], height, label, ...vid });
    if (rest === '') break;
    const gm = /^[ \t\r\n]+/.exec(rest);
    if (!gm) return null; // not a pure-whitespace gap → invalid
    rest = rest.slice(gm[0].length);
  }
  return inners.length >= 2 ? inners : null;
}

// Code LaTeX (e.g. pseudo-code): render $…$ pairs in <pre><code> as inline formula
// — on the final DOM (AFTER syntax highlighting; hljs does not change
// textContent, only the spans → offsets stay valid).
//
// IMPORTANT: hljs likes to split pairs across several text nodes/spans — e.g.
// pseudo-code full of $ characters is auto-detected as Ruby ($x, $: … become
// hljs variable spans, $ at line end swallows the \n). Therefore
// node-based, deterministic replacement WITHOUT splitText and WITHOUT
// delete walk between nodes (both break on such span structures):
//   1. Collect all text nodes together with global offsets ONCE (before any
//      change).
//   2. Split each node at the math boundaries (pair start/end) of its range:
//      non-math sections stay text nodes in the original
//      (hljs) span → highlighting is preserved; math sections are
//      dropped — and at the pair START exactly ONE KaTeX span is inserted (in the
//      node containing the start; the pair is thus replaced exactly once
//      rendered).
// Pairs that do not look like math (see _codeMathLooksLikeMath) stay
// literal. Idempotent: rendered KaTeX contains no $ pairs.
function applyCodeMath(root) {
  root.querySelectorAll('pre code').forEach((code) => {
    const full = code.textContent;
    const re = /\$([^$\n]+?)\$/g;
    const pairs = [];
    let m;
    while ((m = re.exec(full)) !== null) {
      if (_codeMathLooksLikeMath(m[1])) {
        pairs.push({ a: m.index, b: m.index + m[0].length, latex: m[1].trim() });
      } else {
        re.lastIndex = m.index + 1; // no math pair → keep searching from the next $ position
      }
    }
    if (pairs.length === 0) return;

    const doc = code.ownerDocument;
    const nodes = [];
    let off = 0;
    const walker = doc.createTreeWalker(code, NodeFilter.SHOW_TEXT);
    let tn;
    while ((tn = walker.nextNode())) {
      nodes.push({ node: tn, start: off, end: off + tn.nodeValue.length });
      off += tn.nodeValue.length;
    }

    for (const t of nodes) {
      const node = t.node;
      if (!node.parentNode) continue; // defensive: no longer in the tree
      const text = node.nodeValue;
      // Boundaries = node edges + all pair boundaries inside the node
      const bounds = [t.start, t.end];
      for (const p of pairs) {
        if (p.a > t.start && p.a < t.end) bounds.push(p.a);
        if (p.b > t.start && p.b < t.end) bounds.push(p.b);
      }
      bounds.sort((x, y) => x - y);

      const parts = [];
      for (let i = 0; i + 1 < bounds.length; i++) {
        const a = bounds[i];
        const b = bounds[i + 1];
        if (a === b) continue;
        const inMath = pairs.some((p) => p.a <= a && a < p.b);
        if (inMath) {
          const starter = pairs.find((p) => p.a === a);
          if (starter) parts.push({ kind: 'math', latex: starter.latex });
          // The math text itself is dropped (replaced by the KaTeX span)
        } else {
          parts.push({ kind: 'text', text: text.slice(a - t.start, b - t.start) });
        }
      }

      const parent = node.parentNode;
      const ref = node.nextSibling;
      parent.removeChild(node);
      for (const part of parts) {
        let el;
        if (part.kind === 'text') {
          el = doc.createTextNode(part.text);
        } else {
          el = doc.createElement('span');
          el.className = 'aicampus-code-math';
          el.innerHTML = renderLatexInline(part.latex);
        }
        parent.insertBefore(el, ref);
      }
    }
  });
}

// Slide mode: Reveal's highlight plugin rebuilds all code blocks on
// initialization (hljs.highlightElement = innerHTML reset) → code LaTeX
// may only be set AFTER the highlight pass: hook "ready" (fires
// after plugin init). The source text (incl. $ pairs) is unchanged at that point
// (hljs only changes the spans).
// Afterwards refit slides with code: the initial auto-fit (fitSlides) ran
// BEFORE reveal.initialize() — without the line-number column (only built by the
// highlight plugin) and without code LaTeX → the width shrink ({.zoom=auto})
// was too tight, leaving residual x scroll.
function aicampusWireCodeMath(reveal) {
  reveal.on('ready', () => {
    const root = reveal.getRevealElement();
    applyCodeMath(root);
    if (typeof aicampusRefitSlideOf === 'function') {
      const seen = new Set();
      root.querySelectorAll('.slides section pre').forEach((pre) => {
        const sec = pre.closest('section');
        if (!seen.has(sec)) { seen.add(sec); aicampusRefitSlideOf(pre); }
      });
    }
  });
}

// ─── LaTeX fragments (\fragment{…} or \htmlClass{fragment…}) ───────────
// Reveal parts of a formula step by step (slides): \fragment{…} (short form)
// or \htmlClass{fragment}{…}, with ID: \fragment{id}{…} or
// \htmlClass{fragment:id}{…} (ID group = simultaneous). KaTeX's
// htmlClass sets the classes RAW on the wrapper span — but "fragment"
// would be Reveal's fragment class (wrong semantics), and "fragment:label"
// is not a valid CSS class → therefore rewritten here to our own,
// inert classes. _applyFragmentMarkers (phase 1b) then takes the spans
// as normal fragment hosts (group/normal) and removes the
// classes; "enclosing" (KaTeX styling) stays. In the script (without slideMode)
// the spans remain inactive elements — no visual difference.
const KATEX_FRAG_CLASS = 'aicampus-katex-frag';
const KATEX_FRAG_ID_PREFIX = 'aicampus-katex-fragid-';

function _katexFragRewrite(latex) {
  return latex
    // Short form \fragment{…}: first the ID variant (two arguments:
    // {id} + {content}, recognizable by the { directly after the ID group), then
    // the plain variant as a pure prefix swap (content stays
    // untouched, even with nested brackets).
    .replace(/\\fragment\{([\p{L}0-9_-]+)\}(?=\{)/gu, '\\htmlClass{fragment:$1}')
    .replace(/\\fragment\{/g, '\\htmlClass{fragment}{')
    .replace(/\\htmlClass\{fragment:([\p{L}0-9_-]+)\}/gu, '\\htmlClass{' + KATEX_FRAG_CLASS + ' ' + KATEX_FRAG_ID_PREFIX + '$1}')
    .replace(/\\htmlClass\{fragment\}/g, '\\htmlClass{' + KATEX_FRAG_CLASS + '}');
}

// KaTeX trust function (replaces trust:false): allows ONLY \htmlClass with
// exactly our fragment classes and \href with the internal
// xref/citation URLs from formulas (KATEX_HREF_TRUST_RE, steps 5/6 of
// renderMarkdown) — all other trust commands (\htmlClass with foreign
// classes, \href with external URLs, \url, \includegraphics,
// \htmlId/\htmlStyle/\htmlData) remain rejected (red
// unsupported-command text, rest of the formula renders normally).
const KATEX_FRAG_TRUST_RE = new RegExp('^' + KATEX_FRAG_CLASS + '( ' + KATEX_FRAG_ID_PREFIX + '[\\p{L}0-9_-]+)?$', 'u');
// Strict allow list of the hrefs generated by _mathXrefsToLatex:
// in-page anchors (#eq:, #ref-…) and course-internal routes. Everything else
// (e.g. LLM-generated \href) stays untrusted.
const KATEX_HREF_TRUST_RE =
  /^(?:#(?:eq|fig|code|box|tab|sec):[\p{L}0-9_-]+|#ref-[\p{L}0-9_-]+|#\/\d+\/\d+|\/courses\/[\w-]+\/(?:script#(?:(?:eq|fig|code|box|tab|sec):[\p{L}0-9_-]+|chapter-\d+)|references#ref-[\p{L}0-9_-]+|slides\/[\w-]+\/present#\/\d+\/\d+))$/u;
function _katexTrust(ctx) {
  if (!ctx) return false;
  if (ctx.command === '\\htmlClass') return KATEX_FRAG_TRUST_RE.test(String(ctx.class || ''));
  if (ctx.command === '\\href') return KATEX_HREF_TRUST_RE.test(String(ctx.url || ''));
  return false;
}

// Syntax highlighting (hljs, global from base.html): all languages with
// language-<lang> class; without/unknown language = auto-detection. The
// remaining attributes (data-line-numbers for slides) survive the rebuild;
// the class attribute is set anew (language + hljs marker).
// In slide mode the Reveal highlight plugin sweeps over the result
// idempotently (same hljs version) and additionally builds the
// data-line-numbers table/fragments.
function highlightCodeBlocks(html) {
  // <pre> may carry attributes (data-id for {#aaid:…} code blocks) — they
  // survive the rebuild unchanged (preAttrs).
  return html.replace(/<pre([^>]*)><code([^>]*)>([\s\S]*?)<\/code><\/pre>/g, (match, preAttrs, attrs, code) => {
    const decoded = code
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/&amp;/g, '&')
      .replace(/&#39;/g, "'")
      .replace(/&quot;/g, '"');

    const otherAttrs = attrs.replace(/\s*class="[^"]*"/, '').trim();
    const langMatch = /class="language-([\w+-]+)"/.exec(attrs);
    const language = langMatch ? langMatch[1] : null;

    if (typeof hljs !== 'undefined') {
      let highlighted = null;
      try {
        const src = decoded.trim();
        if (src) {
          highlighted = (language && hljs.getLanguage(language))
            ? hljs.highlight(src, { language }).value
            : hljs.highlightAuto(src).value;
        }
      } catch (e) {
        highlighted = null; // fallback below: escaped, unchanged
      }
      if (highlighted !== null) {
        const cls = (language ? `language-${language} ` : '') + 'hljs';
        return `<pre${preAttrs}><code${otherAttrs ? ` ${otherAttrs}` : ''} class="${cls}">${highlighted}</code></pre>`;
      }
    }

    const escaped = decoded
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');

    return `<pre${preAttrs}><code${attrs}>${escaped}</code></pre>`;
  });
}

function decodeTextEntities(html) {
  const parts = html.split(/(<pre[^>]*>[\s\S]*?<\/pre>|<span class="katex(?:-display)?">[\s\S]*?<\/span>|<div class="mermaid-diagram">[\s\S]*?<\/div>|<[^>]*>)/g);
  return parts.map((part, i) => {
    if (i % 2 === 0) {
      return part.replace(/&lt;/g, '<').replace(/&gt;/g, '>');
    }
    return part;
  }).join('');
}

// ─── Mermaid Diagram Rendering ──────────────────────────────────────────

/**
 * Mermaid flowcharts: node text with special characters (e.g. `C[H(X) = log2(n)]`)
 * is not parsable without quotation marks. For flowcharts,
 * unquoted [..]/{..} labels are automatically quoted: C["H(X) = log2(n)"].
 * Already quoted labels as well as other diagram types
 * (sequence, class, ER, …) remain unchanged.
 */
function sanitizeFlowchartLabels(text) {
  const firstLine = text.split('\n').map(l => l.trim()).find(l => l && !l.startsWith('%%')) || '';
  if (!/^(graph|flowchart)\b/i.test(firstLine)) return text;
  return text
    .replace(/\b([A-Za-z0-9_][A-Za-z0-9_-]*)\[([^\[\]"]*)\]/g, (m, id, label) => {
      return /[(){}<>]/.test(label) ? `${id}["${label}"]` : m;
    })
    .replace(/\b([A-Za-z0-9_][A-Za-z0-9_-]*)\{([^\{\}"]*)\}/g, (m, id, label) => {
      return /[(){}<>]/.test(label) ? `${id}{"${label}"}` : m;
    });
}

// zoom: width ×X (slides: also the default height cap ×X, see slides.css);
// height: max height in px (scaled with slide auto-fit) or 'auto' (no cap).
async function renderMermaid(diagramText, zoom = null, height = null) {
  if (typeof mermaid === 'undefined') {
    return `<pre class="text-orange-500 bg-orange-50 p-2 rounded">Mermaid not loaded</pre>`;
  }

  diagramText = sanitizeFlowchartLabels(diagramText);

  // Mermaid renders into a target div that it attaches to document.body itself
  // (it needs the element in the document for text measurement). On success it
  // removes it itself; on errors it only removes it with
  // suppressErrorRendering (see initialize) — additionally
  // catch it here (fallback), otherwise the error sticks below the footer.
  const id = `mermaid-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
  try {
    const { svg: rawSvg } = await mermaid.render(id, diagramText);
    // securityLevel 'loose' renders HTML in labels unfiltered, and the SVG
    // insertion in renderMarkdown (step 11) happens AFTER the central
    // DOMPurify pass (step 10) — so sanitize the SVG itself here
    // (removes on* handlers/javascript: URIs).
    // The DOMPurify default would lose flowchart labels completely:
    // Mermaid renders them in <foreignObject> (not in the default
    // allow list), and the HTML children therein (labels, KaTeX MathML) are denied
    // the SVG→HTML namespace switch, unless the parent tag is listed
    // in HTML_INTEGRATION_POINTS (keys must be lowercase).
    const svg = typeof DOMPurify !== 'undefined' ? DOMPurify.sanitize(rawSvg, {
      ADD_TAGS: ['foreignObject'],
      HTML_INTEGRATION_POINTS: { 'annotation-xml': true, foreignobject: true, desc: true, title: true },
    }) : rawSvg;
    const temp = document.createElement('div');
    temp.innerHTML = svg;
    const svgEl = temp.querySelector('svg');
    const viewBox = svgEl?.getAttribute('viewBox');
    const parts = viewBox?.split(/\s+/);
    const svgWidth = parts && parts.length >= 3 ? parseFloat(parts[2]) : 800;
    svgEl?.setAttribute('width', `${Math.round(svgWidth * (zoom || 1))}px`);
    svgEl?.removeAttribute('height');
    let style = 'max-width:100%;height:auto;display:block';
    if (zoom) style += `;--mmd-zoom:${zoom}`;
    if (height === 'auto') style += ';max-height:none !important';
    else if (height != null) style += `;max-height:${fitPxExpr(height)} !important`;
    svgEl?.setAttribute('style', style);
    return `<div class="mermaid-diagram flex justify-center">${temp.innerHTML}</div>`;
  } catch (e) {
    // Fallback cleanup: Mermaid's target div ("d" + id) should already be gone due to
    // suppressErrorRendering, but do not rely on it.
    document.getElementById(`d${id}`)?.remove();
    document.getElementById(id)?.remove();
    return `<pre class="text-red-500 bg-red-50 p-2 rounded">Mermaid Error: ${escapeHtml(e.message)}\n\n${escapeHtml(diagramText)}</pre>`;
  }
}

/**
 * Create a Markdown editor with a toggle between edit and preview mode.
 */
function createMarkdownEditor(containerId, options = {}) {
  const container = document.getElementById(containerId);
  if (!container) {
    console.warn(`createMarkdownEditor: Container #${containerId} not found`);
    return null;
  }

  const textarea = (options.textareaId
    ? (document.getElementById(options.textareaId) || null)
    : container.querySelector('textarea'));
  if (!textarea) {
    console.warn(`createMarkdownEditor: No textarea found in #${containerId}`);
    return null;
  }

  // CodeMirror (if loaded): markdown editor with syntax highlighting.
  // Light design: CM default theme (white background) — the
  // One Dark theme only applies to code editors explicitly initialized with it.
  // Note: as long as the editor is active, the hidden textarea does
  // not contain the document content — always read values via getValue()/cm.getValue()
  // (cm.save() writes clean text back into the textarea).
  const useCM = (typeof CodeMirror !== 'undefined') &&
    !!(CodeMirror.modes && (CodeMirror.modes.gfm || CodeMirror.modes.markdown)) &&
    (options.codeMirror !== false);
  // CM5 hides the original textarea (display:none) — a "required"
  // attribute on it breaks native form validation ("is not
  // focusable"). We remove it and pass the required flag on to the page via
  // editor.required (validate there via JS).
  const wasRequired = textarea.hasAttribute('required');
  let cm = null;
  if (useCM) {
    textarea.removeAttribute('required');
    // GFM/markdown base mode + AICampus annotations overlay (formulas,
    // boxes, labels, references) — see codemirror-mode-aicampus.js.
    const baseMode = CodeMirror.modes.gfm ? 'gfm' : 'markdown';
    // Important: pass the mode NAME STRING, not the factory function from
    // CodeMirror.modes — a function as mode spec is silently resolved by CM5 to
    // "text/plain" (no highlighting, no error).
    const mode = CodeMirror.modes['aicampus-markdown'] ? 'aicampus-markdown' : baseMode;
    // Fixed height = original height of the textarea (CM5 default would be 300 px);
    // with larger content the editor scrolls internally like the old textarea.
    const wrapperHeight = textarea.offsetHeight || 300;
    cm = CodeMirror.fromTextArea(textarea, {
      mode: mode,
      lineNumbers: true,
      lineWrapping: true,
      matchBrackets: true,
      indentUnit: 2,
      // Find & Replace (search add-ons, see base.html):
      // Ctrl-F persistent search dialog (searches while typing), F3/Shift-F3
      // next/previous match, Ctrl-Shift-F replace, Ctrl-Shift-R
      // replace all (standard keymap), Ctrl-L jump to line.
      extraKeys: {
        "Ctrl-F": "findPersistent",
        "F3": "findNext",
        "Shift-F3": "findPrev",
      },
      // Dialog texts of the search add-ons (default: English) → localized UI
      phrases: uiLang !== 'de' ? undefined : {
        "Search:": "Suchen:",
        "(Use /re/ syntax for regexp search)": "(regulärer Ausdruck: /re/)",
        "Replace:": "Ersetzen:",
        "Replace all:": "Alle ersetzen:",
        "Replace with:": "Ersetzen durch:",
        "With:": "Durch:",
        "Replace?": "Ersetzen?",
        "Yes": "Ja",
        "No": "Nein",
        "All": "Alle",
        "Stop": "Stopp",
        "Jump to line:": "Zur Zeile:",
        "(Use line:column or scroll% syntax)": "(Zeile:Spalte oder scroll%)",
      },
    });
    const wrapper = cm.getWrapperElement();
    wrapper.classList.add('md-codemirror', 'w-full');
    wrapper.style.height = wrapperHeight + 'px';
    // Optional: height adjustable (drag handle bottom right). The handle
    // requires overflow != visible; the content adapts to the new height
    // automatically (CM6 ResizeObserver). resizableKey: remember height per page
    // (localStorage, survives reloads).
    if (options.resizable) {
      wrapper.style.overflow = "auto";
      wrapper.style.resize = "vertical";
      if (options.resizableKey) {
        const stored = localStorage.getItem(options.resizableKey);
        if (stored) wrapper.style.height = stored + "px";
        wrapper.addEventListener("resize", () => {
          localStorage.setItem(options.resizableKey, String(wrapper.offsetHeight));
        });
      }
    }
  }

  // resizable without CodeMirror: native textarea resize (overflow is
  // already auto).
  if (options.resizable && !cm) {
    textarea.style.resize = "vertical";
    if (options.resizableKey) {
      const stored = localStorage.getItem(options.resizableKey);
      if (stored) textarea.style.height = stored + "px";
      textarea.addEventListener("resize", () => {
        localStorage.setItem(options.resizableKey, String(textarea.offsetHeight));
      });
    }
  }

  const previewDiv = document.createElement('div');
  previewDiv.className = 'markdown-preview-area hidden min-h-[200px] border border-gray-300 rounded-lg p-4 bg-white overflow-y-auto';

  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'text-gray-500 hover:text-gray-700 text-sm px-3 py-1.5 rounded-lg border border-gray-300 hover:bg-gray-50 transition inline-flex items-center gap-1.5';
  toggleBtn.innerHTML = '<span>👁️</span> <span>Preview</span>';

  // Attach the preview below the (CodeMirror) editor. CM6 (via shim)
  // pulls the textarea into the .ta-cm wrapper, so attach relative to the
  // editor element itself (textarea.parentNode would be the wrapper).
  // (Pages with externalToggle — e.g. script edit mode — may move the
  // previewDiv into their own layout afterwards.)
  (cm ? cm.getWrapperElement() : textarea).insertAdjacentElement('afterend', previewDiv);

  const anchorId = options.buttonAnchor;
  // externalToggle: the page controls the mode itself (setMode()/own
  // buttons, e.g. the edit/preview group in script edit mode) → no
  // internal preview button.
  if (!options.externalToggle) {
    if (anchorId) {
      const anchorEl = document.getElementById(anchorId);
      if (anchorEl) {
        anchorEl.appendChild(toggleBtn);
      } else {
        toggleBtn.style.marginTop = '0.5rem';
        previewDiv.insertAdjacentElement('beforebegin', toggleBtn);
      }
    } else {
      toggleBtn.style.marginTop = '0.5rem';
      previewDiv.insertAdjacentElement('beforebegin', toggleBtn);
    }
  }

  let isPreview = false;

  // Markdown options for preview + auto-update (sectionId → global numbering)
  const mdRenderOptions = {
    preview: true,
    sectionId: options.sectionId || null,
    bibliography: !!options.bibliography, // whole documents: "Sources" list in the preview
    sourceLines: !!options.livePreview,   // split view: data-src-line for the scroll sync
  };

  // Render preview; options.onPreviewRender is called afterwards
  // (e.g. to reapply script question markers in edit mode)
  // getValue() here is a closure over the constant defined below —
  // renderPreview is only called after its initialization.
  const renderPreview = async () => {
    await renderMarkdown(getValue(), previewDiv, mdRenderOptions).catch(() => {});
    if (options.onPreviewRender) options.onPreviewRender();
  };

  // Edit/preview toggling — internal (button) or via setMode() if the
  // page controls the mode itself (externalToggle).
  function setMode(mode) {
    const next = mode === 'preview';
    if (next === isPreview) return;
    isPreview = next;
    if (isPreview) {
      if (cm) cm.getWrapperElement().classList.add('hidden');
      else textarea.classList.add('hidden');
      previewDiv.classList.remove('hidden');
      if (toggleBtn.isConnected) {
        toggleBtn.innerHTML = '<span>✏️</span> <span>Edit</span>';
        toggleBtn.classList.add('bg-blue-50', 'border-blue-300', 'text-blue-700');
      }
      renderPreview();
    } else {
      previewDiv.classList.add('hidden');
      if (cm) {
        cm.getWrapperElement().classList.remove('hidden');
        cm.refresh(); // recompute sizes (wrapper was hidden)
      } else {
        textarea.classList.remove('hidden');
      }
      if (toggleBtn.isConnected) {
        toggleBtn.innerHTML = '<span>👁️</span> <span>Preview</span>';
        toggleBtn.classList.remove('bg-blue-50', 'border-blue-300', 'text-blue-700');
      }
    }
  }
  toggleBtn.addEventListener('click', () => setMode(isPreview ? 'edit' : 'preview'));

  // Clean value, independent of the editor state
  const getValue = () => (cm ? cm.getValue() : textarea.value);

  let updateTimeout = null;
  const onValueChanged = () => {
    // livePreview: keep up to date also in edit mode (e.g. the
    // preview/editor split view in script edit mode) — but only
    // while the preview is actually visible (do not re-render a hidden preview
    // on every keystroke)
    if (isPreview || (options.livePreview && previewDiv.offsetParent !== null)) {
      clearTimeout(updateTimeout);
      updateTimeout = setTimeout(renderPreview, 300);
    }
    if (options.onValueChange) {
      options.onValueChange(getValue());
    }
  };
  if (cm) {
    cm.on('change', onValueChanged);
  } else {
    textarea.addEventListener('input', onValueChanged);
  }

  // Optional: start directly in preview mode (e.g. for LLM-generated content)
  if (options.startInPreview) {
    setMode('preview');
  }

  return {
    textarea,
    cm,
    previewDiv,
    toggleBtn,
    isPreview: () => isPreview,
    getValue,
    required: wasRequired,
    renderPreview,
    setMode,
    setValue(v) {
      if (cm) cm.setValue(v);
      else textarea.value = v;
    },
  };
}

/**
 * Markdown editor as split view (built on createMarkdownEditor):
 * edit/preview toggle (at least one mode always active — the last
 * active one switches to the other), preview on top / editor below with
 * draggable divider, total height adjustable via grip (optionally
 * remembered in localStorage), preview scroll → editor scroll sync and
 * double-click in the preview sets the editor cursor.
 *
 * Builds the pane structure around the textarea (replaces it in the DOM)
 * and injects the toggle group at options.toggleAnchor.
 * Returns the createMarkdownEditor API extended by the split-view control
 * (see below). CSS: .md-split-* in main.css.
 */
function createMdSplitView(containerId, options = {}) {
  const container = document.getElementById(containerId);
  if (!container) {
    console.warn(`createMdSplitView: Container #${containerId} not found`);
    return null;
  }
  const textarea = (options.textareaId
    ? document.getElementById(options.textareaId)
    : container.querySelector('textarea'));
  if (!textarea) {
    console.warn(`createMdSplitView: No textarea found in #${containerId}`);
    return null;
  }
  const anchor = (typeof options.toggleAnchor === 'string'
    ? document.getElementById(options.toggleAnchor)
    : options.toggleAnchor);
  const minPanesH = options.minPanesH || 200; // matches .md-split-panes min-height

  // ── Build pane structure around the textarea (replaces it in the DOM) ──
  const panes = document.createElement('div');
  panes.className = 'md-split-panes relative flex flex-col border border-gray-200 rounded-lg overflow-hidden bg-white';
  const previewPane = document.createElement('div');
  previewPane.className = 'md-split-pane md-split-pane-preview overflow-y-auto p-4 bg-white';
  const divider = document.createElement('div');
  divider.className = 'md-split-divider';
  divider.setAttribute('role', 'separator');
  divider.title = _('Drag: enlarge preview/editor · Double-click: default size');
  const editorPane = document.createElement('div');
  editorPane.className = 'md-split-pane overflow-hidden relative';
  // absolute inset-0: the editor fills the pane reliably — height:100%
  // against a flex item (sized via flex-grow) is fragile, absolute
  // positioning is always deterministic.
  const abs = document.createElement('div');
  abs.className = 'absolute inset-0';
  const grip = document.createElement('div');
  grip.className = 'md-split-grip';
  grip.setAttribute('role', 'separator');
  grip.setAttribute('aria-orientation', 'horizontal');
  grip.title = _('Drag: change height · Double-click: default height');
  grip.innerHTML = '<svg width="10" height="10" viewBox="0 0 10 10" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M1.5 8.5 L8.5 1.5 M5.5 8.5 L8.5 5.5"/></svg>';
  // Move the textarea into the (not yet linked) panes, then the panes to
  // the old textarea position — replaceWith(panes) does not work because panes
  // contains the textarea and thus its parent (HierarchyRequestError).
  const taParent = textarea.parentNode;
  const taNext = textarea.nextSibling;
  abs.appendChild(textarea);
  editorPane.appendChild(abs);
  panes.append(previewPane, divider, editorPane, grip);
  taParent.insertBefore(panes, taNext);
  // Discard fixed heights/borders of the textarea — the pane frames it and
  // provides the height (CM5 measures the textarea height at init, is replaced
  // by 100% below; textarea fallback fills via h-full).
  textarea.className = 'w-full h-full text-sm focus:outline-none focus:ring-2 focus:ring-blue-500';

  // ── Toggle group (at least one mode always active) ──
  const group = document.createElement('div');
  group.className = 'flex items-center rounded-lg border border-gray-300 overflow-hidden';
  group.setAttribute('role', 'group');
  group.setAttribute('aria-label', 'Edit/Preview');
  const editBtn = document.createElement('button');
  editBtn.type = 'button';
  editBtn.className = 'md-split-btn text-sm px-3 py-1.5 transition inline-flex items-center gap-1.5';
  editBtn.title = _('Show/hide Markdown editor');
  editBtn.innerHTML = '✏️ Edit';
  const prevBtn = document.createElement('button');
  prevBtn.type = 'button';
  prevBtn.className = 'md-split-btn border-l border-gray-300 text-sm px-3 py-1.5 transition inline-flex items-center gap-1.5';
  prevBtn.title = _('Show/hide live preview');
  prevBtn.innerHTML = '👁️ Preview';
  group.append(editBtn, prevBtn);
  if (anchor) {
    anchor.appendChild(group);
  } else {
    group.style.marginBottom = '0.5rem';
    panes.insertAdjacentElement('beforebegin', group);
  }

  // ── Editor: these panes control the mode (externalToggle) and the
  //    preview keeps itself live (sourceLines → scroll sync/double-click) ──
  const editor = createMarkdownEditor(containerId, Object.assign({}, options, {
    externalToggle: true,
    livePreview: true,
  }));
  if (!editor) return null;
  // Preview into the upper pane (the pane provides frame/scroll); the
  // editor fills the lower one.
  previewPane.appendChild(editor.previewDiv);
  editor.previewDiv.className = 'markdown-preview-area';
  const editorEl = editor.cm ? editor.cm.getWrapperElement() : editor.textarea;
  editorEl.style.height = '100%';

  // ── Mode logic: the last active mode switches to the other ──
  const modes = { edit: true, preview: true };
  let prevShown = false;
  function apply() {
    // Single mode: the editor pane fills the area completely again —
    // remove any fixed height set by a split drag
    if (modes.edit !== modes.preview) {
      editorPane.style.height = '';
      editorPane.style.flex = '';
    }
    editorPane.classList.toggle('hidden', !modes.edit);
    previewPane.classList.toggle('hidden', !modes.preview);
    divider.classList.toggle('hidden', !(modes.edit && modes.preview));
    editBtn.classList.toggle('md-split-active', modes.edit);
    prevBtn.classList.toggle('md-split-active', modes.preview);
    if (modes.edit && editor.cm) editor.cm.refresh();
    // Re-render when (re-)showing — livePreview skips
    // hidden previews, this is the only refresh path
    if (modes.preview && !prevShown) editor.renderPreview();
    prevShown = modes.preview;
  }
  function toggle(which) {
    const other = which === 'edit' ? 'preview' : 'edit';
    if (modes[which] && !modes[other]) {
      modes[which] = false;
      modes[other] = true;
    } else {
      modes[which] = !modes[which];
    }
    apply();
  }
  editBtn.addEventListener('click', () => toggle('edit'));
  prevBtn.addEventListener('click', () => toggle('preview'));

  // ── Divider: drag = height of the lower (editor) pane, double-click = reset ──
  const SPLIT_MIN = 120;
  divider.addEventListener('mousedown', (e) => e.preventDefault()); // no text caret
  divider.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    const startY = e.clientY;
    const startH = editorPane.getBoundingClientRect().height;
    const maxH = () => panes.clientHeight - SPLIT_MIN;
    let raf = 0;
    const onMove = (ev) => {
      const size = Math.max(SPLIT_MIN, Math.min(startH + (startY - ev.clientY), maxH()));
      editorPane.style.height = size + 'px';
      editorPane.style.flex = 'none';
      if (!raf) raf = requestAnimationFrame(() => { raf = 0; if (editor.cm) editor.cm.refresh(); });
    };
    const onUp = () => {
      divider.removeEventListener('pointermove', onMove);
      divider.removeEventListener('pointerup', onUp);
      divider.removeEventListener('pointercancel', onUp);
      divider.classList.remove('md-split-dragging');
      document.body.classList.remove('md-split-drag');
      if (editor.cm) editor.cm.refresh();
    };
    divider.setPointerCapture(e.pointerId);
    divider.classList.add('md-split-dragging');
    document.body.classList.add('md-split-drag');
    divider.addEventListener('pointermove', onMove);
    divider.addEventListener('pointerup', onUp);
    divider.addEventListener('pointercancel', onUp);
  });
  divider.addEventListener('dblclick', () => {
    editorPane.style.height = '';
    editorPane.style.flex = '';
    if (editor.cm) editor.cm.refresh();
  });
  // Clamp fixed editor height (after split drag) to the available pane height
  // (window switch / pane resize).
  const clampEditorPane = () => {
    if (!editorPane.style.height || !panes.isConnected) return;
    const clamped = Math.max(SPLIT_MIN, Math.min(parseFloat(editorPane.style.height) || 0, panes.clientHeight - SPLIT_MIN));
    if (clamped !== parseFloat(editorPane.style.height)) editorPane.style.height = clamped + 'px';
  };
  window.addEventListener('resize', clampEditorPane);

  // ── Total height via drag grip bottom right (optionally remember height per
  //    instance) — own drag (pointer events + capture) instead of
  //    CSS resize:vertical, see main.css ──
  if (options.storageKey) {
    const stored = localStorage.getItem(options.storageKey);
    if (stored) panes.style.height = stored + 'px';
  }
  grip.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    const startY = e.clientY;
    const startH = panes.offsetHeight;
    grip.classList.add('md-split-grip-dragging');
    const onMove = (ev) => {
      panes.style.height = Math.max(minPanesH, startH + (ev.clientY - startY)) + 'px';
      clampEditorPane();
    };
    const onUp = () => {
      grip.removeEventListener('pointermove', onMove);
      grip.removeEventListener('pointerup', onUp);
      grip.removeEventListener('pointercancel', onUp);
      grip.classList.remove('md-split-grip-dragging');
      if (options.storageKey) localStorage.setItem(options.storageKey, String(panes.offsetHeight));
    };
    grip.addEventListener('pointermove', onMove);
    grip.addEventListener('pointerup', onUp);
    grip.addEventListener('pointercancel', onUp);
  });
  grip.addEventListener('dblclick', () => {
    panes.style.height = '';
    if (options.storageKey) localStorage.removeItem(options.storageKey);
    clampEditorPane();
  });

  // ── Preview scroll → editor: the topmost visible preview block
  //    (data-src-line from the sourceLines render) determines the
  //    editor line. Only preview→editor (no feedback loop).
  //    Only on USER scroll: live previews (re-render after edit)
  //    replace the preview DOM completely — if the content shrinks,
  //    the browser clamps the scroll position (clamping) and fires
  //    a scroll event that would otherwise drag the editor cursor along
  //    (cursor jump when deleting quickly). ──
  const SCROLL_USER_MS = 300;
  let userScrollUntil = 0;
  const armUserScroll = () => { userScrollUntil = performance.now() + SCROLL_USER_MS; };
  previewPane.addEventListener('wheel', armUserScroll, { passive: true });
  previewPane.addEventListener('touchmove', armUserScroll, { passive: true });
  previewPane.addEventListener('keydown', armUserScroll, { passive: true });
  // Scrollbar dragging: the pointer-down lands on the pane itself
  // (the scrollbar thumb belongs to the pane, not to its children).
  previewPane.addEventListener('pointerdown', (e) => {
    if (e.target === previewPane) armUserScroll();
  }, { passive: true });

  let syncRaf = 0;
  previewPane.addEventListener('scroll', () => {
    if (syncRaf) return;
    syncRaf = requestAnimationFrame(() => {
      syncRaf = 0;
      if (!modes.preview || !editor.cm) return;
      // Programmatic scroll (e.g. clamping after re-render):
      // no user input in the last SCROLL_USER_MS → no sync.
      // Within the window: extend by one frame (momentum
      // scrolling keeps delivering scroll events without new wheel events).
      const now = performance.now();
      if (now > userScrollUntil) return;
      userScrollUntil = now + SCROLL_USER_MS;
      const wrap = previewPane.querySelector('.markdown-preview');
      if (!wrap) return;
      // Lead: the editor jumps to the next line already ~15 px earlier
      // — not only when the block reaches the pane edge.
      const top = previewPane.getBoundingClientRect().top + 2 + 15;
      const els = wrap.querySelectorAll('[data-src-line]');
      // data-src-line elements in document order (incl. box bodies):
      // last one with top ≤ pane edge = topmost visible block element.
      let line = -1, lastIdx = -1;
      for (let i = 0; i < els.length; i++) {
        if (els[i].getBoundingClientRect().top <= top) { line = +els[i].dataset.srcLine; lastIdx = i; }
        else break;
      }
      // Topmost visible block is the first one → editor all the way to the top
      // (L1): invisible lines at the document start (e.g. {#sec:} labels)
      // must not keep the editor from reaching the beginning.
      if (lastIdx === 0) line = 0;
      if (line >= 0) editor.cm.scrollToLineTop(Math.min(line, editor.cm.lastLine()));
    });
  });

  // ── Double-click in the preview: editor cursor to the matching block
  //    (block-precise resolution like the scroll sync, via data-src-line) and
  //    focus the editor. Only if the editor is visible; without markers
  //    the normal word selection behavior is preserved. ──
  previewPane.addEventListener('dblclick', (e) => {
    if (!modes.edit || !editor.cm) return;
    const el = e.target.closest('[data-src-line]');
    if (!el) return;
    e.preventDefault();
    // Line-precise resolution: last data-src-line portion at/below the
    // click position (multi-line paragraphs/list items carry inline
    // line markers; a click left BEFORE the marker on the same
    // visual line still counts as the previous line).
    let line = +el.dataset.srcLine;
    for (const m of el.querySelectorAll('[data-src-line]')) {
      const r = m.getBoundingClientRect();
      if (e.clientY < r.top || (e.clientY < r.bottom && e.clientX < r.left)) break;
      line = +m.dataset.srcLine;
    }
    // Same rule as the scroll sync: first block → editor all the way to the top.
    const wrap = previewPane.querySelector('.markdown-preview');
    if (wrap && el === wrap.querySelector('[data-src-line]')) line = 0;
    editor.cm.scrollToLineTop(line);
    editor.cm.focus();
  });

  apply();

  return Object.assign({}, editor, {
    modes,
    applyModes: apply,
    toggleMode: toggle,
    // Make the editor safely visible without turning off the preview (e.g. before
    // LaTeX insertion)
    ensureEdit() { if (!modes.edit) { modes.edit = true; apply(); } },
    // Make the preview safely visible + render immediately (AI generation/restore);
    // if it was already on, renderPreview without the livePreview debounce
    refreshPreview() {
      if (!modes.preview) { modes.preview = true; apply(); }
      else editor.renderPreview();
    },
    // Scroll preview + editor to source line `line`; `offset` = how far
    // (px) the block has already scrolled beyond the pane top edge
    // (e.g. reading position from the reading view when switching to edit mode).
    scrollToSrcLine(line, offset = 0) {
      if (modes.preview) {
        let target = null;
        for (const el of previewPane.querySelectorAll('[data-src-line]')) {
          if (+el.dataset.srcLine > line) break;
          target = el;
        }
        if (target) {
          previewPane.scrollTop += target.getBoundingClientRect().top
            - previewPane.getBoundingClientRect().top + offset;
        }
      }
      if (editor.cm) editor.cm.scrollToLineTop(Math.min(line, editor.cm.lastLine()));
    },
    panes, previewPane, editorPane, divider, grip, toggleGroup: group,
  });
}

// ─── Xref hover previews (data-xref-tip) ────────────────────────────────
// When hovering over a resolved reference (@eq:/@fig:/@code:/@box:/@sec:)
// a single tooltip element shows a preview of the target object:
// equations rendered via KaTeX, code in <pre>, boxes/sections/figs
// as text (truncated server-side to ~320 characters). The previews themselves
// are provided by the refmap (field "preview" per label); the attribute
// data-xref-tip is JSON {k: kind, p: preview} ("-escaped for the HTML).
let _xrefTipEl = null;
let _xrefTipBound = false;
let _xrefTipTimer = null; // ausstehende Show (Delay)
let _xrefTipPending = null; // anchor for which layout is in progress
let _xrefTipShown = null; // anchor whose preview is currently visible

function _ensureXrefTipEl() {
  if (_xrefTipEl) return _xrefTipEl;
  const el = document.createElement('div');
  el.id = 'aicampus-xref-tip';
  el.innerHTML =
    '<div class="aicampus-xref-tip-title"></div><div class="aicampus-xref-tip-body"></div>';
  document.body.appendChild(el);
  _xrefTipEl = el;
  return el;
}

// Tooltip text with optional formulas: rest HTML-escaped, $…$ spans (and
// $$…$$ blocks) rendered via KaTeX — if the lib is loaded, otherwise
// raw text of the formula. (Important for box previews with inline math.)
function _xrefTipRenderText(text) {
  const out = [];
  let last = 0;
  const re = /\$\$([\s\S]+?)\$\$|\$([^$\n]+?)\$/g;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push(escapeHtml(text.slice(last, m.index)));
    if (typeof katex !== "undefined") {
      out.push(m[1] != null ? renderLatexBlock(m[1]) : renderLatexInline(m[2]));
    } else {
      out.push(escapeHtml(m[1] != null ? m[1] : m[2]));
    }
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(escapeHtml(text.slice(last)));
  return out.join("");
}

function _xrefTipSetContent(anchor) {
  let data = null;
  try {
    data = JSON.parse(anchor.getAttribute('data-xref-tip') || '');
  } catch (e) {
    data = null;
  }
  if (!data || typeof data.p !== 'string' || !data.p) return false;
  const tip = _ensureXrefTipEl();
  tip.querySelector('.aicampus-xref-tip-title').textContent = anchor.textContent.trim();
  const body = tip.querySelector('.aicampus-xref-tip-body');
  if (data.k === 'eq') {
    // LaTeX preview: KaTeX if loaded, otherwise raw text.
    if (typeof katex !== 'undefined') {
      body.innerHTML = renderLatexBlock(data.p);
    } else {
      body.innerHTML = '<pre class="aicampus-xref-tip-code">' + escapeHtml(data.p) + '</pre>';
    }
  } else if (data.k === 'code') {
    body.innerHTML =
      '<pre class="aicampus-xref-tip-code"><code>' + escapeHtml(data.p) + '</code></pre>';
  } else {
    // fig / box / sec: text with optional formulas (KaTeX, pre-wrap in the CSS).
    body.innerHTML =
      '<span class="aicampus-xref-tip-text">' + _xrefTipRenderText(data.p) + '</span>';
  }
  return true;
}

function _xrefTipHide() {
  if (_xrefTipTimer) {
    clearTimeout(_xrefTipTimer);
    _xrefTipTimer = null;
  }
  _xrefTipPending = null;
  _xrefTipShown = null;
  if (_xrefTipEl) _xrefTipEl.style.display = 'none';
}

function _xrefTipPosition(anchor) {
  const r = anchor.getBoundingClientRect();
  const tip = _xrefTipEl;
  // Visibility trick: display:block + hidden → measure → position → show.
  tip.style.display = 'block';
  tip.style.visibility = 'hidden';
  const tw = tip.offsetWidth;
  const th = tip.offsetHeight;
  let left = r.left;
  left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
  let top = r.bottom + 6;
  if (top + th > window.innerHeight - 8) {
    top = r.top - th - 6; // not enough space below → above the anchor
  }
  if (top < 8) top = 8;
  tip.style.left = left + 'px';
  tip.style.top = top + 'px';
  tip.style.visibility = 'visible';
}

function _xrefTipShow(anchor) {
  if (!_xrefTipSetContent(anchor)) return;
  _xrefTipPosition(anchor);
}

function _bindXrefTip() {
  if (_xrefTipBound || typeof document === 'undefined' || !document.body) return;
  _xrefTipBound = true;
  _ensureXrefTipEl();
  document.addEventListener('mouseover', (e) => {
    const a =
      e.target && e.target.closest ? e.target.closest('a.aicampus-xref[data-xref-tip]') : null;
    if (a === _xrefTipPending) return; // already in progress
    if (_xrefTipTimer) {
      clearTimeout(_xrefTipTimer);
      _xrefTipTimer = null;
    }
    // Preview of a different anchor is no longer appropriate → hide immediately
    // (set beforehand, because _xrefTipHide() also resets _xrefTipPending).
    if (_xrefTipShown && _xrefTipShown !== a) _xrefTipHide();
    _xrefTipPending = a;
    if (!a) return;
    _xrefTipTimer = setTimeout(() => {
      _xrefTipTimer = null;
      if (_xrefTipPending === a) {
        _xrefTipShow(a);
        _xrefTipShown = a;
      }
    }, 350);
  });
  // Touch long press = preview (via emulated mouseover): suppress the native
  // link context menu (iOS callout / Android menu) only if
  // a preview is active or pending for this anchor — otherwise
  // "Open link in new tab" etc. stays available for normal links.
  document.addEventListener("contextmenu", (e) => {
    const a =
      e.target && e.target.closest ? e.target.closest('a.aicampus-xref[data-xref-tip]') : null;
    if (a && (a === _xrefTipShown || a === _xrefTipPending)) e.preventDefault();
  });
  // Hide on scroll (capture: also scroll containers) / resize / click.
  document.addEventListener('scroll', _xrefTipHide, true);
  window.addEventListener('resize', _xrefTipHide);
  document.addEventListener('click', _xrefTipHide);
}

if (typeof document !== 'undefined' && document.body) {
  _bindXrefTip();
} else if (typeof document !== 'undefined') {
  document.addEventListener('DOMContentLoaded', _bindXrefTip);
}

// ─── Unlock hidden task (eye on @task:/@task_mc:/@task_applet: boxes) ──
// Tutor/Prof: click → PATCH visibility; immediately switch all boxes of this task on the
// page locally (live update re-renders the other tabs).
function _bindTaskUnhide() {
  document.addEventListener('click', async (e) => {
    const btn = e.target && e.target.closest ? e.target.closest('.aicampus-task-unhide') : null;
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    if (btn.disabled) return;
    btn.disabled = true;
    const id = btn.dataset.taskId;
    const toast = (m, t) => (window.showToast ? window.showToast(m, t) : alert(m));
    try {
      const res = await fetch(`/api/tasks/${id}/visibility`, {
        method: 'PATCH',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_visible: true }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || _('Error while releasing.'));
      document.querySelectorAll(`.aicampus-task-unhide[data-task-id="${id}"]`).forEach((b) => {
        const box = b.closest('.aicampus-taskbox-hidden, .tmc-hidden');
        if (box) box.classList.remove('aicampus-taskbox-hidden', 'tmc-hidden');
        b.remove();
      });
      if (typeof invalidateCourseRefMap === 'function') invalidateCourseRefMap();
      if (window.aicampusTaskMc) window.aicampusTaskMc.invalidate(id);
      if (window.aicampusTaskApplet) window.aicampusTaskApplet.invalidate(id);
      toast(data.message || _('Task is now visible.'), 'success');
    } catch (err) {
      toast(err.message, 'error');
      btn.disabled = false;
    }
  });
}
if (typeof document !== 'undefined') _bindTaskUnhide();

// ─── Source deep links (#ref-{key}) ──────────────────────────────────
// In-page anchors in the source list scroll the entry to the
// viewport center (instead of the default top align, which disappears under the sticky nav bar).
// Short ring highlight like for the deep link in the sources tab.
function _bindRefAnchorScroll() {
  document.addEventListener('click', (e) => {
    const a = e.target && e.target.closest ? e.target.closest('a[href^="#ref-"]') : null;
    if (!a) return;
    const el = document.getElementById(a.getAttribute('href').slice(1));
    if (!el) return;
    e.preventDefault();
    history.replaceState(null, '', a.getAttribute('href'));
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.classList.add('ring-2', 'ring-blue-400', 'rounded-md');
    setTimeout(() => el.classList.remove('ring-2', 'ring-blue-400', 'rounded-md'), 2000);
  });
}

if (typeof document !== 'undefined' && document.body) {
  _bindRefAnchorScroll();
} else if (typeof document !== 'undefined') {
  document.addEventListener('DOMContentLoaded', _bindRefAnchorScroll);
}
