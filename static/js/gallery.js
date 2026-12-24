// ─────────────────────────────────────────────────────────────────────
// Content Gallery (media shared across courses), see
// docs/LLM-plans/content-gallery.md and api/gallery.py.
//
//   GalleryUI.mount(el, { courseId })     Gallery in an element (home page tab);
//                                         courseId = fixed target course for importing
//   GalleryUI.openModal({ courseId, onImported })   Gallery as a modal (media library)
//   GalleryUI.share({ courseId, mediaId, onDone })  Share dialog (media library/studio)
// ─────────────────────────────────────────────────────────────────────
(function () {
  const PAGE_SIZE = 30;
  const TYPE_LABEL = { applet: _("Applet"), image: _("Image"), video: _("Video") };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const toast = (msg, type) => (window.showToast ? window.showToast(msg, type) : alert(msg));

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      ...opts,
      headers: opts.body ? { "Content-Type": "application/json" } : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || _("Error (HTTP {status})", { status: res.status }));
    return data;
  }

  // Round arrow buttons (viewer) with the AICampus chevrons (base.html: AICAMPUS_ICONS)
  const NAV_BTN = "absolute top-1/2 -translate-y-1/2 z-10 sm:static sm:translate-y-0 sm:self-center sm:mx-2 "
    + "shrink-0 h-11 w-11 rounded-full bg-white/90 sm:bg-white border border-gray-200 shadow-md "
    + "flex items-center justify-center text-gray-600 hover:text-gray-900 hover:bg-gray-50 hover:shadow-lg "
    + "transition disabled:opacity-30 disabled:shadow-none disabled:cursor-default disabled:hover:bg-white";
  const chevron = (dir) => (window.AICAMPUS_ICONS?.["chevron" + dir] || (dir === "Left" ? "‹" : "›"))
    .replace("h-4 w-4", "h-6 w-6");

  // Subtle scrollbar (as in the editor panels, see workspace.css)
  if (!document.getElementById("gal-scroll-style")) {
    const st = document.createElement("style");
    st.id = "gal-scroll-style";
    st.textContent = `
      .gal-scroll { scrollbar-width: thin; scrollbar-color: #d1d5db transparent; }
      .gal-scroll::-webkit-scrollbar { width: 8px; }
      .gal-scroll::-webkit-scrollbar-track { background: transparent; margin-block: 14px; }
      .gal-scroll::-webkit-scrollbar-thumb { background: #d1d5db; border-radius: 4px; border: 2px solid transparent; background-clip: padding-box; }
      .gal-scroll::-webkit-scrollbar-thumb:hover { background-color: #9ca3af; }
      /* Action row: if it gets too narrow, ONLY "Import" wraps onto its own line (full width) */
      .gal-actions { container-type: inline-size; }
      @container (max-width: 250px) { .gal-import { flex-basis: 100%; } }
      @container (max-width: 330px) { .gal-actions:has([data-edit]) .gal-import { flex-basis: 100%; } }`;
    document.head.appendChild(st);
  }

  // ─── Modal helpers ──────────────────────────────────────────────
  const openModals = [];
  function modal(html, { wide = false, onClose } = {}) {
    const el = document.createElement("div");
    el.className = `fixed inset-0 bg-black/50 flex items-center justify-center z-50 ${wide ? "sm:p-4" : "p-4"}`;
    // Outside: rounded corners + overflow-hidden; inside: the scroll area (subtle scrollbar,
    // which stays within the rounding thanks to the track spacing)
    el.innerHTML = `<div class="bg-white shadow-2xl w-full ${wide ? "h-full sm:h-[90vh] max-w-6xl sm:rounded-2xl" : "max-w-lg max-h-[90vh] rounded-2xl"} overflow-hidden flex flex-col">
      <div class="gal-scroll flex-1 min-h-0 overflow-y-auto flex flex-col">${html}</div></div>`;
    const close = () => {
      el.remove();
      document.removeEventListener("keydown", onKey);
      openModals.splice(openModals.indexOf(el), 1);
      if (onClose) onClose();
    };
    // Esc closes only the topmost modal (viewer above gallery modal)
    const onKey = (e) => { if (e.key === "Escape" && openModals[openModals.length - 1] === el) close(); };
    openModals.push(el);
    el.addEventListener("click", (e) => { if (e.target === el) close(); });
    document.addEventListener("keydown", onKey);
    document.body.appendChild(el);
    return { el, box: el.firstElementChild.firstElementChild, close };
  }

  // Preview as in the media library: image/SVG → <img>, HTML applet → iframe,
  // video → <video>. live=false: card preview (not operable, lazy).
  function preview(m, live) {
    const isSvg = m.mime_type === "image/svg+xml";
    if (m.media_type === "video") {
      return `<video src="${esc(m.url)}" controls preload="metadata" class="w-full ${live ? "max-h-[65vh]" : "h-40"} bg-black object-contain"></video>`;
    }
    if (m.media_type === "applet" && !isSvg) {
      return live
        ? `<iframe src="${esc(m.url)}" sandbox="allow-scripts" title="${esc(m.title)}" class="aicampus-applet w-full border-0 bg-white"></iframe>`
        : `<iframe src="${esc(m.url)}" loading="lazy" sandbox="allow-scripts" title="${esc(m.title)}" class="w-full h-40 border-0 pointer-events-none bg-white"></iframe>`;
    }
    return `<img src="${esc(m.url)}" alt="${esc(m.title)}" loading="lazy" decoding="async"
                 class="w-full ${live ? "max-h-[65vh] object-contain" : "h-40 " + (isSvg ? "object-contain" : "object-cover")} bg-white">`;
  }

  function creditsText(item, max = 3) {
    const names = (item.credits || []).map((c) => c.name);
    if (!names.length) return "";
    const shown = names.slice(0, max).join(", ");
    return names.length > max ? `${shown} +${names.length - max}` : shown;
  }

  // ─── Import ─────────────────────────────────────────────────────
  let targetsCache = null;
  async function targets() {
    if (!targetsCache) targetsCache = (await api("/api/gallery/targets")).courses || [];
    return targetsCache;
  }

  async function postImport(item, courseId) {
    return api(`/api/gallery/items/${item.id}/import`, {
      method: "POST", body: JSON.stringify({ course_id: courseId }),
    });
  }

  function showImportResult(m, data, course) {
    const snippet = data.snippet;
    m.box.innerHTML = `
      <div class="p-6 space-y-4">
        <h2 class="text-xl font-bold text-gray-800">✅ ${_("Imported")}</h2>
        <p class="text-sm text-gray-600">${esc(data.message)} ${_("Course:")} <strong>${esc(course.name)}</strong></p>
        <div>
          <div class="text-xs text-gray-500 mb-1">${_("Embed in lecture notes, slides or tasks via Markdown snippet:")}</div>
          <div class="flex items-center gap-1 bg-gray-50 border border-gray-200 rounded-lg px-2 py-1.5">
            <code class="text-xs flex-1 overflow-hidden text-ellipsis whitespace-nowrap">${esc(snippet)}</code>
            <button type="button" data-copy class="text-xs text-blue-600 hover:underline shrink-0">${_("Copy")}</button>
          </div>
        </div>
        <div class="flex justify-end gap-3">
          ${course.role === "PROF" ? `<a href="/courses/${course.id}/media" class="px-4 py-2 text-sm text-blue-700 hover:underline">${_("To the media library")}</a>` : ""}
          <button type="button" data-close class="bg-blue-600 text-white px-4 py-2 rounded-lg text-sm hover:bg-blue-700 font-semibold">${_("Done")}</button>
        </div>
      </div>`;
    m.box.querySelector("[data-copy]").onclick = () => navigator.clipboard.writeText(snippet)
      .then(() => toast(_("Markdown snippet copied."), "success"))
      .catch(() => toast(_("Copy failed."), "error"));
    m.box.querySelector("[data-close]").onclick = m.close;
  }

  // Without a fixed target course: choose course (last chosen one preselected).
  async function chooseAndImport(item, onDone) {
    let courses;
    try { courses = await targets(); } catch (e) { toast(e.message, "error"); return; }
    if (!courses.length) {
      toast(_("You are not a lecturer or tutor in any course – importing is not possible."), "error");
      return;
    }
    const last = parseInt(localStorage.getItem("galleryLastCourse") || "0", 10);
    const m = modal(`
      <div class="p-6 space-y-4">
        <h2 class="text-xl font-bold text-gray-800">${_("Import into course")}</h2>
        <p class="text-sm text-gray-600">${_("„{title}“ will be imported as a copy into the course's media library.", { title: esc(item.title) })}</p>
        <select data-course class="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-blue-500 focus:outline-none">
          ${courses.map((c) => `<option value="${c.id}" ${c.id === last ? "selected" : ""}>${esc(c.name)}${c.short_info ? " (" + esc(c.short_info) + ")" : ""}</option>`).join("")}
        </select>
        <div class="flex justify-end gap-3">
          <button type="button" data-cancel class="px-4 py-2 text-sm text-gray-600 hover:text-gray-800">${_("Cancel")}</button>
          <button type="button" data-ok class="bg-blue-600 text-white px-4 py-2 rounded-lg text-sm hover:bg-blue-700 font-semibold disabled:opacity-50">${_("Import")}</button>
        </div>
      </div>`);
    m.box.querySelector("[data-cancel]").onclick = m.close;
    const ok = m.box.querySelector("[data-ok]");
    ok.onclick = async () => {
      const cid = parseInt(m.box.querySelector("[data-course]").value, 10);
      ok.disabled = true;
      try {
        const data = await postImport(item, cid);
        localStorage.setItem("galleryLastCourse", String(cid));
        showImportResult(m, data, courses.find((c) => c.id === cid));
        if (onDone) onDone(data);
      } catch (e) {
        toast(e.message, "error");
        ok.disabled = false;
      }
    };
  }

  // ─── Edit (owner/admin) ─────────────────────────────────────────
  function editItem(item, onSaved) {
    const m = modal(`
      <div class="p-6 space-y-4">
        <h2 class="text-xl font-bold text-gray-800">${_("Edit gallery entry")}</h2>
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">${_("Title")}</label>
          <input data-title type="text" maxlength="300" class="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-blue-500 focus:outline-none">
        </div>
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">${_("Description")}</label>
          <textarea data-desc rows="5" maxlength="2000" class="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-blue-500 focus:outline-none"></textarea>
        </div>
        <p class="text-xs text-gray-500">${_("You update the file itself via „Share in gallery“ on the original medium in your course.")}</p>
        <div class="flex justify-end gap-3">
          <button type="button" data-cancel class="px-4 py-2 text-sm text-gray-600 hover:text-gray-800">${_("Cancel")}</button>
          <button type="button" data-ok class="bg-blue-600 text-white px-4 py-2 rounded-lg text-sm hover:bg-blue-700 font-semibold">${_("Save")}</button>
        </div>
      </div>`);
    m.box.querySelector("[data-title]").value = item.title;
    m.box.querySelector("[data-desc]").value = item.description;
    m.box.querySelector("[data-cancel]").onclick = m.close;
    m.box.querySelector("[data-ok]").onclick = async () => {
      try {
        const data = await api(`/api/gallery/items/${item.id}`, {
          method: "PATCH",
          body: JSON.stringify({
            title: m.box.querySelector("[data-title]").value,
            description: m.box.querySelector("[data-desc]").value,
          }),
        });
        m.close();
        toast(_("Saved."), "success");
        onSaved(data.item);
      } catch (e) { toast(e.message, "error"); }
    };
  }

  // ─── Gallery (list + viewer) ────────────────────────────────────
  function mount(root, opts = {}) {
    const fixedCourse = opts.courseId || null;
    root.innerHTML = `
      <!-- Suche + Dropdowns: bricht die Zeile um, wandern beide Dropdowns gemeinsam
           in die zweite Zeile; dann nehmen Suche und Dropdown-Gruppe je die volle Breite
           (grow-[999]: in einer Zeile bekommt fast nur die Suche den freien Platz).
           Startseite: Aussehen + Verhalten wie die Kurs-Suche (scroll-toolbar.js); im Pop-up nicht sticky -->
      <div data-toolbar class="${opts.scrollRoot ? "" : "scroll-toolbar "}flex flex-wrap items-center gap-3 mb-4">
        <div class="relative grow-[999] basis-64 min-w-0">
          <svg class="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400 pointer-events-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>
          <input type="search" data-q autocomplete="off" placeholder="${_("Search (title, description, course, person)…")}"
                 class="w-full h-10 bg-white border border-gray-300 rounded-lg pl-9 pr-3 py-2 text-sm shadow-sm outline-none focus:outline-none focus:ring-0 focus:border-gray-400">
        </div>
        <div class="grow flex gap-3">
          <select data-type class="flex-1 h-10 bg-white border border-gray-300 rounded-lg px-2 text-sm shadow-sm outline-none focus:outline-none focus:ring-0 focus:border-gray-400">
            <option value="">${_("All types")}</option><option value="applet">${_("Applets")}</option>
            <option value="image">${_("Images")}</option><option value="video">${_("Videos")}</option>
          </select>
          <select data-sort class="flex-1 h-10 bg-white border border-gray-300 rounded-lg px-2 text-sm shadow-sm outline-none focus:outline-none focus:ring-0 focus:border-gray-400">
            <option value="popular">${_("Popular")}</option><option value="imports">${_("Most imported")}</option>
            <option value="newest">${_("Newest")}</option><option value="updated">${_("Recently updated")}</option>
          </select>
        </div>
      </div>
      <p class="text-xs text-gray-500 mb-4">${_("Media shared by lecturers under CC0. As a lecturer, you can share in your course's media library.")}</p>
      <div data-grid class="sm:grid sm:grid-cols-2 lg:grid-cols-3 sm:gap-4"></div>
      <div data-sentinel class="flex items-center justify-center py-3 min-h-8"><span data-status class="text-xs text-gray-400"></span></div>`;
    const $ = (s) => root.querySelector(s);
    if (!opts.scrollRoot) initScrollToolbar($("[data-toolbar]"));
    const grid = $("[data-grid]"), status = $("[data-status]");
    let items = [], hasMore = true, seq = 0, loading = false;

    async function load(reset) {
      if (reset) { items = []; hasMore = true; seq++; loading = false; grid.innerHTML = ""; status.textContent = _("Loading…"); }
      if (loading || !hasMore) return;
      loading = true;
      const my = seq;
      const p = new URLSearchParams({ offset: items.length, limit: PAGE_SIZE, sort: $("[data-sort]").value });
      if ($("[data-q]").value.trim()) p.set("q", $("[data-q]").value.trim());
      if ($("[data-type]").value) p.set("type", $("[data-type]").value);
      try {
        const data = await api(`/api/gallery/items?${p}`);
        if (my !== seq) return;
        const fresh = data.items.filter((i) => !items.some((x) => x.id === i.id));
        fresh.forEach((i) => grid.appendChild(card(i)));
        items.push(...fresh);
        hasMore = data.has_more;
        status.textContent = items.length
          ? (hasMore ? "" : _("{n} media", { n: data.total }))
          : ($("[data-q]").value.trim() || $("[data-type]").value
            ? _("No results.")
            : _("Nothing in the gallery yet. Share the first medium from your course's media library!"));
      } catch (e) {
        if (my === seq) status.textContent = e.message;
      } finally {
        if (my === seq) loading = false;
      }
    }

    function card(item) {
      const el = document.createElement("div");
      el.className = "bg-white border border-gray-200 shadow-sm overflow-hidden flex flex-col -mx-4 border-x-0 border-t-0 rounded-none sm:mx-0 sm:border-t sm:border-x sm:rounded-xl";
      el.dataset.itemId = item.id;
      el.innerHTML = cardHtml(item);
      return el;
    }

    function cardHtml(item) {
      const meta = [
        creditsText(item) && _("by {names}", { names: esc(creditsText(item)) }),
        item.source_course && _("from „{course}“", { course: esc(item.source_course.name) }),
        item.parent && _("Variant of „{title}“", { title: esc(item.parent.title) }),
      ].filter(Boolean).map((t) => `<div class="truncate">${t}</div>`).join("");
      return `
        <div data-open class="relative cursor-pointer" title="${_("Open (live interactive)")}">
          ${preview(item, false)}
          <span class="absolute top-2 left-2 text-[10px] font-semibold bg-white/90 border border-gray-200 rounded px-1.5 py-0.5 text-gray-600">${TYPE_LABEL[item.media_type] || ""}</span>
        </div>
        <div class="p-4 flex-1 flex flex-col gap-1.5">
          <h3 data-open class="font-semibold text-gray-800 text-sm break-words cursor-pointer hover:text-blue-700">${esc(item.title)}</h3>
          <p class="text-xs text-gray-500 line-clamp-3">${esc(item.description)}</p>
          <div class="text-xs text-gray-400 space-y-0.5 mt-auto pt-1">${meta}</div>
        </div>
        <div class="gal-actions flex flex-wrap items-center gap-2 px-4 pb-3">
          ${actionsHtml(item)}
        </div>`;
    }

    function actionsHtml(item) {
      return `
        <button type="button" data-like title="${item.liked ? _("Take back thumbs-up") : _("Thumbs up")}"
                class="whitespace-nowrap shrink-0 text-xs border rounded-lg px-2 py-1.5 transition ${item.liked ? "border-blue-300 bg-blue-50 text-blue-700" : "border-gray-300 text-gray-600 hover:bg-gray-50"}">👍 ${item.like_count}</button>
        <span class="inline-flex items-center gap-1 whitespace-nowrap shrink-0 text-xs text-gray-500" title="${_("Imported in this many courses")}">📥 ${item.import_count}</span>
        <span class="flex-1"></span>
        ${item.can_manage ? `
          <button type="button" data-edit title="${_("Edit title/description")}" class="text-xs border border-gray-300 rounded-lg px-2 py-1.5 text-gray-500 hover:bg-gray-50">✏️</button>
          <button type="button" data-withdraw title="${_("Remove from the gallery")}" class="text-xs border border-gray-300 rounded-lg px-2 py-1.5 text-gray-400 hover:text-red-600 hover:bg-red-50">${window.AICAMPUS_ICONS.trash}</button>` : ""}
        <button type="button" data-import class="whitespace-nowrap shrink-0 text-xs bg-blue-600 text-white rounded-lg px-3 py-1.5 hover:bg-blue-700 font-semibold gal-import">${_("Import")}</button>`;
    }

    // Update entry locally (card + open viewer if any)
    function replaceItem(updated) {
      const i = items.findIndex((x) => x.id === updated.id);
      if (i >= 0) items[i] = updated;
      const el = grid.querySelector(`[data-item-id="${updated.id}"]`);
      if (el) el.innerHTML = cardHtml(updated);
      if (viewer && viewer.item.id === updated.id) viewer.render(updated);
    }

    async function act(action, item) {
      if (action === "open") return openViewer(items.findIndex((x) => x.id === item.id));
      if (action === "like") {
        try { replaceItem((await api(`/api/gallery/items/${item.id}/like`, { method: "POST" })).item); }
        catch (e) { toast(e.message, "error"); }
        return;
      }
      if (action === "import") {
        const done = (data) => { replaceItem(data.item); if (opts.onImported) opts.onImported(data); };
        if (!fixedCourse) return chooseAndImport(item, done);
        try {
          const data = await postImport(item, fixedCourse);
          toast(data.message, data.created ? "success" : "info");
          done(data);
        } catch (e) { toast(e.message, "error"); }
        return;
      }
      if (action === "edit") return editItem(item, replaceItem);
      if (action === "withdraw") {
        if (!confirm(_("Remove „{title}“ from the gallery?\nCopies already imported into courses are kept.", { title: item.title }))) return;
        try {
          toast((await api(`/api/gallery/items/${item.id}`, { method: "DELETE" })).message, "success");
          items = items.filter((x) => x.id !== item.id);
          grid.querySelector(`[data-item-id="${item.id}"]`)?.remove();
          if (viewer && viewer.item.id === item.id) viewer.close();
        } catch (e) { toast(e.message, "error"); }
      }
    }

    function actionOf(target) {
      const b = target.closest("[data-open],[data-like],[data-import],[data-edit],[data-withdraw]");
      if (!b) return null;
      return ["open", "like", "import", "edit", "withdraw"].find((a) => b.hasAttribute("data-" + a));
    }

    grid.addEventListener("click", (e) => {
      const a = actionOf(e.target);
      const el = e.target.closest("[data-item-id]");
      if (!a || !el) return;
      act(a, items.find((x) => x.id === parseInt(el.dataset.itemId, 10)));
    });

    // ─── Viewer: large + live operable, ←/→ to page ───────────────
    let viewer = null;
    function openViewer(idx) {
      if (idx < 0) return;
      const m = modal(`<div data-v class="flex flex-col flex-1 min-h-0"></div>`, { wide: true, onClose: () => { viewer = null; document.removeEventListener("keydown", onKey); } });
      const v = m.box.querySelector("[data-v]");
      // render(it): only update texts/buttons — the live-operated applet stays in place
      viewer = { idx, item: items[idx], close: m.close, render: (it) => { items[viewer.idx] = it; update(); } };

      function update() {
        const item = items[viewer.idx];
        viewer.item = item;
        v.querySelector("[data-vtitle]").textContent = item.title;
        v.querySelector("[data-vdesc]").textContent = item.description;
        v.querySelector("[data-vactions]").innerHTML = actionsHtml(item);
      }

      function render() {
        const item = items[viewer.idx];
        viewer.item = item;
        const meta = [
          creditsText(item, 20) && `<div><span class="text-gray-400">${_("Authors:")}</span> ${esc(creditsText(item, 20))}</div>`,
          item.source_course && `<div><span class="text-gray-400">${_("From the course:")}</span> ${esc(item.source_course.name)}</div>`,
          item.parent && `<div><span class="text-gray-400">${_("Variant of:")}</span> ${esc(item.parent.title)}</div>`,
          `<div><span class="text-gray-400">${_("Version:")}</span> ${item.version}</div>`,
        ].filter(Boolean).join("");
        v.innerHTML = `
          <div class="flex items-center gap-2 px-5 py-3 border-b border-gray-200">
            <h2 data-vtitle class="font-bold text-gray-800 flex-1 truncate">${esc(item.title)}</h2>
            <span class="text-xs text-gray-400">${viewer.idx + 1} / ${items.length}${hasMore ? "+" : ""}</span>
            <button type="button" data-close class="text-gray-400 hover:text-gray-700 text-xl px-2" title="${_("Close (Esc)")}">✕</button>
          </div>
          <div class="relative flex-1 min-h-0 flex items-stretch">
            <button type="button" data-prev class="${NAV_BTN} left-2" title="${_("Previous (←)")}" aria-label="${_("Previous")}" ${viewer.idx === 0 ? "disabled" : ""}>${chevron("Left")}</button>
            <div class="gal-scroll flex-1 min-w-0 overflow-y-auto p-4 sm:px-0 flex flex-col lg:flex-row gap-5">
              <div class="flex-1 min-w-0 flex items-center justify-center">${preview(item, true)}</div>
              <div class="lg:w-72 shrink-0 lg:my-auto space-y-3 text-sm">
                <p data-vdesc class="text-gray-700 whitespace-pre-line">${esc(item.description)}</p>
                <div class="text-xs text-gray-600 space-y-1">${meta}</div>
                <div data-vactions class="gal-actions flex flex-wrap items-center gap-2 pt-2">${actionsHtml(item)}</div>
                <p class="text-[11px] text-gray-400">${_("License: CC0 – free to use and modify.")}</p>
              </div>
            </div>
            <button type="button" data-next class="${NAV_BTN} right-2" title="${_("Next (→)")}" aria-label="${_("Next")}" ${viewer.idx >= items.length - 1 && !hasMore ? "disabled" : ""}>${chevron("Right")}</button>
          </div>`;
      }

      async function go(delta) {
        let n = viewer.idx + delta;
        if (n >= items.length && hasMore) await load(false);
        if (n < 0 || n >= items.length) return;
        viewer.idx = n;
        render();
      }

      const onKey = (e) => {
        if (!viewer || e.target.closest?.("input,textarea,select")) return;
        if (e.key === "ArrowLeft") go(-1);
        if (e.key === "ArrowRight") go(1);
      };
      document.addEventListener("keydown", onKey);
      v.addEventListener("click", (e) => {
        if (e.target.closest("[data-close]")) return m.close();
        if (e.target.closest("[data-prev]")) return go(-1);
        if (e.target.closest("[data-next]")) return go(1);
        const a = actionOf(e.target);
        if (a && a !== "open") act(a, viewer.item);
      });
      render();
    }

    let t = null;
    $("[data-q]").addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => load(true), 300); });
    $("[data-type]").addEventListener("change", () => load(true));
    $("[data-sort]").addEventListener("change", () => load(true));
    new IntersectionObserver((en) => { if (en.some((x) => x.isIntersecting)) load(false); },
      { root: opts.scrollRoot || null, rootMargin: "600px 0px" }).observe($("[data-sentinel]"));
    load(true);
  }

  function openModal(opts = {}) {
    try { navigator.sendBeacon("/api/analytics/home-tab?tab=gallery"); } catch (e) { /* not critical */ }
    const m = modal(`
      <div class="flex items-center px-5 py-3 border-b border-gray-200 sticky top-0 bg-white z-10">
        <h2 class="font-bold text-gray-800 flex-1">🖼️ ${_("Browse gallery")}</h2>
        <button type="button" data-close class="text-gray-400 hover:text-gray-700 text-xl px-2" title="${_("Close (Esc)")}">✕</button>
      </div>
      <div data-body class="px-4 py-5 sm:p-5"></div>`, { wide: true });
    m.box.querySelector("[data-close]").onclick = m.close;
    mount(m.box.querySelector("[data-body]"), { ...opts, scrollRoot: m.box });
  }

  // ─── Share dialog ───────────────────────────────────────────────
  async function share({ courseId, mediaId, onDone }) {
    let st;
    try { st = await api(`/api/courses/${courseId}/media/${mediaId}/gallery`); }
    catch (e) { toast(e.message, "error"); return; }
    const item = st.item;
    const blocked = st.duplicate_of
      ? (st.duplicate_of.owner
        ? _("This medium is already in the gallery: „{title}“ (shared by {name}).", { title: esc(st.duplicate_of.title), name: esc(st.duplicate_of.owner.name) })
        : _("This medium is already in the gallery: „{title}“.", { title: esc(st.duplicate_of.title) }))
      : (item && !item.can_manage ? _("Already shared by {name}. Only this person (or an admin) can update the entry.", { name: esc(item.owner?.name || _("someone else")) }) : "");
    const isUpdate = item && item.can_manage;
    const m = modal(`
      <div class="p-6 space-y-4">
        <h2 class="text-xl font-bold text-gray-800">${isUpdate ? _("Update gallery entry (v{version})", { version: item.version }) : _("Share in gallery")}</h2>
        <div class="rounded-lg border border-gray-200 overflow-hidden">${preview(st.media, false)}</div>
        ${blocked ? `<div class="text-sm bg-yellow-50 border border-yellow-200 text-yellow-800 rounded-lg p-3">${blocked}</div>` : ""}
        ${isUpdate && st.unchanged ? `<p class="text-xs text-gray-500">${_("The file is unchanged – only title and description will be updated.")}</p>` : ""}
        ${isUpdate && !st.unchanged ? `<p class="text-xs text-gray-500">${_("The gallery receives the current state of this medium (new version). Copies already imported into other courses remain unchanged.")}</p>` : ""}
        ${st.parent && !item ? `<p class="text-xs text-gray-500">${_("Variant of „{title}“ – the authors of the original are credited as well.", { title: esc(st.parent.title) })}</p>` : ""}
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">${_("Title")}</label>
          <input data-title type="text" maxlength="300" class="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-blue-500 focus:outline-none">
        </div>
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">${_("Description")} <span class="font-normal text-gray-400">${_("– good description = good discoverability")}</span></label>
          <textarea data-desc rows="5" maxlength="2000" class="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:ring-2 focus:ring-blue-500 focus:outline-none"></textarea>
          <button type="button" data-gen class="mt-1 text-xs text-purple-700 border border-purple-200 bg-purple-50 hover:bg-purple-100 rounded-lg px-2 py-1 font-semibold disabled:opacity-50">🤖 ${_("Generate title & description")}</button>
        </div>
        <div class="text-xs text-gray-600"><span class="text-gray-400">${_("Credited:")}</span> ${esc((st.credits || []).map((c) => c.name).join(", "))}</div>
        <label class="flex items-start gap-2 text-xs text-gray-700">
          <input data-cc0 type="checkbox" class="mt-0.5">
          <span>${_("I make this medium available to all lecturers under {license}: it may be used, modified and shared without restriction.", { license: '<a href="https://creativecommons.org/publicdomain/zero/1.0/deed.de" target="_blank" rel="noopener" class="text-blue-600 hover:underline">CC0 1.0</a>' })}
          ${_("I confirm that no third-party rights are infringed (e.g. figures from textbooks).")}</span>
        </label>
        <div class="flex justify-end gap-3">
          <button type="button" data-cancel class="px-4 py-2 text-sm text-gray-600 hover:text-gray-800">${_("Cancel")}</button>
          <button type="button" data-ok class="bg-blue-600 text-white px-4 py-2 rounded-lg text-sm hover:bg-blue-700 font-semibold disabled:opacity-50 disabled:cursor-not-allowed" disabled>${isUpdate ? _("Update") : _("Share")}</button>
        </div>
      </div>`);
    const $ = (s) => m.box.querySelector(s);
    $("[data-title]").value = isUpdate ? item.title : st.media.title;
    $("[data-desc]").value = isUpdate ? item.description : st.media.description;
    $("[data-cancel]").onclick = m.close;
    $("[data-gen]").onclick = async (e) => {
      const b = e.currentTarget;
      b.disabled = true;
      b.textContent = _("Generating…");
      try {
        const d = await api(`/api/courses/${courseId}/media/${mediaId}/generate-metadata`, { method: "POST" });
        $("[data-title]").value = d.media.title;
        $("[data-desc]").value = d.media.llm_description || "";
      } catch (err) { toast(err.message, "error"); }
      b.disabled = false;
      b.textContent = "🤖 " + _("Generate title & description");
    };
    // Share only after CC0 consent (and only if nothing blocks it)
    const syncOk = () => { $("[data-ok]").disabled = !!blocked || !$("[data-cc0]").checked; };
    $("[data-cc0]").addEventListener("change", syncOk);
    $("[data-ok]").onclick = async () => {
      if (!$("[data-cc0]").checked) return;
      $("[data-ok]").disabled = true;
      try {
        const d = await api(`/api/courses/${courseId}/media/${mediaId}/gallery`, {
          method: "POST",
          body: JSON.stringify({ title: $("[data-title]").value, description: $("[data-desc]").value, accept_cc0: true }),
        });
        m.close();
        toast(d.message, "success");
        if (onDone) onDone(d.item);
      } catch (err) {
        toast(err.message, "error");
        syncOk();
      }
    };
  }

  window.GalleryUI = { mount, openModal, share };
})();
