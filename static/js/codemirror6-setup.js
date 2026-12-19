// CodeMirror 6 Setup — lädt den CM6-Kern (jsDelivr-CDN, per Importmap
// pinned Versionen) und verbindet ihn mit dem Shim
// (static/js/codemirror6-shim.js).
//
// Alle Templates nutzen weiterhin die CM5-kompatible API
// (CodeMirror.fromTextArea + Editor-Methoden); die Übersetzung auf CM6
// passiert hier.
//
// Kein CSS-Link für den Core: @codemirror/view injiziert die Basistyle
// zur Laufzeit (style-mod). Eigene Regeln (Rahmen, Fallback-Textarea,
// Such-Treffer) stehen in main.css.
//
// Versions-Pinning: ALLE Pakete (inkl. der internen @lezer/*-Parser) werden
// über das INLINE-Importmap in base.html (JSON: templates/codemirror6-
// importmap.json) auf exakt eine URL pro Paket gemappt.
// WICHTIG: nie einzelne +esm-/CDN-URLs direkt hier importieren — jsDelivr
// löst dann die internen Bare-Imports auf (ggf. neuere) Versionen auf und
// es landen zwei Instanzen von @codemirror/state im Graphen
// ("Unrecognized extension value" / broken instanceof).
// Neue Sprachen: Bare-Specifier hier importieren + Eintrag ins Importmap.

// ── CM6-Core (via Importmap, pinned) ────────────────────────────────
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
// CM5-Legacy-Modi (StreamLanguage-Definitionen, via Importmap gemappt)
import { shell } from "@codemirror/legacy-modes/mode/shell";
import { nginx } from "@codemirror/legacy-modes/mode/nginx";
import { toml } from "@codemirror/legacy-modes/mode/toml";
import { properties } from "@codemirror/legacy-modes/mode/properties";

// Seit @codemirror/commands 6.11.0 (und analog search/autocomplete) liefern
// diese Pakete ihre Keymaps als ROHE Binding-Arrays statt als keymap.of(...)-
// Extensions. @codemirror/state kann das nicht flatten →
// "Unrecognized extension value in extension set". Die Umwicklung ist in
// einer der beiden Varianten korrekt, damit beide Paketspielarten laufen.
const keymapExt = (bindings) => (Array.isArray(bindings) ? keymap.of(bindings) : bindings);

