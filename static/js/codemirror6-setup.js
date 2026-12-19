// CodeMirror 6 setup — loads the CM6 core (jsDelivr CDN, versions pinned via
// import map) and connects it to the shim
// (static/js/codemirror6-shim.js).
//
// All templates keep using the CM5-compatible API
// (CodeMirror.fromTextArea + editor methods); the translation to CM6
// happens here.
//
// No CSS link for the core: @codemirror/view injects the base styles
// at runtime (style-mod). Own rules (frame, fallback textarea,
// search matches) live in main.css.
//
// Version pinning: ALL packages (incl. the internal @lezer/* parsers) are mapped
// to exactly one URL per package via the INLINE import map in base.html (JSON: templates/codemirror6-
// importmap.json).
// IMPORTANT: never import individual +esm/CDN URLs directly here — jsDelivr
// then resolves the internal bare imports to (possibly newer) versions and
// two instances of @codemirror/state end up in the graph
// ("Unrecognized extension value" / broken instanceof).
// New languages: import the bare specifier here + add an entry to the import map.

// ── CM6 core (via import map, pinned) ───────────────────────────────
import { EditorState, EditorSelection, Compartment, StateField, RangeSetBuilder, Prec } from "@codemirror/state";
import { EditorView, Decoration, keymap, lineNumbers, highlightActiveLine, highlightActiveLineGutter, drawSelection, rectangularSelection, crosshairCursor } from "@codemirror/view";
import { defaultKeymap, history, historyKeymap, indentMore, indentLess } from "@codemirror/commands";
import { closeBrackets, closeBracketsKeymap, autocompletion, completeFromList, snippet, insertCompletionText, acceptCompletion, completionStatus, selectedCompletionIndex, setSelectedCompletion } from "@codemirror/autocomplete";
import { search, searchKeymap, gotoLine } from "@codemirror/search";
import { StreamLanguage, bracketMatching, indentOnInput, HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { tags as t } from "@lezer/highlight";
import { markdown } from "@codemirror/lang-markdown";
import { python } from "@codemirror/lang-python";
import { html } from "@codemirror/lang-html";
import { css } from "@codemirror/lang-css";
import { javascript } from "@codemirror/lang-javascript";
import { json } from "@codemirror/lang-json";
import { cpp } from "@codemirror/lang-cpp";
import { sql } from "@codemirror/lang-sql";
import { yaml } from "@codemirror/lang-yaml";
import { xml } from "@codemirror/lang-xml";
import { oneDark } from "@codemirror/theme-one-dark";
// CM5 legacy modes (StreamLanguage definitions, mapped via import map)
import { shell } from "@codemirror/legacy-modes/mode/shell";
import { nginx } from "@codemirror/legacy-modes/mode/nginx";
import { toml } from "@codemirror/legacy-modes/mode/toml";
import { properties } from "@codemirror/legacy-modes/mode/properties";

// Since @codemirror/commands 6.11.0 (and analogously search/autocomplete) these
// packages deliver their keymaps as RAW binding arrays instead of keymap.of(...)
// extensions. @codemirror/state cannot flatten that →
// "Unrecognized extension value in extension set". The wrapping is correct in
// either of the two variants, so that both package flavors work.
const keymapExt = (bindings) => (Array.isArray(bindings) ? keymap.of(bindings) : bindings);

// ── AICampus annotations (port of codemirror-mode-aicampus.js) ───────
// StateField instead of overlay mode: one scan over the document puts the
// cm-ta-* classes ON TOP OF the markdown highlighting. Rule order and
// behavior match the CM5 overlay 1:1 — including the
// quirk that an opening backtick "swallows" the rest of the line.
const FENCE_OPEN = /^[ \t]*(?:`{3,}|~{3,})/;
const FENCE_CLOSE = /^[ \t]*(?:`{3,}|~{3,})[ \t]*$/;
const BLOCK_MATH_CLOSE = /^\s*[^$]*\$\$/;
const MATH_SAME_LINE = /[^$]*\$\$/;
const MATH_INLINE = /^\$[^$]*\$/;
const RE_STARTBOX = /^@startbox(?::[\w-]+)?/;
const RE_ENDBOX = /^@endbox\b/;
const RE_STARTCOL = /^@startcolumn(?::[0-9]+(?:\.[0-9]+)?)?/;
const RE_NEXTCOL = /^@nextcolumn(?::[0-9]+(?:\.[0-9]+)?)?/;
const RE_ENDCOL = /^@endcolumn\b/;
const RE_LABEL = /^\{[#.][^}\n]*\}/;
const RE_ZOOM = /^\{zoom=\d+(?:\.\d+)?\}/;
const RE_REF = /^@[A-Za-z_][\w-]*:[\p{L}\p{N}_./()#-]+/u; // u flag: umlauts in labels
const RE_PLAIN = /^[^$`@{]+/;

const DEC = {
  math: Decoration.mark({ class: "cm-ta-math" }),
  box: Decoration.mark({ class: "cm-ta-box" }),
  label: Decoration.mark({ class: "cm-ta-label" }),
  ref: Decoration.mark({ class: "cm-ta-ref" }),
};

function scanAnnotations(doc) {
  const builder = new RangeSetBuilder();
  let fence = false;
  let blockMath = false;
  // iterLines() delivers only the TEXT (string) per line — the line
  // offset is carried along manually (update before EVERY exit from the loop,
  // not only at the end).
  let lineFrom = 0;
  for (const text of doc.iterLines()) {
    const lineTo = lineFrom + text.length;
    // Fenced code block: no annotations inside, the closing
    // line also stays unmarked.
    if (fence) {
      if (FENCE_CLOSE.test(text)) fence = false;
      lineFrom = lineTo + 1;
      continue;
    }
    let p = 0;
    // Multi-line formula: look for the closing $$ — marked up to there,
    // then continue with the normal rules (rest of the line).
    if (blockMath) {
      const m = BLOCK_MATH_CLOSE.exec(text);
      if (m) {
        builder.add(lineFrom, lineFrom + m[0].length, DEC.math);
        blockMath = false;
        p = m[0].length;
      } else {
        builder.add(lineFrom, lineTo, DEC.math);
        lineFrom = lineTo + 1;
        continue;
      }
    }
    while (p < text.length) {
      const rest = text.slice(p);
      let m;
      // Fence opening (only at the line start; labels on the fence line
      // are still marked).
      if (p === 0 && (m = FENCE_OPEN.exec(text))) {
        fence = true;
        p += m[0].length;
        continue;
      }
      // Display formula $$…$$ (possibly closes on the same line)
      if (rest.startsWith("$$")) {
        const close = MATH_SAME_LINE.exec(rest.slice(2));
        if (close) {
          builder.add(lineFrom + p, lineFrom + p + 2 + close[0].length, DEC.math);
          p += 2 + close[0].length;
        } else {
          builder.add(lineFrom + p, lineTo, DEC.math);
          blockMath = true;
          p = text.length;
        }
        continue;
      }
      // Inline formula $…$
      if ((m = MATH_INLINE.exec(rest))) {
        builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.math);
        p += m[0].length;
        continue;
      }
      // Inline code: opening backtick swallows the rest of the line
      // (CM5 quirk, deliberately kept).
      if (rest[0] === "`") { p = text.length; continue; }
      // Boxes/columns (before the generic @type:label rule)
      if ((m = RE_STARTBOX.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_ENDBOX.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_STARTCOL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_NEXTCOL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_ENDCOL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      // Labels/metadata
      if ((m = RE_LABEL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.label); p += m[0].length; continue; }
      if ((m = RE_ZOOM.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.label); p += m[0].length; continue; }
      // Cross-references
      if ((m = RE_REF.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.ref); p += m[0].length; continue; }
      // Plain text: skip sections in one go
      if ((m = RE_PLAIN.exec(rest))) { p += m[0].length; continue; }
      p += 1;
    }
    lineFrom = lineTo + 1;
  }
  return builder.finish();
}

const annotationField = StateField.define({
  create: (state) => scanAnnotations(state.doc),
  update: (value, tr) => (tr.docChanged ? scanAnnotations(tr.state.doc) : value),
  provide: (f) => EditorView.decorations.from(f, (value) => value),
});

// ── NASM x86-64 (port of codemirror-mode-nasm.js) ────────────────────
const NASM_DIRECTIVES = new Set([
  "db", "dw", "dd", "dq", "dt", "resb", "resw", "resd", "resq", "times",
  "section", "segment", "global", "extern", "align", "alignb", "alignw",
  "alignq", "bits", "use16", "use32", "use64", "string",
  "byte", "word", "dword", "qword", "tbyte", "float", "double",
]);
const NASM_INSTRUCTIONS = new Set([
  "nop", "ret", "iret", "iretd", "iretq", "syscall", "sysret", "int", "hlt",
  "mov", "movabs", "movsx", "movsxd", "movzx", "lea", "xchg", "xadd",
  "push", "pop", "pushf", "popf", "pushfq", "popfq",
  "inc", "dec", "neg", "not",
  "add", "sub", "adc", "sbb", "and", "or", "xor", "test", "cmp",
  "mul", "imul", "div", "idiv",
  "shl", "shr", "sal", "sar", "rol", "ror", "rcl", "rcr",
  "cdq", "cqo", "cbw", "cwde", "cdqe",
  "cmc", "clc", "stc", "cld", "std",
  "enter", "leave", "call", "jmp",
  "jz", "jnz", "je", "jne", "jl", "jle", "jg", "jge",
  "jb", "jbe", "ja", "jae", "js", "jns", "jo", "jno", "jp", "jnp",
  "loop", "loope", "loopne", "loopeq", "loopnz", "loopz",
  "rep", "repe", "repne", "repz", "repnz",
  "stosb", "stosw", "stosd", "stosq",
  "movsb", "movsw", "movsd", "movsq",
  "lodsb", "lodsw", "lodsd", "lodsq",
  "scasb", "scasw", "scasd", "scasq",
  "in", "out", "insb", "insw", "insd", "outsb", "outsw", "outsd",
  "wait", "ud2", "ud1", "cpuid", "rdrand", "rdtsc", "rdtscp",
  "sfence", "lfence", "mfence", "pause",
]);
const NASM_REGISTERS = (function () {
  const s = new Set();
  ["rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp", "rsp"].forEach((n) => s.add(n));
  for (let i = 8; i <= 15; i++) {
    s.add("r" + i); s.add("r" + i + "b"); s.add("r" + i + "w");
    s.add("r" + i + "d"); s.add("r" + i + "l");
  }
  ["eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp"].forEach((n) => s.add(n));
  ["ax", "bx", "cx", "dx", "si", "di", "bp", "sp", "ip"].forEach((n) => s.add(n));
  ["al", "bl", "cl", "dl", "ah", "bh", "ch", "dh",
   "sil", "dil", "bpl", "spl"].forEach((n) => s.add(n));
  ["cs", "ds", "es", "fs", "gs", "ss"].forEach((n) => s.add(n));
  for (let j = 0; j < 8; j++) s.add("st" + j);
  for (let k = 0; k < 16; k++) s.add("xmm" + k);
  return s;
})();

const nasmLanguage = StreamLanguage.define({
  name: "nasm",
  languageData: () => ({ lineComment: ";", indentUnit: 4 }),
  token(text, state) {
    // Always match explicitly at the current position (the leftmost
    // match of exec() on the whole rest would fail from the 2nd occurrence
    // per line).
    function matchAt(pattern) {
      const m = pattern.exec(text.slice(state.pos));
      if (m && m.index === 0) { state.pos += m[0].length; return m[0]; }
      return null;
    }
    if (matchAt(/;.*/)) return "comment";
    if (matchAt(/%[a-zA-Z_][\w.]*/)) return "keyword";
    if (matchAt(/0[xX][0-9a-fA-F]+/)) return "number";
    if (matchAt(/%[01]+/)) return "number";
    if (matchAt(/\d+[dhwbt]?/)) return "number";
    const ident = matchAt(/[a-zA-Z_.$][\w.$-]*/);
    if (ident) {
      // Label: directly after the identifier a ":" (possibly after whitespace)
      const label = /^\s*:/.exec(text.slice(state.pos));
      if (label && label.index === 0) return "variableName";
      const low = ident.toLowerCase();
      if (NASM_DIRECTIVES.has(low)) return "keyword";
      if (NASM_INSTRUCTIONS.has(low)) return "variableName";
      if (NASM_REGISTERS.has(low)) return "number";
      return null; // extern, sections, symbols — neutral
    }
    if (matchAt(/[ \t]+/)) return null;
    return null; // StreamLanguage advances one character on its own without progress
  },
});

// ── Modes: CM5 names → CM6 extensions ────────────────────────────────
function modeName(mode) {
  if (!mode) return null;
  if (typeof mode === "string") return mode;
  if (typeof mode === "object" && mode.name) return mode.name;
  return null;
}

const legacyLanguages = {
  shell: StreamLanguage.define(shell),
  nginx: StreamLanguage.define(nginx),
  toml: StreamLanguage.define(toml),
  // legacy-modes has no ini mode → .ini files get
  // properties-like highlighting (key =/ : value, #/;/! comments).
  ini: StreamLanguage.define(properties),
};

function languageFor(mode) {
  switch (modeName(mode)) {
    case "python": return python();
    case "javascript": return javascript();
    case "htmlmixed":
    case "html": return html();
    case "xml": return xml();
    case "text/css":
    case "css": return css();
    case "markdown":
    case "gfm": return markdown();
    case "aicampus-markdown":
      return [markdown(), annotationField];
    case "application/json":
    case "json": return json();
    case "shell": return legacyLanguages.shell;
    case "yaml": return yaml();
    case "clike": return cpp();
    case "text/x-csrc":
    case "text/x-c": return cpp({ name: "c" });
    case "text/x-c++src":
    case "text/x-cpp": return cpp();
    case "text/x-nasm":
    case "nasm": return nasmLanguage;
    case "text/x-nginx-conf":
    case "nginx": return legacyLanguages.nginx;
    case "text/x-sql":
    case "sql": return sql();
    case "text/x-ini":
    case "ini": return legacyLanguages.ini;
    case "text/x-toml":
    case "toml": return legacyLanguages.toml;
    default: return null; // "text/plain" & unknown modes
  }
}

// ── Autocompletion ──────────────────────────────────────────────────────
// autocompletion() (see _buildExtensions) queries all sources
// on every input; the sources come per mode via the override config:
// - javascript: globalThis (standard lib + DOM) + snippets + local names
//   (shipped with the package, runs via the mode's language data)
// - sql: dialect keywords (shipped with the package)
// - python / c / c++: the package provides no source → simple
//   keyword lists (completeFromList, purely text-based)
// - aicampus-markdown / gfm / markdown: AICampus source (@ commands,
//   references, box types; labels: current document + course-wide refmaps)

const PYTHON_KEYWORDS = [
  "False", "None", "True", "and", "as", "assert", "async", "await",
  "break", "class", "continue", "def", "del", "elif", "else", "except",
  "finally", "for", "from", "global", "if", "import", "in", "is",
  "lambda", "match", "nonlocal", "not", "or", "pass", "raise", "return",
  "try", "while", "with", "yield",
  // Builtins
  "abs", "all", "any", "bin", "bool", "bytearray", "bytes", "callable",
  "chr", "classmethod", "compile", "complex", "delattr", "dict", "dir",
  "divmod", "enumerate", "eval", "exec", "filter", "float", "format",
  "frozenset", "getattr", "globals", "hasattr", "hash", "help", "hex",
  "id", "input", "int", "isinstance", "issubclass", "iter", "len",
  "list", "locals", "map", "max", "memoryview", "min", "next", "object",
  "oct", "open", "ord", "pow", "print", "property", "range", "repr",
  "reversed", "round", "set", "setattr", "slice", "sorted", "staticmethod",
  "str", "sum", "super", "tuple", "type", "vars", "zip",
];

const CPP_KEYWORDS = [
  // C++17/20 keywords
  "alignas", "alignof", "asm", "auto", "bool", "break", "case", "catch",
  "char", "char8_t", "char16_t", "char32_t", "class", "const",
  "consteval", "constexpr", "constinit", "const_cast", "continue",
  "co_await", "co_return", "co_yield", "decltype", "default", "delete",
  "do", "double", "dynamic_cast", "else", "enum", "explicit", "export",
  "extern", "false", "float", "for", "friend", "goto", "if", "inline",
  "int", "long", "mutable", "namespace", "new", "noexcept", "nullptr",
  "operator", "private", "protected", "public", "register",
  "reinterpret_cast", "requires", "return", "short", "signed", "sizeof",
  "static", "static_assert", "static_cast", "struct", "switch",
  "template", "this", "thread_local", "throw", "true", "try", "typedef",
  "typeid", "typename", "union", "unsigned", "using", "virtual", "void",
  "volatile", "wchar_t", "while",
  // Common standard library
  "cin", "cout", "cerr", "clog", "endl", "size_t", "string", "wstring",
  "vector", "map", "set", "unordered_map", "unordered_set", "pair",
  "array", "deque", "stack", "queue", "list", "shared_ptr", "unique_ptr",
  "make_pair", "make_shared", "make_unique", "function", "bind", "begin",
  "end", "sort", "reverse", "min", "max", "swap", "find", "lower_bound",
  "push_back", "pop_back", "emplace_back", "front", "back", "empty",
  "size", "clear", "std", "printf", "scanf", "fprintf", "puts", "malloc",
  "calloc", "realloc", "free", "memcpy", "memset", "strlen", "strcmp",
  "strcat", "snprintf",
];

// Box types (mirrors CALLOUT_TYPES in markdown-renderer.js; only the
// English keywords — German aliases like hinweis/merksatz keep working)
const TA_BOX_TYPES = [
  "keypoint", "hint", "remark", "warning", "example", "code",
  "definition", "theorem", "satz", "lemma", "proposition", "corollary",
  "proof", "question",
];

const TA_COMMANDS = [
  { label: "startbox:", detail: _("Open box (type: …)") },
  { label: "endbox", detail: _("Close box") },
  { label: "startcolumn:", detail: _("Columns: first") },
  { label: "nextcolumn:", detail: _("Columns: next") },
  { label: "endcolumn", detail: _("Columns: end") },
];

const TA_REF_TYPES = [
  { label: "fig", detail: _("Figure") },
  { label: "eq", detail: _("Equation") },
  { label: "tab", detail: _("Table") },
  { label: "box", detail: _("Box (theorem, definition, …)") },
  { label: "code", detail: _("Code block") },
  { label: "task", detail: _("Task") },
  { label: "task_mc", detail: _("Interactive MC task (own line)") },
  { label: "task_applet", detail: _("Interactive applet task (own line)") },
  { label: "cite", detail: _("Citation [N]") },
  { label: "citet", detail: _("Citation „Author (Year)“") },
  { label: "citep", detail: _("Citation „(Author, Year)“") },
  { label: "profile", detail: _("User profile tile (own line)") },
];

// @username / @profile:username → global user search (only referenceable usernames)
function userOptions(prefix) {
  return fetch(`/api/users/search?q=${encodeURIComponent(prefix)}`, { credentials: "same-origin" })
    .then(r => (r.ok ? r.json() : { users: [] }))
    .then(d => (d.users || [])
      .filter(u => /^[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?$/.test(u.username))
      .map(u => ({ label: u.username, type: "variable", detail: u.name || "" })))
    .catch(() => []);
}

// Kinds with refmap labels (→ label completion with source preview)
const REF_KINDS = new Set(["fig", "eq", "code", "box", "tab"]);

// Cursor in a code block? There @ is just text → no AICampus completion.
function insideFence(state, pos) {
  let open = false;
  const lineTo = state.doc.lineAt(pos).number;
  for (let i = 1; i <= lineTo; i++) {
    if (FENCE_OPEN.test(state.doc.line(i).text)) open = !open;
  }
  return open;
}

// All labels of a type defined in the document ({#fig:label} or similar).
function docLabelsFor(state, type) {
  const re = new RegExp("\\{#" + type + ":([\\p{L}0-9_-]+)\\}", "gu");
  const seen = new Set();
  const out = [];
  for (const m of state.doc.toString().matchAll(re)) {
    if (!seen.has(m[1])) { seen.add(m[1]); out.push(m[1]); }
  }
  return out;
}

// ── Course-wide refmaps for label completion ──────────────────────────
// The refmap endpoints deliver ALL labeled objects of the course
// (script + slides) incl. short previews. The completion source can only run
// synchronously → fetch both refmaps once per page and cache them;
// until the response is there (or on non-course pages) only the
// document-local labels are suggested.
let _courseRefData = null;    // { byKind, tasks, references }
let _courseRefPromise = null;

function _courseIdForCompletion() {
  try {
    const cid = (typeof courseId !== "undefined") ? courseId : null;
    return (cid === null || cid === undefined) ? null : cid;
  } catch (e) {
    return null; // TDZ: declared but not yet initialized
  }
}

function ensureCourseRefData() {
  if (_courseRefData || _courseRefPromise) return _courseRefPromise;
  const cid = _courseIdForCompletion();
  if (cid === null) return null; // not a course page → no course references
  const opts = { credentials: "same-origin", cache: "no-store" };
  const get = (url) => fetch(url, opts).then(r => (r.ok ? r.json() : null)).catch(() => null);
  _courseRefPromise = Promise.all([
    get(`/api/courses/${cid}/script-refmap`),
    get(`/api/courses/${cid}/slides-refmap`),
  ]).then(([script, slides]) => {
    if (!script && !slides) { _courseRefPromise = null; return null; } // try again later
    const byKind = {};
    const addKind = (source, kind, labels) => {
      for (const [key, info] of Object.entries(labels || {})) {
        if (key.slice(0, kind.length + 1) !== kind + ":") continue;
        const preview = info.preview
          ? " · " + String(info.preview).replace(/\s+/g, " ").trim().slice(0, 60)
          : "";
        (byKind[kind] = byKind[kind] || []).push(
          { label: key.slice(kind.length + 1), detail: source + preview });
      }
    };
    for (const kind of ["fig", "eq", "code", "box", "tab"]) {
      addKind(_("Lecture notes"), kind, script && script.labels);
      addKind(_("Slides"), kind, slides && slides.labels);
    }
    _courseRefData = {
      byKind,
      tasks: (script && script.tasks) || {},
      references: (script && script.references) || {},
    };
    return _courseRefData;
  });
  return _courseRefPromise;
}

// AICampus markdown: two-stage completion.
//   "@<word>"            → @ commands + reference types
//   "@<type>:<label prefix>" → labels of this type (or box types
//                             after "@startbox:")
// validFor controls which characters filter the list locally (instead of
// asking again) — the switch point ":" thus triggers the 2nd stage.
const aicampusCompletion = (context) => {
  const state = context.state;
  if (insideFence(state, context.pos)) return null;
  // 100 characters before the cursor suffice (commands/labels are short).
  const before = state.sliceDoc(Math.max(0, context.pos - 100), context.pos);

  // Stage 2: "@type:label prefix" (IMPORTANT: u flag — without it
  // \p{L} degenerates to a literal char class [p{L}] and nothing would match)
  const ref = /@([\p{L}_-]+):([\p{L}0-9_.-]*)$/u.exec(before);
  if (ref) {
    const type = ref[1], prefix = ref[2];
    if (type === "profile") {
      // @profile:username → user search (async, from 1 character)
      if (!prefix) return null;
      return userOptions(prefix).then(options =>
        options.length ? { from: context.pos - prefix.length, options, filter: false } : null);
    }
    let options;
    if (type === "startbox") {
      options = TA_BOX_TYPES
        .filter(t => t.startsWith(prefix))
        .map(t => ({ label: t, type: "keyword", detail: _("Box type") }));
    } else if (type === "startcolumn" || type === "nextcolumn") {
      options = []; // numeric column indices — no completion
    } else if (type === "task" || type === "task_mc" || type === "task_applet") {
      // @task:{id} → course tasks (title from the script refmap)
      const tasks = _courseRefData ? _courseRefData.tasks : {};
      options = Object.values(tasks)
        .filter(t => String(t.id).startsWith(prefix) && (type === "task" || t.taskType === type.slice(5)))
        .map(t => ({ label: String(t.id), type: "reference", detail: t.title || "" }));
    } else if (type === "cite" || type === "citet" || type === "citep") {
      // @cite{,t,p}:{key} → BibTeX keys of the course sources
      const refs = _courseRefData ? _courseRefData.references : {};
      options = Object.values(refs)
        .filter(r => String(r.key).startsWith(prefix))
        .map(r => ({
          label: String(r.key), type: "reference",
          detail: [r.authors, r.year != null ? `(${r.year})` : null,
            r.num != null ? `[${r.num}]` : null].filter(Boolean).join(" "),
        }));
    } else if (REF_KINDS.has(type)) {
      // fig/eq/code/box/tab: first the labels of the current document,
      // then the course-wide ones from both refmaps (resolution order).
      const seen = new Set();
      options = [];
      const take = (label, detail) => {
        if (seen.has(label) || !label.startsWith(prefix)) return;
        seen.add(label);
        options.push({ label, type: "reference", detail });
      };
      for (const l of docLabelsFor(state, type)) take(l, "dieses Dokument");
      for (const o of (_courseRefData && _courseRefData.byKind[type]) || []) take(o.label, o.detail);
    } else {
      options = []; // unknown type (e.g. sec) → no completion
    }
    if (!options.length) return null;
    return {
      from: context.pos - prefix.length,
      options,
      validFor: /^[\p{L}0-9_.-]*$/u,
    };
  }

  // Stage 1: "@word prefix". No alphanumeric may precede the @,
  // otherwise it is probably an email address, not AICampus syntax.
  const word = /(^|[^A-Za-z0-9])@([\p{L}_-]*)$/u.exec(before);
  if (word) {
    const prefix = word[2];
    const options = []
      .concat(TA_COMMANDS.map(c => ({ label: c.label, type: "keyword", detail: c.detail })))
      .concat(TA_REF_TYPES.map(r => ({ label: r.label + ":", type: "reference", detail: r.detail })))
      .filter(o => o.label.startsWith(prefix));
    // from 2 characters additionally users (@username); then without validFor →
    // every input asks again (server filters)
    if (prefix.length >= 2) {
      return userOptions(prefix).then(users => {
        const all = options.concat(users);
        return all.length ? { from: context.pos - prefix.length, options: all } : null;
      });
    }
    if (!options.length) return null;
    return {
      from: context.pos - prefix.length,
      options,
      validFor: /^[\p{L}_-]*$/u,
    };
  }
  return null;
};

// ── LaTeX in formulas: \begin{…}→\end{…} + command completion ────────
// Only inside $…$ / $$…$$ (never in code blocks/inline code).
// Returns: "display" ($$…$$), "inline" ($…$) or false.
function inMath(state, pos) {
  let fence = false, display = false;
  const last = state.doc.lineAt(pos).number;
  for (let n = 1; n <= last; n++) {
    const line = state.doc.line(n);
    if (FENCE_OPEN.test(line.text)) { fence = !fence; continue; }
    if (fence) continue;
    const end = n === last ? pos - line.from : line.length;
    let inline = false, code = false;
    for (let i = 0; i < end; i++) {
      const c = line.text[i];
      if (c === "\\") { i++; continue; }
      if (c === "`" && !display && !inline) { code = !code; continue; }
      if (code || c !== "$") continue;
      if (line.text[i + 1] === "$" && !inline) { display = !display; i++; }
      else if (!display) inline = !inline;
    }
    if (n === last) return display ? "display" : inline ? "inline" : false;
  }
  return false;
}

// KaTeX environments (args: required argument directly after \begin{…})
const LATEX_ENVS = [
  "aligned", "align", "align*", "gathered", "gather", "gather*", "split",
  "equation", "equation*", "cases", "rcases", "dcases",
  "matrix", "pmatrix", "bmatrix", "Bmatrix", "vmatrix", "Vmatrix", "smallmatrix",
  ["array", "{cc}"], "CD",
];
// Allowed only in display mode ($$…$$) (KaTeX error in $…$)
const DISPLAY_ONLY_ENVS = new Set(["align", "align*", "gather", "gather*", "split", "equation", "equation*", "CD"]);

// Does a matching \end{env} already follow (before the next \begin{env}, within
// the formula = up to the next $)? → do not insert a second \end.
function hasEndAfter(state, pos, env) {
  let text = state.sliceDoc(pos, pos + 5000);
  const dollar = text.indexOf("$");
  if (dollar >= 0) text = text.slice(0, dollar);
  const end = text.indexOf("\\end{" + env + "}");
  const begin = text.indexOf("\\begin{" + env + "}");
  return end >= 0 && (begin < 0 || end < begin);
}

// For EVERY cursor (multi-cursor): replace "\begin{prefix" before the cursor with
// "\begin{env}" (+ args) and — if not yet there — add \end{env}:
// in $$…$$ with an indented empty line (cursor there), in $…$
// single-line (line breaks are not possible there).
// env=null (manually typed "}"): take the typed name in each case;
// cursors without \begin{…} then get a normal "}".
// Returns false if there is no \begin{…} at any cursor.
function insertEnv(view, env, args = "") {
  const { state } = view;
  const typed = !env;
  let hit = false;
  const tr = state.changeByRange((r) => {
    const line = state.doc.lineAt(r.from);
    const m = /\\begin\{([A-Za-z]*\*?)$/.exec(state.sliceDoc(line.from, r.from));
    const name = env || (m && m[1]);
    const math = r.empty && m && name && inMath(state, r.from);
    if (!math) {
      if (!typed) return { range: r };
      if (r.empty && state.sliceDoc(r.from, r.from + 1) === "}") return { range: EditorSelection.cursor(r.from + 1) };
      return { changes: { from: r.from, to: r.to, insert: "}" }, range: EditorSelection.cursor(r.from + 1) };
    }
    hit = true;
    const from = r.from - m[1].length;
    let to = r.from;
    if (state.sliceDoc(to, to + 1) === "}") to++; // closeBrackets "}"
    const indent = /^\s*/.exec(line.text)[0];
    let insert = name + "}" + args, cursor = from + insert.length;
    if (hasEndAfter(state, to, name)) {
      // \end is already there → only insert "env}"
    } else if (math === "inline") {
      insert += "  \\end{" + name + "}";
      cursor += 1;
    } else {
      cursor += 1 + indent.length + 2;
      insert += "\n" + indent + "  \n" + indent + "\\end{" + name + "}";
    }
    return { changes: { from, to, insert }, range: EditorSelection.cursor(cursor) };
  });
  if (!hit) return false;
  view.dispatch(state.update(tr, { scrollIntoView: true, userEvent: typed ? "input.type" : "input.complete" }));
  return true;
}

// Manually typed "}" after \begin{env} → add \end{env}.
const latexEnvClose = Prec.high(EditorView.inputHandler.of((view, from, to, text) =>
  text === "}" && !view.state.readOnly && insertEnv(view, null)));

// Snippet with tab fields; CM snippets can only handle ONE cursor → with
// multi-cursor insert the text without fields at all cursors (cursor
// in the first field each).
function latexSnippet(tpl) {
  const snip = snippet(tpl);
  const plain = tpl.replace(/\$\{\}/g, "");
  const back = plain.length - tpl.indexOf("${}");
  return (view, c, from, to) => {
    if (view.state.selection.ranges.length === 1) return snip(view, c, from, to);
    const spec = insertCompletionText(view.state, plain, from, to);
    spec.selection = EditorSelection.create(
      spec.selection.ranges.map((r) => EditorSelection.cursor(r.head - back)), spec.selection.mainIndex);
    view.dispatch(spec);
  };
}

// Common KaTeX commands; ${} = tab fields.
const LATEX_SNIPPETS = {
  frac: "{${}}{${}}${}", dfrac: "{${}}{${}}${}", sqrt: "{${}}${}", binom: "{${}}{${}}${}",
  text: "{${}}${}", mathrm: "{${}}${}", mathbf: "{${}}${}", mathbb: "{${}}${}",
  mathcal: "{${}}${}", operatorname: "{${}}${}", hat: "{${}}${}", bar: "{${}}${}",
  vec: "{${}}${}", tilde: "{${}}${}", dot: "{${}}${}", overline: "{${}}${}",
  underline: "{${}}${}", underbrace: "{${}}_{${}}${}", left: "( ${} \\right)${}",
};
const LATEX_WORDS = (
  "alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda " +
  "mu nu xi pi rho sigma tau phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi " +
  "Sigma Phi Psi Omega sum prod int iint oint lim infty partial nabla cdot cdots ldots " +
  "vdots ddots times div pm mp leq geq neq approx equiv sim propto in notin subset " +
  "subseteq supset supseteq cup cap setminus emptyset forall exists neg land lor to " +
  "rightarrow leftarrow leftrightarrow Rightarrow Leftarrow Leftrightarrow longrightarrow " +
  "longleftarrow longleftrightarrow Longrightarrow Longleftarrow Longleftrightarrow " +
  "uparrow downarrow hookrightarrow mapsto implies iff log ln " +
  "exp sin cos tan det max min sup inf quad qquad langle rangle lfloor rfloor lceil " +
  "rceil ell circ star mid perp parallel top"
).split(" ");
const LATEX_OPTIONS = [
  { label: "\\begin", type: "keyword", detail: _("Environment"), apply: "\\begin{" },
  ...Object.entries(LATEX_SNIPPETS).map(([n, tpl]) =>
    ({ label: "\\" + n, type: "function", apply: latexSnippet("\\" + n + tpl) })),
  ...LATEX_WORDS.map((n) => ({ label: "\\" + n, type: "constant" })),
];

const latexCompletion = (context) => {
  const before = context.state.sliceDoc(Math.max(0, context.pos - 60), context.pos);
  const env = /\\begin\{([A-Za-z]*\*?)$/.exec(before);
  const cmd = env ? null : /\\[A-Za-z]+$/.exec(before);
  const math = (env || cmd) && inMath(context.state, context.pos);
  if (!math) return null;
  if (cmd) return { from: context.pos - cmd[0].length, options: LATEX_OPTIONS, validFor: /^\\[A-Za-z]*$/ };
  return {
    from: context.pos - env[1].length,
    validFor: /^[A-Za-z]*\*?$/,
    options: LATEX_ENVS.map((e) => (Array.isArray(e) ? e : [e, ""]))
      .filter(([name]) => math === "display" || !DISPLAY_ONLY_ENVS.has(name))
      .map(([name, args]) => ({ label: name, type: "keyword", detail: _("Environment"),
        apply: (view) => insertEnv(view, name, args) })),
  };
};

// Tab accepts the (first or selected) suggestion. Prec.highest:
// also within active snippet fields (whose Tab would otherwise jump on).
const tabAcceptCompletion = Prec.highest(keymap.of([{ key: "Tab", run: (view) => {
  if (completionStatus(view.state) !== "active") return false;
  if (selectedCompletionIndex(view.state) == null || selectedCompletionIndex(view.state) < 0)
    view.dispatch({ effects: setSelectedCompletion(0) });
  return acceptCompletion(view);
} }]));

// autocompletion() config per mode (default: the sources shipped with
// the language package — e.g. globalThis for JS, keywords for SQL).
function autocompletionFor(mode) {
  switch (modeName(mode)) {
    case "aicampus-markdown":
    case "gfm":
    case "markdown":
      ensureCourseRefData(); // fire-and-forget, cached once per page
      return autocompletion({
        override: [aicampusCompletion, latexCompletion],
        // After selecting "fig:" / "startbox:" / "\begin" directly continue completing
        // with the next stage (labels/box types/environments).
        activateOnCompletion: (c) => c.label.endsWith(":") || c.label === "\\begin",
        // Nothing preselected: Enter stays a line break (otherwise
        // e.g. "\in"+Enter would become "\int"). Accept: Tab or arrow+Enter.
        selectOnOpen: false,
      });
    case "python":
      return autocompletion({ override: [completeFromList(PYTHON_KEYWORDS)] });
    case "clike":
    case "text/x-csrc":
    case "text/x-c":
    case "text/x-c++src":
    case "text/x-cpp":
      return autocompletion({ override: [completeFromList(CPP_KEYWORDS)] });
    default:
      return autocompletion();
  }
}

// Light highlighting for the editor modes without One Dark — colors from the
// CM5 default theme (gfm & friends), so that markdown looks as
// usual again (bold purple headings, blue links, red inline code, …).
// oneDark editors stay unchanged, since oneDark brings its own
// HighlightStyle.
const lightHighlight = HighlightStyle.define([
  { tag: t.heading, color: "#708", fontWeight: "bold" },
  { tag: t.strong, fontWeight: "bold" },
  { tag: t.emphasis, fontStyle: "italic" },
  { tag: t.strikethrough, textDecoration: "line-through" },
  { tag: [t.link, t.url], color: "#00c" },
  { tag: t.monospace, color: "#a11" },
  { tag: t.quote, color: "#090" },
  { tag: t.contentSeparator, color: "#999" },
  { tag: t.comment, color: "#a50" },
  { tag: t.string, color: "#a11" },
  { tag: [t.number, t.bool], color: "#164" },
  { tag: t.atom, color: "#990" },
  { tag: [t.keyword, t.operatorKeyword, t.controlKeyword], color: "#708" },
  { tag: t.propertyName, color: "#888" },
  { tag: t.operator, color: "#888" },
  { tag: t.definition(t.variableName), color: "#00f" },
  { tag: t.function(t.variableName), color: "#05a" },
  { tag: t.typeName, color: "#085" },
]);

function themeFor(theme) {
  // One Dark is the dark theme; "dracula" is also mapped for compatibility
  // (older template places).
  if (theme === "oneDark" || theme === "one-dark" || theme === "dracula") return oneDark;
  // Note: a HighlightStyle object is itself NOT an extension (no
  // FacetProvider, no .extension getter) — only the
  // syntaxHighlighting() wrapper is valid (otherwise: "Unrecognized
  // extension value in extension set").
  return syntaxHighlighting(lightHighlight);
}

// Markdown: "$" with an active selection wraps it in $…$ (selection stays
// on the content → a second "$" yields $$…$$). Without selection: normal typing.
const dollarWrap = EditorView.inputHandler.of((view, from, to, text) => {
  if (text !== "$" || view.state.readOnly) return false;
  const { state } = view;
  if (state.selection.ranges.every((r) => r.empty)) return false;
  view.dispatch(state.update(state.changeByRange((r) => r.empty
    ? { changes: { from: r.from, insert: "$" }, range: EditorSelection.cursor(r.from + 1) }
    : {
        changes: [{ from: r.from, insert: "$" }, { from: r.to, insert: "$" }],
        range: EditorSelection.range(r.anchor + 1, r.head + 1),
      }), { scrollIntoView: true, userEvent: "input.type" }));
  return true;
});

// Counterpart: Ctrl/Cmd+$ removes one level of $ around the selection — whether
// the $ lie outside ($[text]$) or inside ([$text$]) the selection.
function dollarUnwrap(view) {
  const { state } = view;
  if (state.readOnly) return false;
  const doc = state.doc;
  let changed = false;
  const tr = state.changeByRange((r) => {
    if (doc.sliceString(r.from - 1, r.from) === "$" && doc.sliceString(r.to, r.to + 1) === "$") {
      changed = true;
      return {
        changes: [{ from: r.from - 1, to: r.from }, { from: r.to, to: r.to + 1 }],
        range: EditorSelection.range(r.anchor - 1, r.head - 1),
      };
    }
    if (r.to - r.from >= 2 && doc.sliceString(r.from, r.from + 1) === "$" && doc.sliceString(r.to - 1, r.to) === "$") {
      changed = true;
      const fwd = r.head >= r.anchor;
      return {
        changes: [{ from: r.from, to: r.from + 1 }, { from: r.to - 1, to: r.to }],
        range: fwd ? EditorSelection.range(r.from, r.to - 2) : EditorSelection.range(r.to - 2, r.from),
      };
    }
    return { range: r };
  });
  if (!changed) return false;
  view.dispatch(state.update(tr, { scrollIntoView: true, userEvent: "delete" }));
  return true;
}
const dollarKeymap = keymap.of([{ key: "Mod-$", run: dollarUnwrap }]);

// ── Facade: CM5-compatible editor API on CM6 ─────────────────────────
class CM6Editor {
  constructor(ta, cfg = {}, wrapper) {
    this.ta = ta;
    this.cfg = cfg || {};
    this._options = {};
    this._readOnly = this.cfg.readOnly ? true : false;
    // readOnly is a facet and thus immutable per state — for a
    // runtime switch (setOption) a compartment is needed.
    this._readOnlyComp = new Compartment();
    this._handlers = { change: [] };
    this._lastValue = ta.value;
    if (!wrapper) {
      wrapper = document.createElement("div");
      wrapper.className = "ta-cm";
      ta.parentNode.insertBefore(wrapper, ta);
    }
    this.wrapper = wrapper;
    if (!wrapper.contains(ta)) wrapper.appendChild(ta);
    // The document state is synchronized into the (hidden)
    // textarea on every change — HTMX form requests work this way
    // even without an explicit save().
    this._updateListener = EditorView.updateListener.of((vu) => {
      if (!vu.docChanged) return;
      const value = vu.state.doc.toString();
      if (value === this._lastValue) return; // e.g. state swap on mode change
      this._lastValue = value;
      this.ta.value = value;
      for (const fn of this._handlers.change.slice()) {
        try { fn(this); } catch (err) { console.error(err); }
      }
    });
    this.view = new EditorView({
      parent: wrapper,
      state: EditorState.create({ doc: ta.value, extensions: this._buildExtensions() }),
    });
    ta.style.display = "none";
    // Slide editor: browser scroll anchoring had been disabled on the (then still
    // visible) textarea → carry over to the scroller.
    if (ta.style.overflowAnchor) this.view.scrollDOM.style.overflowAnchor = ta.style.overflowAnchor;
  }

  _buildExtensions() {
    const cfg = this.cfg;
    // setOption("mode") ends up in _options — without this lookup
    // the original mode (always "text/plain" in the workspace) would be used
    // and the highlighting would not switch.
    const mode = this._options.mode !== undefined ? this._options.mode : cfg.mode;
    const exts = [
      lineNumbers(),
      highlightActiveLine(),
      highlightActiveLineGutter(),
      // Multi-cursor: Ctrl/Cmd+click, Ctrl+D (next occurrence),
      // Alt+drag (rectangular selection). drawSelection() is needed so that
      // multiple cursors/selections are drawn at all.
      EditorState.allowMultipleSelections.of(true),
      drawSelection(),
      rectangularSelection(),
      crosshairCursor(),
      history(),              // → Ctrl-Z / Ctrl-Shift-Z works step by step
      keymapExt(historyKeymap),
      keymapExt(defaultKeymap),
      keymapExt(searchKeymap),    // Ctrl-F, F3, Shift-F3, Ctrl-Shift-F
      keymapExt(closeBracketsKeymap),
      // Ctrl-L = "Go to line" (CM5 muscle memory)
      keymap.of([{ key: "Ctrl-l", run: gotoLine }, { key: "Mod-l", run: gotoLine }]),
      indentOnInput(),
      bracketMatching(),
      closeBrackets(),    // CM5 autoCloseBrackets
      search(),
      autocompletionFor(mode),   // completion (Ctrl-Space / while typing)
      // Tab/Shift-Tab indent. Mandatory AFTER autocompletionFor(), so that
      // Tab in the open completion menu accepts the selection (the
      // completionKeymap has the highest priority there) and otherwise goes through.
      keymap.of([
        { key: "Tab", run: indentMore },
        { key: "Shift-Tab", run: indentLess },
      ]),
      this._updateListener,
    ];
    if (cfg.tabSize) exts.push(EditorState.tabSize.of(cfg.tabSize));
    if (cfg.lineWrapping) exts.push(EditorView.lineWrapping);
    exts.push(this._readOnlyComp.of(EditorState.readOnly.of(this._readOnly)));
    const lang = languageFor(mode);
    if (lang) exts.push(lang);
    if (["markdown", "gfm", "aicampus-markdown"].includes(modeName(mode))) {
      exts.push(dollarWrap, dollarKeymap, latexEnvClose, tabAcceptCompletion);
    }
    const theme = themeFor(cfg.theme);
    if (theme) exts.push(theme);
    return exts;
  }

  // ── CM5-compatible API ────────────────────────────────────────
  getValue() { return this.view.state.doc.toString(); }

  setValue(value) {
    const v = String(value == null ? "" : value);
    if (v === this._lastValue) return;
    // Important: no-op skip — otherwise every LLM reload/identical
    // setValue() would create an undo step (the original "Ctrl-Z
    // undoes everything at once" problem).
    this.view.dispatch({
      changes: { from: 0, to: this.view.state.doc.length, insert: v },
      selection: { anchor: 0 },
    });
  }

  // Load initial content (e.g. slides loadContent()): as long as the editor
  // is empty, create a NEW state instead of a setValue() transaction —
  // otherwise the "empty → full" transition is one undo step and Ctrl-Z
  // would wipe out the entire content.
  setInitialContent(v) {
    v = String(v == null ? "" : v);
    const { state } = this.view;
    if (v.length === 0) return;
    if (state.doc.length !== 0) return this.setValue(v);
    // setState() does NOT run the update listener (plugins + DocView are
    // rebuilt directly) → synchronize textarea and change handler manually
    // (CM5 setValue would always have fired change).
    this._lastValue = v;
    this.ta.value = v;
    this.view.setState(EditorState.create({
      doc: v,
      extensions: this._buildExtensions(),
    }));
    for (const fn of this._handlers.change.slice()) {
      try { fn(this); } catch (err) { console.error(err); }
    }
  }

  getCursor() {
    const head = this.view.state.selection.main.head;
    const line = this.view.state.doc.lineAt(head);
    return { line: line.number - 1, ch: head - line.from }; // CM5: 0-based
  }

  setCursor(line, ch, opts) {
    const s = this.view.state;
    const n = Math.max(0, Math.min(line | 0, s.doc.lines - 1));
    const ln = s.doc.line(n + 1);
    const pos = Math.max(ln.from, Math.min(ln.to, ln.from + (ch | 0)));
    this.view.dispatch({
      selection: { anchor: pos },
      scrollIntoView: (opts && opts.scroll === false) ? false : true,
    });
  }

  replaceRange(text, from, to) {
    const a = this._indexAt(from);
    const b = to ? this._indexAt(to) : a;
    const t = String(text == null ? "" : text);
    this.view.dispatch({
      changes: { from: a, to: b, insert: t },
      selection: { anchor: a + t.length },
    });
  }

  indexFromPos(pos) { return this._indexAt(pos); }

  lastLine() { return this.view.state.doc.lines - 1; } // CM5: 0-based

  on(type, fn) {
    if (type === "change") this._handlers.change.push(fn);
    return this;
  }

  off(type, fn) {
    if (type === "change") {
      const i = this._handlers.change.indexOf(fn);
      if (i >= 0) this._handlers.change.splice(i, 1);
    }
    return this;
  }

  focus() { this.view.focus(); }
  refresh() { /* no-op — CM6 re-measures via ResizeObserver */ }

  getOption(name) {
    if (name === "readOnly") return this._readOnly;
    if (name in this._options) return this._options[name];
    return this.cfg[name];
  }

  setOption(name, value) {
    this._options[name] = value;
    if (name === "readOnly") {
      this._readOnly = value ? true : false;
      // CM6: read-only states only block user interaction;
      // programmatic setValue() keeps working (as in CM5).
      this.view.dispatch({ effects: this._readOnlyComp.reconfigure(EditorState.readOnly.of(this._readOnly)) });
      return;
    }
    if (name === "mode") {
      // Rebuild state with the new mode (document + cursor stay).
      const s = this.view.state;
      const doc = s.doc.toString();
      const head = s.selection.main.head;
      this.view.setState(EditorState.create({
        doc,
        selection: { anchor: head },
        extensions: this._buildExtensions(),
      }));
    }
  }

  save() { this.ta.value = this.getValue(); }

  toTextArea() {
    const { ta, wrapper } = this;
    this.save();
    this.view.destroy();
    this.view = null;
    ta.style.display = "";
    if (wrapper.parentNode && wrapper.contains(ta)) {
      wrapper.parentNode.replaceChild(ta, wrapper);
    }
  }

  // Scroll a line exactly to the top edge of the editor (slide
  // navigation, preview sync). Two ways:
  //  a) Target in the rendered area → set scroller.scrollTop DIRECTLY.
  //     (DIRECTLY instead of CM6's scrollIntoView effect: that can make scrollable
  //     ancestors up to doc.body scroll along — on a scrollable
  //     page like the script the page would jump along on every sync event.
  //     Only the near range goes through here, because the
  //     scroll sync fires per event.)
  //  b) Target outside the viewport → coordsAtPos returns NULL (CM6
  //     virtual rendering does not estimate heights), so the native
  //     EditorView.scrollIntoView effect: it converges internally over
  //     several frames. Occurs only on rare far jumps (slide
  //     navigation), not in the sync event flow.
  scrollToLineTop(line) {
    const s = this.view.state;
    const n = Math.max(0, Math.min(line | 0, s.doc.lines - 1));
    const from = s.doc.line(n + 1).from;
    const scroller = this.view.scrollDOM;
    // Selection change without scroll effect (CM6 does not scroll on
    // programmatic selections) — set first, then scroll,
    // so that the cursor is already on the target line when the viewport
    // catches up.
    this.view.dispatch({ selection: { anchor: from } });
    if (n === 0) {
      // Document start: directly to the scroller top.
      scroller.scrollTop = 0;
      return;
    }
    const coords = this.view.coordsAtPos(from);
    if (coords) {
      // Target in the rendered area (the usual case: scroll sync, clicks
      // nearby): exactly one-shot — line top edge to scroller top:
      // scrollTop = coords.top − documentTop (both client-Y values
      // shift together when scrolling → scroll-independent).
      // Important: SET, do not add — otherwise the offset accumulates
      // on every sync event and the editor runs to the bottom.
      scroller.scrollTop = Math.max(0, coords.top - this.view.documentTop);
      return;
    }
    // Target OUTSIDE the rendered viewport: coordsAtPos returns null
    // (CM6 virtual rendering). The native CM6 effect alone is NOT
    // reliable here: its viewport extension estimates the target position
    // via uniform line heights (heightOracle) — with lineWrapping
    // wrapped lines are much taller, and the estimate misses the target
    // systematically, the narrower the editor (mobile). Then the target line
    // is never rendered, the effect scrolls nothing at all, and the cursor sits
    // on the right line, but the viewport does not. Therefore: first
    // approximate proportionally (line fraction × content height), then land
    // exactly per frame as soon as the target line is rendered.
    scroller.scrollTop = Math.max(
      0,
      Math.round((n / Math.max(1, s.doc.lines - 1)) * (this.view.contentHeight || 0)),
    );
    const tryLand = (left) => {
      if (!this.view) return;
      const c = this.view.coordsAtPos(from);
      if (c) {
        // exactly like the one-shot path above (line top edge to scroller top)
        scroller.scrollTop = Math.max(0, c.top - this.view.documentTop);
        return;
      }
      if (left <= 1) {
        // Safety net (e.g. editor not yet fully measured):
        // CM6 effect — it converges internally over several frames.
        this.view.dispatch({ effects: EditorView.scrollIntoView(from, { y: "start" }) });
        return;
      }
      requestAnimationFrame(() => tryLand(left - 1));
    };
    requestAnimationFrame(() => tryLand(30));
  }

  getWrapperElement() { return this.wrapper; }
  getScrollerElement() { return this.view.scrollDOM; }

  _indexAt(pos) {
    const s = this.view.state;
    const n = Math.max(0, Math.min(pos.line | 0, s.doc.lines - 1));
    const ln = s.doc.line(n + 1);
    return Math.max(ln.from, Math.min(ln.to, ln.from + (pos.ch | 0)));
  }
}

// ── Connect shim: upgrade all placeholders in place ──────────────────
window.CodeMirror.__connect(CM6Editor);
