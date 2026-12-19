"""
Unified Markdown manual for all LLM prompts (script, slides, import).

The values are injected as VARIABLES into the Jinja templates
(``{{ markdown_manual }}`` / ``{{ edits_spec }}``) or concatenated as strings
into the import prompts. The curly braces in the values
(``{#fig:label}``, ``{height=X}``, …) are NOT parsed by Jinja —
they are just the value of the expression, not template syntax.

Structure:
- MARKDOWN_MANUAL: shared core (Markdown, KaTeX, media+subfigures+captions,
  labels, cross-references, boxes, columns, code, tables, Mermaid).
- SCRIPT_MARKDOWN_MANUAL: core + script-specific rules (sec labels,
  chapter label, box discipline).
- SLIDES_MARKDOWN_MANUAL: core + slide-specific rules (separators,
  directives, notes, fragments, auto-animate, code tokens, …).
- SCRIPT_CONTENT_EDITS_SPEC / SLIDES_CONTENT_EDITS_SPEC: specification of the
  partial edit objects ("content_edits") for script and slides respectively.
"""

MARKDOWN_MANUAL = """\
- Plain Markdown (lecture content).
- NO MANUAL NUMBERS — AICampus numbers everything AUTOMATICALLY: chapters ("Ch. N"),
  sections ("N.M"), figures ("Fig. N:"), equations ("(N)"), code blocks ("Code N:"),
  tables ("Table N"), boxes ("Theorem N:"), slide numbers (labels follow the course language).
  Manually written numbers would be shown TWICE and become wrong after every change/reordering:
  - Headings: "## Fundamentals" NOT "## 3.2 Fundamentals" — and no "Chapter 3"/"Slide 2" texts.
  - Figures: caption without a "Fig. N" prefix: "![Distribution function](/media/…){#fig:cdf}"
    NOT "![Fig. 3: Distribution function](/media/…)".
  - Equations: no number as text after the $$…$$ line (e.g. "(3)").
- Math: $...$ (inline) and $$...$$ (display), KaTeX syntax.
  Display formulas that are too wide are automatically scaled down to the available width ({zoom=auto}, default). Optional {zoom=1.5} at the very end (after $$…$$ and any {#eq:…}/{#fragment}/{#aaid:…}) = fixed formula size ×1.5 (too wide → horizontal scrolling).
  STANDARD KATEX ONLY: no LaTeX packages, no \\newcommand/\\def or other custom macros —
  macros defined in the source must be replaced by/expanded to their definition at EVERY occurrence
  (e.g. \\newcommand{\\R}{\\mathbb{R}} → \\mathbb{R}). Rewrite commands not supported by KaTeX
  with supported equivalents (common: \\hdots → \\cdots, \\bm{…} → \\boldsymbol{…}).
  Multi-line equations (aligned/gathered): alignment point = &= (NOT &=& — that would
  right-align the right-hand side).
- Line break in running text: two spaces at the end of the line OR a single backslash \\ — NEVER a double backslash \\\\ (renders as a visible backslash; \\\\ or \\newline in the source →
  single backslash or two spaces); inside $$…$$ formulas, \\\\ remains the formula line break.
- Media: ![Caption](/media/…) — the alt text is the caption (shown below the medium).
  Control the size directly after the snippet: {height=X} = max height in pixels (suffix `px` optional) —
  images use the available width until the max height is reached (aspect ratio is preserved);
  applets always use the full width and adapt to the max height (the applet only scrolls if the content does not fit),
  and {zoom=X} sets the zoom factor of the applet content (e.g. {zoom=1.5} = 150 %, default: 1.0).
  Interactive applets/websites: ![Title](/media/…/file.html) or ![Title](https://…)
  (rendered as an iframe and embedded in Markdown exactly like images).
  Videos (mp4/webm): ![Title](/media/…/file.mp4) — rendered as a player (play/seek);
  {height=X} as for images. Playback attributes (values true/false, leading dot optional,
  freely combinable): {autoplay=…}, {controls=…}, {loop=…}, {muted=…} —
  {controls=false} without an explicit {autoplay=…} turns autoplay on (otherwise the
  video could not be started); autoplay with sound may be blocked by the browser (then additionally
  set {muted=true}).
- Combine related media (e.g. sub-figures) as SUBFIGURES into ONE figure (one shared
  "Fig. N: overall caption", media side by side, each with its own small caption — do NOT write "a)"/"b)" prefixes manually into the
  captions, they are added automatically; the inners may only carry {height=X} and an optional
  {#fig:label} (plus the video playback attributes for video inners) — no {#fragment}; as soon as at least
  one inner carries a {#fig:label}, the complex is
  numbered as "Fig. N" (even WITHOUT its own complex {#fig:label}) and ALL inners are automatically given
  a), b), c), …; labelled inners can be referenced via @fig:label → "Fig. N a)"
  (a/b/… = position in the complex), in that case the outer {#fig:label} after the closing ) is optional):
  ![Overall caption](![Caption 1](/media/…){height=300}{#fig:part1} ![Caption 2](/media/…){height=300}){#fig:label}
- Captions (figure/code/table/box) may contain inline math ($...$) and inline Markdown
  (**bold**, *italic*, `code`, ~~strikethrough~~, links [text](URL) e.g. for image sources); in code blocks, too
  (e.g. pseudo-code), $...$ pairs are rendered as formulas. Figure captions (alt text) may
  additionally contain citations @cite:key / @citet:key / @citep:key (rendered as in running text).
- Labels (snake_case, lowercase, unique across the entire course):
  - Figure: ![Caption](/media/…){#fig:label}  →  rendered as "Fig. N: Caption".
  - Display math: $$…$$ {#eq:label}  →  rendered as "(N)" next to the formula — the number is generated AUTOMATICALLY,
    NEVER write it manually or append it as text (e.g. \\text{(Eq. @eq:…)} = WRONG);
    references in running text: @eq:label as normal text.
    Custom tag instead of a number (sparingly, only for central axioms/assumptions): $$…$$ {#eq:label tag=Ex} or
    {#eq:label tag="A 1"} (with spaces in quotes; allowed: letters, digits, spaces, ' * + . - _)
    →  "(Ex)" instead of "(N)", @eq:label → "Eq. Ex"; tagged formulas do not consume a number (like LaTeX \\tag — but
    NEVER write \\tag{…} into the formula).
    Repeating the same formula elsewhere: simply set the same {#eq:label} again → shows the same
    number/tag (the first occurrence is the jump target of @eq:label).
  - Code block: label on the opening fence line: ```python {#code:label}[Caption]  →  rendered as "Code N: Caption".
  - Box: label AND/OR [Caption] on the @startbox: line directly after the type (any order), see below.
  - Table: {#tab:label}[Caption] as a line directly below the pipe table  →  rendered as "Table N"
    (caption optional; optionally at the end {zoom=X} = font size ×X, e.g. {zoom=0.8} for wide tables).
- Cross-references as NORMAL RUNNING TEXT (never in backticks, code blocks or quotes):
  @fig:label / @eq:label / @code:label / @box:label / @tab:label / @sec:label
  → replaced by clickable references ("Fig. N" / "Eq. N" / "Code N" / "Theorem N" / "Table N" / "Sec. N.M"; labels follow the course language).
  Correct: "as shown in @eq:shannon" — Wrong: "as shown in `@eq:shannon`".
  Tasks (ID from the task list) ALWAYS as a SEPARATE LINE (own paragraph), NEVER in the middle of a sentence —
  both render a full-width box:
  @task:ID (e.g. @task:243) → task box (title as link, points, type; students: own progress).
  @task_mc:ID → interactive multiple-choice task directly in the text/on the slide (MC tasks only):
  one question per view, swipeable sideways, submission + result right there; tutors/profs see
  the live answer distribution there. Fits well on a slide of its own (poll during the lecture).
  @task_applet:ID → applet task directly in the text/on the slide (applet tasks only): the applet
  runs embedded, the submission counts as on the task page (points + feedback below).
  ALWAYS write @-references with the ACTUAL label or the ACTUAL ID and WITHOUT curly
  braces: @task:243 NOT @task:{243}, @cite:shannon1948 NOT @cite:{key} —
  curly braces belong ONLY to the label markers ({#fig:label}, {#eq:label}, …), never to @-references.
  @eq:label and @cite:key / @citet:key / @citep:key are also allowed INSIDE formulas ($...$ / $$...$$)
  (preferably inside \\text{…}) → clickable upright text ("Eq. N" / "[N]" / "Author (Year)" /
  "(Author, Year)"), e.g. \\text{see @eq:shannon} or \\text{cf. @cite:shannon1948}.
  All other reference types (@fig:/@code:/@box:/@tab:/@sec:) are NOT resolved inside formulas —
  avoid them there.
- References to people (platform username, e.g. from the profile link /u/<username>):
  @username → the real name in running text; clicking opens a DM chat with the person directly
  (the page stays open). Example: "Feel free to ask @mmuster."
  @profile:username → ALWAYS as a SEPARATE LINE: profile tile (profile picture + name; click → profile,
  💬 button → DM chat). Write usernames exactly as they are (letters, digits, . _ -).
  A trailing period does not count as part of the name (end of sentence is fine); directly attached characters as in
  "@mmuster-group" would be read as part of the name. Only use real usernames —
  unknown ones remain plain text "@name" (greyed out for @profile:).
- Mathematical boxes for definitions, theorems, lemmas, propositions, corollaries, proofs and
  examples — markers EACH on their OWN line, content in between (Markdown, $...$ and @-references allowed):
  @startbox:theorem[Name] {#box:label}
  ...box content...
  @endbox
  → rendered as "Theorem N: Name" (type as header; [Caption] and {#box:label} optional, any
  order on the @startbox: line). Available types: theorem, definition, lemma, proposition, corollary, proof, example
  (German aliases korollar, beweis, beispiel are also accepted). Note: `satz` exists as a SEPARATE type for the German
  "Satz" (rendered "Satz" in German courses, "Theorem" in English ones) — only use it if the source/context
  distinguishes Satz from Theorem.
  Boxes are NESTABLE (any depth): a @startbox:{type} inside a box opens an inner box,
  each with its own @endbox (e.g. proof box inside a theorem box) — an @endbox always closes the
  most recently opened (inner) box, the outer box gets its own @endbox.
  IMPORTANT: @startbox:… STARTS a box and @endbox closes it; @box:label REFERENCES a
  labelled box in running text ("Theorem N") — do NOT confuse the two syntaxes.
- Note boxes for special paragraphs (e.g. central key points, typical mistakes, side remarks, questions):
  @startbox:keypoint  …  @endbox  (types: keypoint, hint, remark, warning, question; the German aliases
  merksatz, hinweis, bemerkung, warnung, frage are also accepted)
  IMPORTANT: The markers @startbox:… and @endbox are NOT code — NEVER put them in backticks or code blocks,
  otherwise the box will NOT be rendered.
- Columns (several columns side by side, also nested) — markers EACH on their own line at the start of the line:
  @startcolumn:2
  ...content of column 1...
  @nextcolumn:1
  ...content of column 2...
  @endcolumn
  → rendered as a column row (grid). Weight = positive number after ":" (default 1) = width share
  (e.g. 2:1); each "@nextcolumn[:weight]" line starts another column. Cell content = normal
  Markdown (headings, bullets, formulas, media, boxes, code, further column rows for nesting).
  Content BEFORE "@startcolumn" (e.g. a heading) stays full-width above the column row. 2–4 columns
  are sensible — for comparisons (e.g. two approaches, before/after) and mixed rows
  (e.g. full width at the top, 2 columns below).
  IMPORTANT: Each column row has exactly ONE "@endcolumn" marker, at the very END — the columns
  are NOT closed individually (unlike boxes!). "@nextcolumn[:weight]" only separates them.
  So this is WRONG:
  @startcolumn:2
  ...column 1...
  @endcolumn        ← too early: breaks off the column row after column 1
  @nextcolumn:1
  ...column 2...
  @endcolumn
- Code blocks: fenced block with the language on the opening line (``` + language, any
  highlight.js language, e.g. python) → rendered with syntax highlighting.
- Tables: pipe tables; label LINE {#tab:label}[Caption] directly below the table (see above).
- If graphs are needed for the description: use Mermaid (```mermaid … ```).
  Important: node texts with special characters (e.g. round brackets or <, > in formulas) MUST be put in double
  quotes: e.g. C["H(X) = log2(n)"] (NOT C[H(X) = log2(n)]).
  Math in node/edge texts with $$…$$ (KaTeX, rendered natively), e.g. A["$$x^2 - 2x + 1$$"].
  ONLY ONE $$…$$ block per text — several $$…$$ blocks in one text break the diagram. Mix of
  formula AND normal text: everything in ONE $$…$$ block, normal text with \\text{…}, e.g.
  A["$$b\\text{: coefficients of } b \\text{ in the basis } \\{e_1,\\ldots,e_m\\}$$"].
  Label/caption as for code blocks on the opening line: ```mermaid {#code:label}[Caption]
  → rendered as "Code N: Caption" below the diagram (label important diagrams
  that are referred to in the text). Optional {.zoom=X} (size ×X) and/or {.height=Y} (max height
  Y px; {.height=auto} = no height cap), e.g. ```mermaid {#code:label}[Caption]{.zoom=1.5}
"""