// ── AICampus-Annotationen (Port von codemirror-mode-aicampus.js) ────────
// StateField statt Overlay-Mode: Ein Scan über das Dokument legt die
// cm-ta-*-Klassen AUF das Markdown-Highlighting. Regelreihenfolge und
// Verhalten stimmen 1:1 mit dem CM5-Overlay überein — inkl. der
// Eigenart, dass ein öffnender Backtick den Rest der Zeile "verschlingt".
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
const RE_REF = /^@[A-Za-z_][\w-]*:[\p{L}\p{N}_./()#-]+/u; // u-Flag: Umlaute in Labels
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
  // iterLines() liefert pro Zeile nur den TEXT (String) — der Zeilen-
  // Offset wird manuell mitgeführt (vor JEDEM Ausstieg aus der Schleife
  // aktualisieren, nicht nur am Ende).
  let lineFrom = 0;
  for (const text of doc.iterLines()) {
    const lineTo = lineFrom + text.length;
    // Fenced-Codeblock: innen keine Annotationen, auch die schließende
    // Zeile bleibt unmarkiert.
    if (fence) {
      if (FENCE_CLOSE.test(text)) fence = false;
      lineFrom = lineTo + 1;
      continue;
    }
    let p = 0;
    // Mehrzeilige Formel: schließendes $$ suchen — bis dorthin markiert,
    // danach weiter mit den normalen Regeln (Rest der Zeile).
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
      // Fence-Öffnung (nur am Zeilenanfang; Labels auf der Fence-Zeile
      // werden weiterhin markiert).
      if (p === 0 && (m = FENCE_OPEN.exec(text))) {
        fence = true;
        p += m[0].length;
        continue;
      }
      // Display-Formel $$…$$ (schließt ggf. auf derselben Zeile)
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
      // Inline-Formel $…$
      if ((m = MATH_INLINE.exec(rest))) {
        builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.math);
        p += m[0].length;
        continue;
      }
      // Inline-Code: öffnender Backtick verschlingt den Rest der Zeile
      // (CM5-Quirk, bewusst erhalten).
      if (rest[0] === "`") { p = text.length; continue; }
      // Boxen/Spalten (vor der generischen @typ:label-Regel)
      if ((m = RE_STARTBOX.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_ENDBOX.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_STARTCOL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_NEXTCOL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      if ((m = RE_ENDCOL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.box); p += m[0].length; continue; }
      // Labels/Metadaten
      if ((m = RE_LABEL.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.label); p += m[0].length; continue; }
      if ((m = RE_ZOOM.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.label); p += m[0].length; continue; }
      // Querverweise
      if ((m = RE_REF.exec(rest))) { builder.add(lineFrom + p, lineFrom + p + m[0].length, DEC.ref); p += m[0].length; continue; }
      // Fließtext: Abschnitte in einem Zug überspringen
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

// ── NASM x86-64 (Port von codemirror-mode-nasm.js) ───────────────────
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
    // Matching immer explizit an der aktuellen Position (der leftmost-
    // Match von exec() auf dem ganzen Rest würde ab dem 2. Vorkommen
    // pro Zeile fehlschlagen).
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
      // Label: direkt nach dem Bezeichner ein ":" (ggf. nach Leerzeichen)
      const label = /^\s*:/.exec(text.slice(state.pos));
      if (label && label.index === 0) return "variableName";
      const low = ident.toLowerCase();
      if (NASM_DIRECTIVES.has(low)) return "keyword";
      if (NASM_INSTRUCTIONS.has(low)) return "variableName";
      if (NASM_REGISTERS.has(low)) return "number";
      return null; // extern, Abschnitte, Symbole — neutral
    }
    if (matchAt(/[ \t]+/)) return null;
    return null; // StreamLanguage rückt ohne Fortschritt selbst ein Zeichen weiter
  },
});

// ── Modi: CM5-Namen → CM6-Extensions ─────────────────────────────────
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
  // legacy-modes kennt keinen ini-Modus → .ini-Dateien bekommen
  // properties-artiges Highlighting (Key =/ : Wert, #/;/!-Kommentare).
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
    default: return null; // "text/plain" & unbekannte Modi
  }
}

// ── Autocompletion ──────────────────────────────────────────────────────
// autocompletion() (s. _buildExtensions) fragt bei jeder Eingabe alle
// Quellen ab; die Quellen kommen pro Mode über die override-Config:
// - javascript: globalThis (Standardlib + DOM) + Snippets + lokale Namen
//   (im Paket mitgeliefert, läuft über die Language-Data des Modes)
// - sql: Dialekt-Keywords (im Paket mitgeliefert)
// - python / c / c++: das Paket liefert keine Quelle → einfache
//   Keyword-Listen (completeFromList, rein textbasiert)
// - aicampus-markdown / gfm / markdown: AICampus-Quelle (@-Befehle,
//   Referenzen, Box-Typen; Labels: aktuelles Dokument + kursweite Refmaps)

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
  // C++17/20-Keywords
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
  // Häufige Standardbibliothek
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

// Box-Typen (spiegelt CALLOUT_TYPES in markdown-renderer.js; nur die
// englischen Keywords — deutsche Aliase wie hinweis/merksatz gehen weiterhin)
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

