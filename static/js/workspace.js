/* ═══════════════════════════════════════════════════════════════
   WorkspaceUI — shared file tree + editor component for
   workspace tasks.

   Used by:
   - templates/tutor/task_detail_workspace.html  (tutor/prof: full rights)
   - templates/student/task_solve_workspace.html (student: restricted)

   Initialization in the template:
     const wsUI = WorkspaceUI.init({
       treeEl, editorEl, apiBase, ...   // see init() below
     });

   Concepts:
   - Access classes (explicit per file AND folder, marked in the tree):
       ✏️ edit      — tutor + student write (default)
       🔒 readonly  — student read-only (shared: 1 copy for all)
       👤 hidden    — student never sees it (only tutor + grading)
     Effective class = most restrictive of (own explicit, all
     folder ancestors). The backend delivers the effective class per file
     (`access`) + the explicit one (`file_access`); folder classes come as
     `folders` list {path, access (effective), own (explicit)}.
   - Init artifacts (.init.sh/.init_hidden.sh results, with `init: true`
     from the backend): at the real path in the tree, read-only (📦 marker),
     only created/changed by a new init build.
   - Folders are managed on disk + in the DB (folderApi): create /
     move / delete via /folders endpoints — even EMPTY folders
     stay persisted (disk directory + explicit row) and visible.
   - Move/rename = backend endpoint /files/move (files) or
     /folders/move (tutor: folder incl. access classes in one call).
   - Order: files, folders and [init] artifacts can be sorted per folder via
     drag & drop (display only — structure unchanged). Tutor:
     persisted globally (sort_order / task_workspace_orders via /reorder);
     student: own view only (localStorage per user+task, localOrderKey).
     Drop in the same folder = reorder; into another folder = move (gates).
   ═══════════════════════════════════════════════════════════════ */