SCRIPT_MARKDOWN_MANUAL = MARKDOWN_MANUAL + """\
- Do NOT start the content with an H1 heading (the chapter title is displayed separately); use ## for sections and ### for subsections.
- LABEL EVERY HEADING (##/###/####) with a {#sec:label} at the end of the line — including those not referred to in the text (e.g. ## Fundamentals {#sec:fundamentals} → "N.M Fundamentals").
- Chapter label: At the very beginning of the chapter, as a SEPARATE LINE (the first non-empty line of the content, BEFORE the first heading), stands the {#sec:label} of the chapter. This line is NOT rendered — it only serves as the chapter's label. From OTHER chapters, the whole chapter is referenced with @sec:label (rendered as "Ch. N").
- Label all objects you refer to in the text, AND important definitions, theorems and formulas (important definitions/theorems as boxes, e.g. @startbox:definition {#box:…} or @startbox:theorem {#box:…}) — even without immediate reference in the text, so that they can be referenced in later chapters and exercises. Do not reuse labels that already exist (see "other chapters" above) and do not invent labels that are already taken there.
- ALWAYS label IMPORTANT EQUATIONS with {#eq:label} (directly after the $$…$$ line) — including those not referred to in the text: central formulas (main formulas, important definitions/identities, central equations from theorems) get a label so that they can be referenced in later chapters and exercises.
- Cross-references to figures/equations/code/boxes/tables/sections/chapters in OTHER chapters work the same way: use the labels listed there (e.g. @fig:entropy, @eq:shannon, @code:sort, @box:pythagoras, @tab:probabilities, @sec:statistics).
- Use boxes CONSISTENTLY: EVERY paragraph set off as a definition/theorem/lemma/proposition/corollary/proof/example becomes a box (not normal running text); note boxes (keypoint, hint, remark, warning, question) for central key points, typical mistakes, important side remarks — not for normal running text.
- Code blocks automatically show line numbers. Optional tokens directly after the language on the opening line: {.zoom=auto} (default: code that is too wide is scaled down automatically) or {.zoom=1.5} (fixed font size, code that is too wide scrolls horizontally); {.height=300} (max height in px + internal scrolling), {.height=auto} (default in the script: full height).
"""