// @username / @profile:username → globale User-Suche (nur verweisbare Usernamen)
function userOptions(prefix) {
  return fetch(`/api/users/search?q=${encodeURIComponent(prefix)}`, { credentials: "same-origin" })
    .then(r => (r.ok ? r.json() : { users: [] }))
    .then(d => (d.users || [])
      .filter(u => /^[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?$/.test(u.username))
      .map(u => ({ label: u.username, type: "variable", detail: u.name || "" })))
    .catch(() => []);
}

// Kinds mit Refmap-Labels (→ Label-Completion mit Quellen-Preview)
const REF_KINDS = new Set(["fig", "eq", "code", "box", "tab"]);

// Cursor in einem Code-Block? Dort ist @ nur Text → kein AICampus-Completion.
function insideFence(state, pos) {
  let open = false;
  const lineTo = state.doc.lineAt(pos).number;
  for (let i = 1; i <= lineTo; i++) {
    if (FENCE_OPEN.test(state.doc.line(i).text)) open = !open;
  }
  return open;
}

// Alle im Dokument definierten Labels eines Typs ({#fig:label} o. ä.).
function docLabelsFor(state, type) {
  const re = new RegExp("\\{#" + type + ":([\\p{L}0-9_-]+)\\}", "gu");
  const seen = new Set();
  const out = [];
  for (const m of state.doc.toString().matchAll(re)) {
    if (!seen.has(m[1])) { seen.add(m[1]); out.push(m[1]); }
  }
  return out;
}

// ── Kursweite Refmaps für Label-Completion ────────────────────────────
// Die Refmap-Endpoints liefern ALLE beschrifteten Objekte des Kurses
// (Skript + Slides) inkl. Kurz-Previews. Die Completion-Quelle kann nur
// synchron laufen → beide Refmaps einmal pro Seite holen und cachen;
// bis die Antwort da ist (oder auf Nicht-Kurs-Seiten) werden nur die
// dokument-lokalen Labels vorgeschlagen.
let _courseRefData = null;    // { byKind, tasks, references }
let _courseRefPromise = null;

function _courseIdForCompletion() {
  try {
    const cid = (typeof courseId !== "undefined") ? courseId : null;
    return (cid === null || cid === undefined) ? null : cid;
  } catch (e) {
    return null; // TDZ: deklariert, aber noch nicht initialisiert
  }
}

function ensureCourseRefData() {
  if (_courseRefData || _courseRefPromise) return _courseRefPromise;
  const cid = _courseIdForCompletion();
  if (cid === null) return null; // Nicht-Kurs-Seite → keine Kurs-Referenzen
  const opts = { credentials: "same-origin", cache: "no-store" };
  const get = (url) => fetch(url, opts).then(r => (r.ok ? r.json() : null)).catch(() => null);
  _courseRefPromise = Promise.all([
    get(`/api/courses/${cid}/script-refmap`),
    get(`/api/courses/${cid}/slides-refmap`),
  ]).then(([script, slides]) => {
    if (!script && !slides) { _courseRefPromise = null; return null; } // später erneut versuchen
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

// AICampus-Markdown: Zwei-Stufen-Completion.
//   "@<Wort>"            → @-Befehle + Referenz-Typen
//   "@<typ>:<label-Präfix>" → Labels dieses Typs (bzw. Box-Typen
//                             nach "@startbox:")
// validFor steuert, welche Zeichen die Liste lokal filtern (statt
// neu zu fragen) — der Wechselpunkt ":" löst damit die 2. Stufe aus.
const aicampusCompletion = (context) => {
  const state = context.state;
  if (insideFence(state, context.pos)) return null;
  // 100 Zeichen vor dem Cursor reichen (Befehle/Labels sind kurz).
  const before = state.sliceDoc(Math.max(0, context.pos - 100), context.pos);

  // Stufe 2: "@typ:label-Präfix" (WICHTIG: u-Flag — ohne es degeneriert
  // \p{L} zu einer Literal-Charclass [p{L}] und nichts würde matchen)
  const ref = /@([\p{L}_-]+):([\p{L}0-9_.-]*)$/u.exec(before);
  if (ref) {
    const type = ref[1], prefix = ref[2];
    if (type === "profile") {
      // @profile:username → User-Suche (async, ab 1 Zeichen)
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
      options = []; // numerische Spalten-Indizes — kein Completion
    } else if (type === "task" || type === "task_mc" || type === "task_applet") {
      // @task:{id} → Kurs-Aufgaben (Titel aus dem script-refmap)
      const tasks = _courseRefData ? _courseRefData.tasks : {};
      options = Object.values(tasks)
        .filter(t => String(t.id).startsWith(prefix) && (type === "task" || t.taskType === type.slice(5)))
        .map(t => ({ label: String(t.id), type: "reference", detail: t.title || "" }));
    } else if (type === "cite" || type === "citet" || type === "citep") {
      // @cite{,t,p}:{key} → BibTeX-Keys der Kurs-Quellen
      const refs = _courseRefData ? _courseRefData.references : {};
      options = Object.values(refs)
        .filter(r => String(r.key).startsWith(prefix))
        .map(r => ({
          label: String(r.key), type: "reference",
          detail: [r.authors, r.year != null ? `(${r.year})` : null,
            r.num != null ? `[${r.num}]` : null].filter(Boolean).join(" "),
        }));
    } else if (REF_KINDS.has(type)) {
      // fig/eq/code/box/tab: zuerst die Labels des aktuellen Dokuments,
      // dann die kursweiten aus beiden Refmaps (Auflösungs-Reihenfolge).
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
      options = []; // unbekannter Typ (z. B. sec) → kein Completion
    }
    if (!options.length) return null;
    return {
      from: context.pos - prefix.length,
      options,
      validFor: /^[\p{L}0-9_.-]*$/u,
    };
  }

  // Stufe 1: "@Wort-Präfix". Vor dem @ darf keine Alphanumerik stehen,
  // sonst ist es wahrscheinlich eine E-Mail-Adresse, keine AICampus-Syntax.
  const word = /(^|[^A-Za-z0-9])@([\p{L}_-]*)$/u.exec(before);
  if (word) {
    const prefix = word[2];
    const options = []
      .concat(TA_COMMANDS.map(c => ({ label: c.label, type: "keyword", detail: c.detail })))
      .concat(TA_REF_TYPES.map(r => ({ label: r.label + ":", type: "reference", detail: r.detail })))
      .filter(o => o.label.startsWith(prefix));
    // ab 2 Zeichen zusätzlich User (@username); dann ohne validFor →
    // jede Eingabe fragt neu (Server filtert)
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

// ── LaTeX in Formeln: \begin{…}→\end{…} + Befehls-Completion ─────────
// Nur innerhalb von $…$ / $$…$$ (nie in Code-Blöcken/Inline-Code).
// Rückgabe: "display" ($$…$$), "inline" ($…$) oder false.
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

// KaTeX-Umgebungen (args: Pflicht-Argument direkt hinter \begin{…})
const LATEX_ENVS = [
  "aligned", "align", "align*", "gathered", "gather", "gather*", "split",
  "equation", "equation*", "cases", "rcases", "dcases",
  "matrix", "pmatrix", "bmatrix", "Bmatrix", "vmatrix", "Vmatrix", "smallmatrix",
  ["array", "{cc}"], "CD",
];
// Nur im Display-Modus ($$…$$) erlaubt (KaTeX-Fehler in $…$)
const DISPLAY_ONLY_ENVS = new Set(["align", "align*", "gather", "gather*", "split", "equation", "equation*", "CD"]);

// Passendes \end{env} folgt schon (vor dem nächsten \begin{env}, innerhalb
// der Formel = bis zum nächsten $)? → kein zweites \end einfügen.
function hasEndAfter(state, pos, env) {
  let text = state.sliceDoc(pos, pos + 5000);
  const dollar = text.indexOf("$");
  if (dollar >= 0) text = text.slice(0, dollar);
  const end = text.indexOf("\\end{" + env + "}");
  const begin = text.indexOf("\\begin{" + env + "}");
  return end >= 0 && (begin < 0 || end < begin);
}

// Für JEDEN Cursor (Multi-Cursor): "\begin{präfix" vor dem Cursor durch
// "\begin{env}" (+ args) ersetzen und – falls noch nicht da – \end{env}
// ergänzen: in $$…$$ mit eingerückter Leerzeile (Cursor dort), in $…$
// einzeilig (Zeilenumbrüche sind dort nicht möglich).
// env=null (manuell getipptes "}"): jeweils den getippten Namen nehmen;
// Cursor ohne \begin{…} bekommen dann ein normales "}".
// Rückgabe false, wenn an keinem Cursor ein \begin{…} steht.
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
    if (state.sliceDoc(to, to + 1) === "}") to++; // closeBrackets-"}"
    const indent = /^\s*/.exec(line.text)[0];
    let insert = name + "}" + args, cursor = from + insert.length;
    if (hasEndAfter(state, to, name)) {
      // \end ist schon da → nur "env}" einsetzen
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

// Manuell getipptes "}" nach \begin{env} → \end{env} ergänzen.
const latexEnvClose = Prec.high(EditorView.inputHandler.of((view, from, to, text) =>
  text === "}" && !view.state.readOnly && insertEnv(view, null)));

// Snippet mit Tab-Feldern; CM-Snippets können nur EINEN Cursor → bei
// Multi-Cursor den Text ohne Felder an allen Cursorn einfügen (Cursor
// jeweils ins erste Feld).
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

// Gängige KaTeX-Befehle; ${} = Tab-Felder.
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

// Tab übernimmt den (ersten bzw. markierten) Vorschlag. Prec.highest:
// auch innerhalb aktiver Snippet-Felder (deren Tab springt sonst weiter).
const tabAcceptCompletion = Prec.highest(keymap.of([{ key: "Tab", run: (view) => {
  if (completionStatus(view.state) !== "active") return false;
  if (selectedCompletionIndex(view.state) == null || selectedCompletionIndex(view.state) < 0)
    view.dispatch({ effects: setSelectedCompletion(0) });
  return acceptCompletion(view);
} }]));

// autocompletion()-Config je Mode (Default: die vom Sprache-Paket
// mitgelieferten Quellen — z. B. globalThis für JS, Keywords für SQL).
function autocompletionFor(mode) {
  switch (modeName(mode)) {
    case "aicampus-markdown":
    case "gfm":
    case "markdown":
      ensureCourseRefData(); // Fire-and-forget, einmal pro Seite gecacht
      return autocompletion({
        override: [aicampusCompletion, latexCompletion],
        // Nach Auswahl von "fig:" / "startbox:" / "\begin" direkt mit der
        // nächsten Stufe (Labels/Box-Typen/Umgebungen) weitervervollständigen.
        activateOnCompletion: (c) => c.label.endsWith(":") || c.label === "\\begin",
        // Nichts vorausgewählt: Enter bleibt Zeilenumbruch (sonst würde
        // z. B. "\in"+Enter zu "\int"). Übernehmen: Tab oder Pfeil+Enter.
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

// Helles Highlighting für die Editor-Modi ohne One Dark — Farben aus dem
// CM5-Default-Theme (gfm & friends), damit Markdown wieder wie gewohnt
// aussieht (fett-lila Headings, blaue Links, roter Inline-Code, …).
// oneDark-Editoren bleiben unverändert, da oneDark seinen eigenen
// HighlightStyle mitbringt.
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
  // One Dark ist das Dark-Theme; "dracula" wird aus Kompatibilität
  // (ältere Template-Stellen) ebenfalls gemappt.
  if (theme === "oneDark" || theme === "one-dark" || theme === "dracula") return oneDark;
  // Achtung: Ein HighlightStyle-Objekt ist selbst KEINE Extension (kein
  // FacetProvider, kein .extension-Getter) — nur der
  // syntaxHighlighting()-Wrapper ist gültig (sonst: "Unrecognized
  // extension value in extension set").
  return syntaxHighlighting(lightHighlight);
}

// Markdown: "$" bei aktiver Auswahl umschließt sie mit $…$ (Auswahl bleibt
// auf dem Inhalt → zweites "$" ergibt $$…$$). Ohne Auswahl: normales Tippen.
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

// Gegenstück: Strg/Cmd+$ entfernt eine Ebene $ um die Auswahl — egal ob
// die $ außerhalb ($[Text]$) oder innerhalb ([$Text$]) der Auswahl liegen.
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

// ── Fassade: CM5-kompatible Editor-API auf CM6 ───────────────────────
class CM6Editor {
  constructor(ta, cfg = {}, wrapper) {
    this.ta = ta;
    this.cfg = cfg || {};
    this._options = {};
    this._readOnly = this.cfg.readOnly ? true : false;
    // readOnly ist ein Facet und damit pro State immutable — zum
    // Laufzeit-Wechsel (setOption) braucht es ein Compartment.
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
    // Der Dokumentstand wird bei jeder Änderung in das (versteckte)
    // Textarea synchronisiert — HTMX-Form-Requests funktionieren so
    // auch ohne explizites save().
    this._updateListener = EditorView.updateListener.of((vu) => {
      if (!vu.docChanged) return;
      const value = vu.state.doc.toString();
      if (value === this._lastValue) return; // z. B. State-Swap beim Mode-Wechsel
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
    // Folien-Editor: Browser-Scroll-Anchoring war auf dem (damals noch
    // sichtbaren) Textarea deaktiviert worden → auf den Scroller übernehmen.
    if (ta.style.overflowAnchor) this.view.scrollDOM.style.overflowAnchor = ta.style.overflowAnchor;
  }

  _buildExtensions() {
    const cfg = this.cfg;
    // setOption("mode") landet in _options — ohne diesen Lookup würde
    // der (im Workspace immer "text/plain") Ursprungsmodus benutzt und
    // das Highlighting nicht wechseln.
    const mode = this._options.mode !== undefined ? this._options.mode : cfg.mode;
    const exts = [
      lineNumbers(),
      highlightActiveLine(),
      highlightActiveLineGutter(),
      // Multi-Cursor: Strg/Cmd+Klick, Strg+D (nächstes Vorkommen),
      // Alt+Ziehen (Rechteck-Auswahl). drawSelection() ist nötig, damit
      // mehrere Cursor/Auswahlen überhaupt gezeichnet werden.
      EditorState.allowMultipleSelections.of(true),
      drawSelection(),
      rectangularSelection(),
      crosshairCursor(),
      history(),              // → Ctrl-Z / Ctrl-Shift-Z funktioniert schrittweise
      keymapExt(historyKeymap),
      keymapExt(defaultKeymap),
      keymapExt(searchKeymap),    // Ctrl-F, F3, Shift-F3, Ctrl-Shift-F
      keymapExt(closeBracketsKeymap),
      // Ctrl-L = "Zur Zeile springen" (CM5-Muskelgedächtnis)
      keymap.of([{ key: "Ctrl-l", run: gotoLine }, { key: "Mod-l", run: gotoLine }]),
      indentOnInput(),
      bracketMatching(),
      closeBrackets(),    // CM5 autoCloseBrackets
      search(),
      autocompletionFor(mode),   // Completion (Ctrl-Space / beim Tippen)
      // Tab/Shift-Tab indenten. Zwingend NACH autocompletionFor(), damit
      // Tab im geöffneten Completion-Menü die Auswahl akzeptiert (das
      // completionKeymap hat dort höchste Priorität) und sonst eingeht.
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

  // ── CM5-kompatible API ────────────────────────────────────────
  getValue() { return this.view.state.doc.toString(); }

  setValue(value) {
    const v = String(value == null ? "" : value);
    if (v === this._lastValue) return;
    // Wichtig: no-op-Skip — sonst würde jeder LLM-Reload/identische
    // setValue() einen Undo-Step erzeugen (das ursprüngliche "Ctrl-Z
    // macht alles auf einmal rückgängig"-Problem).
    this.view.dispatch({
      changes: { from: 0, to: this.view.state.doc.length, insert: v },
      selection: { anchor: 0 },
    });
  }

  // Erstes Inhalt laden (z. B. Folien loadContent()): Solange der Editor
  // leer ist, NEUEN State erstellen statt setValue()-Transaktion —
  // sonst ist die "leer → voll"-Übergang ein Undo-Step und Strg-Z
  // würde den gesamten Inhalt ausradieren.
  setInitialContent(v) {
    v = String(v == null ? "" : v);
    const { state } = this.view;
    if (v.length === 0) return;
    if (state.doc.length !== 0) return this.setValue(v);
    // setState() läuft den Update-Listener NICHT (Plugins + DocView werden
    // direkt neu aufgebaut) → Textarea und change-Handler manuell
    // synchronisieren (CM5-setValue hätte change immer feuern lassen).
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
    return { line: line.number - 1, ch: head - line.from }; // CM5: 0-basiert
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

  lastLine() { return this.view.state.doc.lines - 1; } // CM5: 0-basiert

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
  refresh() { /* no-op — CM6 misst über ResizeObserver neu */ }

  getOption(name) {
    if (name === "readOnly") return this._readOnly;
    if (name in this._options) return this._options[name];
    return this.cfg[name];
  }

  setOption(name, value) {
    this._options[name] = value;
    if (name === "readOnly") {
      this._readOnly = value ? true : false;
      // CM6: read-only-States blocken nur User-Interaktion;
      // programmatische setValue() funktioniert weiter (wie in CM5).
      this.view.dispatch({ effects: this._readOnlyComp.reconfigure(EditorState.readOnly.of(this._readOnly)) });
      return;
    }
    if (name === "mode") {
      // State mit neuem Modus neu aufbauen (Dokument + Cursor bleiben).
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

  // Zeile exakt an den oberen Rand des Editors scrollen (Folien-
  // Navigation, Preview-Sync). Zwei Wege:
  //  a) Ziel im gerenderten Bereich → scroller.scrollTop DIREKT setzen.
  //     (DIREKT statt CM6s scrollIntoView-Effect: der kann scrollbare
  //     Vorfahren bis doc.body mitscrollen lassen — auf einer scrollbaren
  //     Seite wie dem Skript würde bei jedem Sync-Event die Seite
  //     mitspringen. Nur der Nahbereich läuft hier durch, weil der
  //     Scroll-Sync pro Event feuert.)
  //  b) Ziel außerhalb des Viewports → coordsAtPos liefert NULL (CM6
  //     Virtual Rendering schätzt keine Höhen), also nativer
  //     EditorView.scrollIntoView-Effect: der konvergiert intern über
  //     mehrere Frames. Tritt nur bei seltenen Fern-Jumps auf (Folien-
  //     Navigation), nicht im Sync-Event-Fluss.
  scrollToLineTop(line) {
    const s = this.view.state;
    const n = Math.max(0, Math.min(line | 0, s.doc.lines - 1));
    const from = s.doc.line(n + 1).from;
    const scroller = this.view.scrollDOM;
    // Selektionsänderung ohne Scroll-Effekt (CM6 scrollt bei
    // programmatischen Selections nicht) — erst setzen, dann scrollen,
    // damit der Cursor schon auf der Zielzeile ist, wenn der Viewport
    // nachzieht.
    this.view.dispatch({ selection: { anchor: from } });
    if (n === 0) {
      // Dokumentanfang: direkt ans Scroller-Top.
      scroller.scrollTop = 0;
      return;
    }
    const coords = this.view.coordsAtPos(from);
    if (coords) {
      // Ziel im gerenderten Bereich (der übliche Fall: Scroll-Sync, Klicks
      // in der Nähe): exakt one-shot — Zeilen-Oberrand an Scroller-Top:
      // scrollTop = coords.top − documentTop (beide client-Y-Werte
      // verschieben sich beim Scrollen gemeinsam → scrollunabhängig).
      // Wichtig: SETZEN, nicht addieren — sonst addiert sich der Offset
      // bei jedem Sync-Event und der Editor läuft auf den Boden.
      scroller.scrollTop = Math.max(0, coords.top - this.view.documentTop);
      return;
    }
    // Ziel AUSSERHALB des gerenderten Viewports: coordsAtPos liefert null
    // (CM6 Virtual Rendering). Der native CM6-Effect allein ist hier
    // NICHT verlässlich: Seine Viewport-Erweiterung schätzt die Zielposition
    // über uniforme Zeilenhöhen (heightOracle) — bei lineWrapping sind
    // umgebrochene Zeilen viel höher, und die Schätzung verfehlt das Ziel
    // systematisch, je enger der Editor (Mobile). Dann wird die Zielzeile
    // nie gerendert, der Effect scrollt gar nichts, und der Cursor sitzt
    // auf der richtigen Zeile, aber der Viewport nicht. Deshalb: erst
    // proportional annähern (Zeilenanteil × Content-Höhe), dann pro Frame
    // exakt landen, sobald die Zielzeile gerendert ist.
    scroller.scrollTop = Math.max(
      0,
      Math.round((n / Math.max(1, s.doc.lines - 1)) * (this.view.contentHeight || 0)),
    );
    const tryLand = (left) => {
      if (!this.view) return;
      const c = this.view.coordsAtPos(from);
      if (c) {
        // exakt, wie der one-shot-Pfad oben (Zeilen-Oberrand an Scroller-Top)
        scroller.scrollTop = Math.max(0, c.top - this.view.documentTop);
        return;
      }
      if (left <= 1) {
        // Safety-Net (z. B. Editor noch nicht vollständig gemessen):
        // CM6-Effect — der konvergiert intern über mehrere Frames.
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

// ── Shim verbinden: alle Platzhalter am Ort upgraden ─────────────────
window.CodeMirror.__connect(CM6Editor);