(function () {
  "use strict";

  // ─── Access classes (explicit, matches the backend model) ──
  const ACCESS = {
    edit:     { icon: "✏️", label: _("Editable — tutor + student can write") },
    readonly: { icon: "🔒", label: _("Read-only — student may only read (shared for all)") },
    hidden:   { icon: "👤", label: _("Hidden — student never sees it (tutor + grading only)") },
  };
  const ACCESS_RANK = { edit: 0, readonly: 1, hidden: 2 };
  const ACCESS_BY_RANK = ["edit", "readonly", "hidden"];

  // Play/Stop icons for .sh scripts (SVG instead of emoji — device-independent
  // rendering).
  const WPLAY_SVG = '<svg viewBox="0 0 24 24" class="h-4 w-4" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>';
  const WSTOP_SVG = '<svg viewBox="0 0 24 24" class="h-4 w-4" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="1.5"/></svg>';

  function accessLabel(a) {
    if (a === "readonly") return "🔒 " + _("read-only");
    if (a === "hidden") return "👤 " + _("hidden");
    return "✏️ " + _("editable");
  }

  // System scripts with a fixed access class (mirrors system_file_access
  // in the backend): these cannot be switched in the context menu.
  // All six always sit in the root (soft dot convention: 👤
  // starts with ".").
  const SYSTEM_FILE_ACCESS = {
    "run.sh": "readonly",
    ".init.sh": "hidden",
    "test.sh": "readonly",
    ".init_hidden.sh": "hidden",
    ".test_private.sh": "hidden",
    ".test_solution.sh": "hidden",
  };
  function systemAccessOf(path) {
    const p = String(path).replace(/\\/g, "/").replace(/^\/+/, "");
    return SYSTEM_FILE_ACCESS[p] || null;
  }

  // ─── small helpers (with fallback, as page globals only exist in the body) ──
  function esc(s) {
    if (typeof escapeHtml === "function") return escapeHtml(s);
    return String(s).replace(/[&<>"']/g, c => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }
  function toast(msg, type) {
    if (typeof showToast === "function") showToast(msg, type);
  }
  function fmtBytes(n) {
    if (n == null) return "";
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
    return (n / 1048576).toFixed(1) + " MB";
  }
  function fileIcon(p) {
    const ext = p.slice(p.lastIndexOf(".")).toLowerCase();
    if (ext === ".py" || ext === ".pyw") return "🐍";
    if ([".c", ".cpp", ".cc", ".h", ".hpp"].includes(ext)) return "⚙️";
    if (ext === ".asm") return "🔧";
    if ([".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"].includes(ext)) return "🖼️";
    if ([".csv", ".json"].includes(ext)) return "🗃️";
    if ([".sh", ".conf"].includes(ext)) return "📜";
    return "📄";
  }

  // ─── CodeMirror modes by file extension ────────────────────────────
  const CM_MODES = {
    ".py": "python", ".pyw": "python",
    ".js": "javascript",
    ".html": "htmlmixed", ".htm": "htmlmixed",
    ".xml": "xml", ".svg": "xml",
    ".css": "text/css",
    ".md": "gfm", ".markdown": "gfm",
    ".json": "application/json",
    ".sh": "shell", ".bash": "shell",
    ".yml": "yaml", ".yaml": "yaml",
    ".c": "text/x-csrc", ".h": "text/x-csrc",
    ".cpp": "text/x-c++src", ".cc": "text/x-c++src", ".hpp": "text/x-c++src",
    ".asm": "text/x-nasm",
    ".conf": "text/x-nginx-conf", ".nginx": "text/x-nginx-conf",
    ".sql": "text/x-sql",
    ".ini": "text/x-ini",
    ".toml": "text/x-toml",
    ".txt": "text/plain",
  };
  function cmModeForPath(p) {
    const dot = String(p).lastIndexOf(".");
    if (dot < 0) return null;
    const m = CM_MODES[p.slice(dot).toLowerCase()];
    // Depending on registration, modes are available under CodeMirror.modes (name key,
    // e.g. "clike") OR CodeMirror.mimeModes (MIME key, e.g. "text/x-c++src")
    // — check both tables.
    if (!m || !window.CodeMirror) return null;
    const known = (CodeMirror.modes && CodeMirror.modes[m]) ||
                  (CodeMirror.mimeModes && CodeMirror.mimeModes[m]);
    return known ? m : null;
  }

  // ─── Media detection (preview instead of editor) ────────────────────
  const IMG_EXTS = [".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp"];
  const VIDEO_EXTS = [".mp4", ".webm", ".ogv", ".mov", ".m4v"];
  const AUDIO_EXTS = [".mp3", ".wav", ".ogg", ".oga", ".m4a", ".flac", ".aac"];

  function mediaKind(path, contentType) {
    const p = String(path).toLowerCase();
    const ends = exts => exts.some(e => p.endsWith(e));
    if (ends(IMG_EXTS) || (contentType || "").startsWith("image/")) return "image";
    if (ends(VIDEO_EXTS)) return "video";
    if (ends(AUDIO_EXTS)) return "audio";
    if (p.endsWith(".pdf")) return "pdf";
    if ((contentType || "").includes("octet-stream")) return "binary";
    return null;
  }

  function encPath(p) {
    return String(p).split("/").map(encodeURIComponent).join("/");
  }

  // ─── Context menu (global, max. 1 open) ─────────────────────────
  let ctxMenu = null, ctxEsc = null, ctxClick = null;
  function hideCtxMenu() {
    if (ctxMenu) { ctxMenu.remove(); ctxMenu = null; }
    if (ctxEsc) { document.removeEventListener("keydown", ctxEsc); ctxEsc = null; }
    if (ctxClick) { document.removeEventListener("click", ctxClick, true); ctxClick = null; }
  }
  function showCtxMenu(x, y, items) {
    hideCtxMenu();
    const menu = document.createElement("div");
    menu.className = "ws-ctx-menu";
    items.forEach(it => {
      if (it.sep) {
        const s = document.createElement("div");
        s.className = "ws-ctx-sep";
        menu.appendChild(s);
        return;
      }
      const el = document.createElement("div");
      el.className = "ws-ctx-item" + (it.danger ? " ws-ctx-danger" : "") +
        (it.header ? " ws-ctx-header" : "");
      el.textContent = it.label;
      el.title = it.label;
      if (!it.header && it.fn) el.onclick = () => { hideCtxMenu(); it.fn(); };
      menu.appendChild(el);
    });
    document.body.appendChild(menu);
    const r = menu.getBoundingClientRect();
    menu.style.left = Math.max(8, Math.min(x, window.innerWidth - r.width - 8)) + "px";
    menu.style.top = Math.max(8, Math.min(y, window.innerHeight - r.height - 8)) + "px";
    ctxMenu = menu;
    ctxEsc = e => { if (e.key === "Escape") hideCtxMenu(); };
    ctxClick = e => { if (ctxMenu && !ctxMenu.contains(e.target)) hideCtxMenu(); };
    // Listener only after the click that opened the menu
    setTimeout(() => {
      document.addEventListener("keydown", ctxEsc);
      document.addEventListener("click", ctxClick, true);
    }, 0);
  }

  // ─── Init ──────────────────────────────────────────────
  // opts:
  //   treeEl, editorEl      HTMLElement (required)
  //   mediaEl               HTMLElement | null (media preview area)
  //   apiBase               string | null (null = task not yet saved;
  //                         can be set later via setApiBase — "New" page)
  //   mainFile              initial main file ("" = none)
  //   allowMain             ⭐ marker + main file settable (context menu)
  //   readOnlyCheck         fn(path) -> bool
  //   canCreate / canDelete / canMove / allowBulk   boolean permissions
  //   canUpload             upload: context menu items "Upload files/folder"
  //                         + drag & drop of files/folders
  //                         from the OS directly onto the file tree
  //   canReorder            drag & drop changes the order (files + folders)
  //   localOrderKey         localStorage key for the LOCAL order
  //                         (student: own view, per user+task); tutor:
  //                         omit (global via /reorder API)
  //   canSetAccess          context menu offers "Access" (tutor: true)
  //   folderMove            folder move = a single API call /folders/move (tutor)
  //   folderApi             folders are managed on disk (student: true):
  //                         create/move/delete via /folders endpoints,
  //                         even if empty (stays visible after reload)
  //   moveGate              fn(src, dst) -> {ok, reason?}
  //   onRunScript(path) / onStopScript(path)
  //                         ▶/⏹ button on .sh files in the tree (student:
  //                         terminal run, see task_solve_workspace.html)
  //   startCollapsed        folders are closed when they first appear
  //                         (AI workspace: may contain thousands of files)
  //   saveStateEl           optional HTMLElement (auto-save status)
  //   emptyMsg / noTaskMsg  placeholders in the tree
  //   onMainFileChange(p) / onFilesLoaded(files)
  //   onViewChanged(view)   fn("editor"|"media") — the editor area has
  //                         just received focus (template uses this for
  //                         terminal/preview views; default: ignored)
  //   onChanged()             fn — the file tree was changed (file
  //                         created/deleted/moved, access or order
  //                         changed; all operations end in
  //                         refresh()). Template uses this to
  //                         trigger the task auto-save (version update);
  //                         student: null (ignored)
  function init(opts) {
    const {
      treeEl, editorEl, mediaEl = null, apiBase: _apiBase = null,
      mainFile = "", allowMain = false,
      readOnlyCheck = () => false,
      canCreate = false, canDelete = false, canMove = false, allowBulk = false,
      canUpload = false,
      canReorder = false, canSetAccess = false, folderMove = false,
      folderApi = false,
      localOrderKey = null,
      moveGate = () => ({ ok: true }),
      onRunScript = null, onStopScript = null,
      runDisabled = null,  // fn() -> bool: ▶ buttons disabled (e.g.
                           // container not started); queried on render
                           // and by the template after status changes
      startCollapsed = false, saveStateEl = null,
      emptyMsg = _("(no files)"), noTaskMsg = null,
      onMainFileChange = null, onFilesLoaded = null,
      onViewChanged = null, onChanged = null,
    } = opts;
    // Mutable: on the "New task" page null (task not yet created) —
    // set via setApiBase() after the first save, then refresh() loads
    // the tree without a reload.
    let apiBase = _apiBase;

    const state = {
      files: [],            // [{path, size, is_binary, access, file_access, init}]
      folders: [],          // folders [{path, access, own}] — own: null =
                           // implicit on-disk folder without a class row
      folderMap: {},        // path → explicit class ("readonly"/"hidden")
      folderOrder: {},      // path → display order (folders + [init] artifacts, backend)
      localOrder: {},       // student: local order per folder (localStorage)
      currentFile: null,
      fileFocused: true,    // row highlight: true as long as the directory
                            // has "the focus" (student: terminal/preview views
                            // take it away via setFileFocused; globally exactly
                            // one focused element across all lists)
      currentViewKind: "editor",  // "editor" | "media" — view of the current file
      dirty: false,
      mainFile: String(mainFile || ""),
      collapsed: new Set(), // collapsed folders (path without slash)
      seenDirs: new Set(),  // startCollapsed: folders that were closed once
      extraDirs: new Set(), // client-side folders (not persisted)
      mediaUrl: null,
      saveTimer: null,
      suppressChange: false, // true during programmatic cm.setValue
      dragPath: null,
      dragType: null,       // "file" | "dir" (set during the drag)
      dragRejected: null,   // last rejection reason (→ error message on dragend)
      dragMulti: false,     // drag takes the whole multi-selection along
      selected: new Set(),  // multi-selection (file paths; marked from 2)
      selAnchor: null,      // anchor path for shift range selection
      visibleFiles: [],     // visible file paths in tree order
      scriptRuns: new Set(),  // running .sh scripts (▶→⏹ in the tree)
    };

    // ── Local order (student: own view only) ──────────
    // {"<folder>": {"dirs": [names], "files": [names]}} — only groups
    // explicitly changed by drag; new entries sort to the end.
    function loadLocalOrder() {
      if (!localOrderKey) return {};
      try {
        const raw = localStorage.getItem(localOrderKey);
        const o = raw ? JSON.parse(raw) : null;
        return (o && typeof o === "object") ? o : {};
      } catch (err) { return {}; }
    }
    function saveLocalOrder() {
      if (!localOrderKey) return;
      try { localStorage.setItem(localOrderKey, JSON.stringify(state.localOrder)); }
      catch (err) { /* ignore (e.g. quota/private mode) */ }
    }
    state.localOrder = loadLocalOrder();

    // ── Effective access classes (client-side; primary source is the
    //    backend field `access` — this computation serves as fallback +
    //    for folders/probe paths) ────────────────────────────────────
    // [init] detection: the backend flags init artifacts (init: true) —
    // they live at the real path and are read-only.
    // [init] folders: manifest entry from the before/after diff of the last
    // init build (state.folders row with init flag) — exactly the folders
    // that .init.sh created (including empty ones). Explicit tutor rows
    // win (then no init flag → editable).
    function isInitDir(path) {
      path = String(path || "");
      if (!path) return false;
      return state.folders.some(fd => fd.path === path && fd.init);
    }
    // Also for paths located INSIDE an [init] folder: new
    // files/folders (create/upload) or move targets — the path
    // does not exist yet, but an ancestor folder is [init].
    function isInitPath(path) {
      const f = state.files.find(x => x.path === String(path || ""));
      if (f) return !!f.init;
      let q = String(path || "");
      while (q) {
        if (isInitDir(q)) return true;
        q = q.includes("/") ? q.slice(0, q.lastIndexOf("/")) : "";
      }
      return false;
    }
    function ancestorRank(path) {
      let rank = 0;
      let parent = dirOf(path);
      while (parent) {
        rank = Math.max(rank, ACCESS_RANK[state.folderMap[parent] || "edit"] || 0);
        parent = dirOf(parent);
      }
      return rank;
    }
    function effWithAncestors(path, own) {
      const ownRank = ACCESS_RANK[own || "edit"] || 0;
      return ACCESS_BY_RANK[Math.max(ownRank, ancestorRank(path))];
    }
    function effectiveAccess(path) {
      const p = String(path || "").replace(/\/+$/, "");
      if (!p) return "edit";
      const f = state.files.find(x => x.path === p);
      if (f) return f.access || effWithAncestors(p, f.file_access);
      return effWithAncestors(p, state.folderMap[p]);
    }

    const cm = window.CodeMirror.fromTextArea(editorEl, {
      // Explicitly "text/plain": without a mode CM5 would take the FIRST registered
      // mode as default (here "python") — misleading before the first
      // file. openFile() sets the correct mode per file.
      mode: "text/plain",
      theme: "oneDark",
      lineNumbers: true,
      autoCloseBrackets: true,
      indentUnit: 4,
      tabSize: 4,
      lineWrapping: true,
      matchBrackets: true,
    });

    // ── Divider tree/editor (drag → enlarge tree/editor) ──────
    // Orientation follows the layout breakpoint (sm = 640 px):
    // desktop (rows) changes the width of the tree panel,
    // mobile (columns) its height. Double-click = default size.
    // Scoped to THIS instance (tree wrapper instead of document): task pages
    // can embed several read-only submission workspaces next to the live workspace
    // — same IDs, each instance finds its own elements.
    const instanceWrap = treeEl ? treeEl.closest(".ws-tree-editor-wrap") : null;
    const splitHandle = instanceWrap
      ? instanceWrap.querySelector("#ws-split-handle") : null;
    const splitPanel = splitHandle && treeEl ? treeEl.parentElement : null;
    const splitWrap = splitHandle ? splitHandle.closest(".ws-tree-editor-wrap") : null;
    const SPLIT_MIN = 180;
    if (splitHandle && splitPanel && splitWrap) {
      // A click/double-click on the (empty) handle would otherwise place a
      // text caret in the browser → blinking cursor in the divider.
      splitHandle.addEventListener("mousedown", (e) => e.preventDefault());
      splitHandle.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        const horizontal = window.innerWidth >= 640;
        const rect = splitPanel.getBoundingClientRect();
        const startX = e.clientX, startY = e.clientY;
        const startSize = horizontal ? rect.width : rect.height;
        const maxSize = () => {
          const r = splitWrap.getBoundingClientRect();
          return Math.floor((horizontal ? r.width : r.height) * 0.6);
        };
        let raf = 0;
        function onMove(ev) {
          const delta = (horizontal ? ev.clientX : ev.clientY)
                        - (horizontal ? startX : startY);
          const size = Math.max(SPLIT_MIN, Math.min(startSize + delta, maxSize()));
          if (horizontal) splitPanel.style.width = size + "px";
          else splitPanel.style.height = size + "px";
          if (!raf) raf = requestAnimationFrame(() => { raf = 0; cm.refresh(); });
        }
        function onUp() {
          splitHandle.removeEventListener("pointermove", onMove);
          splitHandle.removeEventListener("pointerup", onUp);
          splitHandle.removeEventListener("pointercancel", onUp);
          splitHandle.classList.remove("ws-split-dragging");
          document.body.classList.remove("ws-split-drag", "ws-split-drag-h", "ws-split-drag-v");
          cm.refresh();
          // Editor area has changed (split handle) — this fires NO
          // window resize: explicitly inform layout listeners (e.g. student terminal
          // → re-fit xterm).
          document.dispatchEvent(new CustomEvent("ws-layout-changed"));
        }
        splitHandle.setPointerCapture(e.pointerId);
        splitHandle.classList.add("ws-split-dragging");
        document.body.classList.add("ws-split-drag",
                                     horizontal ? "ws-split-drag-h" : "ws-split-drag-v");
        splitHandle.addEventListener("pointermove", onMove);
        splitHandle.addEventListener("pointerup", onUp);
        splitHandle.addEventListener("pointercancel", onUp);
      });
      splitHandle.addEventListener("dblclick", () => {
        splitPanel.style.width = "";
        splitPanel.style.height = "";
        cm.refresh();
      });
      // Discard inline size on breakpoint transition (otherwise e.g.
      // the desktop width would stick in the mobile layout).
      window.addEventListener("resize", () => {
        if (window.innerWidth < 640) splitPanel.style.width = "";
        else splitPanel.style.height = "";
      });
    }

    // ── Fullscreen (tree + editor fill the whole browser window) ─────
    // Toggle button in the tree toolbar (both templates). ESC ends
    // the mode — the CodeMirror search dialog consumes ESC before us
    // (e_stop → stopPropagation), so no collision.
    const fsBtn = instanceWrap
      ? (instanceWrap.querySelector("#ws-fullscreen-btn") ||
         instanceWrap.querySelector("#ws-files-fullscreen-btn"))
      : null;
    const fsWrap = fsBtn ? fsBtn.closest(".ws-tree-editor-wrap") : null;
    function setFullscreen(on) {
      if (!fsWrap) return;
      fsWrap.classList.toggle("ws-fullscreen", on);
      document.body.classList.toggle("ws-fs-lock", on);
      if (fsBtn) {
        fsBtn.classList.toggle("ws-tree-btn-active", on);
        fsBtn.title = on ? _("Exit fullscreen (Esc)") : _("Fullscreen");
      }
      // CodeMirror does not notice size changes itself → refresh.
      requestAnimationFrame(() => cm.refresh());
      // As with the split handle: layout change without window resize.
      document.dispatchEvent(new CustomEvent("ws-layout-changed"));
    }
    if (fsBtn && fsWrap) {
      fsBtn.addEventListener("click", () =>
        setFullscreen(!fsWrap.classList.contains("ws-fullscreen")));
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && fsWrap.classList.contains("ws-fullscreen"))
          setFullscreen(false);
      });
    }

    // ── Status ─────────────────────────────────────────────────────
    function setSaveState(txt) {
      if (saveStateEl) saveStateEl.textContent = txt || "";
    }

    // ── Tree build (files + persisted folders + client-side folders) ──
    function buildTree() {
      const root = {};
      const ensureDir = parts => {
        let node = root;
        parts.forEach(part => {
          if (!node[part] || node[part].file) node[part] = {};
          node = node[part];
        });
      };
      state.extraDirs.forEach(d => ensureDir(d.split("/")));
      state.folders.forEach(fd => ensureDir(fd.path.split("/")));
      state.files.forEach(f => {
        const parts = f.path.split("/");
        let node = root;
        parts.forEach((part, i) => {
          if (!node[part] || node[part].file) node[part] = {};
          node = node[part];
          if (i === parts.length - 1) {
            node.file = {
              size: f.size,
              binary: !!f.is_binary,
              fullPath: f.path,
              sort_order: f.sort_order == null ? null : f.sort_order,
              access: f.access || null,
              file_access: f.file_access == null ? null : f.file_access,
              init: !!f.init,
            };
          }
        });
      });
      return root;
    }

    function allDirPaths() {
      const dirs = new Set();
      state.files.forEach(f => {
        const parts = f.path.split("/");
        let p = "";
        for (let i = 0; i < parts.length - 1; i++) {
          p = p ? p + "/" + parts[i] : parts[i];
          dirs.add(p);
        }
      });
      state.folders.forEach(fd => dirs.add(fd.path));
      state.extraDirs.forEach(d => dirs.add(d));
      return Array.from(dirs).sort();
    }

    // ── Drag & drop ───────────────────────────────────────────────
    function dirOf(p) {
      return p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "";
    }
    // File order: sort_order (null = last place), then alphabetical.
    function cmpFileOrder(a, b) {
      const oa = a.sort_order == null ? Number.POSITIVE_INFINITY : a.sort_order;
      const ob = b.sort_order == null ? Number.POSITIVE_INFINITY : b.sort_order;
      return (oa - ob) || a.fullPath.localeCompare(b.fullPath);
    }
    // ── Group order (files + folders per folder) ──────────
    // Display: local student order (localStorage) > maintained
    // sort_order (files: DB; folders/[init] artifacts: folder_order)
    // > alphabetical.
    function localPos(dir, kind, name) {
      const saved = state.localOrder[dir] && state.localOrder[dir][kind];
      if (!Array.isArray(saved)) return null;
      const i = saved.indexOf(name);
      return i === -1 ? null : i;
    }
    function cmpGroup(dir, kind, defaultCmp) {
      return (a, b) => {
        const pa = localPos(dir, kind, a.name);
        const pb = localPos(dir, kind, b.name);
        if (pa !== null || pb !== null) {
          const va = pa === null ? Number.MAX_SAFE_INTEGER : pa;
          const vb = pb === null ? Number.MAX_SAFE_INTEGER : pb;
          if (va !== vb) return va - vb;
        }
        return defaultCmp(a, b);
      };
    }
    // Folders directly below you in the base order (names).
    function currentDirNames(dir) {
      return allDirPaths()
        .filter(d => dirOf(d) === dir &&
                     (effectiveAccess(d) !== "hidden" || canSetAccess))
        .sort((a, b) => {
          const oa = state.folderOrder[a], ob = state.folderOrder[b];
          const va = oa == null ? Number.MAX_SAFE_INTEGER : oa;
          const vb = ob == null ? Number.MAX_SAFE_INTEGER : ob;
          if (va !== vb) return va - vb;
          return a.localeCompare(b);
        })
        .map(d => d.split("/").pop());
    }
    // Files directly below you in the base order (names).
    function currentFileNames(dir) {
      return state.files
        .filter(f => dirOf(f.path) === dir)
        .sort((a, b) => {
          const oa = a.sort_order == null ? Number.MAX_SAFE_INTEGER : a.sort_order;
          const ob = b.sort_order == null ? Number.MAX_SAFE_INTEGER : b.sort_order;
          return (oa - ob) || a.path.localeCompare(b.path);
        })
        .map(f => f.path.split("/").pop());
    }
    // Current display order of a group (local before global).
    function currentGroupNames(dir, kind) {
      const base = kind === "dirs" ? currentDirNames(dir) : currentFileNames(dir);
      const saved = state.localOrder[dir] && state.localOrder[dir][kind];
      if (!Array.isArray(saved) || !saved.length) return base;
      const pos = new Map(saved.map((n, i) => [n, i]));
      return base.slice().sort((a, b) => {
        const ia = pos.has(a) ? pos.get(a) : Number.MAX_SAFE_INTEGER;
        const ib = pos.has(b) ? pos.get(b) : Number.MAX_SAFE_INTEGER;
        return ia - ib;  // stable → ties keep the base order
      });
    }
    // Error text for rejected drop targets ("Already there." stays silent).
    function rejectReason(gate) {
      return (gate.reason && gate.reason !== _("Already there.")) ? gate.reason : null;
    }
    // Folders with content (files or persisted access class) are
    // movable. Student: additionally only effectively editable ones.
    function canDragDir(dir) {
      if (!canMove) return false;
      if (isInitDir(dir)) return false;  // .init.sh result: read-only
      const hasContent = state.files.some(f => f.path.startsWith(dir + "/")) ||
        state.folders.some(fd => fd.path === dir || fd.path.startsWith(dir + "/"));
      if (!hasContent) return false;
      if (folderMove) return true;
      // Student: gate via subtree files or probe path (empty folder)
      const sub = filesInDir(dir);
      if (sub.length) return !!moveGate(sub[0].path, sub[0].path).ok;
      return !!moveGate(dir + "/__.probe", dir + "/__.probe").ok;
    }
    function dropGateDir(srcDir, dstDir) {
      const curParent = srcDir.includes("/") ? srcDir.slice(0, srcDir.lastIndexOf("/")) : "";
      if (dstDir === curParent) return { ok: false, reason: _("Already there.") };
      if (dstDir === srcDir || dstDir.startsWith(srcDir + "/")) {
        return { ok: false, reason: _("A folder cannot be moved into itself.") };
      }
      // Access-class check via a representative file (all
      // switch together) — e.g. the student move gate blocks moves
      // from 🔒/👤 areas.
      const sub = filesInDir(srcDir);
      if (sub.length) {
        const f = sub[0];
        const subPath = f.path.slice(srcDir.length + 1);
        return moveGate(f.path, dstDir ? dstDir + "/" + subPath : subPath);
      }
      return { ok: true };
    }
    function dropGate(src, dstDir) {
      const name = src.split("/").pop();
      const dst = dstDir ? dstDir + "/" + name : name;
      if (dst === src) return { ok: false, reason: _("Already there.") };
      if (dstDir && src.startsWith(dstDir + "/")) {
        return { ok: false, reason: _("File is already in this folder.") };
      }
      return moveGate(src, dst);
    }

    // ── Multi-selection (Ctrl/Cmd = toggle, Shift = range) ─────────
    function clearSelection() {
      state.selected = new Set();
      state.selAnchor = null;
    }
    // Selection without .init.sh results (read-only, created by init build).
    function bulkTargets() {
      return [...state.selected].filter(p => {
        const f = state.files.find(x => x.path === p);
        return !(f && f.init);
      });
    }
    // Gate for bulk move: all selected files must be allowed into the target
    // (files that already lie there do not block).
    function dropGateMulti(dstDir) {
      for (const s of bulkTargets()) {
        const g = dropGate(s, dstDir);
        if (!g.ok && g.reason !== _("Already there.") &&
            g.reason !== _("File is already in this folder.")) return g;
      }
      return { ok: true };
    }

    // Move without confirmation popup (visible in the tree, ↺/undo not
    // needed — the target is chosen explicitly on drop).
    function doMove(src, dstDir, multi) {
      if (multi) {
        moveSelectedTo(dstDir);
        return;
      }
      const gate = dropGate(src, dstDir);
      if (!gate.ok) {
        if (gate.reason && gate.reason !== _("Already there.")) toast(gate.reason, "warning");
        return;
      }
      const name = src.split("/").pop();
      const dst = dstDir ? dstDir + "/" + name : name;
      moveFile(src, dst);
    }

    // Move folder: gate check over all subtree files, then
    // depending on role: tutor = a single call /folders/move (disk + file rows +
    // folder class rows move along); student = sequentially each file
    // (a student never changes folder classes). Empty client-side folders
    // (extraDirs) are only remapped, without an API call.
    async function moveDirImpl(srcDir, newDir) {
      // On-disk folders (implicit state.folders entries) also block
      // the target name — otherwise the folder would move into itself.
      if (state.files.some(f => f.path === newDir || f.path.startsWith(newDir + "/")) ||
          state.folders.some(fd => fd.path === newDir)) {
        toast(_("„{name}“ already exists — please rename.", { name: newDir }), "error");
        return;
      }
      if (folderMove) {
        const persisted = filesInDir(srcDir).length > 0 ||
          state.folders.some(fd => fd.path === srcDir || fd.path.startsWith(srcDir + "/"));
        if (persisted) {
          try {
            const res = await fetch(apiBase + "/folders/move", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              credentials: "same-origin",
              body: JSON.stringify({ src: srcDir, dst: newDir }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || res.status);
          } catch (err) {
            toast(_("Moving folder failed: {error}", { error: err.message }), "error");
            return;
          }
        }
      } else {
        const inDir = filesInDir(srcDir);
        // On-disk folder (e.g. via terminal/mkdir) without files: a single
        // call moves the folder in the volume. Pure extraDirs folders
        // (client-side only) are only remapped below.
        const onDisk = state.folders.some(fd => fd.path === srcDir && !fd.own);
        if (!inDir.length && onDisk) {
          try {
            const res = await fetch(apiBase + "/folders/move", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              credentials: "same-origin",
              body: JSON.stringify({ src: srcDir, dst: newDir }),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || res.status);
          } catch (err) {
            toast(_("Moving folder failed: {error}", { error: err.message }), "error");
            return;
          }
        } else {
          for (const f of inDir) {
            const sub = f.path.slice(srcDir.length + 1);
            const g = moveGate(f.path, newDir + "/" + sub);
            if (!g.ok) {
              toast(g.reason || _("„{name}“ cannot be moved.", { name: f.path }), "warning");
              return;
            }
          }
          for (const f of inDir) {
            const sub = f.path.slice(srcDir.length + 1);
            if (!await moveFile(f.path, newDir + "/" + sub)) return;
          }
        }
      }
      // remap client-side (empty) folders of the subtree
      Array.from(state.extraDirs).forEach(d => {
        if (d === srcDir) {
          state.extraDirs.delete(d);
          state.extraDirs.add(newDir);
        } else if (d.startsWith(srcDir + "/")) {
          state.extraDirs.delete(d);
          state.extraDirs.add(newDir + d.slice(srcDir.length));
        }
      });
      state.extraDirs.delete(srcDir);  // source folder becomes empty → remove
      await refresh();
    }

    async function doMoveDir(srcDir, dstDir) {
      const gate = dropGateDir(srcDir, dstDir);
      if (!gate.ok) {
        if (gate.reason && gate.reason !== _("Already there.")) toast(gate.reason, "warning");
        return;
      }
      const name = srcDir.split("/").pop();
      await moveDirImpl(srcDir, dstDir ? dstDir + "/" + name : name);
    }

    // Sorting: insert src in dir before/after target (group
    // "files"|"dirs"). Student: own view only (localStorage, no
    // API call); tutor: persisted globally via /reorder.
    async function reorderInDir(dir, kind, src, target, before) {
      const srcName = src.split("/").pop();
      const tName = target.split("/").pop();
      const without = currentGroupNames(dir, kind).filter(n => n !== srcName);
      let idx = without.indexOf(tName);
      if (idx === -1) return;
      if (!before) idx += 1;
      const ordered = without.slice(0, idx).concat(srcName, without.slice(idx));
      if (localOrderKey) {
        state.localOrder[dir] = Object.assign({}, state.localOrder[dir], {
          [kind]: ordered,
        });
        saveLocalOrder();
        renderTree();
        return;
      }
      const full = n => (dir ? dir + "/" + n : n);
      // Tutor: empty client-side folders (extraDirs) have no
      // backend presence → filter (keep the base position).
      const send = kind === "dirs"
        ? ordered.filter(n => !state.extraDirs.has(full(n))).map(full)
        : ordered.map(full);
      if (!send.length) return;
      try {
        const res = await fetch(apiBase + "/reorder", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ order: send }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        await refresh();
      } catch (err) {
        toast(_("Sorting failed: {error}", { error: err.message }), "error");
        await refresh();
      }
    }
    // Folder onto a file row in the same folder: the folder group always
    // sits above the files → folder to the end of the group.
    function reorderDirToEnd(dir, srcDir) {
      const others = currentGroupNames(dir, "dirs")
        .filter(n => n !== srcDir.split("/").pop());
      if (!others.length) return;
      const last = others[others.length - 1];
      reorderInDir(dir, "dirs", srcDir, dir ? dir + "/" + last : last, false);
    }

    // ── Rows ────────────────────────────────────────────────────────────
    function fileRow(name, meta, path, depth) {
      const div = document.createElement("div");
      const isInit = !!meta.init;
      const acc = isInit ? "readonly" : (meta.access || effectiveAccess(path));
      const accDef = ACCESS[acc] || ACCESS.edit;
      const isMain = allowMain && path === state.mainFile;
      const active = path === state.currentFile && state.fileFocused;
      const ro = readOnlyCheck(path);
      // ▶/⏹ on .sh files (template callback: terminal run)
      const isSh = !!(onRunScript && /\.sh$/i.test(name));
      const runActive = isSh && state.scriptRuns.has(path);
      // Container not started (e.g. cold review) → ▶ blocked
      // (analogous to the terminal "+"; ⏹ of running scripts stays possible).
      const runBlocked = isSh && !runActive &&
        !!(runDisabled && runDisabled());
      // All files are draggable via the handle; access classes/script-fixed
      // paths are blocked by the drop gate (with error message, not without a handle).
      const draggable = !!(canMove || canReorder);
      // Multi-selection (blue) takes precedence over the active marker;
      // with a single selection the normal active coloring stays.
      const multiSel = state.selected.size > 1 && state.selected.has(path);
      div.className = "ws-row ws-row-file px-1 py-1.5 rounded flex items-center gap-1 " +
        (multiSel ? "bg-blue-100 text-blue-900"
                  : active ? "bg-indigo-100 text-indigo-900"
                           : "text-gray-700 hover:bg-gray-200");
      // Handle stays left-aligned; the depth indent sits at the icon.
      div.style.paddingLeft = "2px";
      div.dataset.path = path;
      div.title = isInit
        ? _(".init.sh result — read-only (regenerated by a new init build)")
        : (acc !== "edit" ? accDef.label : "");
      div.innerHTML =
        '<span class="ws-drag' + (draggable ? "" : " ws-drag-off") + '"' +
        (draggable ? ' title="' + _("Drag: move / sort") + '"' : "") + ">⠿</span>" +
        '<span class="shrink-0"' + (depth ? ' style="margin-left:' + (depth * 14) + 'px"' : "") + ">" + fileIcon(path) + "</span>" +
        (isInit
          ? '<span title="' + _(".init.sh result — read-only") + '">📦</span>'
          : '<span title="' + esc(accDef.label) + '">' + accDef.icon + "</span>") +
        (isSh
          ? '<button type="button" class="ws-runbtn shrink-0 select-none inline-flex items-center justify-center h-5 w-5 rounded text-white ' +
            (runActive ? "bg-red-600 hover:bg-red-700"
                       : runBlocked ? "bg-gray-300 cursor-not-allowed"
                                    : "bg-green-600 hover:bg-green-700") +
            '" data-path="' + esc(path) + '"' +
            (runBlocked ? " disabled" : "") + ' title="' +
            (runActive ? _("Stop script")
                       : runBlocked ? _("Container is not running — ▶ Start first")
                                    : _("Run script")) + '">' +
            (runActive ? WSTOP_SVG : WPLAY_SVG) + "</button>"
          : "") +
        '<span class="truncate flex-1">' + esc(name) + "</span>" +
        (isMain ? '<span class="shrink-0" title="' + _("Main file (editor focus)") + '">⭐</span>' : "") +
        '<span class="text-[10px] text-gray-400 shrink-0">' + fmtBytes(meta.size) + "</span>";
      div.onclick = e => {
        // Ctrl/Cmd = toggle selection, Shift = range from the anchor,
        // plain click = open (selection = only this file).
        if (e.ctrlKey || e.metaKey) {
          if (state.selected.has(path)) state.selected.delete(path);
          else state.selected.add(path);
          state.selAnchor = path;
          renderTree();
          return;
        }
        if (e.shiftKey) {
          const list = state.visibleFiles;
          const a = state.selAnchor ? list.indexOf(state.selAnchor) : -1;
          const b = list.indexOf(path);
          if (a !== -1 && b !== -1) {
            const lo = Math.min(a, b), hi = Math.max(a, b);
            state.selected = new Set(list.slice(lo, hi + 1));
          } else {
            state.selected = new Set([path]);
          }
          state.selAnchor = path;
          renderTree();
          return;
        }
        state.selected = new Set([path]);
        state.selAnchor = path;
        openFile(path);
      };
      div.oncontextmenu = e => showFileMenu(e, path);
      // Drag handle (not the whole row → long press on touch devices
      // still triggers the context menu instead of drag & drop).
      if (draggable) {
        const handle = div.querySelector(".ws-drag");
        handle.draggable = true;
        handle.ondragstart = e => {
          state.dragPath = path;
          state.dragType = "file";
          state.dragRejected = null;
          state.dragMulti = state.selected.size > 1 && state.selected.has(path);
          e.dataTransfer.effectAllowed = "move";
          try {
            e.dataTransfer.setData("text/plain",
              state.dragMulti ? [...state.selected].join("\n") : path);
          } catch (err) { /* IE */ }
          e.stopPropagation();
        };
        handle.ondragend = () => {
          const rejected = state.dragRejected;
          state.dragPath = null;
          state.dragType = null;
          state.dragMulti = false;
          state.dragRejected = null;
          clearDropMarks();
          if (rejected) toast(rejected, "warning");
        };
      }
      if (isSh) {
        const rb = div.querySelector(".ws-runbtn");
        rb.onclick = e => {
          e.stopPropagation();
          if (state.scriptRuns.has(path)) {
            if (onStopScript) onStopScript(path);
          } else if (onRunScript) onRunScript(path);
        };
      }
      // Drop target: drag into the folder of this file (also over files in
      // open folders) or — if sortable and in the same folder —
      // insert before/after the file (upper half of the row = before, lower = after).
      div.ondragover = e => {
        if (externalFileDrag(e)) {
          // External file drag: upload into the folder of this file.
          if (!uploadGate(dirOf(path))) return;
          e.preventDefault();
          e.stopPropagation();
          e.dataTransfer.dropEffect = "copy";
          treeEl.classList.remove("ws-tree-droproot");
          div.classList.add("ws-drop-ok");
          return;
        }
        if (!state.dragPath) return;
        if (!state.dragMulti && state.dragPath === path) return;
        const src = state.dragPath;
        const myDir = dirOf(path);
        // Folder drag: file row in the same folder = reorder the folder
        // group (folders sit above all files → to the end); otherwise
        // drop target "into the folder of this file".
        if (state.dragType === "dir") {
          if (canReorder && dirOf(src) === myDir) {
            e.preventDefault();
            e.stopPropagation();
            e.dataTransfer.dropEffect = "move";
            treeEl.classList.remove("ws-tree-droproot");
            div.classList.add("ws-drop-after");
            return;
          }
          const gd = dropGateDir(src, myDir);
          if (!gd.ok) { state.dragRejected = rejectReason(gd); return; }
          state.dragRejected = null;
          e.preventDefault();
          e.stopPropagation();
          e.dataTransfer.dropEffect = "move";
          treeEl.classList.remove("ws-tree-droproot");
          div.classList.add("ws-drop-ok");
          return;
        }
        // Multi-drag: all selected files must be allowed into the target.
        if (state.dragMulti) {
          const gm = dropGateMulti(myDir);
          if (!gm.ok) { state.dragRejected = rejectReason(gm); return; }
          state.dragRejected = null;
          e.preventDefault();
          e.stopPropagation();
          e.dataTransfer.dropEffect = "move";
          treeEl.classList.remove("ws-tree-droproot");
          div.classList.add("ws-drop-ok");
          return;
        }
        if (canReorder && dirOf(src) === myDir) {
          e.preventDefault();
          e.stopPropagation();
          e.dataTransfer.dropEffect = "move";
          treeEl.classList.remove("ws-tree-droproot");
          const r = div.getBoundingClientRect();
          const before = (e.clientY - r.top) < r.height / 2;
          div.classList.toggle("ws-drop-before", before);
          div.classList.toggle("ws-drop-after", !before);
          return;
        }
        const g = dropGate(src, myDir);
        if (!g.ok) { state.dragRejected = rejectReason(g); return; }
        state.dragRejected = null;
        e.preventDefault();
        e.stopPropagation();
        e.dataTransfer.dropEffect = "move";
        treeEl.classList.remove("ws-tree-droproot");
        div.classList.add("ws-drop-ok");
      };
      div.ondragleave = () => div.classList.remove("ws-drop-ok", "ws-drop-before", "ws-drop-after");
      div.ondrop = e => {
        if (externalFileDrag(e)) {
          e.preventDefault();
          e.stopPropagation();
          clearDropMarks();
          const dt = e.dataTransfer;
          collectDroppedFiles(dt).then(entries => {
            if (entries.length) return uploadEntries(entries, dirOf(path), { noPrompt: true });
            toast(_("No files to upload detected."), "warning");
          }).catch(err => {
            console.error(err);
            toast(_("Upload failed: {error}", { error: err && err.message ? err.message : err }), "error");
          });
          return;
        }
        if (!state.dragPath) return;
        const multi = state.dragMulti;
        if (!multi && state.dragPath === path) return;
        e.preventDefault();
        e.stopPropagation();
        const src = state.dragPath;
        const dt = state.dragType;
        const myDir = dirOf(path);
        const r = div.getBoundingClientRect();
        const before = (e.clientY - r.top) < r.height / 2;
        state.dragPath = null;
        state.dragType = null;
        state.dragMulti = false;
        clearDropMarks();
        if (dt === "dir") {
          if (canReorder && dirOf(src) === myDir) reorderDirToEnd(myDir, src);
          else doMoveDir(src, myDir);
          return;
        }
        if (!multi && canReorder && dirOf(src) === myDir) reorderInDir(myDir, "files", src, path, before);
        else doMove(src, myDir, multi);
      };
      return div;
    }

    function dirRow(name, path, depth) {
      const div = document.createElement("div");
      const isInit = isInitDir(path);
      const acc = effectiveAccess(path);
      const accDef = ACCESS[acc] || ACCESS.edit;
      const open = !state.collapsed.has(path);
      // Every folder is draggable via the handle (reordering = always allowed;
      // moves are blocked by the drop gate with an error message, not by the handle).
      // [init] folders (.init.sh results) are read-only → no drag.
      const dirDraggable = !isInit && !!(canMove || canReorder);
      div.className = "ws-row ws-row-dir px-1 py-1.5 flex items-center gap-1 text-gray-500 hover:bg-gray-100 rounded cursor-pointer";
      // Handle stays left-aligned; the depth indent sits at the icon.
      div.style.paddingLeft = "2px";
      div.dataset.path = path;
      div.title = isInit
        ? _(".init.sh result — read-only (regenerated by a new init build)")
        : (acc !== "edit" ? accDef.label : "");
      div.innerHTML =
        '<span class="ws-drag' + (dirDraggable ? "" : " ws-drag-off") + '"' +
        (dirDraggable ? ' title="' + _("Drag: move / sort folder") + '"' : "") + ">⠿</span>" +
        '<span class="shrink-0"' + (depth ? ' style="margin-left:' + (depth * 14) + 'px"' : "") + '>' + (open ? "📂" : "📁") + "</span>" +
        (isInit
          ? '<span title="' + _(".init.sh result — read-only") + '">📦</span>'
          : '<span title="' + esc(accDef.label) + '">' + accDef.icon + "</span>") +
        '<span class="truncate flex-1">' + esc(name) + "/</span>";
      div.onclick = () => {
        clearSelection();
        if (state.collapsed.has(path)) state.collapsed.delete(path);
        else state.collapsed.add(path);
        renderTree();
      };
      div.oncontextmenu = e => showDirMenu(e, path);
      if (dirDraggable) {
        const handle = div.querySelector(".ws-drag");
        handle.draggable = true;
        handle.ondragstart = e => {
          state.dragPath = path;
          state.dragType = "dir";
          state.dragRejected = null;
          e.dataTransfer.effectAllowed = "move";
          try { e.dataTransfer.setData("text/plain", path); } catch (err) { /* IE */ }
          e.stopPropagation();
        };
        handle.ondragend = () => {
          const rejected = state.dragRejected;
          state.dragPath = null;
          state.dragType = null;
          state.dragRejected = null;
          clearDropMarks();
          if (rejected) toast(rejected, "warning");
        };
      }
      // Drop target (folder) — for file AND folder drags
      div.ondragover = e => {
        if (externalFileDrag(e)) {
          // External file drag: upload directly into this folder.
          if (!uploadGate(path)) return;
          e.preventDefault();
          e.stopPropagation();
          e.dataTransfer.dropEffect = "copy";
          treeEl.classList.remove("ws-tree-droproot");
          div.classList.add("ws-drop-ok");
          return;
        }
        if (!state.dragPath) return;
        const src = state.dragPath;
        if (src === path) return;
        // Folder drag in the same folder: reorder (half row =
        // before/after) — display only, without move gates.
        if (state.dragType === "dir" && canReorder && dirOf(src) === dirOf(path)) {
          e.preventDefault();
          e.stopPropagation();
          e.dataTransfer.dropEffect = "move";
          treeEl.classList.remove("ws-tree-droproot");
          const r = div.getBoundingClientRect();
          const before = (e.clientY - r.top) < r.height / 2;
          div.classList.toggle("ws-drop-before", before);
          div.classList.toggle("ws-drop-after", !before);
          return;
        }
        const gate = state.dragType === "dir" ? dropGateDir(src, path)
                    : (state.dragMulti ? dropGateMulti(path) : dropGate(src, path));
        if (!gate.ok) { state.dragRejected = rejectReason(gate); return; }
        state.dragRejected = null;
        e.preventDefault();
        e.stopPropagation();
        e.dataTransfer.dropEffect = "move";
        treeEl.classList.remove("ws-tree-droproot");
        div.classList.add("ws-drop-ok");
      };
      div.ondragleave = () => div.classList.remove("ws-drop-ok", "ws-drop-before", "ws-drop-after");
      div.ondrop = e => {
        e.preventDefault();
        e.stopPropagation();
        if (externalFileDrag(e)) {
          clearDropMarks();
          const dtx = e.dataTransfer;
          collectDroppedFiles(dtx).then(entries => {
            if (entries.length) return uploadEntries(entries, path, { noPrompt: true });
            else toast(_("No files to upload detected."), "warning");
          }).catch(err => {
            console.error(err);
            toast(_("Upload failed: {error}", { error: err && err.message ? err.message : err }), "error");
          });
          return;
        }
        const src = state.dragPath;
        const dt = state.dragType;
        const multi = state.dragMulti;
        state.dragPath = null;
        state.dragType = null;
        state.dragMulti = false;
        clearDropMarks();
        if (!src || src === path) return;
        if (dt === "dir") {
          if (canReorder && dirOf(src) === dirOf(path)) {
            const r = div.getBoundingClientRect();
            const before = (e.clientY - r.top) < r.height / 2;
            reorderInDir(dirOf(path), "dirs", src, path, before);
          } else {
            doMoveDir(src, path);
          }
          return;
        }
        doMove(src, path, multi);
      };
      return div;
    }

    function clearDropMarks() {
      treeEl.querySelectorAll(".ws-drop-ok,.ws-drop-before,.ws-drop-after")
        .forEach(el => el.classList.remove("ws-drop-ok", "ws-drop-before", "ws-drop-after"));
      treeEl.classList.remove("ws-tree-droproot");
    }

    // Tree root = drop target for "move to root".
    // Applies wherever no row took the drop itself
    // (empty area, rows without a valid target) — so dragging out of a
    // folder into the root also works reliably.
    treeEl.ondragover = e => {
      if (externalFileDrag(e)) {
        // Upload into the root (empty area). Over a row
        // the row itself decides: accepted → stopPropagation,
        // rejected (read-only) → no preventDefault → no drop.
        if (e.target && e.target.closest && e.target.closest(".ws-row")) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = "copy";
        treeEl.classList.add("ws-tree-droproot");
        return;
      }
      if (!state.dragPath) return;
      const src = state.dragPath;
      const gate = state.dragType === "dir" ? dropGateDir(src, "")
                  : (state.dragMulti ? dropGateMulti("") : dropGate(src, ""));
      if (!gate.ok) {
        // Row targets have already done the gate check (bubbling): keep their
        // (more specific) error text in case the root is not a target.
        state.dragRejected = rejectReason(gate) || state.dragRejected;
        return;
      }
      state.dragRejected = null;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      treeEl.classList.add("ws-tree-droproot");
    };
    treeEl.ondragleave = e => {
      if (!treeEl.contains(e.relatedTarget)) treeEl.classList.remove("ws-tree-droproot");
    };
    treeEl.ondrop = e => {
      e.preventDefault();
      if (externalFileDrag(e)) {
        clearDropMarks();
        const dtx = e.dataTransfer;
        collectDroppedFiles(dtx).then(entries => {
          if (entries.length) return uploadEntries(entries, "", { noPrompt: true });
          toast(_("No files to upload detected."), "warning");
        }).catch(err => {
          console.error(err);
          toast(_("Upload failed: {error}", { error: err && err.message ? err.message : err }), "error");
        });
        return;
      }
      const src = state.dragPath;
      const dt = state.dragType;
      const multi = state.dragMulti;
      state.dragPath = null;
      state.dragType = null;
      state.dragMulti = false;
      clearDropMarks();
      if (!src) return;
      if (dt === "dir") doMoveDir(src, "");
      else doMove(src, "", multi);
    };

    // Click on an empty tree area or Escape: clear the selection.
    treeEl.onclick = e => {
      if (e.target !== treeEl || !state.selected.size) return;
      clearSelection();
      renderTree();
    };
    document.addEventListener("keydown", e => {
      if (e.key !== "Escape" || !state.selected.size || ctxMenu) return;
      const t = e.target;
      if (t && (editorEl.contains(t) || t.isContentEditable ||
                /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || ""))) return;
      clearSelection();
      renderTree();
    });

    function renderTree() {
      const top = treeEl.scrollTop;
      treeEl.innerHTML = "";
      if (!apiBase) {
        treeEl.innerHTML = '<div class="text-gray-400 text-xs p-1">' +
          esc(noTaskMsg || emptyMsg) + "</div>";
        treeEl.scrollTop = top;
        return;
      }
      if (!state.files.length && !state.extraDirs.size && !state.folders.length) {
        treeEl.innerHTML = '<div class="text-gray-400 text-xs p-1">' + esc(emptyMsg) + "</div>";
        treeEl.scrollTop = top;
        return;
      }
      const root = buildTree();
      state.visibleFiles = [];
      const frag = document.createDocumentFragment();
      const walk = (node, parentPath, depth) => {
        const dirs = [];
        const filesList = [];
        Object.keys(node).forEach(k => {
          const child = node[k];
          const childPath = parentPath ? parentPath + "/" + k : k;
          if (child.file) filesList.push({ name: k, meta: child.file, path: childPath });
          else dirs.push({ name: k, node: child, path: childPath });
        });
        // Folders first, then files — each group in the maintained
        // order (local > sort_order > alphabetical).
        dirs.sort(cmpGroup(parentPath, "dirs", (a, b) => {
          const oa = state.folderOrder[a.path], ob = state.folderOrder[b.path];
          const va = oa == null ? Number.MAX_SAFE_INTEGER : oa;
          const vb = ob == null ? Number.MAX_SAFE_INTEGER : ob;
          if (va !== vb) return va - vb;
          return a.name.localeCompare(b.name);
        }));
        filesList.sort(cmpGroup(parentPath, "files", (a, b) => cmpFileOrder(a.meta, b.meta)));
        dirs.forEach(d => {
          // 👤 folder: invisible to non-tutors (no canSetAccess).
          if (effectiveAccess(d.path) === "hidden" && !canSetAccess) return;
          frag.appendChild(dirRow(d.name, d.path, depth));
          if (!state.collapsed.has(d.path)) walk(d.node, d.path, depth + 1);
        });
        filesList.forEach(f => {
          if (effectiveAccess(f.path) === "hidden" && !canSetAccess) return;
          state.visibleFiles.push(f.path);  // order for shift range
          frag.appendChild(fileRow(f.name, f.meta, f.path, depth));
        });
      };
      walk(root, "", 0);
      treeEl.appendChild(frag);
      treeEl.scrollTop = top;
    }

    // ── Context menus ──────────────────────────────────────────────
    // Target folders for "Move to:" (context menu; touch fallback for
    // drag & drop). isDir: src is a folder — the gate checks via the
    // drop gate (incl. access class check of the subtree files).
    function moveDestDirs(src, isDir) {
      const out = [];
      const name = src.split("/").pop();
      const srcParent = src.includes("/") ? src.slice(0, src.lastIndexOf("/")) : "";
      const seen = new Set();
      const gateDir = (dir) => {
        if (isDir) return dropGateDir(src, dir);
        const dst = dir ? dir + "/" + name : name;
        return moveGate(src, dst);
      };
      const add = (label, dir) => {
        if (dir === srcParent || seen.has(dir)) return;
        const gate = gateDir(dir);
        if (!gate.ok) return;
        seen.add(dir);
        out.push({ label: label, path: dir });
      };
      add(_("(root)"), "");
      allDirPaths().forEach(d => {
        if (d === src || d.startsWith(src + "/")) return; // not into/under itself
        add(d + "/", d);
      });
      return out;
    }

    // Target folders for bulk moves: only targets that ALL selected files
    // may go into and where at least one does not yet lie.
    function moveDestDirsBulk() {
      const out = [];
      const seen = new Set();
      const add = (label, dir) => {
        if (seen.has(dir)) return;
        if (!dropGateMulti(dir).ok) return;
        if (!bulkTargets().some(p => dropGate(p, dir).ok)) return;
        seen.add(dir);
        out.push({ label: label, path: dir });
      };
      add(_("(root)"), "");
      allDirPaths().forEach(d => add(d + "/", d));
      return out;
    }

    function showFileMenu(e, path) {
      e.preventDefault();
      e.stopPropagation();
      if (state.selected.size > 1 && state.selected.has(path)) {
        showBulkFileMenu(e);
        return;
      }
      if (state.selected.size > 1) {
        // Right-click outside the selection → selection becomes this file.
        state.selected = new Set([path]);
        state.selAnchor = path;
        renderTree();
      }
      const f = state.files.find(x => x.path === path);
      const isInit = !!(f && f.init);
      const items = [];
      items.push({ label: "📂 " + _("Open file"), fn: () => openFile(path) });
      if (isInit) {
        // .init.sh result: read-only, nothing more to manage.
        showCtxMenu(e.clientX, e.clientY, items);
        return;
      }
      if (canSetAccess) {
        items.push({ sep: true });
        const fixed = systemAccessOf(path);
        if (fixed) {
          // System script: fixed class, no selection items.
          items.push({ label: "🔐 " + _("Access: {access} (system script — fixed)", { access: accessLabel(fixed) }), header: true });
        } else {
          const own = f ? f.file_access : null;
          items.push({ label: "🔐 " + _("Access (current: {access})", { access: accessLabel(effectiveAccess(path)) }), header: true });
          items.push({ label: (own == null ? "✓ " : "✏️ ") + _("Editable"),
                      fn: () => setAccess(path, false, null) });
          items.push({ label: (own === "readonly" ? "✓ " : "🔒 ") + _("Read-only"),
                      fn: () => setAccess(path, false, "readonly") });
          items.push({ label: (own === "hidden" ? "✓ " : "👤 ") + _("Hidden"),
                      fn: () => setAccess(path, false, "hidden") });
        }
      }
      if (canMove && moveGate(path, path).ok) {
        items.push({ label: "✏️ " + _("Rename") + " …", fn: () => renameFile(path) });
        const dirs = moveDestDirs(path);
        if (dirs.length) {
          items.push({ sep: true });
          items.push({ label: _("Move to:"), header: true });
          dirs.forEach(d => items.push({
            label: "→ " + d.label,
            fn: () => {
              const dst = d.path ? d.path + "/" + path.split("/").pop() : path.split("/").pop();
              moveFile(path, dst);
            },
          }));
        }
      }
      if (allowMain && effectiveAccess(path) === "edit") {
        if (state.mainFile !== path) {
          items.push({ label: "⭐ " + _("Set as main file"), fn: () => setMainFile(path) });
        }
      }
      if (canDelete && !readOnlyCheck(path)) {
        items.push({ sep: true });
        items.push({ label: "🗑 " + _("Delete"), danger: true, fn: () => deleteFile(path) });
      }
      if (items.length) showCtxMenu(e.clientX, e.clientY, items);
    }

    // Context menu for a multi-selection (bulk move/delete).
    function showBulkFileMenu(e) {
      const sel = [...state.selected];
      const items = [{ label: _("{n} files selected", { n: sel.length }), header: true }];
      if (canMove) {
        const dirs = moveDestDirsBulk();
        if (dirs.length) {
          items.push({ sep: true });
          items.push({ label: _("Move to:"), header: true });
          dirs.forEach(d => items.push({
            label: "→ " + d.label,
            fn: () => moveSelectedTo(d.path),
          }));
        }
      }
      if (canDelete) {
        const deletable = bulkTargets().filter(p => !readOnlyCheck(p));
        if (deletable.length) {
          items.push({ sep: true });
          const skipped = sel.length - deletable.length;
          items.push({
            label: "🗑 " + (skipped ? _("Delete {n} of {m} file(s)", { n: deletable.length, m: sel.length })
                                 : _("Delete {n} file(s)", { n: deletable.length })),
            danger: true,
            fn: () => deleteSelected(deletable, skipped),
          });
        }
      }
      showCtxMenu(e.clientX, e.clientY, items);
    }

    function showDirMenu(e, dirPath) {
      e.preventDefault();
      e.stopPropagation();
      if (isInitDir(dirPath)) {
        // .init.sh result: read-only, nothing more to manage.
        showCtxMenu(e.clientX, e.clientY, [
          { label: "📦 " + _(".init.sh result — read-only"), header: true }]);
        return;
      }
      const items = [];
      // Create only in editable areas (tutor: everywhere — their
      // readOnlyCheck only covers init paths).
      if (canCreate && (canSetAccess || effectiveAccess(dirPath) === "edit")) {
        items.push({ label: "＋ " + _("New file …"), fn: () => newFileIn(dirPath) });
        items.push({ label: "＋ " + _("New folder …"), fn: () => newFolderIn(dirPath) });
      }
      if (canUpload && uploadGate(dirPath)) {
        if (items.length) items.push({ sep: true });
        items.push({ label: "📤 " + _("Upload files …"), fn: () => uploadTo(dirPath, "files") });
        items.push({ label: "📤 " + _("Upload folders …"), fn: () => uploadTo(dirPath, "folders") });
      }
      if (canSetAccess) {
        if (items.length) items.push({ sep: true });
        const own = state.folderMap[dirPath] || null;
        items.push({ label: "🔐 " + _("Access (current: {access})", { access: accessLabel(effectiveAccess(dirPath)) }), header: true });
        items.push({ label: (own == null ? "✓ " : "✏️ ") + _("Editable"),
                    fn: () => setAccess(dirPath, true, null) });
        items.push({ label: (own === "readonly" ? "✓ " : "🔒 ") + _("Read-only"),
                    fn: () => setAccess(dirPath, true, "readonly") });
        items.push({ label: (own === "hidden" ? "✓ " : "👤 ") + _("Hidden"),
                    fn: () => setAccess(dirPath, true, "hidden") });
      }
      if (canMove && canDragDir(dirPath)) {
        const dirs = moveDestDirs(dirPath, true);
        if (dirs.length) {
          if (items.length) items.push({ sep: true });
          items.push({ label: _("Move to:"), header: true });
          dirs.forEach(d => items.push({
            label: "→ " + d.label,
            fn: () => doMoveDir(dirPath, d.path),
          }));
        }
      }
      if (allowBulk && dirOpGate(dirPath).ok) {
        if (items.length) items.push({ sep: true });
        items.push({ label: "✏️ " + _("Rename folder …"), fn: () => renameDir(dirPath) });
        items.push({ label: "🗑 " + _("Delete folder"), danger: true, fn: () => deleteDir(dirPath) });
      }
      if (items.length) showCtxMenu(e.clientX, e.clientY, items);
    }

    // Set access class (file: null = inherit / folder: null = edit).
    async function setAccess(path, isFolder, access) {
      try {
        const res = await fetch(apiBase + "/access", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ path: path, is_folder: isFolder, access: access }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        await refresh();
        return true;
      } catch (err) {
        toast(_("Access class not changed: {error}", { error: err.message }), "error");
        return false;
      }
    }

    // ── File operations ─────────────────────────────────────────
    function validRelPath(p) {
      return !!p && !p.startsWith("/") && !p.split("/").includes("..");
    }

    // ── Tree change detection (onChanged) ─────────────────────
    // Signature of the server tree state (files + folders + order).
    // The first refresh only sets the baseline (merely loading the page
    // does not count as a change); every real change (all file
    // operations end in refresh()) fires the callback exactly once.
    let lastTreeSig = null;
    function treeSignature() {
      const byPath = (a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
      return JSON.stringify([
        [...state.files].sort(byPath),
        [...state.folders].sort(byPath),
        state.folderOrder,
      ]);
    }

    async function refresh(openPath, silent = false) {
      if (!apiBase) {
        renderTree();
        return;
      }
      try {
        // no-store: after moves/deletes the cached (old) list would otherwise
        // come back and files would seem "duplicated".
        const res = await fetch(apiBase + "/files", { credentials: "same-origin", cache: "no-store" });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        state.files = data.files || [];
        state.folders = data.folders || [];
        state.folderOrder = data.folder_order || {};
        state.folderMap = {};
        // Only explicit classes into the map (implicit on-disk folders
        // have own: null and are editable by default).
        state.folders.forEach(fd => { if (fd.own) state.folderMap[fd.path] = fd.own; });
        // Narrow the multi-selection to still existing files.
        if (state.selected.size) {
          state.selected = new Set(
            [...state.selected].filter(p => state.files.some(f => f.path === p)));
          if (state.selAnchor && !state.files.some(f => f.path === state.selAnchor)) {
            state.selAnchor = null;
          }
        }
        if (startCollapsed) {
          allDirPaths().forEach(d => {
            if (!state.seenDirs.has(d)) { state.seenDirs.add(d); state.collapsed.add(d); }
          });
          for (let d = dirOf(openPath || ""); d; d = dirOf(d)) state.collapsed.delete(d);
        }
        renderTree();
        if (onFilesLoaded) onFilesLoaded(state.files);
        const sig = treeSignature();
        if (!silent && lastTreeSig !== null && sig !== lastTreeSig && onChanged) onChanged();
        lastTreeSig = sig;
        if (openPath) {
          await openFile(openPath);
          return;
        }
        // (Re)open only if the currently open file is missing
        if (!state.currentFile || !state.files.some(f => f.path === state.currentFile)) {
          const main = state.mainFile || "";
          const target = (state.files.some(f => f.path === main) && main) ||
            (startCollapsed ? state.files.find(f => !f.path.includes("/")) : state.files[0])?.path;
          if (target) await openFile(target);
        }
      } catch (err) {
        treeEl.innerHTML =
          '<div class="text-red-500 text-xs p-1">' + _("Files could not be loaded:") + ' ' +
          esc(err.message) + "</div>";
      }
    }

    async function openFile(path) {
      if (!apiBase) return;
      if (path === state.currentFile) {
        // Re-focus the file (e.g. return from terminal/preview):
        // restore highlight + switch the view there, without a
        // network request — otherwise the other view would stay visible.
        if (!state.fileFocused) { state.fileFocused = true; renderTree(); }
        if (onViewChanged) onViewChanged(state.currentViewKind);
        if (state.currentViewKind === "editor") cm.focus();
        return;
      }
      if (state.dirty) {
        // Auto-save: save the current file on switch (instead of discarding).
        if (!await saveFile()) return;  // save failed → stay
      }
      try {
        const res = await fetch(apiBase + "/files/" + encPath(path), { credentials: "same-origin", cache: "no-store" });
        if (!res.ok) {
          let detail = res.status;
          try { detail = (await res.json()).detail || detail; } catch (err) { /* ignore */ }
          throw new Error(detail);
        }
        const ct = res.headers.get("Content-Type") || "";
        const kind = mediaKind(path, ct);
        if (kind && mediaEl) {
          await showMediaView(kind, path, res);
          return;
        }
        if (kind) {
          toast(_("Binary file — cannot be opened in the text editor."), "warning");
          return;
        }
        const text = await res.text();
        closeMediaView();
        state.currentFile = path;
        state.currentViewKind = "editor";
        state.fileFocused = true;
        state.dirty = false;
        if (state.saveTimer) { clearTimeout(state.saveTimer); state.saveTimer = null; }
        cm.setOption("readOnly", readOnlyCheck(path) ? "nocursor" : false);
        // setValue fires a "change" event → would wrongly mark the file
        // dirty and start the 3-sec autosave (PUT).
        state.suppressChange = true;
        cm.setValue(text);
        state.suppressChange = false;
        // Always set the mode (fallback "text/plain"): otherwise the mode
        // of the previous file would stick with an unknown extension.
        const mode = cmModeForPath(path);
        cm.setOption("mode", mode || "text/plain");
        setSaveState("");
        renderTree();
        if (onViewChanged) onViewChanged("editor");
      } catch (err) {
        toast(_("File not opened: {error}", { error: err.message }), "error");
      }
    }

    // Returns true if saved (or nothing to save).
    async function saveFile() {
      if (state.saveTimer) { clearTimeout(state.saveTimer); state.saveTimer = null; }
      if (!state.currentFile || !state.dirty) return true;
      if (!apiBase) return false;
      if (readOnlyCheck(state.currentFile)) {
        toast(_("This file is read-only (managed by the tutor)."), "warning");
        return false;
      }
      setSaveState("⏳ " + _("Saving …"));
      try {
        const res = await fetch(apiBase + "/files/" + encPath(state.currentFile), {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ content: cm.getValue() }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        state.dirty = false;
        setSaveState("✓ " + _("saved") + " " + new Date().toLocaleTimeString(uiLang));
        setTimeout(() => setSaveState(""), 3000);
        await refresh();
        return true;
      } catch (err) {
        setSaveState("");
        toast(_("Saving failed: {error}", { error: err.message }), "error");
        return false;
      }
    }

    async function createFile(path) {
      path = String(path || "").trim();
      if (!validRelPath(path)) {
        toast(_("Invalid path (relative, without „..“)."), "error");
        return false;
      }
      if (readOnlyCheck(path)) {
        toast(_("This area is read-only — no file can be created there."), "warning");
        return false;
      }
      if (state.files.some(f => f.path === path)) {
        toast(_("File already exists."), "error");
        return false;
      }
      if (state.folders.some(fd => fd.path === path)) {
        toast(_("Folder already exists."), "error");
        return false;
      }
      try {
        const res = await fetch(apiBase + "/files", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ path: path, content: "" }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        await refresh(path);
        return true;
      } catch (err) {
        toast(_("Creating failed: {error}", { error: err.message }), "error");
        return false;
      }
    }

    async function deleteFile(path) {
      if (!confirm(_("Really delete „{name}“?", { name: path }))) return false;
      return deleteFileQuiet(path);
    }

    async function deleteFileQuiet(path, doRefresh = true) {
      try {
        // Cancel the autosave before the DELETE — otherwise a 3-sec-old PUT reaches
        // the server after the DELETE and re-creates the file
        // right away (hence "delete multiple times").
        if (state.currentFile === path) {
          if (state.saveTimer) { clearTimeout(state.saveTimer); state.saveTimer = null; }
          state.dirty = false;
        }
        const res = await fetch(apiBase + "/files/" + encPath(path), {
          method: "DELETE", credentials: "same-origin",
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        if (state.currentFile === path) clearEditorState();
        if (state.mainFile === path) setMainFileState("");
        if (doRefresh) await refresh();  // deleteDir refreshes itself at the end
        return true;
      } catch (err) {
        toast(_("Deleting failed: {error}", { error: err.message }), "error");
        return false;
      }
    }

    // Multi-selection: move one after another into dstDir (files that
    // already lie there and read-only init files are skipped).
    async function moveSelectedTo(dstDir) {
      const toMove = [];
      for (const s of bulkTargets()) {
        const g = dropGate(s, dstDir);
        if (g.ok) { toMove.push(s); continue; }
        if (g.reason === _("Already there.") ||
            g.reason === _("File is already in this folder.")) continue;
        toast(g.reason || _("Not possible."), "warning");
        return;
      }
      if (!toMove.length) return;
      for (const s of toMove) {
        const n = s.split("/").pop();
        if (!await moveFile(s, dstDir ? dstDir + "/" + n : n)) return;
      }
      clearSelection();
      renderTree();
    }

    async function deleteSelected(paths, skipped) {
      const lines = paths.slice(0, 10).map(p => "  • " + p).join("\n");
      const more = paths.length > 10 ? "\n  … " + _("({n} more)", { n: paths.length - 10 }) : "";
      const extra = skipped ? "\n" + _("{n} read-only/init file(s) will be skipped.", { n: skipped }) : "";
      if (!confirm(_("Really delete {n} file(s)?", { n: paths.length }) + "\n" + lines + more + extra)) return;
      let ok = 0;
      for (const p of paths) {
        if (await deleteFileQuiet(p, false)) ok++;
      }
      clearSelection();
      await refresh();
      if (ok < paths.length) toast(_("Only {n} of {m} files deleted.", { n: ok, m: paths.length }), "warning");
    }

    async function moveFile(src, dst) {
      try {
        const res = await fetch(apiBase + "/files/move", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ src: src, dst: dst }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        if (state.currentFile === src) state.currentFile = dst;
        if (state.mainFile === src) setMainFileState(dst);
        await refresh();
        return true;
      } catch (err) {
        toast(_("Moving failed: {error}", { error: err.message }), "error");
        return false;
      }
    }

    async function uploadFile(file, path) {
      path = String(path || "").trim();
      if (state.files.some(f => f.path === path)) {
        toast(_("File already exists."), "error");
        return false;
      }
      if (state.folders.some(fd => fd.path === path)) {
        toast(_("Folder already exists."), "error");
        return false;
      }
      try {
        const fd = new FormData();
        fd.append("file", file);
        fd.append("path", String(path || "").trim());
        const res = await fetch(apiBase + "/upload", {
          method: "POST", credentials: "same-origin", body: fd,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.status);
        toast(_("Upload done — sync is running in the background."), "success");
        await refresh();
        return true;
      } catch (err) {
        toast(_("Upload failed: {error}", { error: err.message }), "error");
        return false;
      }
    }

    // ── Upload: multiple files / complete folders ────────────────
    // Entries: [{file: File, relPath: string}] — relPath carries the
    // relative folder structure (webkitRelativePath from the <input> or
    // fullPath of the drag entry); for a simple multi-selection
    // relPath is just the file name. Target path = target folder + relPath.
    const uploadInputs = {};
    function uploadPickerInput(kind) {
      if (!uploadInputs[kind]) {
        const inp = document.createElement("input");
        inp.type = "file";
        inp.className = "hidden";
        if (kind === "folders") inp.setAttribute("webkitdirectory", "");
        else inp.multiple = true;
        document.body.appendChild(inp);
        uploadInputs[kind] = inp;
      }
      return uploadInputs[kind];
    }

    function entriesFromFileList(list) {
      const out = [];
      Array.from(list || []).forEach(f => out.push({
        file: f,
        relPath: f.webkitRelativePath || f.name,
      }));
      return out;
    }

    // Drag & drop: collect the folder structure recursively via the FileSystemEntry API
    // (readEntries returns max. 100 entries per batch).
    function collectEntry(entry, out) {
      if (entry.isFile) {
        return new Promise(resolve => {
          entry.file(f => {
            out.push({ file: f, relPath: entry.fullPath.replace(/^\/+/, "") || f.name });
            resolve();
          }, () => resolve());
        });
      }
      if (entry.isDirectory) {
        const kids = [];
        return new Promise(resolve => {
          const reader = entry.createReader();
          const readBatch = () => reader.readEntries(bs => {
            kids.push.apply(kids, bs);
            if (bs.length) readBatch();
            else resolve();
          }, () => resolve());
          readBatch();
        }).then(() => Promise.all(kids.map(k => collectEntry(k, out))));
      }
      return Promise.resolve();
    }

    function collectDroppedFiles(dataTransfer) {
      let items = [];
      try { items.push.apply(items, dataTransfer.items || []); } catch (err) { /* ignore */ }
      items = items.filter(it => it && it.kind === "file");
      if (!items.length) {
        // Fallback without items API: webkitRelativePath (Chromium/Firefox)
        const files = dataTransfer.files || [];
        return Promise.resolve(Array.from(files).map(f => ({
          file: f, relPath: f.webkitRelativePath || f.name,
        })));
      }
      const out = [];
      const jobs = items.map(it => {
        let entry = null;
        try { entry = it.webkitGetAsEntry ? it.webkitGetAsEntry() : null; }
        catch (err) { entry = null; }
        if (!entry) {
          // No readable entry (broken drag entry) → flat file.
          const f = it.getAsFile ? it.getAsFile() : null;
          if (f) out.push({ file: f, relPath: f.name });
          return Promise.resolve();
        }
        return collectEntry(entry, out);
      });
      return Promise.all(jobs).then(() => out);
    }

    // External drag (files/folders from the OS) instead of internal move:
    // internal drags carry text/plain + state.dragPath, external ones "Files".
    function externalFileDrag(e) {
      if (state.dragPath || !e.dataTransfer) return false;
      const types = e.dataTransfer.types;
      if (!types) return false;
      try {
        for (let i = 0; i < types.length; i++) {
          if (types[i] === "Files") return true;
        }
      } catch (err) { /* ignore */ }
      return false;
    }

    // Upload target gate: not read-only/hidden areas + tutor init paths;
    // tutors (canSetAccess) may otherwise go anywhere (access
    // classes only determine the student view).
    function uploadGate(dir) {
      if (readOnlyCheck(dir)) return false;
      return canSetAccess || effectiveAccess(dir) === "edit";
    }

    async function uploadEntries(entries, targetDir, opts) {
      if (!apiBase) {
        toast(noTaskMsg || _("Upload currently not available."), "error");
        return;
      }
      if (!entries || !entries.length) return;
      opts = opts || {};
      const hasStructure = entries.some(e => e.relPath && e.relPath !== e.file.name);
      let gateDir, paths;
      if (entries.length === 1 && !hasStructure && !opts.noPrompt) {
        // Single file without structure: prompt for the exact target path
        // (established single-file UX, suggestion "data/train.csv").
        const f = entries[0].file;
        const def = (targetDir ? targetDir : "data") + "/" + f.name;
        const p = prompt(_("Target path for the upload (suggestion: {path})", { path: def }), def);
        if (p == null) return;
        const path = p.trim();
        if (!path) return;
        if (!validRelPath(path)) {
          toast(_("Invalid path (relative, no „..“)."), "error");
          return;
        }
        paths = [path];
        gateDir = dirOf(path);
      } else {
        // Multiple files or folder structure: target FOLDER (given
        // via context menu/drag & drop, otherwise prompt; empty = root).
        let dir = String(targetDir || "").trim().replace(/\/+$/, "");
        if (dir === "" && !opts.noPrompt) {
          const p = prompt(_("Target folder for the upload (empty = root):"), "");
          if (p == null) return;
          dir = p.trim().replace(/\/+$/, "");
        }
        if (dir && !validRelPath(dir)) {
          toast(_("Invalid folder path (relative, no „..“)."), "error");
          return;
        }
        gateDir = dir;
        paths = entries.map(e => {
          const rel = (e.relPath && e.relPath !== e.file.name) ? e.relPath : e.file.name;
          return dir ? dir + "/" + rel : rel;
        });
      }
      if (!uploadGate(gateDir || "")) {
        toast(_("This area is read-only — nothing can be uploaded there."), "warning");
        return;
      }
      // Detect conflicts up front: an existing file/folder at the target path
      // is skipped instead of overwritten (consistent for tutor
      // AND student — overwriting deliberately goes via "delete + new").
      const isConflict = p => state.files.some(f => f.path === p) ||
                              state.folders.some(f => f.path === p);
      const skipped = new Set(paths.filter(isConflict));
      if (skipped.size) {
        const list = [...skipped].slice(0, 5).map(x => "  • " + x).join("\n") +
          (skipped.size > 5 ? "\n  …" : "");
        if (!confirm((skipped.size === 1 ? _("1 file already exists and will be skipped:")
                                    : _("{n} files already exist and will be skipped:", { n: skipped.size })) +
          "\n" + list + "\n\n" + _("Upload the rest now?"))) {
          return;
        }
      }
      let ok = 0;
      const errors = [];
      for (let i = 0; i < paths.length; i++) {
        const path = paths[i];
        if (skipped.has(path)) continue;
        try {
          const fd = new FormData();
          fd.append("file", entries[i].file);
          fd.append("path", path);
          const res = await fetch(apiBase + "/upload", {
            method: "POST", credentials: "same-origin", body: fd,
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(data.detail || res.status);
          ok++;
        } catch (err) {
          errors.push(path + " — " + err.message);
        }
      }
      await refresh();
      const total = paths.length - skipped.size;
      const skipMsg = skipped.size
        ? ", " + _("{n} skipped (already exist)", { n: skipped.size }) : "";
      if (errors.length) {
        toast(_("Upload: {n} of {m} file(s) uploaded", { n: ok, m: total }) + skipMsg +
              " — " + _("Error") + ": " + errors[0] +
              (errors.length > 1 ? " " + _("(+{n} more)", { n: errors.length - 1 }) : ""), "error");
      } else {
        toast(_("Upload done — {n} file(s) uploaded", { n: ok }) + skipMsg + ".", "success");
      }
    }

    // Start the picker: kind = "files" (multiple files) | "folders"
    // (complete folder with structure, webkitdirectory).
    function uploadTo(targetDir, kind) {
      if (!apiBase) {
        toast(noTaskMsg || _("Save the task first."), "warning");
        return;
      }
      const inp = uploadPickerInput(kind);
      inp.onchange = () => {
        const entries = entriesFromFileList(inp.files);
        inp.value = "";
        if (entries.length) uploadEntries(entries, targetDir || "");
      };
      inp.click();
    }

    // Drop-down for the upload toolbar button: files | folder.
    // The browser picker cannot do both in one dialog
    // (multiple vs. webkitdirectory), hence two entries.
    function uploadMenu(x, y, targetDir) {
      showCtxMenu(x, y, [
        { label: "📄 " + _("Upload files …"), fn: () => uploadTo(targetDir, "files") },
        { label: "📁 " + _("Upload folders … (incl. structure)"),
          fn: () => uploadTo(targetDir, "folders") },
      ]);
    }

    // ── Main file ────────────────────────────────────────────────
    function setMainFileState(p) {
      state.mainFile = String(p || "");
    }
    function setMainFile(p) {
      p = String(p || "").trim();
      if (p && !validRelPath(p)) {
        toast(_("Invalid path for the main file."), "error");
        return;
      }
      setMainFileState(p);
      renderTree();
      if (onMainFileChange) onMainFileChange(p);
      // The main file is not part of the /files state → the tree signature
      // does not notice the change; report it explicitly (the field itself
      // is saved via the task payload).
      if (onChanged) onChanged();
    }
    function getMainFile() {
      return state.mainFile;
    }

    // ── Editor reset / media ─────────────────────────────────────
    function clearEditorState() {
      state.currentFile = null;
      state.currentViewKind = "editor";
      state.dirty = false;
      if (state.saveTimer) { clearTimeout(state.saveTimer); state.saveTimer = null; }
      closeMediaView();
      cm.setOption("readOnly", false);
      state.suppressChange = true;
      cm.setValue("");
      state.suppressChange = false;
      setSaveState("");
      renderTree();
      if (onViewChanged) onViewChanged("editor");
    }

    // ── Version restore ───────────────────────────────────────────
    // The server state was just replaced by a version →
    // reload the file area completely: discard unsaved editor state
    // (otherwise it would write back over the restored state on the next
    // file switch via auto-save) and reopen the file
    // (the previous one if it still exists, otherwise
    // main or first file — refresh() opens it itself).
    async function restoreReload() {
      if (!apiBase) return;
      const keep = state.currentFile;
      clearEditorState();
      await refresh();
      if (keep && state.files.some(f => f.path === keep)) {
        await openFile(keep);
      }
    }

    // Files changed elsewhere (MCP, other tab): update tree + open file quietly
    // — no onChanged (already versioned there), view/cursor/scroll stay.
    async function syncExternal() {
      if (!apiBase) return;
      const path = state.currentFile;
      const size = () => (state.files.find(f => f.path === path) || {}).size;
      const oldSize = size();
      await refresh(null, true);
      if (!path || state.currentFile !== path || state.dirty) return;
      if (state.currentViewKind !== "editor") {
        if (size() !== oldSize) { state.currentFile = null; await openFile(path); }
        return;
      }
      try {
        const res = await fetch(apiBase + "/files/" + encPath(path), { credentials: "same-origin", cache: "no-store" });
        if (!res.ok) return;
        const text = await res.text();
        // Meanwhile typed or switched file → do not touch the editor
        if (state.currentFile !== path || state.dirty || cm.getValue() === text) return;
        const cur = cm.getCursor(), scroller = cm.getScrollerElement(), top = scroller.scrollTop;
        state.suppressChange = true;
        cm.setValue(text);
        state.suppressChange = false;
        cm.setCursor(cur.line, cur.ch, { scroll: false });
        scroller.scrollTop = top;
      } catch (err) { /* offline → next event */ }
    }

    async function showMediaView(kind, path, res) {
      const blob = await res.blob();
      if (state.mediaUrl) URL.revokeObjectURL(state.mediaUrl);
      const url = URL.createObjectURL(blob);
      state.mediaUrl = url;
      state.currentFile = path;
      state.currentViewKind = "media";
      state.fileFocused = true;
      state.dirty = false;
      if (state.saveTimer) { clearTimeout(state.saveTimer); state.saveTimer = null; }
      setSaveState("");
      const name = path.split("/").pop();
      cm.getWrapperElement().style.display = "none";
      let mediaHtml, label;
      if (kind === "image") {
        label = "🖼 " + _("Image");
        mediaHtml = '<img src="' + url + '" alt="' + esc(name) + '" class="max-w-full h-auto rounded shadow-sm">';
      } else if (kind === "video") {
        label = "🎬 " + _("Video");
        mediaHtml = '<video src="' + url + '" controls class="max-w-full rounded shadow-sm"></video>';
      } else if (kind === "audio") {
        label = "🎧 Audio";
        mediaHtml = '<div class="w-full bg-white border border-gray-200 rounded-lg p-4"><audio src="' + url + '" controls class="w-full"></audio></div>';
      } else if (kind === "pdf") {
        label = "📄 PDF";
        mediaHtml = '<iframe src="' + url + '" title="' + esc(name) + '" class="w-full h-full bg-white rounded shadow-sm"></iframe>';
      } else {
        label = "📦 " + _("Binary file");
        mediaHtml = '<div class="text-center text-gray-500 text-sm bg-white border border-gray-200 rounded-lg p-6">' +
          _("This file cannot be previewed.") +
          '<div class="mt-3"><a href="' + url + '" download="' + esc(name) + '" ' +
          'class="text-blue-700 hover:text-blue-900 border border-blue-300 hover:border-blue-500 px-3 py-2 rounded-lg transition text-sm inline-block">⬇️ ' + _("Download file") + '</a></div></div>';
      }
      mediaEl.classList.remove("hidden");
      mediaEl.innerHTML =
        '<div class="h-full overflow-auto p-3 flex flex-col gap-2">' +
        '<div class="flex items-center gap-2 text-xs text-gray-500">' +
        "<span>" + label + "</span>" +
        '<span class="font-mono truncate">' + esc(path) + "</span>" +
        (kind !== "binary"
          ? '<a href="' + url + '" download="' + esc(name) + '" ' +
            'class="ml-auto text-blue-600 hover:underline shrink-0">⬇️ Download</a>' : "") +
        "</div>" +
        '<div class="flex-1 min-h-[200px] flex items-start justify-center bg-gray-100 rounded-lg p-2 overflow-auto">' +
        mediaHtml +
        "</div>" +
        "</div>";
      if (kind === "pdf") {
        const frame = mediaEl.querySelector("iframe");
        if (frame) frame.style.height = "500px";
      }
      renderTree();
      if (onViewChanged) onViewChanged("media");
    }

    function closeMediaView() {
      if (!mediaEl) {
        if (state.mediaUrl) { URL.revokeObjectURL(state.mediaUrl); state.mediaUrl = null; }
        if (onViewChanged) onViewChanged("editor");
        return;
      }
      if (!mediaEl.classList.contains("hidden")) {
        mediaEl.classList.add("hidden");
        mediaEl.innerHTML = "";
      }
      cm.getWrapperElement().style.display = "";
      if (state.mediaUrl) {
        URL.revokeObjectURL(state.mediaUrl);
        state.mediaUrl = null;
      }
      if (onViewChanged) onViewChanged("editor");
    }

    // ── New file / folder ───────────────────────────────────────
    function newFileIn(dir) {
      const prefix = dir ? dir + "/" : "";
      const name = prompt(_("File name in {dir}:", { dir: dir || _("root") }), "neue_datei.py");
      if (!name || !name.trim()) return;
      const n = name.trim();
      if (n.includes("/") || n.includes("\\")) {
        toast(_("Only a file name (no path separators) — for subdirectories create a folder first."), "error");
        return;
      }
      createFile(prefix + n);
    }

    async function newFolderIn(dir) {
      const prefix = dir ? dir + "/" : "";
      const name = prompt(_("Name of the new folder in {dir}:", { dir: dir || _("root") }), "neuer_ordner");
      if (!name || !name.trim()) return;
      const n = name.trim().replace(/[/\\]/g, "");
      if (!n) return;
      const p = prefix + n;
      if (readOnlyCheck(p)) {
        toast(_("This area is read-only — no folder can be created there."), "warning");
        return;
      }
      if (state.files.some(f => f.path === p)) {
        toast(_("File already exists."), "error");
        return;
      }
      if (state.folders.some(fd => fd.path === p) || state.extraDirs.has(p)) {
        toast(_("Folder already exists."), "error");
        return;
      }
      if (state.files.some(f => f.path.startsWith(p + "/"))) {
        toast(_("Folder already exists."), "error");
        return;
      }
      if (folderApi) {
        // Create on disk (persisted in the volume — stays visible even when empty
        // after reload).
        try {
          const res = await fetch(apiBase + "/folders", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            credentials: "same-origin",
            body: JSON.stringify({ path: p }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || res.status);
        } catch (err) {
          toast(_("Creating folder failed: {error}", { error: err.message }), "error");
          return;
        }
        await refresh();
        toast(_("Folder created."), "success");
        return;
      }
      state.extraDirs.add(p);
      // make all parents visible as well
      const parts = p.split("/");
      for (let i = 1; i < parts.length; i++) state.extraDirs.add(parts.slice(0, i).join("/"));
      renderTree();
      toast(_("Folder created (persists as soon as it contains a file or an access class is set)."), "success");
    }

    // ── Folder rename / delete (bulk via file moves) ──────
    function filesInDir(dir) {
      return state.files.filter(f => f.path.startsWith(dir + "/"));
    }

    // Gate for folder rename/delete: folders with read-only content
    // (init results, 🔒/👤 files) must not be rebuilt
    // (applies to both roles). Additionally for students only: folders with
    // a fixed access class (own row or in the subtree) — the
    // class rows would otherwise stay on the old path on rename/delete
    // (students have no /access route).
    function dirOpGate(dir) {
      const blocked = filesInDir(dir).filter(f => readOnlyCheck(f.path));
      if (blocked.length) {
        return { ok: false, reason: _("Contains {n} read-only file(s) — cannot be deleted/renamed.", { n: blocked.length }) };
      }
      if (!canSetAccess) {
        if (effectiveAccess(dir) !== "edit") {
          return { ok: false, reason: _("Folder is read-only/hidden — not editable as a student.") };
        }
        if (state.folders.some(fd => fd.own &&
          (fd.path === dir || fd.path.startsWith(dir + "/")))) {
          return { ok: false, reason: _("A subfolder has a fixed access class — not editable as a student.") };
        }
      }
      return { ok: true };
    }

    async function renameDir(dir) {
      if (isInitDir(dir)) return;  // .init.sh result: read-only
      const gate = dirOpGate(dir);
      if (!gate.ok) { toast(gate.reason, "warning"); return; }
      const name = dir.split("/").pop();
      const parent = dir.slice(0, dir.length - name.length);
      const nn = prompt(_("New name for folder „{name}“:", { name: dir }), name);
      if (!nn) return;
      const n = nn.trim().replace(/[/\\]/g, "");
      if (!n || n === name) return;
      const newDir = parent + n;
      if (state.files.some(f => f.path === newDir || f.path.startsWith(newDir + "/")) ||
          state.folders.some(fd => fd.path === newDir)) {
        toast(_("„{name}“ already exists.", { name: newDir }), "error");
        return;
      }
      const inDir = filesInDir(dir);
      const hasRow = state.folders.some(fd => fd.path === dir || fd.path.startsWith(dir + "/"));
      if (!inDir.length && !hasRow) {
        if (state.extraDirs.has(dir)) {
          state.extraDirs.delete(dir);
          state.extraDirs.add(newDir);
          renderTree();
        }
        return;
      }
      if (!confirm(_("Rename „{old}“ to „{new}“?", { old: dir, new: newDir }) + "\n" +
        _("{n} file(s) will be moved (access classes are kept).", { n: inDir.length }))) return;
      await moveDirImpl(dir, newDir);
    }

    async function deleteDir(dir) {
      if (isInitDir(dir)) return;  // .init.sh result: read-only
      const gate = dirOpGate(dir);
      if (!gate.ok) { toast(gate.reason, "warning"); return; }
      const inDir = filesInDir(dir);
      const rows = state.folders.filter(fd => fd.own &&
        (fd.path === dir || fd.path.startsWith(dir + "/")));
      // Implicit entry = folder exists on disk (in the volume).
      const onDisk = state.folders.some(fd => fd.path === dir && !fd.own);
      if (!inDir.length && !rows.length && !onDisk && !state.extraDirs.has(dir)) return;
      if (!confirm(_("Delete folder „{name}“?", { name: dir }) + "\n" +
        _("{n} file(s) will be permanently removed.", { n: inDir.length }))) return;
      if (folderApi) {
        // A single call removes the whole subtree (disk + DB rows: files +
        // folder classes) — even if the folder is only a row.
        try {
          const res = await fetch(apiBase + "/folders/" + encPath(dir), {
            method: "DELETE", credentials: "same-origin",
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || res.status);
        } catch (err) {
          toast(_("Deleting folder failed: {error}", { error: err.message }), "error");
          return;
        }
      } else {
        for (const f of inDir) {
          if (!await deleteFileQuiet(f.path, false)) return;
        }
        // Remove persisted access classes of the (now empty) folder:
        for (const r of rows) {
          if (!await setAccess(r.path, true, null)) return;
        }
      }
      // Clean up client-side (empty) folders of the subtree:
      Array.from(state.extraDirs).forEach(d => {
        if (d === dir || d.startsWith(dir + "/")) state.extraDirs.delete(d);
      });
      await refresh();
    }

    function renameFile(path) {
      const name = path.split("/").pop();
      const dir = path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "";
      const nn = prompt(_("New name for „{name}“:", { name }), name);
      if (!nn) return;
      const n = nn.trim().replace(/[/\\]/g, "");
      if (!n || n === name) return;
      const dst = dir ? dir + "/" + n : n;
      if (state.files.some(f => f.path === dst)) {
        toast(_("„{name}“ already exists.", { name: dst }), "error");
        return;
      }
      const gate = moveGate(path, dst);
      if (!gate.ok) { toast(gate.reason || _("Not possible."), "warning"); return; }
      moveFile(path, dst);
    }

    // ── Editor events ─────────────────────────────────────────────
    // Auto-save: 3 s after the last change (also on file switch it is saved
    // immediately via openFile→saveFile).
    cm.on("change", () => {
      if (state.suppressChange) return;
      if (!apiBase || cm.getOption("readOnly")) return;
      if (!state.dirty) {
        state.dirty = true;
        setSaveState("● " + _("unsaved"));
      }
      if (state.saveTimer) clearTimeout(state.saveTimer);
      state.saveTimer = setTimeout(() => saveFile(), 3000);
    });

    // Page leave/tab close: rescue pending changes via keepalive PUT.
    window.addEventListener("beforeunload", () => {
      if (!apiBase || !state.dirty || !state.currentFile) return;
      if (readOnlyCheck(state.currentFile)) return;
      try {
        fetch(apiBase + "/files/" + encPath(state.currentFile), {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          keepalive: true,
          body: JSON.stringify({ content: cm.getValue() }),
        });
      } catch (err) { /* ignore */ }
    });

    document.addEventListener("keydown", e => {
      if ((e.ctrlKey || e.metaKey) && e.key === "s") {
        e.preventDefault();
        saveFile();
      }
    });

    return {
      get files() { return state.files; },
      get folders() { return state.folders; },
      get currentFile() { return state.currentFile; },
      get dirty() { return state.dirty; },
      accessOf: effectiveAccess,
      isInitPath,
      // ▶/⏹ state per .sh file (template: terminal run start/stop)
      setScriptRun: (path, running) => {
        path = String(path || "");
        if (running) state.scriptRuns.add(path);
        else state.scriptRuns.delete(path);
        treeEl.querySelectorAll(".ws-runbtn").forEach(b => {
          if (b.dataset.path !== path) return;
          const on = state.scriptRuns.has(path);
          b.innerHTML = on ? WSTOP_SVG : WPLAY_SVG;
          b.title = on ? _("Stop script") : _("Run script");
          b.classList.toggle("bg-red-600", on);
          b.classList.toggle("hover:bg-red-700", on);
          b.classList.toggle("bg-green-600", !on);
          b.classList.toggle("hover:bg-green-700", !on);
        });
      },
      // Block/unblock ▶ buttons (container not started) — without
      // tree re-render; running scripts (⏹) stay operable.
      setRunDisabled: (blocked) => {
        treeEl.querySelectorAll(".ws-runbtn").forEach(b => {
          if (b.classList.contains("bg-red-600")) return;  // ⏹ running
          if (blocked) {
            b.disabled = true;
            b.classList.remove("bg-green-600", "hover:bg-green-700");
            b.classList.add("bg-gray-300", "cursor-not-allowed");
            b.title = _("Container is not running — ▶ Start first");
          } else if (b.disabled) {
            b.disabled = false;
            b.classList.remove("bg-gray-300", "cursor-not-allowed");
            b.classList.add("bg-green-600", "hover:bg-green-700");
            b.title = _("Run script");
          }
        });
      },
      refresh,
      // "New task" page: after the direct creation (first auto-save) set the
      // files API base, which was null at init time — the tree then loads
      // without a reload (see task_detail_workspace.html, _wsActivate).
      setApiBase: (url) => { apiBase = url || null; },
      openFile,
      saveFile,
      createFile,
      deleteFile,
      moveFile,
      uploadFile,
      uploadEntries,
      uploadTo,
      uploadMenu,
      newFileIn,
      newFolderIn,
      getMainFile,
      setMainFile,
      getCurrentFile: () => state.currentFile,
      // Directory focus on/off (student template: globally exactly one
      // focused element across directory/terminals/ports — controlled in
      // wsSetView; other consumers never call it → default
      // true stays, behavior unchanged).
      setFileFocused: (on) => {
        on = !!on;
        if (state.fileFocused !== on) { state.fileFocused = on; renderTree(); }
      },
      isDirty: () => state.dirty,
      clearEditorState,
      restoreReload,
      syncExternal,
      closeMediaView,
      // Re-measure CodeMirror (after unhide, e.g. return from
      // terminal/preview view)
      refreshEditor: () => { try { cm.refresh(); } catch (err) { /* ignore */ } },
      // for tests/debug
      _state: state,
    };
  }

  window.WorkspaceUI = {
    ACCESS,
    ACCESS_RANK,
    accessLabel,
    fmtBytes,
    fileIcon,
    cmModeForPath,
    mediaKind,
    init,
  };
})();