SLIDES_MARKDOWN_MANUAL = MARKDOWN_MANUAL + """\
- Slides are separated by a line of its own containing exactly "---" (nothing else on the line).
- Optional: A slide can be split into vertically stacked SUB-SLIDES that appear one after another in the presentation (with ↓) — e.g. to build up an explanation step by step: separate them with a line of its own containing exactly "--" (nothing else on the line). Each sub-slide is like a normal slide (own directives, "notes" etc.). Use sparingly (max. 1–2 slides per deck with max. 3–4 sub-slides each); "--" is ONLY allowed within a slide and NEVER as a replacement for "---".
- Directives are at the VERY TOP of the slide — directly after the "---" separator line, BEFORE the title and before any other content. Each directive on its own line, each at most ONCE per slide, only these values:
  layout: center | topleft | default
  transition: fade | slide | zoom | none | autoanimate
  class: <identifier>
  notes: <speaker note, single line>
  background: ![Title](/media/…/file.png) or ![Title](/media/…/file.html) or ![Title](https://…)
  (optional for .html applets: {zoom=X} at the end — scale applet content by factor X)
  ATTENTION: Directives are ONLY recognised in the first lines of the slide. If a directive appears anywhere else (e.g. after the title or in the middle of the text), it is NOT treated as a directive but rendered as visible slide text — that is an error.
  CORRECT (directives directly after the "---", BEFORE the title):
  ---
  notes: What I say about this slide as the lecturer
  transition: fade
  ## Slide title
  ...content...

  WRONG (directive after the title):
  ---
  ## Slide title
  transition: fade    ← rendered as visible text!
  ...content...
- "notes" is MANDATORY for every content slide (1–3 full sentences: what you say about the slide as the lecturer — somewhat more depth/context than on the slide itself; the notes are NOT visible to students). The title slide and section slides may omit "notes".
- ASSIGNMENT OF NOTES: The "notes:" line belongs to the slide whose CONTENT it explains — it goes at the BEGINNING of exactly that slide (directly after the "---" separator line, BEFORE the "## Title"). NEVER write the note for the previous slide at the beginning of the next slide: once the content of slide 3 is finished and you write the "---" for slide 4, the note for slide 3 must already be at the BEGINNING of slide 3 — never after the "---".
- "layout:" is usually OMITTED for normal content slides → default layout "default": title at the top left, remaining content vertically centred in the slide area. "layout: topleft" only for slides with A LOT of text (content directly below the title, without centring).
- "layout: center" ONLY for the title slide and short, centred slides (e.g. section heading).
- "background" (optional) ONLY use it if the instruction explicitly asks for a slide background (e.g. an animated applet background for the title slide): full-area image, .html applet or (if explicitly requested) an external website (https://…) behind the slide — path exactly as in the media list; .html applets and external websites remain interactive behind the slide. Do NOT additionally embed the medium as a snippet in the slide text. Note: applet/website backgrounds are not printed in the PDF export — if the background should also be visible in the PDF, use an image (.png/.jpg).
- "transition" is "autoanimate" by default (Reveal auto-animate: the content animates between the slides). For an individual slide, set a classic transition ("fade", "slide", "zoom" or "none") if auto-animate is disruptive there or a specific transition is desired (e.g. "none" for section slides). Note: A zoomed applet ({zoom=X}) is automatically skipped by auto-animate (the applet zoom is preserved, the applet simply fades in/out) — this does not change the transition choice of the slide.
- Title slide with "#", titles of content slides as "##" (e.g. "## Recursion — tree diagram").
- Supertitles: Slides that start with a sub-heading (##, ###, …) show the most recently seen parent headings in small print at the top ("H1 > H2"). If a heading is too long for that, give it a short title at the end of the line: "# Long title {short: Short title}" — the supertitles of the following slides then show the short title (the addition itself is not displayed; it goes before any {#sec:label}). An empty short title "{short:}" omits the heading from the supertitles entirely.
- Short, concise slides: max. 5–6 bullets per slide, one bullet max. 1–2 lines, one central message per slide.
  Central statements, definitions and formulas as display math ($$...$$) or as a highlighted bullet — not as long running text.
  SUMMARISE long sentences and rephrase them into bullets — do not copy whole paragraphs.
- No manual slide numbers or "Slide N" texts — the numbering is displayed automatically.
- Media: embed them if they really fit the content (sparingly: max. 1–2 per slide, max. 3–5 in the whole deck).
  Media with the .html extension are interactive applets — they are rendered as an interactive preview (iframe) and embedded in Markdown exactly like images. External websites (https://…) are ONLY embedded if the instruction explicitly asks for it (then as an iframe, without a label, in Markdown like an image: ![Title](https://…)). External websites & YouTube links (watch?v=…, youtu.be/…, shorts/…) are embedded automatically (16:9 embed player); {height=…} fixes the iframe height (width proportional).
- Labels: objects that ALSO OCCUR IN THE SCRIPT (see "labels" of the chapters above): reuse the labels already assigned there EXACTLY (same spelling, snake_case) — this gives the slide the same number as the script and the number is rendered as a link to the script. Do NOT invent new labels for such objects.
  Labels for new objects that only occur in this slide deck: fresh, unique snake_case labels that do NOT collide with ANY of the listed script labels (these get their own slide numbering (S1), (S2), …).
  Only label objects that you actually embed or refer to — not every formula needs a label.
- Put central theorems/definitions/examples in boxes (with {#box:label}) if space permits — sparingly, only the truly central ones.
  Give EVERY box a [Caption] on the @startbox: line (name from the source, otherwise short and descriptive), e.g.
  @startbox:definition[Derivative] {#box:derivative}  →  header "Definition N: Derivative".
- Step-by-step reveal (use sparingly, max. ~3 markers per slide), each at the end of the line (after a bullet, paragraph or $$…$$ formula):
  - {#fragment} → the element only appears in the presentation with an extra click (e.g. building up an argument step by step). Works at the end of the line after bullets/paragraphs/formulas, directly after images/applets/videos (also without {#fig:…}, e.g. ![](image.png){#fragment}) and in the line after tables and code blocks.
  - {#fragment:id} (e.g. {#fragment:step-1}) → all elements with the same ID appear SIMULTANEOUSLY (e.g. two bullets or a text with a formula on one click).
  - {#Fragment} (capital letter, WITHOUT ID) → this element AND all following content of the slide only appear with a single click ("and now the rest" effect). Attention: own fragments after such a gate are revealed together with it.
  - Formula parts step by step (sparingly, max. 2–3 parts per formula): \\fragment{term} directly in the formula ($$…$$ or $…$) → the wrapped part only appears with an extra click (e.g. explaining a formula term by term or adding an underbrace in a later step). \\fragment{id}{term} → all parts with the same ID appear simultaneously.
  - Auto-animate element ID (ONLY if the content between two consecutive slides without an ID is not paired cleanly by position, e.g. because a list item was inserted in between): {#aaid:<label>} at the end of the line (or after $$…$$/{#eq:…}/image snippet) — elements with the same label on both slides animate into each other by ID.
- Code blocks: for a short highlighted snippet in running text: @startbox:code … @endbox (dark code box with "Code" header, fenced block inside).
  Line numbers are always displayed. Highlight lines + switch step by step (sparingly): {#lines:1,3-5} directly after the language on the opening line → these lines are highlighted (and automatically scrolled into view), "|" = further step (e.g. ```python {#lines:1|2-3}).
  Tokens directly after the language on the opening line (any order, also without spaces): {#lines:…}, {#aaid:…} (auto-animate ID), {.zoom=…}, {.height=…}, {#code:label}[caption] (numbered code block "Code N: caption", number clickable if the label also occurs in the script).
  {.zoom=auto} (default, need not be specified): code that is too wide is automatically scaled down until it fits. {.zoom=1.5} = fixed font size ×1.5 (code that is too wide then scrolls horizontally).
  {.height=300} = max height in px + internal scrolling. Without it, a default max height applies (as with applets, longer code scrolls). {.height=auto} = full height without scrolling — if the slide then does not fit, it (and if necessary the code font) is scaled down automatically (for very long code, better shorten it or split it across several slides).
- Highlighting: @startbox:highlight … @endbox → transparent, blurred area in the primary colour (e.g. for titles on deck slides); @boxcolor:<colour> as the first line of a slide → override the box colour (hex, rgb()/rgba(), CSS colour name).
"""

