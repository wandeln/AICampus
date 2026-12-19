/**
 * autosave-versions.js — reusable autosave + version-history logic.
 *
 * For all editable element types (currently script chapters, slide decks
 * + applets, later e.g. tasks). Hooks into the generic versions API:
 *   GET/POST /api/versions/{entity_type}/{entity_id}
 *   PUT/PATCH/DELETE/POST(restore) /api/versions/{version_id}
 *
 * The API endpoints save the element (adapter) and the version
 * at the same time → one request per autosave.
 *
 * Usage (page):
 *   const av = AV.create({
 *     entityType: 'script_section',
 *     entityId: 42,                // null = new element (created via createEntity)
 *     createEntity: async (p) => { ...POST...; return {id}; },  // only for new
 *     getPayload:  () => ({title, content, summary}),
 *     applyPayload:(p) => { ...fill editor... },
 *     shouldSave:  (p) => !!p.title.trim(),   // optional, default: true
 *     onSaved:     (info) => {},              // optional
 *     onRestored:  (v) => {},                 // optional
 *     hostEl: toolbarElement,
 *   });
 *   // On editor change:    av.onChange();
 *   // Tree/file change:    av.touch();   // same payload, only files
 *   // "Done":              const id = await av.finish();
 *   // Cleanup:             av.destroy();
 *
 * History semantics: one version per editing session (created on the first
 * autosave and updated by subsequent autosaves). Restore
 * stores the old state as a new (current) version. Renaming the
 * current version closes it — the next change starts a
 * new version.
 */
