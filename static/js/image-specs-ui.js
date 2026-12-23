/*
 * AICampus image spec UI — shared UI logic for image spec management
 * (admin console: global specs, course settings: course specs).
 *
 * - Spec = "recipe" (plain Dockerfile, name in its own DB column)
 * - The image is built by the task sync (on_task_saved) on the task's engines
 *
 * The module renders a complete section into a container element:
 *   1. Spec list as collapsible cards (design analogous to
 *      compute engine rows / course material import):
 *      - Summary: editable name (like engine rows), scope badge, chevron
 *      - Expanded: Dockerfile editor, then LLM box (prompt +
 *        "🤖 Generate draft" / "🤖 Apply change", design like
 *        the LLM boxes in script chapters), below it red
 *        "🗑 Remove spec…" (or "✕ Discard draft" for new,
 *        not yet saved specs) and on the right "💾 Save"
 *      - Read-only scopes (readonlyScopes): Dockerfile view only, no actions
 *   2. "＋ Add image spec" below the list → new (transient) card,
 *      which is persisted only with "💾 Save"
 *
 * Call (see templates/admin/dashboard.html, templates/course/settings.html):
 *   window.AICampusImageSpecs.init({
 *     mount:        HTMLElement,   // container the section is rendered into
 *     specsUrl:     string,        // e.g. "/api/admin/image-specs"
 *     title:        string,        // heading (optional)
 *     readonlyScopes: [string],    // specs in these scopes are read-only
 *     onSpecSaved:  (spec) => void // optional, after successful save
 *   });
 */