# ─── content_edits specifications (partial edits) ───────────

SCRIPT_CONTENT_EDITS_SPEC = """\
Each edit object contains a key "op" with exactly one of these values:
- {"op": "replace_section", "heading": "### Example", "content": "..."}
  Replaces the content of the section (everything from the heading line up to the next heading — subsections below it remain untouched) with the new "content".
  "heading" = the EXISTING heading line of the section, VERBATIM (incl. # characters, exactly as in the existing content).
  "content" = complete NEW section content WITHOUT the heading line itself (which is kept).
- {"op": "insert_after", "heading": "## Fundamentals", "content": "..."}
  Inserts the "content" directly AFTER the given section. The content may contain its own headings (e.g. a new "###" section).
- {"op": "delete_section", "heading": "### Old example"}
  Deletes the entire section (heading + content).
- {"op": "replace_span", "old": "...", "new": "..."}
  Replaces a SHORT (max. 1-2 lines) snippet that occurs EXACTLY ONCE in the existing content VERBATIM with "new". Only for changes within a paragraph that do not affect a whole section. "old" must occur exactly like this in the existing content (incl. all backslashes, spaces and line breaks).
Rules for "content_edits":
- Use ONLY headings and snippets that actually exist in the existing content — do not invent any.
- Each "heading" or "old" must occur EXACTLY ONCE in the content (unique); the edits must not overlap.
- Preserve existing fig/eq/code/box/tab labels and @fig:/@eq:/@code:/@box:/@tab:/@task:/@task_mc:/@task_applet: references unless the instruction requires otherwise.
- If the change affects a large part of the chapter, use "content" (full text) INSTEAD.
"""

