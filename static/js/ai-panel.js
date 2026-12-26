/* ──────────────────────────────────────────────────────────────────
   AI panel: chat with the AI assistant (navbar popup, layout like the
   DM panel). API: api/ai.py. A running answer is followed via SSE
   (/api/ai/chats/{id}/stream); it continues on the server even if the
   panel is closed or the page changes. The event "ai_chat" of the
   notification stream (base.html) reports starts and finished answers.
   ────────────────────────────────────────────────────────────────── */
(function () {
  const panel = document.getElementById("ai-panel");
  if (!panel) return;
  const $ = (id) => document.getElementById(id);
  const KEY = "aicampus-ai-panel";

  const state = {
    open: false,
    pinned: false,
    size: { w: 460, h: 620 },
    chats: [],
    chatId: null,     // null = new chat
    running: false,   // the open chat is answering
    sending: false,
    stream: null,
    useContext: true, // send page + selection
    files: [],        // attachments of the next message: {name, path (after the upload)}
  };

  async function api(url, method = "GET", body) {
    const res = await fetch("/api/ai" + url, {
      method, credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg = typeof data.detail === "string" ? data.detail : _("Error ({status})", { status: res.status });
      throw Object.assign(new Error(msg), { status: res.status });
    }
    return data;
  }

  // ─── Window: open, pin, resize ────────────────────────────────────

  function save() {
    try {
      localStorage.setItem(KEY, JSON.stringify({
        open: state.open, pinned: state.pinned, size: state.size, chatId: state.chatId }));
    } catch { /* private mode */ }
  }

  function applyLayout() {
    panel.classList.toggle("dm-pinned", state.pinned);
    panel.style.width = state.pinned ? state.size.w + "px" : "";
    panel.style.height = state.pinned ? state.size.h + "px" : "";
    if (panel.offsetWidth) panel.classList.toggle("narrow", state.pinned && panel.offsetWidth < 640);
    const btn = $("ai-pin-btn");
    btn.className = "dm-pin-btn p-1.5 rounded-lg transition " + (state.pinned ? "text-gray-400" : "bg-purple-50 text-purple-600");
    btn.title = state.pinned
      ? _("Unpin: window becomes a centered pop-up again")
      : _("Pin: window stays open at the bottom right, even when changing pages");
    $("ai-unpin-line").style.display = state.pinned ? "" : "none";
  }

  const isPhone = () => !window.matchMedia("(min-width: 640px)").matches;

  function setOpen(open) {
    if (open === state.open) return;
    state.open = open;
    save();
    panel.classList.toggle("hidden", !open);
    $("ai-btn").setAttribute("aria-expanded", String(open));
    if (open) {
      dmClosePanel(); // DM or AI, never both
      closeNotifMenu(); closeUserMenu(); closeMobileMenu();
      applyLayout();
      updateContext();
      loadChats().catch(() => {});
      // Phone: start with the list; otherwise continue the last chat
      if (isPhone()) panel.classList.remove("mobile-viewing");
      showChat(isPhone() ? null : state.chatId);
    } else {
      closeStream();
      updateContext(); // removes the highlight on the page
    }
  }
  window.aiTogglePanel = () => setOpen(!state.open);
  window.aiClosePanel = () => setOpen(false);

  $("ai-pin-btn").onclick = () => { state.pinned = !state.pinned; applyLayout(); save(); };
  window.addEventListener("resize", () => { if (state.open) applyLayout(); });

  $("ai-resize").addEventListener("pointerdown", (e) => {
    e.preventDefault();
    const el = e.currentTarget, x = e.clientX, y = e.clientY, w = panel.offsetWidth, h = panel.offsetHeight;
    el.setPointerCapture(e.pointerId);
    el.onpointermove = (ev) => {
      state.size = {
        w: Math.min(1100, Math.max(340, w + x - ev.clientX)),
        h: Math.min(window.innerHeight - 80, Math.max(320, h + y - ev.clientY)),
      };
      applyLayout();
    };
    el.onpointerup = el.onpointercancel = () => { el.onpointermove = null; save(); };
  });

  document.addEventListener("click", (e) => {
    if (!state.open || state.pinned) return;
    const path = e.composedPath(); // stays valid after a re-render
    if (!path.includes(panel) && !path.includes($("ai-wrap"))) setOpen(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.open && !state.pinned) setOpen(false);
  });

  // ─── Chat list ────────────────────────────────────────────────────

  async function loadChats() {
    state.chats = await api("/chats");
    const badge = $("ai-badge");
    const running = state.chats.some((c) => c.running), unread = state.chats.some((c) => c.unread);
    badge.classList.toggle("hidden", !running && !unread);
    badge.classList.toggle("bg-red-500", unread);
    badge.classList.toggle("bg-purple-300", !unread);
    badge.classList.toggle("animate-pulse", !unread);
    if (state.open) renderChats();
  }

  function renderChats() {
    const list = $("ai-chat-list");
    list.innerHTML = state.chats.length ? "" :
      `<p class="text-sm text-gray-400 text-center py-8 px-4">${_("No chats yet.")}</p>`;
    for (const c of state.chats) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "w-full flex items-center gap-2 px-3 py-2.5 text-left text-sm transition " +
        (c.id === state.chatId ? "bg-purple-50" : "hover:bg-gray-100");
      row.innerHTML =
        `<span class="flex-1 min-w-0 truncate ${c.unread ? "font-semibold" : ""}">${escHtml(c.title)}</span>` +
        (c.running ? '<span class="w-2 h-2 rounded-full bg-purple-500 animate-pulse shrink-0"></span>'
          : c.unread ? '<span class="w-2 h-2 rounded-full bg-red-500 shrink-0"></span>' : "");
      row.onclick = () => showChat(c.id, true);
      list.appendChild(row);
    }
    const chat = state.chats.find((c) => c.id === state.chatId);
    $("ai-chat-title").textContent = chat ? chat.title : _("New chat");
    $("ai-rename-btn").classList.toggle("hidden", !chat);
    $("ai-delete-btn").classList.toggle("hidden", !chat);
  }

  const draft = chatDraft("ai", $("ai-input")); // unsent text per chat (null = new chat)
  let shownId = null; // chat whose messages are in the DOM

  // view = show the conversation instead of the list (narrow window, mobile)
  async function showChat(id, view) {
    closeStream();
    state.chatId = id;
    if (view) panel.classList.add("mobile-viewing");
    setRunning(false);
    save();
    renderChats();
    draft.open(id);
    const box = $("ai-messages");
    if (id == null) {
      shownId = null;
      box.innerHTML = `<p class="text-sm text-gray-400 text-center py-8 px-4">${_("Ask questions about your courses or have content created and edited.")}</p>`;
      return;
    }
    let data;
    try {
      data = await api(`/chats/${id}/messages`);
    } catch (e) {
      if (state.chatId !== id) return;
      if (e.status === 404) showChat(null);
      else box.innerHTML = `<p class="text-sm text-red-600 text-center py-8">${escHtml(e.message)}</p>`;
      return;
    }
    if (state.chatId !== id) return; // switched in the meantime
    const els = data.messages.map(messageEl);
    await Promise.all(els.map((el) => el.ready));
    if (state.chatId !== id) return;
    const top = shownId === id && !atBottom ? box.scrollTop : null; // scrolled up → stay there
    shownId = id;
    box.replaceChildren(...els);
    box.scrollTop = top ?? box.scrollHeight;
    const chat = state.chats.find((c) => c.id === id);
    if (chat && chat.unread) loadChats().catch(() => {});
    const last = data.messages[data.messages.length - 1];
    if (last && last.status === "running") follow(els[els.length - 1]);
  }

  $("ai-new-btn").onclick = () => { showChat(null, true); $("ai-input").focus(); };
  $("ai-back-btn").onclick = () => panel.classList.remove("mobile-viewing");
  $("ai-rename-btn").onclick = async () => {
    const chat = state.chats.find((c) => c.id === state.chatId);
    const title = chat && prompt(_("New name:"), chat.title);
    if (!title || !title.trim()) return;
    try { await api(`/chats/${chat.id}`, "PATCH", { title: title.trim() }); await loadChats(); }
    catch (e) { showToast(e.message, "error"); }
  };
  $("ai-delete-btn").onclick = async () => {
    const chat = state.chats.find((c) => c.id === state.chatId);
    if (!chat || !confirm(_("Really delete chat \"{name}\"?", { name: chat.title }))) return;
    try {
      await api(`/chats/${chat.id}`, "DELETE");
      panel.classList.remove("mobile-viewing");
      showChat(null);
      await loadChats();
    } catch (e) { showToast(e.message, "error"); }
  };

  // ─── Messages ─────────────────────────────────────────────────────

  function messageEl(m) {
    const el = document.createElement("div");
    if (m.role === "user") {
      el.className = "ai-part ml-8 sm:ml-16 rounded-xl bg-purple-100 px-3 py-2 text-sm break-words";
      const text = document.createElement("div");
      el.ready = markdown(m.parts.filter((p) => p.t === "text").map((p) => p.text).join("\n"), text, true);
      for (const p of m.parts.filter((x) => x.t === "file")) {
        const a = document.createElement("a");
        a.className = "flex items-center gap-1 text-purple-800 hover:underline";
        a.href = "/api/ai/workspace/files/" + p.path.split("/").map(encodeURIComponent).join("/");
        a.target = "_blank";
        a.innerHTML = `${AICAMPUS_ICONS.clip}<span class="truncate">${escHtml(p.path.split("/").pop())}</span>`;
        el.appendChild(a);
      }
      el.appendChild(text);
      return el;
    }
    el.className = "text-sm text-gray-800 space-y-2 break-words";
    el.ready = renderParts(el, m.parts);
    if (m.status === "stopped" || m.status === "error") {
      const note = document.createElement("p");
      note.className = m.status === "error" ? "text-red-600" : "text-gray-400 italic";
      note.textContent = m.status === "error" ? "⚠️ " + (m.error || _("An error occurred.")) : _("Stopped.");
      el.appendChild(note);
    }
    return el;
  }

  // Data for @task:ID boxes; the tasks may belong to any course of the user:
  // task → course → refmap of the course (each loaded once).
  const taskCourse = new Map(), courseMaps = new Map(); // ID → promise
  const getJson = (url) => fetch(url, { credentials: "same-origin" }).then((r) => (r.ok ? r.json() : null)).catch(() => null);

  async function courseMap(cid) {
    if (!courseMaps.has(cid)) courseMaps.set(cid, getJson(`/api/courses/${cid}/script-refmap`));
    const req = courseMaps.get(cid), map = await req;
    if (!map && courseMaps.get(cid) === req) courseMaps.delete(cid); // error → try again next time
    return map;
  }

  // Links to labels in a script or to references (/courses/5/script#eq:x) get the
  // hover preview of cross-references. The course is part of the link → one
  // answer can refer to several courses.
  const REF_LINK = /\/courses\/(\d+)\/(?:script#((?:fig|eq|sec|code|box|tab):[^\s)"]+)|references#ref-([^\s)"]+))/;
  const linkPreviews = (root) => Promise.all([...root.querySelectorAll('a[href*="#"]')].map(async (a) => {
    const m = REF_LINK.exec(a.getAttribute("href"));
    const map = m && await courseMap(Number(m[1]));
    if (!map) return;
    const key = decodeURIComponent(m[2] || m[3]);
    const hit = (m[2] ? map.labels : map.references)[key];
    const preview = hit && (m[2] ? hit.preview : hit.entry || hit.title);
    if (!preview) return;
    a.classList.add("aicampus-xref");
    a.dataset.xrefTip = JSON.stringify({ k: m[2] ? hit.kind : "cite", p: preview });
  }));

  async function taskMap(text) {
    const map = { labels: {}, tasks: {}, hiddenTasks: {} };
    const ids = [...new Set([...text.matchAll(/@task(?:_mc|_applet)?:(\d+)/g)].map((m) => m[1]))];
    const missing = ids.filter((id) => !taskCourse.has(id));
    if (missing.length) {
      const req = getJson(`/api/ai/task-courses?ids=${missing.join(",")}`);
      missing.forEach((id) => taskCourse.set(id, req.then((d) => d && d[id])));
    }
    await Promise.all(ids.map(async (id) => {
      const cid = await taskCourse.get(id);
      if (!cid) { taskCourse.delete(id); return; }
      const course = await courseMap(cid);
      if (!course) return;
      for (const list of ["tasks", "hiddenTasks"]) {
        if (course[list][id]) map[list][id] = { ...course[list][id], courseId: cid, mode: course.mode };
      }
      if (!map.tasks[id] && !map.hiddenTasks[id]) courseMaps.delete(cid); // created after loading
    }));
    return map;
  }

  // Render off-screen, then swap: no flicker while the text is growing.
  async function markdown(text, el, breaks) {
    el.dataset.md = "";
    el._md = { text, breaks }; // for the live update below
    const tmp = document.createElement("div");
    try {
      await renderMarkdown(text, tmp, { breaks: !!breaks, refMap: await taskMap(text) });
      if (!el._live) await linkPreviews(tmp).catch(() => {}); // stays a normal link
      el.replaceChildren(...tmp.childNodes);
    } catch (e) {
      el.textContent = text;
    }
  }

  // Live: tasks, applets and images shown in the chat changed in their course →
  // drop cached data, re-render only the texts that contain them.
  const changed = { ids: new Set(), files: new Set(), courses: new Set(), all: false };
  let changedTimer = null;
  function refreshPreviews() {
    const { ids, files, courses, all } = { ...changed };
    Object.assign(changed, { ids: new Set(), files: new Set(), courses: new Set(), all: false });
    if (!state.open) return; // rendered again on opening
    for (const el of $("ai-messages").querySelectorAll("[data-md]")) {
      const { text, breaks } = el._md;
      if (el._live || !(/@task(?:_mc|_applet)?:|\/media\//.test(text) || REF_LINK.test(text))) continue;
      if (all || [...text.matchAll(/@task(?:_mc|_applet)?:(\d+)/g)].some((m) => ids.has(m[1])) ||
          [...files].some((f) => text.includes(f)) || [...courses].some((c) => text.includes(`/courses/${c}/`))) markdown(text, el, breaks).then(stick);
    }
  }
  function contentChanged(p) { // p = event "content_updated"; null = events missed → everything
    const id = p && p.entity_type === "task" ? String(p.entity_id) : null;
    const labels = p && !p.embedded && ["script_section", "reference"].includes(p.entity_type);
    if (p && !id && !labels && !p.origin_media) return;
    if (labels) { changed.courses.add(p.course_id); courseMaps.delete(p.course_id); }
    if (id) changed.ids.add(id);
    if (p && p.origin_media) {
      changed.files.add(p.origin_media);
      (window.aicampusMediaBusts = window.aicampusMediaBusts || {})[p.origin_media] = Date.now();
    }
    if (!p) { changed.all = true; courseMaps.clear(); } else if (id) courseMaps.delete(p.course_id);
    for (const w of [window.aicampusTaskMc, window.aicampusTaskApplet]) if (w && (id || !p)) w.invalidate(id);
    clearTimeout(changedTimer);
    changedTimer = setTimeout(refreshPreviews, 700); // series of edits → once
  }
  const events = window.aicampusStream && aicampusStream();
  if (events) {
    events.addEventListener("resync", () => contentChanged(null));
    events.addEventListener("message", (e) => {
      if (!e.data.includes('"content_updated"')) return;
      try { contentChanged(JSON.parse(e.data)); } catch { /* foreign event */ }
    });
  }

  // Growing text: always render the latest state, at most ~4×/s.
  async function liveMarkdown(el, text) {
    el._text = text;
    if (el._busy) return;
    el._busy = true;
    for (let shown = null; shown !== el._text;) {
      shown = el._text;
      // While growing: images, applets and interactive tasks only as placeholders
      // (they would reload with every step)
      await markdown(!el._live ? shown : shown
        .replace(/!\[([^\]\n]*)\]\([^)\n]*\)?/g, "🖼️ *$1*")
        .replace(/@task_(?:mc|applet):/g, "@task:"), el);
      if (el._live) { stick(); await new Promise((r) => setTimeout(r, 250)); }
    }
    el._busy = false;
  }

  const VERBS = /* HTML */ () => ({ create: "➕ " + _("Created"), edit: "✏️ " + _("Edited"), delete: `<span class="inline-block align-text-bottom">${AICAMPUS_ICONS.trash}</span> ` + _("Deleted"), restore: "↩️ " + _("Restored") });

  function stepLabel(p) {
    if (p.tool === "bash") return _("Command");
    if (/^(web|fetch)/.test(p.tool)) return _("Web");
    if (/^(write|edit|patch|apply_patch|multiedit)$/.test(p.tool)) return _("Write file");
    if (/^(read|glob|grep|list)$/.test(p.tool)) return _("Read file");
    if (/_(users|profile)$/.test(p.tool)) return _("Search people");
    if (/(^|_)(read|list|search|overview|manual)/.test(p.tool)) return _("Read course content");
    return p.tool;
  }

  function editEl(p) {
    const el = document.createElement("div");
    el.className = "flex items-center gap-2 rounded-lg border bg-white px-3 py-2 " + (p.state === "error" ? "border-red-200" : "border-gray-200");
    const title = escHtml(p.title || p.tool);
    el.innerHTML =
      `<span class="flex-1 min-w-0 truncate"><span class="text-gray-500">${VERBS()[p.verb]}:</span> ` +
      (p.url ? `<a href="${escHtml(p.url)}" class="text-blue-600 hover:underline">${title}</a>` : title) + "</span>" +
      (p.state === "running" ? '<span class="animate-pulse">…</span>' : p.state === "error" ? "⚠️" : "");
    if (p.error) el.title = p.error;
    if (p.version_id) {
      const undo = document.createElement("button");
      undo.type = "button";
      undo.className = "shrink-0 text-xs text-gray-500 hover:text-gray-800 border border-gray-300 rounded px-2 py-0.5 transition";
      undo.textContent = "↩ " + _("Undo");
      undo.onclick = () => undoEdit(p.version_id, undo);
      el.appendChild(undo);
    }
    return el;
  }

  async function undoEdit(versionId, btn) {
    btn.disabled = true;
    try {
      try {
        await api(`/undo/${versionId}`, "POST");
      } catch (e) {
        if (e.status !== 409) throw e;
        if (!confirm(e.message + " " + _("Undo anyway? Later changes are then undone as well."))) { btn.disabled = false; return; }
        await api(`/undo/${versionId}?force=true`, "POST");
      }
      btn.textContent = "✓ " + _("Undone");
    } catch (e) {
      btn.disabled = false;
      showToast(e.message, "error");
    }
  }

  function stepsEl(steps, old) {
    const el = document.createElement("details");
    el.className = "text-xs text-gray-500";
    el.open = !!(old && old.open);
    const last = steps[steps.length - 1];
    const label = steps.length === 1 ? stepLabel(last) : _("{n} steps", { n: steps.length });
    el.innerHTML =
      `<summary class="cursor-pointer select-none hover:text-gray-700">🔎 ${escHtml(label)}</summary>` +
      steps.map((p) =>
        `<div class="ml-4 mt-1 truncate" title="${escHtml(p.error || p.detail || "")}">${p.state === "error" ? "⚠️ " : ""}${escHtml(stepLabel(p))}` +
        (p.detail ? ` <code class="text-gray-400">${escHtml(p.detail)}</code>` : "") + "</div>").join("");
    return el;
  }

  // Parts → blocks (text, edit, group of other steps); unchanged blocks stay.
  function renderParts(el, parts, live) {
    const blocks = [];
    for (const p of parts) {
      const kind = p.t === "text" ? "text" : p.verb ? "edit" : "steps";
      if (kind === "text" && !p.text) continue;
      const prev = blocks[blocks.length - 1];
      if (kind === "steps" && prev && prev.kind === "steps") prev.parts.push(p);
      else blocks.push({ kind, parts: [p] });
    }
    const jobs = [];
    blocks.forEach((b, i) => {
      const old = el.children[i], sig = b.kind + JSON.stringify(b.parts);
      if (old && old._sig === sig) return;
      let node;
      if (b.kind === "text") {
        node = old && old._kind === "text" ? old : document.createElement("div");
        node.className = "ai-part";
        node._live = live;
        jobs.push(liveMarkdown(node, b.parts[0].text));
      } else {
        node = b.kind === "edit" ? editEl(b.parts[0]) : stepsEl(b.parts, old);
      }
      node._sig = sig;
      node._kind = b.kind;
      if (node !== old) old ? old.replaceWith(node) : el.appendChild(node);
    });
    return live ? null : Promise.all(jobs);
  }

  // ─── Live output ──────────────────────────────────────────────────

  let atBottom = true;
  $("ai-messages").addEventListener("scroll", (e) => {
    const b = e.currentTarget;
    atBottom = b.scrollHeight - b.scrollTop - b.clientHeight < 80;
  });
  function stick() {
    const b = $("ai-messages");
    if (atBottom) b.scrollTop = b.scrollHeight;
  }
  new ResizeObserver(stick).observe($("ai-messages")); // e.g. keyboard opened

  function closeStream() {
    if (state.stream) state.stream.close();
    state.stream = null;
  }

  function setRunning(running) {
    state.running = running;
    $("ai-send-btn").textContent = running ? "■" : "➤";
    $("ai-send-btn").title = running ? _("Stop") : _("Send");
  }

  function follow(el) {
    closeStream();
    setRunning(true);
    const id = state.chatId, parts = {};
    const body = document.createElement("div"), status = document.createElement("p");
    body.className = "space-y-2";
    status.className = "text-gray-400 animate-pulse";
    status.textContent = _("Starting …");
    el.replaceChildren(body, status);
    atBottom = true;
    stick();
    if (document.hidden) return; // continues via visibilitychange
    const es = state.stream = new EventSource(`/api/ai/chats/${id}/stream`);
    es.onmessage = async (e) => {
      const data = JSON.parse(e.data);
      if (!data.done) {
        Object.assign(parts, data.parts);
        renderParts(body, Object.values(parts), true);
        status.textContent = {
          building: _("The AI workspace is being set up. This happens only once and takes a few minutes …"),
          starting: _("Starting …"),
          queued: _("Waiting for free capacity …"),
          unreachable: _("The language model is currently not reachable, retrying …"),
        }[data.status] || _("Working …");
        stick();
        return;
      }
      es.close();
      await loadChats().catch(() => {}); // also resumes after a server restart
      if (state.stream !== es) return;
      const again = state.chats.some((c) => c.id === id && c.running);
      setTimeout(() => { if (state.stream === es) showChat(id); }, again ? 1000 : 0);
    };
  }

  document.addEventListener("visibilitychange", () => {
    if (!state.open || !state.running) return;
    if (document.hidden) closeStream();
    else showChat(state.chatId);
  });

  window.aiChatsDeleted = () => { showChat(null); loadChats().catch(() => {}); }; // settings page

  window.aiOnSseEvent = (p) => {
    loadChats().catch(() => {});
    // Started/finished in another tab
    if (state.open && p.chat_id === state.chatId && !state.stream && !state.sending && !document.hidden) showChat(state.chatId);
  };

  // ─── Sending ──────────────────────────────────────────────────────

  // Page + selection sent with the message (js/mcp-context.js, course pages only)
  const context = () => (window.aicMcpContext ? window.aicMcpContext() : null);

  function updateContext() {
    const ctx = context(), chip = $("ai-context");
    const on = state.useContext, quote = on && ctx && ctx.selection;
    $("ai-quote").classList.toggle("hidden", !quote);
    $("ai-quote-text").textContent = $("ai-quote-text").title = quote ? `📖 „${quote}“` : "";
    if (ctx) aicMcpHighlightSelection(state.open && !!quote);
    chip.classList.toggle("hidden", !ctx);
    if (!ctx) return;
    chip.textContent = "📍 " + document.title.replace(/^AICampus\s*-\s*/, "");
    chip.className = "max-w-full mb-1.5 px-2 py-0.5 rounded-full border text-xs truncate transition " +
      (on ? "bg-purple-50 border-purple-200 text-purple-700" : "bg-white border-gray-200 text-gray-400 line-through");
  }
  $("ai-context").onclick = () => { state.useContext = !state.useContext; updateContext(); };
  $("ai-quote-clear").onclick = () => { aicMcpClearSelection(); updateContext(); $("ai-input").focus(); };
  window.addEventListener("aic-selection", () => { if (state.open) updateContext(); });
  panel.addEventListener("pointerenter", updateContext);
  panel.addEventListener("focusin", updateContext);

  const input = $("ai-input");
  function fitInput() {
    input.style.height = "";
    if (input.value && input.scrollHeight) input.style.height = Math.min(input.scrollHeight + 2, 200) + "px";
  }
  input.addEventListener("input", fitInput);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (!state.running) send();
    }
  });
  $("ai-composer").addEventListener("submit", (e) => {
    e.preventDefault();
    if (!state.running) send();
    else api(`/chats/${state.chatId}/stop`, "POST").catch((err) => showToast(err.message, "error"));
  });

  // Attachments: uploaded to the AI workspace immediately, sent as paths
  function renderFiles() {
    $("ai-files-row").replaceChildren(...state.files.map((f) => {
      const chip = document.createElement("span");
      chip.className = "inline-flex items-center gap-1 max-w-full px-2 py-0.5 rounded-full border border-gray-200 bg-gray-50 text-xs text-gray-700";
      chip.innerHTML = `${f.path ? AICAMPUS_ICONS.clip : "⏳"}<span class="truncate ${f.path ? "" : "animate-pulse"}">${escHtml(f.name)}</span>` +
        `<button type="button" class="text-gray-400 hover:text-red-600" title="${_("Remove")}">✕</button>`;
      chip.lastElementChild.onclick = () => { state.files = state.files.filter((x) => x !== f); renderFiles(); };
      return chip;
    }));
  }

  function attach(list) {
    for (const file of [...list].slice(0, Math.max(0, 20 - state.files.length))) {
      const f = { name: file.name, path: null };
      state.files.push(f);
      const body = new FormData();
      body.append("file", file);
      fetch("/api/ai/workspace/attachments", { method: "POST", credentials: "same-origin", body })
        .then(async (res) => {
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : _("Error ({status})", { status: res.status }));
          f.path = data.path;
        })
        .catch((e) => {
          state.files = state.files.filter((x) => x !== f);
          showToast(`${file.name}: ${e.message}`, "error");
        })
        .finally(renderFiles);
    }
    renderFiles();
  }
  const canAttach = !!$("ai-attach-btn"); // only with a workspace (staff/admins)
  if (canAttach) $("ai-attach-btn").onclick = () => $("ai-file-input").click();
  $("ai-file-input").onchange = (e) => { attach(e.target.files); e.target.value = ""; };
  input.addEventListener("paste", (e) => {
    if (canAttach && e.clipboardData.files.length) { e.preventDefault(); attach(e.clipboardData.files); }
  });
  const hasFiles = (e) => canAttach && e.dataTransfer && [...e.dataTransfer.types].includes("Files");
  panel.addEventListener("dragover", (e) => { if (hasFiles(e)) { e.preventDefault(); panel.classList.add("ai-drop"); } });
  panel.addEventListener("dragleave", (e) => { if (!panel.contains(e.relatedTarget)) panel.classList.remove("ai-drop"); });
  panel.addEventListener("drop", (e) => {
    panel.classList.remove("ai-drop");
    if (hasFiles(e)) { e.preventDefault(); attach(e.dataTransfer.files); }
  });

  async function send() {
    const content = input.value.trim(), files = state.files;
    if (!content && !files.length) return;
    if (files.some((f) => !f.path)) { showToast(_("Please wait until the files are uploaded."), "warning"); return; }
    const chatId = state.chatId, ctx = state.useContext ? context() : null;
    setRunning(true); // no double send
    state.sending = true;
    draft.set(chatId, "");
    state.files = [];
    renderFiles();
    try {
      const data = await api("/messages", "POST", {
        chat_id: chatId, content, files: files.map((f) => f.path), context: ctx,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone });
      // The quote belongs to this message (keep one selected in the meantime)
      if (ctx && ctx.selection && context().selection === ctx.selection) { aicMcpClearSelection(); updateContext(); }
      loadChats().catch(() => {});
      if (state.chatId !== chatId) return; // switched in the meantime
      const box = $("ai-messages");
      if (chatId == null) box.replaceChildren();
      state.chatId = shownId = data.chat.id;
      save();
      if (chatId == null) { // typed in the meantime → belongs to the created chat
        const typed = input.value;
        draft.set(null, "");
        draft.set(data.chat.id, typed);
        draft.open(data.chat.id);
      }
      const els = data.messages.map(messageEl);
      box.append(...els);
      follow(els[1]);
    } catch (e) {
      draft.set(chatId, content);
      state.files = files.concat(state.files);
      renderFiles();
      setRunning(false);
      showToast(e.message, "error");
    } finally {
      state.sending = false;
    }
  }

  // ─── Start ────────────────────────────────────────────────────────

  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(KEY)) || {}; } catch { /* broken */ }
  state.chatId = Number(saved.chatId) || null;
  state.pinned = !!saved.pinned;
  if (saved.size && saved.size.w && saved.size.h) state.size = saved.size;
  setRunning(false);
  if (state.chatId) panel.classList.add("mobile-viewing");
  const dmOpen = !$("dm-panel").classList.contains("hidden");
  if (saved.open && saved.pinned && !dmOpen && !isPhone()) setOpen(true);
  else loadChats().catch(() => {});
})();