(function () {
  const AV = {};
  window.AV = AV;

  // ─── API ──────────────────────────────────────────────────────
  const api = {
    async _json(url, method, body) {
      const res = await fetch(url, {
        method: method || 'GET',
        credentials: 'same-origin',
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || _('Error ({status})', { status: res.status }));
      return data;
    },
    list: (type, id) => api._json(`/api/versions/${type}/${id}`).then(d => d.versions || []),
    create: (type, id, snapshot) =>
      api._json(`/api/versions/${type}/${id}`, 'POST', { snapshot }).then(d => d.version),
    update: (versionId, snapshot) =>
      api._json(`/api/versions/${versionId}`, 'PUT', { snapshot }).then(d => d.version),
    rename: (versionId, name) =>
      api._json(`/api/versions/${versionId}/name`, 'PATCH', { name }).then(d => d.version),
    remove: (versionId) => api._json(`/api/versions/${versionId}`, 'DELETE'),
    restore: (versionId) => api._json(`/api/versions/${versionId}/restore`, 'POST').then(d => d.version),
  };
  AV.api = api;

  // ─── Utilities ────────────────────────────────────────────────
  AV.fmtTime = function (iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleString(uiLang, { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  };

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function samePayload(a, b) {
    if (!a || !b) return false;
    // Payloads always come from the same getPayload function → same
    // key order, so a JSON comparison is element-type-agnostic
    // and safe (e.g. also for applets: {title, html, llm_description}).
    return JSON.stringify(a) === JSON.stringify(b);
  }

  const STATUS = {
    clean: '',
    pending: '…',
    saving: _('Saving…'),
    saved: _('Saved') + ' ✓',
    error: '⚠ ' + _('Auto-save error'),
  };

  // ─── Controller ───────────────────────────────────────────────
  function createController(cfg) {
    const type = cfg.entityType;
    let id = cfg.entityId != null ? cfg.entityId : null;
    const getPayload = cfg.getPayload;
    const applyPayload = cfg.applyPayload;
    const shouldSave = cfg.shouldSave || (() => true);
    const createEntity = cfg.createEntity || null;
    const onSaved = cfg.onSaved || (() => {});
    const onRestored = cfg.onRestored || null;
    const hostEl = cfg.hostEl;
    const debounceMs = cfg.debounceMs || 1200;

    let versionId = null;
    let lastPayload = null;
    let dirty = false;
    let saving = false;
    let timer = null;
    let force = false;  // next save: skip the samePayload check
    let versions = [];
    let renaming = false;  // rename input active (panel must not close)

    // ── UI: button + status + panel ──
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'bg-gray-200 hover:bg-gray-300 text-gray-700 px-3 py-1.5 rounded-lg text-sm font-medium transition';
    btn.innerHTML = '🕓 ' + _('Versions');
    btn.title = _('Version history (restore, rename, delete)');

    const statusEl = document.createElement('span');
    statusEl.className = 'av-status text-xs text-gray-400 select-none whitespace-nowrap';
    statusEl.textContent = '';

    const panel = document.createElement('div');
    panel.className = 'av-panel hidden fixed z-50 bg-white border border-gray-200 rounded-xl shadow-xl overflow-hidden';
    panel.style.width = '340px';
    panel.style.maxHeight = '420px';
    panel.style.display = 'none';

    if (hostEl) {
      hostEl.appendChild(btn);
      hostEl.appendChild(statusEl);
    }
    document.body.appendChild(panel);

    function setStatus(key) {
      statusEl.textContent = STATUS[key] || '';
      statusEl.style.color = key === 'error' ? '#b91c1c' : '#9ca3af';
    }

    // ── Autosave ──
    function onChange() {
      // Even during a running save: the change is recorded and
      // saved again after the running save (otherwise typing
      // pauses during slow requests get lost).
      dirty = true;
      setStatus('pending');
      if (timer) clearTimeout(timer);
      timer = setTimeout(doAutosave, debounceMs);
    }

    // File/tree change (e.g. workspace file tree): the element payload
    // (regular fields) often stays unchanged, but saving
    // is REQUIRED — the server captures the current file state in the
    // version. Discrete operations → shorter debounce than onChange.
    function touch() {
      dirty = true;
      force = true;
      setStatus('pending');
      if (timer) clearTimeout(timer);
      timer = setTimeout(doAutosave, 600);
    }

    async function doAutosave() {
      if (timer) { clearTimeout(timer); timer = null; }
      if (saving) {
        // Previous save still running → retry shortly
        timer = setTimeout(doAutosave, 500);
        return;
      }
      const payload = getPayload();
      const forced = force;
      force = false;
      if (!shouldSave(payload) || (samePayload(payload, lastPayload) && !forced)) {
        dirty = false;
        setStatus('clean');
        return;
      }
      saving = true;
      setStatus('saving');
      try {
        let created = false;
        if (id == null) {
          if (!createEntity) throw new Error(_('No createEntity defined (new element).'));
          const saved = await createEntity(payload);
          id = saved && saved.id != null ? saved.id : saved;
          // The initial version "Created" is created server-side on
          // element creation → adopt it instead of creating a second one here.
          if (saved && saved.version_id != null) versionId = saved.version_id;
          created = true;
        }
        if (versionId == null) {
          const v = await api.create(type, id, payload);
          versionId = v.id;
        } else {
          await api.update(versionId, payload);
        }
        lastPayload = payload;
        dirty = false;
        setStatus('saved');
        try { onSaved({ created, id, versionId }); } catch (e) { /* ignore */ }
      } catch (e) {
        dirty = true; // try again on the next change/"Done"
        setStatus('error');
        showToast(_('Auto-save failed: {message}', { message: e.message || '' }), 'error');
      } finally {
        saving = false;
      }
    }

    // "Done": flush pending autosave.
    // Returns { id, ok, versionId } – ok=false if the last save failed.
    async function finish() {
      if (timer) { clearTimeout(timer); timer = null; }
      if (dirty) await doAutosave();
      return { id, ok: !dirty && id != null, versionId };
    }

    function setBaseline(payload) {
      lastPayload = payload;
      dirty = false;
      if (timer) { clearTimeout(timer); timer = null; }
      setStatus('clean');
    }

    // ── Versions dropdown ──
    async function refreshVersions() {
      if (id == null) {
        versions = [];
        renderPanel();
        return;
      }
      try {
        versions = await api.list(type, id);
      } catch (e) {
        versions = [];
      }
      renderPanel();
    }

    function displayName(v) {
      return v.name || AV.fmtTime(v.updated_at);
    }

    function renderPanel() {
      // Trash can: bulk-delete all versions without their own name
      // (the current version, index 0, is always kept).
      const unlabeledCount = versions.reduce((n, v, i) => n + (i > 0 && !v.name ? 1 : 0), 0);
      let html = '<div class="px-3 py-2 border-b border-gray-100 bg-gray-50 flex items-center justify-between gap-2">' +
        '<span class="text-xs font-semibold text-gray-500 uppercase tracking-wide">' + _('Version history') + '</span>' +
        (unlabeledCount > 0
          ? '<button type="button" data-act="bulk-delete-unlabeled" class="text-gray-400 hover:text-red-600 text-sm px-1.5 py-0.5 rounded hover:bg-red-50 transition" title="' + _('Delete all versions without a custom name (the current version is kept)') + '">' + ((window.AICAMPUS_ICONS || {}).trash || '🗑') + '</button>'
          : '') +
        '</div>';
      html += '<div class="av-list overflow-y-auto" style="max-height:360px">';
      if (!versions.length) {
        html += '<div class="px-3 py-4 text-sm text-gray-400">' +
          (id == null ? _('Not saved yet – versions appear after the first auto-save.')
                      : _('No versions yet.')) +
          '</div>';
      }
      versions.forEach((v, i) => {
        const current = i === 0;
        html += '<div class="av-row group flex items-center gap-2 px-3 py-2 border-b border-gray-50 hover:bg-blue-50 transition" data-vid="' + v.id + '">' +
          '<div class="flex-1 min-w-0 cursor-pointer" data-act="restore" title="' + _('Restore this version') + '">' +
            '<div class="text-sm text-gray-800 truncate">' + esc(displayName(v)) +
              (current ? ' <span class="ml-1 text-[10px] font-semibold text-blue-600 bg-blue-100 rounded px-1 py-0.5 align-middle">' + _('current') + '</span>' : '') +
            '</div>' +
            '<div class="text-[11px] text-gray-400">' + (v.name ? AV.fmtTime(v.updated_at) : _('As of {time}', { time: AV.fmtTime(v.updated_at) })) + (v.author ? ' · ' + esc(v.author) : '') + '</div>' +
          '</div>' +
          '<button type="button" class="av-rename opacity-0 group-hover:opacity-100 text-gray-400 hover:text-blue-600 text-sm px-1.5 py-1 rounded hover:bg-blue-50" data-act="rename" title="' + _('Rename') + '">✏️</button>' +
          '<button type="button" class="av-delete opacity-0 group-hover:opacity-100 text-gray-400 hover:text-red-600 text-sm px-1.5 py-1 rounded hover:bg-red-50" data-act="delete" title="' + _('Delete version') + '">✖</button>' +
        '</div>';
      });
      html += '</div>';
      panel.innerHTML = html;
    }

    function positionPanel() {
      const rect = btn.getBoundingClientRect();
      const w = 340;
      let left = rect.right - w;
      if (left < 8) left = 8;
      let top = rect.bottom + 6;
      panel.style.left = left + 'px';
      panel.style.top = top + 'px';
      // At the bottom of the viewport → open upwards
      requestAnimationFrame(() => {
        const ph = panel.offsetHeight;
        if (top + ph > window.innerHeight - 8) {
          panel.style.top = Math.max(8, rect.top - ph - 6) + 'px';
        }
      });
    }

    function openPanel() {
      refreshVersions();
      panel.style.display = 'block';
      panel.classList.remove('hidden');
      positionPanel();
    }
    function closePanel() {
      panel.style.display = 'none';
      panel.classList.add('hidden');
    }
    function togglePanel() {
      if (panel.style.display === 'block') closePanel();
      else openPanel();
    }

    async function restoreVersion(vid) {
      const v = versions.find((x) => x.id === vid);
      const label = v ? displayName(v) : _('this version');
      if (!confirm(_('Restore version "{label}"?\nThe current content will be replaced by the version state.', { label }))) return;
      try {
        const nv = await api.restore(vid);
        versionId = nv.id;
        applyPayload(nv.snapshot || {});
        setBaseline(nv.snapshot || {});
        setStatus('saved');
        await refreshVersions();
        closePanel();
        try { if (onRestored) onRestored(nv); } catch (e) { /* ignore */ }
        showToast(_('Version restored.'), 'success');
      } catch (e) {
        showToast(_('Restore failed: {message}', { message: e.message || '' }), 'error');
      }
    }

    async function deleteVersion(vid) {
      if (!confirm(_('Really delete this version?'))) return;
      try {
        await api.remove(vid);
        if (versionId === vid) versionId = null; // current version deleted → next save creates a new one
        await refreshVersions();
      } catch (e) {
        showToast(_('Delete failed: {message}', { message: e.message || '' }), 'error');
      }
    }

    // Bulk-delete: all versions without their own name (the current
    // version, index 0, is always kept).
    async function bulkDeleteUnlabeled() {
      const targets = [];
      versions.forEach((v, i) => { if (i > 0 && !v.name) targets.push(v); });
      if (!targets.length) return;
      const n = targets.length;
      if (!confirm(n === 1 ? _('Delete 1 version without a custom name?\nThe current version is kept.')
                           : _('Delete {n} versions without a custom name?\nThe current version is kept.', { n }))) return;
      try {
        for (const v of targets) {
          await api.remove(v.id);
          if (versionId === v.id) versionId = null;
        }
        await refreshVersions();
        showToast(n === 1 ? _('1 version deleted.') : _('{n} versions deleted.', { n }), 'success');
      } catch (e) {
        showToast(_('Delete failed: {message}', { message: e.message || '' }), 'error');
        refreshVersions();
      }
    }

    function startRename(vid, rowEl) {
      const v = versions.find((x) => x.id === vid);
      if (!v) return;
      const nameWrap = rowEl.querySelector('[data-act="restore"] > div:first-child');
      if (!nameWrap) return;
      const input = document.createElement('input');
      input.type = 'text';
      input.value = v.name || '';
      input.placeholder = AV.fmtTime(v.updated_at) + ' (' + _('default') + ')';
      input.maxLength = 200;
      input.className = 'w-full text-sm border border-blue-300 rounded px-2 py-1 focus:outline-none focus:ring-2 focus:ring-blue-400';
      nameWrap.innerHTML = '';
      nameWrap.appendChild(input);
      renaming = true;  // panel must not close meanwhile (e.g.
      // mobile: virtual keyboard triggers resize/scroll)
      input.focus();
      input.select();
      let done = false;
      const commit = async (save) => {
        if (done) return;
        done = true;
        renaming = false;
        const newName = save ? input.value.trim() : v.name;
        if (save && newName !== v.name) {
          try {
            await api.rename(vid, newName);
            // A named version is "closed": the next save
            // creates a new version instead of updating the named one.
            if (vid === versionId) versionId = null;
            await refreshVersions();
          } catch (e) {
            showToast(_('Rename failed: {message}', { message: e.message || '' }), 'error');
            renderPanel();
          }
        } else {
          renderPanel();
        }
      };
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); commit(true); }
        else if (e.key === 'Escape') { e.preventDefault(); commit(false); }
      });
      input.addEventListener('blur', () => commit(true));
    }

    // Event delegation in the panel
    panel.addEventListener('click', (e) => {
      if (e.target.closest('[data-act="bulk-delete-unlabeled"]')) {
        bulkDeleteUnlabeled();
        return;
      }
      const row = e.target.closest('.av-row');
      if (!row) return;
      const vid = parseInt(row.getAttribute('data-vid'), 10);
      const actEl = e.target.closest('[data-act]');
      const act = actEl ? actEl.getAttribute('data-act') : null;
      if (act === 'rename') startRename(vid, row);
      else if (act === 'delete') deleteVersion(vid);
      else if (act === 'restore' || act == null) restoreVersion(vid);
    });

    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      togglePanel();
    });
    const onDocClick = (e) => {
      if (panel.style.display === 'block' && !panel.contains(e.target) && !btn.contains(e.target)) {
        closePanel();
      }
    };
    const onDocKey = (e) => {
      // During rename: Escape belongs to the input (only cancels the rename).
      if (e.key === 'Escape' && !renaming) closePanel();
    };
    // The panel is positioned fixed: scrolling the page (outside the
    // panel) closes it. Exception: scrolling *inside* the panel (version list)
    // must not close it.
    const onScroll = (e) => {
      if (panel.style.display !== 'block') return;
      const t = e.target;
      if (t instanceof Element && panel.contains(t)) return;  // list scroll
      // Rename active (mobile: keyboard shown → scroll/resize):
      // do not close, only align to the button.
      if (renaming) { positionPanel(); return; }
      closePanel();
    };
    const onResize = () => {
      if (panel.style.display !== 'block') return;
      if (renaming) { positionPanel(); return; }
      closePanel();
    };
    document.addEventListener('click', onDocClick);
    document.addEventListener('keydown', onDocKey);
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', onResize);

    // ── Initial: set baseline (current editor state) ──
    try { setBaseline(getPayload()); } catch (e) { /* editor not ready yet */ }

    return {
      get id() { return id; },
      get versionId() { return versionId; },
      get dirty() { return dirty; },
      // Last saved state (baseline): lets the live-update handler
      // tell own autosaves apart from external content.
      getBaseline: () => lastPayload,
      onChange,
      touch,
      finish,
      setBaseline,
      // Another flow (e.g. the image endpoint) has already created the medium + version
      // server-side → controller adopts ID + version and
      // no longer creates a (second) version on the next autosave.
      adopt(newId, newVersionId, baselinePayload) {
        if (newId != null) id = newId;
        if (newVersionId != null) versionId = newVersionId;
        if (baselinePayload != null) setBaseline(baselinePayload);
        refreshVersions();
      },
      // External change silently applied to the editor (live update):
      // new baseline, next autosave creates a NEW version
      // (as after a page reload).
      reload(baselinePayload) {
        versionId = null;
        setBaseline(baselinePayload);
        refreshVersions();
      },
      refreshVersions,
      restoreVersion,
      deleteVersion,
      closePanel,
      destroy() {
        if (timer) { clearTimeout(timer); timer = null; }
        document.removeEventListener('click', onDocClick);
        document.removeEventListener('keydown', onDocKey);
        window.removeEventListener('scroll', onScroll, true);
        window.removeEventListener('resize', onResize);
        closePanel();
        if (btn.parentNode) btn.parentNode.removeChild(btn);
        if (statusEl.parentNode) statusEl.parentNode.removeChild(statusEl);
        if (panel.parentNode) panel.parentNode.removeChild(panel);
      },
    };
  }

  AV.create = createController;

  // ── Title sync ──────────────────────────────────────────────────
  // Keeps the title shown on the page (heading / browser tab)
  // in sync with a title input: `apply(value)` is called on every
  // input event. Additionally call the returned function
  // manually whenever the input is set programmatically
  // (LLM fill, restore …).
  AV.bindTitleSync = (input, apply) => {
    const sync = () => apply(input.value);
    if (input) input.addEventListener("input", sync);
    return sync;
  };
})();