(function () {
  "use strict";

  function _toast(msg, type) {
    if (window.showToast) { showToast(msg, type || "info"); }
    else { alert(msg); }
  }

  function _esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function _fetchJson(url, opts) {
    const res = await fetch(url, Object.assign({ credentials: "same-origin" }, opts || {}));
    let data = null;
    try { data = await res.json(); } catch (e) { /* non-JSON */ }
    if (!res.ok) {
      throw new Error((data && data.detail) || ("HTTP " + res.status));
    }
    return data;
  }

  // Delete dialog: lists the tasks using the spec (links in a new tab; the list
  // refreshes when the user comes back). Resolves true = delete.
  async function _confirmDelete(usageUrl, name) {
    let usage = await _fetchJson(usageUrl);
    return new Promise(resolve => {
      const el = document.createElement("div");
      el.className = "fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4";
      el.innerHTML =
        '<div role="dialog" aria-modal="true" class="bg-white rounded-xl shadow-xl w-full max-w-lg max-h-[80vh] flex flex-col p-5">' +
        '<h3 class="text-base font-semibold text-gray-800 mb-2">' + _esc(_("Really delete image spec „{name}“?", { name: name })) + "</h3>" +
        '<div class="spec-usage overflow-y-auto text-sm text-gray-600"></div>' +
        '<div class="flex justify-end gap-2 mt-4">' +
        '<button type="button" class="spec-no px-3 py-1.5 text-sm rounded-lg border border-gray-300 text-gray-700 hover:bg-gray-100">' + _esc(_("Cancel")) + "</button>" +
        '<button type="button" class="spec-yes px-3 py-1.5 text-sm rounded-lg bg-red-600 text-white hover:bg-red-700"></button>' +
        "</div></div>";
      const render = () => {
        const n = usage.tasks.length;
        const hint = usage.global_fallback
          ? _("These tasks will then use the global image spec of the same name:")
          : _("These tasks use the image spec. Without a new selection they have no image after deletion, and students cannot start them:");
        el.querySelector(".spec-usage").innerHTML = !n
          ? _esc(_("No task uses this image spec."))
          : '<p class="mb-2">⚠️ ' + _esc(hint) + '</p><ul class="list-disc pl-5 space-y-1">' +
            usage.tasks.map(t => '<li><a class="text-blue-600 hover:underline" target="_blank" rel="noopener" href="/courses/' +
              t.course_id + "/tasks/" + t.id + '">' + _esc(t.title) + '</a> <span class="text-xs text-gray-400">' +
              _esc(t.course_name) + "</span></li>").join("") + "</ul>";
        if (!usage.global_fallback) {
          el.querySelector(".spec-usage").innerHTML += '<p class="mt-3 text-xs text-gray-500">' +
            _esc(_("The image is also removed from the compute engines. Workspaces still running with it are stopped (files are kept).")) + "</p>";
        }
        el.querySelector(".spec-yes").textContent = n ? _("Delete anyway") : _("Delete");
      };
      const refresh = async () => {
        try { usage = await _fetchJson(usageUrl); render(); } catch (e) { /* keep the old list */ }
      };
      const onKey = e => { if (e.key === "Escape") { close(false); } };
      const close = ok => {
        window.removeEventListener("focus", refresh);
        document.removeEventListener("keydown", onKey);
        el.remove();
        resolve(ok);
      };
      window.addEventListener("focus", refresh);
      document.addEventListener("keydown", onKey);
      el.onclick = e => { if (e.target === el) { close(false); } };
      el.querySelector(".spec-no").onclick = () => close(false);
      el.querySelector(".spec-yes").onclick = () => close(true);
      render();
      document.body.appendChild(el);
      el.querySelector(".spec-no").focus();
    });
  }

  function init(opts) {
    const mount = opts.mount;
    const specsUrl = opts.specsUrl;
    const readonlyScopes = opts.readonlyScopes || [];
    if (!mount || !specsUrl) { return; }

    let specs = [];

    // ── Render section ───────────────────────────────────────────
    mount.innerHTML =
      "<style>" +
      "/* Chevron der Spec-Zeilen: animiert (analog Compute-Engines) */" +
      ".tspec-card .tspec-chevron { transition: transform 0.2s ease; }" +
      ".tspec-card[open] .tspec-chevron { transform: rotate(180deg); }" +
      "</style>" +
      '<h3 class="text-sm font-semibold text-gray-700 mb-2">' + _esc(opts.title || _("Image specs")) + "</h3>" +
      '<p class="text-xs text-gray-400 mb-3">' + _("Spec = image „recipe“ (plain Dockerfile on a public base image). The image is built automatically on the engines of a workspace task when the task is saved (once per engine, shared by all tasks). New specs and changes are applied per row via „💾 Save“.") + '</p>' +
      '<div class="tspec-list"></div>' +
      '<button type="button" class="tspec-add-btn mt-1 text-xs px-2.5 py-1 rounded-lg border border-gray-300 text-gray-700 hover:bg-gray-100 transition">＋ ' + _("Add image spec") + '</button>';

    const listEl = mount.querySelector(".tspec-list");
    mount.querySelector(".tspec-add-btn").onclick = addSpecCard;

    function _readonly(s) {
      return readonlyScopes.indexOf(s.scope) >= 0;
    }

    // ── Spec cards ───────────────────────────────────────────────
    // Take over open state (persisted cards, by ID) and drafts (transient
    // cards incl. field values) from the live DOM before the DOM swap
    // — as with the compute engines: toggle events fire unreliably on the
    // innerHTML swap, reading the DOM is unambiguous.
    function _captureCardStates() {
      const openById = {};
      const transient = [];
      listEl.querySelectorAll("details.tspec-card").forEach(d => {
        if (d.dataset.transient) {
          transient.push({
            open: d.open,
            dirty: !!d._dirty,
            name: (d.querySelector(".tspec-name") || { value: "" }).value,
            desc: (d.querySelector(".tspec-desc") || { value: "" }).value,
            yaml: (d.querySelector(".tspec-yaml") || { value: "" }).value,
          });
        } else if (d.dataset.specId) {
          openById[d.dataset.specId] = d.open;
        }
      });
      return { openById, transient };
    }

    async function loadSpecs() {
      const states = _captureCardStates();
      try {
        const data = await _fetchJson(specsUrl);
        specs = data.specs || [];
      } catch (err) {
        listEl.innerHTML = '<div class="p-3 text-red-500 text-xs">' + _("Specs could not be loaded: {msg}", { msg: _esc(err.message) }) + "</div>";
        return;
      }
      listEl.innerHTML = "";
      if (!specs.length && !states.transient.length) {
        listEl.innerHTML = '<div class="tspec-empty text-xs text-gray-400 py-1">' + _("No image specs yet.") + '</div>';
      }
      specs.forEach(s => {
        const d = _specCard(s);
        d.open = !!states.openById[s.id];
        listEl.appendChild(d);
      });
      states.transient.forEach(t => {
        const d = _specCard(null, t);
        d.open = !!t.open;
        listEl.appendChild(d);
      });
    }

    // One spec card (details). s = persisted spec (null → new
    // draft), t = optionally preserved transient state (field values).
    function _specCard(s, t) {
      const ro = s ? _readonly(s) : false;
      const isNew = !s;
      const d = document.createElement("details");
      d.className = "tspec-card border border-gray-200 rounded-lg bg-white mb-3";
      if (isNew) { d.dataset.transient = "1"; }
      else { d.dataset.specId = s.id; }

      const descPlaceholder = isNew
        ? _("Description: e.g. Python environment for deep learning (PyTorch, torchvision)")
        : _("Change request: e.g. „Also add the package nvidia-warp“");
      const llmTitle = "🤖 " + (isNew ? _("Generate LLM draft") : _("Adjust with LLM"));
      const llmBtnLabel = isNew ? _("Generate draft") : _("Apply change");

      d.innerHTML =
        '<summary class="flex items-center gap-2 sm:gap-3 px-3 sm:px-4 py-2.5 sm:py-3 cursor-pointer select-none list-none [&::-webkit-details-marker]:hidden">' +
        (ro
          ? '<span class="tspec-sum-name font-mono text-sm font-semibold text-gray-800 truncate min-w-0">' + _esc(s.name) + "</span>"
          : '<input type="text" class="tspec-name w-full min-w-0 sm:w-52 border border-gray-300 rounded px-2 py-1 text-sm font-mono" placeholder="' + _("Name (slug, e.g. dl-torch)") + '" spellcheck="false" title="' + _("Name (slug) — apply changes via „💾 Save“") + '">'
        ) +
        (s ? (s.scope === "ai"
          ? '<span class="text-[10px] px-1 rounded bg-purple-50 text-purple-600 whitespace-nowrap">' + _("AI workspace") + " (" + _("read-only") + ")</span>"
          : ro
          ? '<span class="text-[10px] px-1 rounded bg-blue-50 text-blue-600 whitespace-nowrap" title="' + _("Global specs are managed in the admin console") + '">' + _("global (read-only)") + '</span>'
          : '<span class="text-[10px] px-1 rounded bg-indigo-50 text-indigo-600 whitespace-nowrap">' + _("course") + '</span>')
          : '<span class="text-[10px] px-1 rounded bg-gray-100 text-gray-500 whitespace-nowrap">' + _("new draft") + '</span>') +
        '<span class="ml-auto flex items-center gap-2 flex-shrink-0">' +
        '<svg class="tspec-chevron h-5 w-5 text-gray-400 flex-shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>' +
        "</span>" +
        "</summary>" +
        '<div class="px-4 pb-4 pt-3 border-t border-gray-100">' +
        '<label class="block text-[10px] uppercase tracking-wide text-gray-400 font-semibold mb-1">Dockerfile' + (ro ? ", " + _("read-only") : "") + '</label>' +
        '<textarea class="tspec-yaml w-full border ' + (ro ? "border-gray-200 bg-gray-50" : "border-gray-300") + ' rounded px-2 py-1.5 text-xs font-mono" rows="10" ' + (ro ? "readonly " : "") + 'spellcheck="false"></textarea>' +
        (ro ? "":
          '<div class="mt-3 bg-purple-50 border border-purple-300 rounded-lg p-3">' +
          '<div class="text-xs font-semibold text-gray-700 mb-2">' + llmTitle + "</div>" +
          '<textarea class="tspec-desc w-full border border-purple-300 rounded px-2 py-1.5 text-xs bg-white mb-2" rows="2" placeholder="' + descPlaceholder + '" spellcheck="false"></textarea>' +
          '<div class="flex justify-end">' +
          '<button type="button" class="tspec-llm bg-purple-600 text-white px-3 py-1.5 rounded-lg text-xs hover:bg-purple-700 transition font-medium">' + llmBtnLabel + "</button>" +
          "</div>" +
          "</div>" +
          '<div class="tspec-card-error hidden mt-2 px-3 py-2 rounded-lg text-xs bg-red-50 border border-red-200 text-red-700"></div>' +
          '<div class="mt-3 flex flex-wrap gap-2 items-center justify-between">' +
          '<button type="button" class="tspec-card-del text-xs px-2.5 py-1 rounded-lg border ' +
          (isNew
            ? 'border-gray-300 text-gray-600 hover:bg-gray-100" title="' + _("Discard draft (not saved yet)") + '">✕ ' + _("Discard draft")
            : 'border-red-200 text-red-600 hover:bg-red-50" title="' + _("Delete spec — already installed images remain on the engines") + '">🗑 ' + _("Remove spec…")) +
          "</button>" +
          '<button type="button" class="tspec-save text-xs px-3 py-1 rounded-lg bg-green-600 text-white hover:bg-green-700 transition">💾 ' + _("Save") + '</button>' +
          "</div>"
        ) +
        "</div>";

      const nameIn = d.querySelector(".tspec-name");
      const descIn = d.querySelector(".tspec-desc");
      const yamlTa = d.querySelector(".tspec-yaml");
      const errBox = d.querySelector(".tspec-card-error");
      const cardError = (msg) => {
        if (!errBox) { return; }
        errBox.textContent = msg;
        errBox.classList.toggle("hidden", !msg);
      };

      // Initial values (persisted spec or preserved draft state)
      if (nameIn) { nameIn.value = t ? t.name : (s ? s.name : ""); }
      if (descIn) { descIn.value = t ? t.desc : ""; }
      if (yamlTa) { yamlTa.value = t ? t.yaml : (s ? s.dockerfile : ""); }
      let dirty = !!(t && t.dirty);
      d._dirty = dirty;

      // Interactive elements in the summary must not toggle the details
      d.querySelector("summary").addEventListener("click", (e) => {
        if (e.target.closest("input,button,select,textarea,label,a")) { e.preventDefault(); }
      });

      // Unsaved changes: closing only after confirm
      [nameIn, descIn, yamlTa].forEach(el => {
        if (el) {
          el.addEventListener("input", () => { dirty = true; d._dirty = true; });
        }
      });
      d.addEventListener("toggle", () => {
        if (!d.open && dirty && !confirm(_("Discard unsaved changes to this image spec?"))) {
          d.open = true;
        }
      });

      const llmBtn = d.querySelector(".tspec-llm");
      if (llmBtn) {
        llmBtn.onclick = async function () {
          const description = descIn.value.trim();
          const name = nameIn.value.trim();
          if (!description) {
            cardError(isNew
              ? _("Please enter a description first (basis for the LLM draft).")
              : _("Please enter a change request first."));
            return;
          }
          if (!name) {
            cardError(_("Please enter a name first (Dockerfiles contain no name)."));
            return;
          }
          llmBtn.disabled = true;
          const oldLabel = llmBtn.textContent;
          llmBtn.textContent = "⏳ " + _("Generating …");
          cardError("");
          try {
            const data = await _fetchJson(specsUrl + "/generate", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                description: description,
                name: name,
                current_dockerfile: s ? s.dockerfile : null,
              }),
            });
            if (nameIn && !nameIn.value.trim()) {
              nameIn.value = data.name || "";
            }
            yamlTa.value = data.dockerfile || "";
            dirty = true;
            d._dirty = true;
            cardError(s
              ? _("Dockerfile adjusted by LLM (draft) — please check, then save.")
              : _("LLM draft created — please check, then save."));
          } catch (err) {
            cardError(_("LLM generation failed: {msg}", { msg: err.message }));
          } finally {
            llmBtn.disabled = false;
            llmBtn.textContent = oldLabel;
          }
        };
      }

      const saveBtn = d.querySelector(".tspec-save");
      if (saveBtn) {
        saveBtn.onclick = async function () {
          const name = nameIn.value.trim();
          const dockerfile = yamlTa.value.trim();
          if (!name) { cardError(_("Name missing.")); return; }
          if (!dockerfile) { cardError(_("Dockerfile missing.")); return; }
          saveBtn.disabled = true;
          cardError("");
          try {
            const body = JSON.stringify({ name: name, dockerfile: dockerfile });
            const data = await _fetchJson(
              s ? specsUrl + "/" + s.id : specsUrl,
              { method: s ? "PUT" : "POST",
                headers: { "Content-Type": "application/json" }, body: body });
            _toast(_("Spec „{name}“ saved.", { name: data.name || name }), "success");
            d.remove();  // card comes back via API reload
            loadSpecs();
            if (typeof opts.onSpecSaved === "function") { opts.onSpecSaved(data); }
          } catch (err) {
            cardError(_("Saving failed: {msg}", { msg: err.message }));
          } finally {
            saveBtn.disabled = false;
          }
        };
      }

      const delBtn = d.querySelector(".tspec-card-del");
      if (delBtn) {
        delBtn.onclick = async () => {
          if (isNew) { d.remove(); return; }
          try {
            if (!await _confirmDelete(specsUrl + "/" + s.id + "/usage", s.name)) { return; }
            await _fetchJson(specsUrl + "/" + s.id, { method: "DELETE" });
            _toast(_("Spec „{name}“ deleted.", { name: s.name }), "success");
            loadSpecs();
          } catch (err) {
            _toast(_("Delete failed: {msg}", { msg: err.message }), "error");
          }
        };
      }
      return d;
    }

    function addSpecCard() {
      const hint = listEl.querySelector(".tspec-empty");
      if (hint) { hint.remove(); }
      const d = _specCard(null);
      d.open = true;
      listEl.appendChild(d);
      const nameIn = d.querySelector(".tspec-name");
      if (nameIn) { nameIn.focus(); nameIn.select(); }
      d.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    // ── Start ────────────────────────────────────────────────────
    loadSpecs();
  }

  window.AICampusImageSpecs = { init: init };
})();
