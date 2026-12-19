/**
 * autosave-versions.js — wiederverwendbare Autosave- + Versions-History-Logik.
 *
 * Für alle bearbeitbaren Elementtypen (aktuell Skript-Kapitel, Slide-Decks
 * + Applets, später u. a. Aufgaben). Koppelt an die generische Versions-API:
 *   GET/POST /api/versions/{entity_type}/{entity_id}
 *   PUT/PATCH/DELETE/POST(restore) /api/versions/{version_id}
 *
 * Die API-Endpunkte speichert gleichzeitig das Element (Adapter) und die
 * Version → ein Request pro Autosave.
 *
 * Nutzung (Seite):
 *   const av = AV.create({
 *     entityType: 'script_section',
 *     entityId: 42,                // null = neues Element (erstellt per createEntity)
 *     createEntity: async (p) => { ...POST...; return {id}; },  // nur bei Neu
 *     getPayload:  () => ({title, content, summary}),
 *     applyPayload:(p) => { ...Editor befüllen... },
 *     shouldSave:  (p) => !!p.title.trim(),   // optional, Default: true
 *     onSaved:     (info) => {},              // optional
 *     onRestored:  (v) => {},                 // optional
 *     hostEl: toolbarElement,
 *   });
 *   // Beim Editor-Ändern:  av.onChange();
 *   // Baum-/Datei-Änderung: av.touch();   // Payload gleich, nur Dateien
 *   // „Fertig":            const id = await av.finish();
 *   // Aufräumen:           av.destroy();
 *
 * Semantik History: Pro Bearbeitungs-Session eine Version (wird beim ersten
 * Autosave angelegt und durch subsequente Autosaves geupdatet). Restore
 * hinterlegt den alten Stand als neue (aktuelle) Version. Umbenennen der
 * aktuellen Version schließt sie ab — die nächste Änderung beginnt eine
 * neue Version.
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
    // Payloads stammen jeweils aus derselben getPayload-Funktion → gleiche
    // Schlüsselreihenfolge, daher ist ein JSON-Vergleich elementtyp-agnostisch
    // sicher (z. B. auch für Applets: {title, html, llm_description}).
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
    let force = false;  // nächstes Save: samePayload-Check überspringen
    let versions = [];
    let renaming = false;  // Rename-Input aktiv (Panel muss nicht schließen)

    // ── UI: Button + Status + Panel ──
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
      // Auch während eines laufenden Saves: Änderung wird erfasst und
      // nach dem laufenden Save erneut gespeichert (sonst gehen
      // Tipppausen während langsamer Requests verloren).
      dirty = true;
      setStatus('pending');
      if (timer) clearTimeout(timer);
      timer = setTimeout(doAutosave, debounceMs);
    }

    // Datei-/Baum-Änderung (z. B. Workspace-Dateibaum): Das Element-Payload
    // (reguläre Felder) bleibt dabei oft unverändert, aber gespeichert
    // werden MUSS — der Server erfasst den aktuellen Datei-Stand in der
    // Version. Discrete Operationen → kürzeres Debounce als onChange.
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
        // Vorheriges Save läuft noch → kurz später erneut versuchen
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
          // Initial-Version „Erstellt“ entsteht serverseitig bei der
          // Element-Anlage → übernehmen statt hier eine zweite anzulegen.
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
        try { onSaved({ created, id, versionId }); } catch (e) { /* ignoriere */ }
      } catch (e) {
        dirty = true; // beim nächsten Ändern/„Fertig“ erneut versuchen
        setStatus('error');
        showToast(_('Auto-save failed: {message}', { message: e.message || '' }), 'error');
      } finally {
        saving = false;
      }
    }

    // „Fertig“: ausstehendes Autosave-Flush.
    // Liefert { id, ok, versionId } – ok=false, wenn das letzte Speichern fehlgeschlagen ist.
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

    // ── Versions-Dropdown ──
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
      // Mülleimer: Bulk-Delete aller Versionen ohne eigenen Namen
      // (die aktuelle Version, Index 0, bleibt stets erhalten).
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
      // Unten im Viewport → nach oben klappen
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
        try { if (onRestored) onRestored(nv); } catch (e) { /* ignoriere */ }
        showToast(_('Version restored.'), 'success');
      } catch (e) {
        showToast(_('Restore failed: {message}', { message: e.message || '' }), 'error');
      }
    }

    async function deleteVersion(vid) {
      if (!confirm(_('Really delete this version?'))) return;
      try {
        await api.remove(vid);
        if (versionId === vid) versionId = null; // aktuelle Version gelöscht → nächstes Speichern legt neue an
        await refreshVersions();
      } catch (e) {
        showToast(_('Delete failed: {message}', { message: e.message || '' }), 'error');
      }
    }

    // Bulk-Delete: alle Versionen ohne eigenen Namen (die aktuelle
    // Version, Index 0, bleibt stets erhalten).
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
      renaming = true;  // Panel muss währenddessen nicht schließen (u. a.
      // mobile: virtuelle Tastatur löst resize/scroll aus)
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
            // Benannte Version ist „abgeschlossen“: das nächste Speichern
            // legt eine neue Version an, statt die benannte zu aktualisieren.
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

    // Event-Delegierung im Panel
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
      // Während Rename: Escape gehört zum Input (bricht nur den Rename ab).
      if (e.key === 'Escape' && !renaming) closePanel();
    };
    // Das Panel ist fixed positioniert: Scrollen der Seite (außerhalb des
    // Panels) schließt es. Ausnahme: Scrollen *im* Panel (Versionsliste)
    // darf es nicht schließen.
    const onScroll = (e) => {
      if (panel.style.display !== 'block') return;
      const t = e.target;
      if (t instanceof Element && panel.contains(t)) return;  // Listen-Scroll
      // Rename aktiv (mobil: Tastatur-Einblendung → scroll/resize):
      // nicht schließen, nur am Button ausrichten.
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

    // ── Initial: Baseline setzen (aktueller Editor-Stand) ──
    try { setBaseline(getPayload()); } catch (e) { /* Editor noch nicht bereit */ }

    return {
      get id() { return id; },
      get versionId() { return versionId; },
      get dirty() { return dirty; },
      // Letzter gespeicherter Stand (Baseline): Live-Update-Handler damit
      // eigene Auto-Saves vom externen Content unterscheiden können.
      getBaseline: () => lastPayload,
      onChange,
      touch,
      finish,
      setBaseline,
      // Ein anderer Flow (z. B. der Image-Endpoint) hat das Medium + Version
      // serverseitig bereits angelegt → Controller übernimmt ID + Version und
      // legt beim nächsten Auto-Save keine (zweite) Version mehr an.
      adopt(newId, newVersionId, baselinePayload) {
        if (newId != null) id = newId;
        if (newVersionId != null) versionId = newVersionId;
        if (baselinePayload != null) setBaseline(baselinePayload);
        refreshVersions();
      },
      // Externe Änderung still in den Editor übernommen (Live-Update):
      // neue Baseline, nächstes Auto-Save legt eine NEUE Version an
      // (wie nach einem Seiten-Reload).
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

  // ── Titel-Sync ──────────────────────────────────────────────────
  // Hält den auf der Seite angezeigten Titel (Überschrift / Browser-Tab)
  // mit einem Titel-Eingabefeld synchron: `apply(value)` wird bei jedem
  // input-Event aufgerufen. Die zurückgegebene Funktion zusätzlich
  // manuell aufrufen, wann immer das Eingabefeld programmatisch gesetzt
  // wird (LLM-Befüllung, Restore …).
  AV.bindTitleSync = (input, apply) => {
    const sync = () => apply(input.value);
    if (input) input.addEventListener("input", sync);
    return sync;
  };
})();