SLIDES_CONTENT_EDITS_SPEC = """\
Each edit object contains a key "op" with exactly one of these values:
- {"op": "replace_slide", "slide": 3, "content": "..."}
  Replaces slide 3 (number see the "%% Folie N %%" markers above) with a new slide. "content" = complete NEW slide content in slide format (incl. directives such as "notes:", WITHOUT "%%" markers).
- {"op": "insert_slide_after", "slide": 3, "content": "..."}
  Inserts a new slide directly AFTER slide 3. "slide": 0 = as the FIRST slide of the deck.
- {"op": "delete_slide", "slide": 4}
  Deletes slide 4.
- {"op": "replace_span", "old": "...", "new": "..."}
  Replaces a SHORT (max. 1-2 lines) snippet that occurs EXACTLY ONCE in ONE (sub-)slide VERBATIM with "new". Only for changes within a (sub-)slide that do not affect a whole slide. "old" must occur exactly like this in the existing content (incl. all backslashes, spaces and line breaks) and must NOT contain a separator ("---" or "--").
Rules for "content_edits":
- Use ONLY slide numbers and snippets that actually exist in the existing deck — do not invent any.
- Slide numbers refer to the whole slide INCLUDING all its "--" sub-slides: replace_slide/delete_slide remove/replace the complete content of the slide (all sub-slides); for a change to ONLY ONE sub-slide without replacing the full text of the slide, use "replace_span" (the snippet stays within the sub-slide).
- A slide is touched at most ONCE with replace_slide or delete_slide (do not combine these two ops on the same slide); several insert_slide_after or replace_span are allowed as long as each snippet remains unique.
- Preserve existing fig/eq/code/box labels and @-references unless the instruction specifies otherwise.
- NEVER copy the "%% Folie N %%" markers into "content", "old" or "new".
- If the change affects a large part of the deck, use "content" (full text) INSTEAD.
"""
