/*
 * Kurs-Kalender (Info-Tab + Dashboard-Reiter). Vanilla JS, keine Vendor-Lib.
 * Plan: docs/LLM-plans/course-calendar.md · API: api/calendar.py
 *
 *   mountCalendar(el, {
 *     courseId,      // Kurs-Kalender (null = Dashboard: alle eigenen Kurse)
 *     canEdit,       // Tutor/Prof/Admin des Kurses
 *     groups,        // Vorschläge Gruppenfilter (Annotationen)
 *     courses,       // [{id, name}] eigene Kurse (Filter / Abo-Dialog)
 *     onEmpty,       // optional: Callback(hasEvents) nach jedem Laden
 *   })
 */
(() => {
  const COLORS = {
    blue:   { bg: '#dbeafe', bd: '#3b82f6', fg: '#1e3a8a' },
    green:  { bg: '#dcfce7', bd: '#22c55e', fg: '#14532d' },
    orange: { bg: '#ffedd5', bd: '#f97316', fg: '#7c2d12' },
    red:    { bg: '#fee2e2', bd: '#ef4444', fg: '#7f1d1d' },
    purple: { bg: '#f3e8ff', bd: '#a855f7', fg: '#581c87' },
    teal:   { bg: '#ccfbf1', bd: '#14b8a6', fg: '#134e4a' },
    pink:   { bg: '#fce7f3', bd: '#ec4899', fg: '#831843' },
    gray:   { bg: '#f3f4f6', bd: '#9ca3af', fg: '#374151' },
  };
  const PRESETS = [['blue', _('Lecture')], ['green', _('Tutorial')], ['orange', _('Lab')],
                   ['red', _('Exam')], ['gray', _('Other')], ['purple', ''], ['teal', ''], ['pink', '']];
  // Kursfarben (Dashboard-Streifen) — kräftig, gut unterscheidbar
  const DAYS = [_('Mon'), _('Tue'), _('Wed'), _('Thu'), _('Fri'), _('Sat'), _('Sun')];
  const HOUR_PX = 40;
  const LIST_CHUNK = 120;  // Tage pro Nachlade-Schritt in der Liste
  const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const pad = (n) => String(n).padStart(2, '0');
  const dkey = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const addDays = (d, n) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
  const dayStart = (d) => { const x = new Date(d); x.setHours(0, 0, 0, 0); return x; };
  const weekStart = (d) => { const x = dayStart(d); return addDays(x, -((x.getDay() + 6) % 7)); };
  const fromKey = (k) => { const [y, m, d] = k.split('-').map(Number); return new Date(y, m - 1, d); };
  const hm = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const localInput = (d) => `${dkey(d)}T${hm(d)}`;
  const fmtDate = (d, opts) => d.toLocaleDateString(uiLang, opts);
  const color = (k) => COLORS[k] || COLORS.blue;

  function injectStyle() {
    if (document.getElementById('cal-style')) return;
    const st = document.createElement('style');
    st.id = 'cal-style';
    st.textContent = `
      .cal-btn { display:inline-flex; align-items:center; justify-content:center; min-height:26px; gap:4px; font-size:.8rem; line-height:1.25rem; padding:2px 8px; border:1px solid #d1d5db; border-radius:6px; background:#fff; color:#374151; white-space:nowrap; }
      .cal-btn:hover { background:#f3f4f6; }
      .cal-btn.active { background:#1f2937; color:#fff; border-color:#1f2937; }
      select.cal-btn { cursor:pointer; padding-right:1.6rem; }
      .cal-fab { position:absolute; right:14px; bottom:14px; z-index:6; width:40px; height:40px; border-radius:10px; background:#111827; color:#fff; font-size:1.5rem; line-height:1; padding:0; display:flex; align-items:center; justify-content:center; box-shadow:0 4px 12px rgba(0,0,0,.25); }
      .cal-fab:hover { background:#374151; }
      .cal-scroll { overflow-x:auto; }
      .cal-week { min-width:640px; }
      .cal-whead, .cal-allday { display:grid; grid-template-columns:44px repeat(7, 1fr); }
      .cal-whead > div { text-align:center; font-size:.75rem; color:#6b7280; padding:4px 0; border-bottom:1px solid #e5e7eb; }
      .cal-whead .today { color:#2563eb; font-weight:700; }
      .cal-allday > div { border-left:1px solid #f3f4f6; border-bottom:1px solid #e5e7eb; padding:2px; min-height:8px; }
      .cal-allday > div:first-child { border-left:0; font-size:.65rem; color:#9ca3af; padding:4px 4px 0 0; text-align:right; }
      .cal-grid { display:grid; grid-template-columns:44px repeat(7, 1fr); position:relative; }
      .cal-hours > div { height:${HOUR_PX}px; font-size:.65rem; color:#9ca3af; text-align:right; padding-right:4px; transform:translateY(-6px); }
      .cal-col { position:relative; border-left:1px solid #f3f4f6; background-image:linear-gradient(#f3f4f6 1px, transparent 1px); background-size:100% ${HOUR_PX}px; }
      .cal-col.today { background-color:#f8fbff; }
      .cal-ev { position:absolute; overflow:hidden; border-radius:4px; border-left:3px solid; padding:1px 4px; font-size:.7rem; line-height:1.1rem; cursor:pointer; box-sizing:border-box; }
      .cal-ev:hover { filter:brightness(.97); z-index:2; }
      .cal-chip { display:block; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; border-radius:4px; border-left:3px solid; padding:0 4px; margin-bottom:2px; font-size:.7rem; line-height:1.1rem; cursor:pointer; }
      .cal-ghost { opacity:.4; }
      .cal-ev, .cal-chip, .cal-cf { transition:opacity .15s; }
      .cal-dim { opacity:.2 !important; }
      .cal-done { opacity:.55; }
      .cal-live { display:inline-block; width:7px; height:7px; border-radius:9999px; background:#ef4444; margin-right:5px; vertical-align:middle; animation:cal-pulse 1.5s ease-in-out infinite; }
      @keyframes cal-pulse { 50% { opacity:.3; } }
      .cal-frame { border:1px solid #e5e7eb; border-radius:8px; overflow:hidden; }
      .cal-wtop { position:sticky; top:0; z-index:4; background:#fff; }
      .cal-scroll { position:relative; max-height:min(32rem, 65vh); overflow-y:auto; scrollbar-width:thin; scrollbar-color:#d1d5db transparent; }
      .cal-scroll::-webkit-scrollbar { width:6px; height:6px; }
      .cal-scroll::-webkit-scrollbar-track { background:transparent; }
      .cal-scroll::-webkit-scrollbar-thumb { background:#d1d5db; border-radius:9999px; }
      .cal-scroll::-webkit-scrollbar-thumb:hover { background:#9ca3af; }
      .cal-now { position:absolute; left:0; right:0; height:2px; background:#ef4444; z-index:3; pointer-events:none; }
      .cal-month { display:grid; grid-template-columns:repeat(7, minmax(0, 1fr)); gap:1px; background:#e5e7eb; }
      .cal-month > div { background:#fff; min-height:84px; padding:2px; min-width:0; }
      .cal-month .cal-mh { min-height:0; text-align:center; font-size:.75rem; color:#6b7280; }
      .cal-month .other { background:#fafafa; }
      .cal-month .dnum { font-size:.7rem; color:#6b7280; padding:0 2px; }
      .cal-month .today .dnum { color:#fff; background:#2563eb; border-radius:9999px; padding:0 6px; }
      .cal-more { font-size:.7rem; color:#2563eb; cursor:pointer; padding:0 4px; }
      .cal-modal { position:fixed; inset:0; background:rgba(0,0,0,.4); z-index:60; display:flex; align-items:center; justify-content:center; padding:12px; }
      .cal-modal > div { background:#fff; border-radius:12px; box-shadow:0 10px 30px rgba(0,0,0,.2); width:100%; max-width:30rem; max-height:90vh; overflow:auto; padding:20px; }
      .cal-modal label { display:block; font-size:.75rem; color:#4b5563; margin:10px 0 2px; }
      .cal-modal input[type=text], .cal-modal input[type=date], .cal-modal input[type=datetime-local], .cal-modal textarea { width:100%; border:1px solid #d1d5db; border-radius:6px; padding:4px 8px; font-size:.875rem; }
      .cal-sw { display:inline-flex; align-items:center; gap:4px; font-size:.75rem; padding:2px 8px 2px 4px; border:2px solid transparent; border-radius:9999px; cursor:pointer; margin:0 2px 4px 0; }
      .cal-sw.sel { border-color:#1f2937; }
      .cal-sw i { width:14px; height:14px; border-radius:9999px; display:inline-block; }
    `;
    document.head.appendChild(st);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, { credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, ...opts });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || _('Error {status}', { status: res.status }));
    return data;
  }
  const toast = (msg, type) => (window.showToast ? window.showToast(msg, type) : alert(msg));

  function modal(html) {
    const m = document.createElement('div');
    m.className = 'cal-modal';
    m.innerHTML = `<div>${html}</div>`;
    m.addEventListener('mousedown', (e) => { if (e.target === m) m.remove(); });
    const onKey = (e) => { if (e.key === 'Escape' || !m.isConnected) { m.remove(); document.removeEventListener('keydown', onKey); } };
    document.addEventListener('keydown', onKey);
    document.body.appendChild(m);
    return m;
  }

  // Instanz normalisieren: Date-Objekte + lokale Tages-Keys
  function norm(ev, opts) {
    ev.s = new Date(ev.start);
    ev.e = new Date(ev.end);
    if (ev.all_day) {
      ev.sk = ev.start_date;
      ev.ek = ev.end_date;
    }
    ev.ghost = !!opts.courseId && ev.course_id !== opts.courseId;
    return ev;
  }

  function mountCalendar(el, opts) {
    injectStyle();
    opts = { groups: [], courses: [], ...opts };
    const store = `cal:${opts.courseId || 'dash'}`;
    const saved = JSON.parse(localStorage.getItem(store) || '{}');
    const st = {
      view: ['week', 'month', 'list'].includes(saved.view) ? saved.view : 'week',
      anchor: new Date(),
      overlay: !!saved.overlay,
      sel: new Set(),  // Dashboard: angeklickte Kurse (Rest blass)
      events: [],
    };
    const save = () => localStorage.setItem(store, JSON.stringify({ view: st.view, overlay: st.overlay }));

    el.innerHTML = `
      <div class="flex items-center gap-1 flex-wrap mb-2">
        <button class="cal-btn !px-1" data-a="prev" title="${_('Back')}">${window.AICAMPUS_ICONS?.chevronLeft || '‹'}</button>
        <button class="cal-btn" data-a="today">${_('Today')}</button>
        <button class="cal-btn !px-1" data-a="next" title="${_('Next')}">${window.AICAMPUS_ICONS?.chevronRight || '›'}</button>
        <span class="cal-title text-sm font-semibold text-gray-700 mx-1"></span>
        <span class="flex-1"></span>
        <select class="cal-btn cal-view" title="${_('View')}">
          <option value="week">${_('Week')}</option><option value="month">${_('Month')}</option><option value="list">${_('List')}</option>
        </select>
        <button class="cal-btn" data-a="feed" title="${_('Subscribe to the calendar in Outlook/Google/phone (ICS)')}">🔗 ${_('Subscribe')}</button>
      </div>
      <div class="cal-opts flex items-center gap-1 flex-wrap mb-2 text-xs text-gray-600"></div>
      <div class="relative"><div class="cal-body"></div>
        ${opts.canEdit ? `<button class="cal-fab" data-a="new" title="${_('Create new event')}" aria-label="${_('Create new event')}">${window.AICAMPUS_ICONS?.plus || '+'}</button>` : ''}</div>`;
    el.querySelector('.cal-view').addEventListener('change', (e) => { st.view = e.target.value; save(); load(); });
    const body = el.querySelector('.cal-body');
    const optsBar = el.querySelector('.cal-opts');

    // Optionsleiste: Kurs-Overlay (Kurs) bzw. Kursfilter (Dashboard)
    function renderOpts() {
      if (opts.courseId) {
        const others = opts.courses.filter((c) => c.id !== opts.courseId).length;
        optsBar.innerHTML = others ? `<label class="inline-flex items-center gap-1 cursor-pointer select-none">
          <input type="checkbox" class="cal-ov" ${st.overlay ? 'checked' : ''}> ${_('Show events of all courses')}</label>` : '';
        optsBar.querySelector('.cal-ov')?.addEventListener('change', (e) => { st.overlay = e.target.checked; save(); load(); });
      } else {
        // Nur Kurse mit Terminen im angezeigten Zeitraum
        const present = new Set(st.events.map((x) => x.course_id));
        st.sel.forEach((cid) => { if (!present.has(Number(cid))) st.sel.delete(cid); });  // kein unsichtbarer Filter
        optsBar.innerHTML = opts.courses.filter((c) => present.has(c.id)).map((c) => `
          <button class="cal-btn cal-cf${st.sel.has(String(c.id)) ? ' active' : ''}" data-cid="${c.id}">${esc(c.name)}</button>`).join('');
        optsBar.querySelectorAll('.cal-cf').forEach((b) => b.addEventListener('click', () => {
          const cid = b.dataset.cid;
          st.sel.has(cid) ? st.sel.delete(cid) : st.sel.add(cid);
          b.classList.toggle('active', st.sel.has(cid));
          dim();
        }));
      }
    }

    function range() {
      if (st.view === 'week') { const s = weekStart(st.anchor); return [s, addDays(s, 7)]; }
      if (st.view === 'month') {
        const s = weekStart(new Date(st.anchor.getFullYear(), st.anchor.getMonth(), 1));
        return [s, addDays(s, 42)];
      }
      // Liste: Fenster um heute, wächst beim Scrollen (extend); zu groß (Server max. 800 Tage) → zurücksetzen
      if (!st.lr || (st.lr[1] - st.lr[0]) / 864e5 > 790) {
        const t = dayStart(new Date());
        st.lr = [addDays(t, -LIST_CHUNK / 2), addDays(t, LIST_CHUNK)];
      }
      return st.lr;
    }

    async function fetchRange(s, e) {
      const q = `start=${encodeURIComponent(s.toISOString())}&end=${encodeURIComponent(e.toISOString())}`;
      let evs;
      if (opts.courseId) {
        evs = await api(`/api/courses/${opts.courseId}/events?${q}`);
        if (st.overlay) {
          const all = await api(`/api/calendar/events?${q}`);
          evs = evs.concat(all.filter((x) => x.course_id !== opts.courseId));
        }
      } else {
        evs = await api(`/api/calendar/events?${q}`);
      }
      return evs.map((x) => norm(x, opts));
    }

    let loadSeq = 0;
    async function load() {
      const [s, e] = range();
      const seq = ++loadSeq;
      try {
        const evs = await fetchRange(s, e);
        if (seq !== loadSeq) return;
        st.events = evs;
        opts.onEmpty?.(st.events.some((x) => !x.ghost));
        if (!opts.courseId) renderOpts();
      } catch (err) {
        body.innerHTML = `<p class="text-sm text-red-600">${esc(err.message)}</p>`;
        return;
      }
      render();
    }

    const visible = () => st.events;

    // Liste: frühere (dir<0) bzw. spätere (dir>0) Termine nachladen
    let extending = false;
    const noAuto = {};  // Richtung ohne neue Termine → nur noch per Klick weiter (kein Endlos-Nachladen)
    async function extend(dir, auto = false) {
      if (extending || st.view !== 'list' || (auto && noAuto[dir])) return;
      extending = true;
      const seq = loadSeq, [a, b] = st.lr;
      const [s, e] = dir < 0 ? [addDays(a, -LIST_CHUNK), a] : [b, addDays(b, LIST_CHUNK)];
      try {
        const evs = await fetchRange(s, e);
        if (seq !== loadSeq || st.view !== 'list') return;
        const key = (x) => `${x.id}:${x.occurrence}`, have = new Set(st.events.map(key));
        const fresh = evs.filter((x) => !have.has(key(x)));  // Termine über der Grenze nur einmal
        noAuto[dir] = !fresh.length;
        st.events = st.events.concat(fresh);
        st.lr = dir < 0 ? [s, b] : [a, e];
        const box = body.querySelector('.cal-scroll'), h0 = box?.scrollHeight || 0;
        if (!opts.courseId) renderOpts();
        render();
        const nb = body.querySelector('.cal-scroll');
        if (dir < 0 && nb && !pinToday) nb.scrollTop += nb.scrollHeight - h0;  // Position halten beim Voranstellen
      } catch (err) {
        toast(err.message, 'error');
      } finally {
        extending = false;
      }
    }

    // Dashboard: angeklickte Kurse + Kurs unter der Maus kräftig, Rest blass (nichts davon → alles normal)
    let hl = null;
    function dim() {
      if (opts.courseId) return;
      const strong = new Set(st.sel);
      if (hl) strong.add(hl);
      el.querySelectorAll('[data-cid]').forEach((x) => x.classList.toggle('cal-dim', strong.size > 0 && !strong.has(x.dataset.cid)));
    }

    function evStyle(ev) {
      const c = color(ev.color);
      return `background:${c.bg};border-left-color:${c.bd};color:${c.fg};`;
    }
    const evClass = (ev) => (ev.ghost ? ' cal-ghost' : '');
    const evLabel = (ev) => esc(ev.title) + (ev.ghost || !opts.courseId ? ` <span class="opacity-70">· ${esc(ev.course_name || '')}</span>` : '');

    // Liegt die Instanz (auch) an Tag d? (ganztägig: Tages-Keys, sonst Zeit)
    function onDay(ev, d) {
      if (ev.all_day) { const k = dkey(d); return ev.sk <= k && k <= ev.ek; }
      return ev.s < addDays(d, 1) && ev.e > d;
    }

    function render() {
      el.querySelector('.cal-view').value = st.view;
      const [s, e] = range();
      const title = el.querySelector('.cal-title');
      if (st.view === 'week') {
        const l = addDays(e, -1);
        title.textContent = `${fmtDate(s, { day: 'numeric', month: 'short' })} – ${fmtDate(l, { day: 'numeric', month: 'short', year: 'numeric' })}`;
        renderWeek(s);
      } else if (st.view === 'month') {
        title.textContent = fmtDate(st.anchor, { month: 'long', year: 'numeric' });
        renderMonth(s);
      } else {
        title.textContent = _('Events');
        renderList();
      }
      dim();
    }

    function renderWeek(s) {
      const days = [...Array(7)].map((_x, i) => addDays(s, i));
      const evs = visible();
      const today = dkey(new Date());
      // Stundenbereich: 8–18, erweitert um Termine der Woche
      let h0 = 8, h1 = 18;
      for (const ev of evs) {
        if (ev.all_day) continue;
        days.forEach((d) => {
          if (!onDay(ev, d)) return;
          const a = ev.s < d ? 0 : ev.s.getHours();
          const b = ev.e >= addDays(d, 1) ? 24 : ev.e.getHours() + (ev.e.getMinutes() ? 1 : 0);
          h0 = Math.min(h0, a); h1 = Math.max(h1, b);
        });
      }
      const cols = days.map((d) => {
        const segs = evs.filter((ev) => !ev.all_day && onDay(ev, d)).map((ev) => {
          const a = ev.s < d ? d : ev.s, b = ev.e > addDays(d, 1) ? addDays(d, 1) : ev.e;
          const top = ((a - d) / 3.6e6 - h0) * HOUR_PX;
          return { ev, a, b, top, h: Math.max(((b - a) / 3.6e6) * HOUR_PX, 16) };
        }).sort((x, y) => x.a - y.a || y.b - x.b);
        // Überlappungen: Cluster → Spalten
        let cluster = [], end = 0;
        const flush = () => { const n = Math.max(...cluster.map((c) => c.col)) + 1; cluster.forEach((c) => (c.n = n)); cluster = []; };
        for (const sg of segs) {
          if (cluster.length && sg.top >= end) flush();
          const used = new Set(cluster.filter((c) => c.top + c.h > sg.top).map((c) => c.col));
          sg.col = 0; while (used.has(sg.col)) sg.col++;
          cluster.push(sg); end = Math.max(end, sg.top + sg.h);
        }
        if (cluster.length) flush();
        const items = segs.map((sg) => `<div class="cal-ev${evClass(sg.ev)}" data-cid="${sg.ev.course_id}" data-i="${evs.indexOf(sg.ev)}"
            style="${evStyle(sg.ev)}top:${sg.top}px;height:${sg.h - 1}px;left:calc(${(sg.col / sg.n) * 100}% + 1px);width:calc(${100 / sg.n}% - 2px)"
            title="${esc(sg.ev.title)}"><b>${hm(sg.ev.s)}</b> ${evLabel(sg.ev)}${sg.ev.location ? `<div class="opacity-80">📍 ${esc(sg.ev.location)}</div>` : ''}</div>`).join('');
        let now = '';
        if (dkey(d) === today) {
          const t = new Date(), y = ((t - d) / 3.6e6 - h0) * HOUR_PX;
          if (y >= 0 && y <= (h1 - h0) * HOUR_PX) now = `<div class="cal-now" style="top:${y}px"></div>`;
        }
        return `<div class="cal-col${dkey(d) === today ? ' today' : ''}" data-day="${dkey(d)}" style="height:${(h1 - h0) * HOUR_PX}px">${items}${now}</div>`;
      });
      const allday = days.map((d) => `<div>${evs.filter((ev) => ev.all_day && onDay(ev, d)).map((ev) =>
        `<span class="cal-chip${evClass(ev)}" data-cid="${ev.course_id}" data-i="${evs.indexOf(ev)}" style="${evStyle(ev)}" title="${esc(ev.title)}">${evLabel(ev)}</span>`).join('')}</div>`).join('');
      body.innerHTML = `<div class="cal-frame"><div class="cal-scroll"><div class="cal-week">
        <div class="cal-wtop"><div class="cal-whead"><div></div>${days.map((d, i) => `<div class="${dkey(d) === today ? 'today' : ''}">${DAYS[i]} ${d.getDate()}.${d.getMonth() + 1}.</div>`).join('')}</div>
        <div class="cal-allday"><div>${_('All-day')}</div>${allday}</div></div>
        <div class="cal-grid" style="margin-top:6px"><div class="cal-hours">${[...Array(h1 - h0)].map((_x, i) => `<div>${i ? `${h0 + i}:00` : ''}</div>`).join('')}</div>${cols.join('')}</div>
      </div></div></div>`;
      bindEvents(evs);
      if (opts.canEdit) {
        body.querySelectorAll('.cal-col').forEach((col) => col.addEventListener('click', (e) => {
          if (e.target !== col) return;
          const hour = Math.floor(h0 + e.offsetY / HOUR_PX);
          const st0 = fromKey(col.dataset.day); st0.setHours(hour, 0, 0, 0);
          openEditor(null, { start: st0 });
        }));
      }
    }

    function renderMonth(s) {
      const evs = visible();
      const today = dkey(new Date()), m = st.anchor.getMonth();
      const cells = [...Array(42)].map((_x, i) => {
        const d = addDays(s, i);
        const list = evs.filter((ev) => onDay(ev, d)).sort((a, b) => (b.all_day - a.all_day) || (a.s - b.s));
        const max = 3;
        const chips = list.slice(0, list.length > max ? max - 1 : max).map((ev) =>
          `<span class="cal-chip${evClass(ev)}" data-cid="${ev.course_id}" data-i="${evs.indexOf(ev)}" style="${evStyle(ev)}" title="${esc(ev.title)}">${ev.all_day ? '' : `<b>${hm(ev.s)}</b> `}${evLabel(ev)}</span>`).join('');
        const more = list.length > max ? `<div class="cal-more" data-day="${dkey(d)}">${_('+{n} more', { n: list.length - max + 1 })}</div>` : '';
        return `<div class="cal-mc${d.getMonth() !== m ? ' other' : ''}${dkey(d) === today ? ' today' : ''}" data-day="${dkey(d)}"><span class="dnum">${d.getDate()}</span>${chips}${more}</div>`;
      });
      body.innerHTML = `<div class="cal-frame"><div class="cal-month">${DAYS.map((d) => `<div class="cal-mh">${d}</div>`).join('')}${cells.join('')}</div></div>`;
      bindEvents(evs);
      body.querySelectorAll('.cal-more').forEach((x) => x.addEventListener('click', () => {
        st.anchor = fromKey(x.dataset.day); st.view = 'week'; save(); load();
      }));
      if (opts.canEdit) {
        body.querySelectorAll('.cal-mc').forEach((c) => c.addEventListener('click', (e) => {
          if (e.target !== c && !e.target.classList.contains('dnum')) return;
          const d = fromKey(c.dataset.day); d.setHours(10, 0, 0, 0);
          openEditor(null, { start: d });
        }));
      }
    }

    function whenText(ev) {
      if (ev.all_day) {
        const a = fromKey(ev.sk), b = fromKey(ev.ek);
        const f = (d) => fmtDate(d, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
        return ev.sk === ev.ek ? `${f(a)} · ${_('all-day')}` : `${f(a)} – ${f(b)} · ${_('all-day')}`;
      }
      const f = (d) => fmtDate(d, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
      return dkey(ev.s) === dkey(ev.e) || (ev.e - dayStart(ev.e) === 0 && dkey(addDays(ev.e, -1)) === dkey(ev.s))
        ? `${f(ev.s)} · ${hm(ev.s)}–${hm(ev.e)}`
        : `${f(ev.s)} ${hm(ev.s)} – ${f(ev.e)} ${hm(ev.e)}`;
    }

    function renderList() {
      const now = new Date(), today = dkey(now), day = (ev) => (ev.all_day ? ev.sk : dkey(ev.s));
      // Tage chronologisch, innerhalb des Tages: ganztägig, dann nach Uhrzeit
      const evs = [...visible()].sort((a, b) => (day(a) < day(b) ? -1 : day(a) > day(b) ? 1 : 0)
        || (b.all_day - a.all_day) || (a.s - b.s));
      const prevTop = body.querySelector('.cal-list')?.scrollTop;  // nur aus der Liste (nicht Woche)  // Live-Update: Position halten
      if (!evs.length) {
        body.innerHTML = '<div class="cal-frame"><div class="cal-scroll cal-list" style="padding:4px 10px">' + more(-1) + '<p class="text-sm text-gray-400 py-4 text-center">' + _('No events.') + '</p>' + more(1) + '</div></div>';
      } else {
        let last = '';
        body.innerHTML = '<div class="cal-frame"><div class="cal-scroll cal-list" style="padding:4px 10px">' + more(-1) + evs.map((ev) => {
          const k = day(ev);
          const head = k !== last ? `<div class="cal-day text-xs font-semibold mb-1${last ? ' mt-3' : ''} ${k === today ? 'text-blue-600' : 'text-gray-500'}" data-day="${k}">${k === today ? _('Today') + ' · ' : ''}${fmtDate(fromKey(k), { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })}</div>` : '';
          last = k;
          const live = !ev.all_day && ev.s <= now && now < ev.e;
          const done = ev.all_day ? ev.ek < today : ev.e <= now;
          return `${head}<div class="cal-chip${evClass(ev)}${done ? ' cal-done' : ''}" data-cid="${ev.course_id}" data-i="${evs.indexOf(ev)}" style="${evStyle(ev)}font-size:.8rem;line-height:1.3rem;padding:3px 8px;white-space:normal">
            <span class="inline-block w-24 font-semibold">${live ? `<span class="cal-live" title="${_('in progress')}"></span>` : ''}${ev.all_day ? _('all-day') : `${hm(ev.s)}–${hm(ev.e)}`}</span>${evLabel(ev)}
            ${ev.location ? `<span class="opacity-80"> · 📍 ${esc(ev.location)}</span>` : ''}
            ${ev.group_filter && opts.canEdit ? `<span class="opacity-80"> · 👥 ${esc(ev.group_filter)}</span>` : ''}</div>`;
        }).join('') + more(1) + '</div></div>';
      }
      bindEvents(evs);
      const box = body.querySelector('.cal-scroll');
      box.querySelectorAll('[data-more]').forEach((b) => b.addEventListener('click', () => extend(Number(b.dataset.more))));
      box.addEventListener('scroll', () => {
        if (box.scrollTop < 60) extend(-1, true);
        else if (box.scrollHeight - box.scrollTop - box.clientHeight < 60) extend(1, true);
      });
      // Bis zur ersten Nutzer-Interaktion auf „heute“ halten (auch wenn Nachladen die Höhe ändert)
      if (prevTop == null) pinToday = true;
      ['wheel', 'touchstart', 'pointerdown', 'keydown'].forEach((t) => box.addEventListener(t, () => { pinToday = false; }, { passive: true }));
      if (pinToday) scrollToday(false);
      else box.scrollTop = prevTop;
    }

    let pinToday = false;
    const more = (dir) => {
      const d = dir < 0 ? st.lr[0] : addDays(st.lr[1], -1);
      return `<button type="button" data-more="${dir}" class="block w-full text-center text-xs text-gray-400 hover:text-blue-600 py-1.5">
        ${dir < 0 ? '↑ ' + _('Load earlier events (before {date})', { date: fmtDate(d, { day: 'numeric', month: 'short', year: 'numeric' }) }) : '↓ ' + _('Load later events (after {date})', { date: fmtDate(d, { day: 'numeric', month: 'short', year: 'numeric' }) })}</button>`;
    };

    // Liste: zum ersten Tag ab heute scrollen
    function scrollToday(smooth = true) {
      const box = body.querySelector('.cal-scroll');
      const h = [...(box?.querySelectorAll('.cal-day') || [])].find((x) => x.dataset.day >= dkey(new Date()));
      if (box) box.scrollTo({ top: h ? Math.max(0, h.offsetTop - 4) : box.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
    }

    function bindEvents(evs) {
      body.querySelectorAll('[data-i]').forEach((x) => x.addEventListener('click', (e) => {
        e.stopPropagation();
        showDetails(evs[Number(x.dataset.i)]);
      }));
    }

    function showDetails(ev) {
      const c = color(ev.color);
      const editable = opts.canEdit && !ev.ghost;
      const m = modal(`
        <div class="flex items-start gap-2">
          <i style="width:12px;height:12px;border-radius:3px;background:${c.bd};margin-top:7px;flex-shrink:0"></i>
          <div class="flex-1 min-w-0">
            <h3 class="text-lg font-semibold text-gray-800 break-words">${esc(ev.title)}</h3>
            ${ev.course_name && (ev.ghost || !opts.courseId) ? `<a href="/courses/${ev.course_id}/info" class="text-xs text-blue-600 hover:underline">${esc(ev.course_name)}</a>` : ''}
          </div>
          <button class="text-gray-400 hover:text-gray-600 text-xl leading-none" data-x>&times;</button>
        </div>
        <div class="text-sm text-gray-700 mt-3 space-y-1">
          <div>🕒 ${esc(whenText(ev))}</div>
          ${ev.repeat_until ? `<div>🔁 ${_('weekly until {date}', { date: fmtDate(fromKey(ev.repeat_until), { day: 'numeric', month: 'long', year: 'numeric' }) })}</div>` : ''}
          ${ev.location ? `<div>📍 ${esc(ev.location)}</div>` : ''}
          ${ev.group_filter ? `<div>👥 ${_('group only:')} ${esc(ev.group_filter)}</div>` : ''}
        </div>
        ${ev.description ? '<div class="cal-desc markdown-preview text-sm mt-3 border-t pt-3"></div>' : ''}
        ${editable ? `<div class="flex justify-end gap-2 mt-4">
          ${ev.repeat_until ? `<div class="relative inline-flex">
            <button class="px-3 py-1.5 text-sm text-red-600 border border-red-200 rounded-l-md hover:bg-red-50" data-del="one" title="${_('Delete only this event of the series')}">${_('Delete')}</button>
            <button class="px-1.5 text-red-600 border border-l-0 border-red-200 rounded-r-md hover:bg-red-50" data-delmenu title="${_('More delete options')}" aria-haspopup="true">
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"></path></svg></button>
            <div class="hidden fixed w-64 bg-white border border-gray-200 rounded-lg shadow-lg py-1" style="z-index:70" data-menu>
              <button class="block w-full text-left px-3 py-1.5 text-sm text-gray-700 hover:bg-red-50" data-del="one">${_('Only this event')}</button>
              <button class="block w-full text-left px-3 py-1.5 text-sm text-gray-700 hover:bg-red-50" data-del="following">${_('This and all following events')}</button>
              <button class="block w-full text-left px-3 py-1.5 text-sm text-gray-700 hover:bg-red-50" data-del="all">${_('All events of the series')}</button>
            </div></div>`
          : '<button class="px-3 py-1.5 text-sm text-red-600 border border-red-200 rounded-md hover:bg-red-50" data-del="all">' + _('Delete') + '</button>'}
          <button class="px-3 py-1.5 text-sm text-white bg-blue-600 rounded-md hover:bg-blue-700" data-edit>${_('Edit')}</button></div>` : ''}`);
      m.querySelector('[data-x]').onclick = () => m.remove();
      const desc = m.querySelector('.cal-desc');
      if (desc) (window.renderMarkdown ? window.renderMarkdown(ev.description, desc) : (desc.textContent = ev.description));
      if (!editable) return;
      m.querySelector('[data-edit]').onclick = () => { m.remove(); openEditor(ev); };
      const del = async (scope) => {
        try {
          await api(`/api/courses/${opts.courseId}/events/${ev.id}?occurrence=${ev.occurrence}&scope=${scope}`, { method: 'DELETE' });
          m.remove(); load();
        } catch (err) { toast(err.message, 'error'); }
      };
      const ASK = { one: ev.repeat_until ? _('Delete this event of the series?') : _('Delete event?'),
                    following: _('Delete this and all following events?'), all: ev.repeat_until ? _('Delete all events of the series?') : _('Delete event?') };
      m.querySelectorAll('[data-del]').forEach((b) => (b.onclick = () => { if (confirm(ASK[b.dataset.del])) del(b.dataset.del); }));
      const menu = m.querySelector('[data-menu]');
      // fixed + am Button ausgerichtet: sonst schneidet das scrollbare Modal das Menü ab
      m.querySelector('[data-delmenu]')?.addEventListener('click', (e) => {
        e.stopPropagation();
        const r = e.currentTarget.parentElement.getBoundingClientRect();
        menu.style.left = `${Math.max(8, Math.min(r.left, window.innerWidth - 264))}px`;
        menu.style.bottom = `${window.innerHeight - r.top + 4}px`;
        menu.classList.toggle('hidden');
      });
      m.firstElementChild.addEventListener('scroll', () => menu?.classList.add('hidden'));
      m.addEventListener('click', (e) => { if (menu && !e.target.closest('[data-delmenu]')) menu.classList.add('hidden'); });
    }

    function openEditor(ev, defaults = {}) {
      const isNew = !ev;
      let s, e;
      if (ev) {
        if (ev.all_day) { s = fromKey(ev.series_start_date); e = fromKey(ev.series_end_date); }
        else { s = new Date(ev.series_start); e = new Date(ev.series_end); }
      } else {
        s = defaults.start || (() => { const d = new Date(); d.setMinutes(0, 0, 0); d.setHours(d.getHours() + 1); return d; })();
        e = new Date(s.getTime() + 3.6e6);
      }
      const allDay = !!ev?.all_day;
      const groups = opts.groups.map((g) => `<option value="${esc(g)}">`).join('');
      const sel = ev?.color || (isNew ? 'blue' : '');
      const m = modal(`
        <h3 class="text-lg font-semibold text-gray-800">${isNew ? _('New event') : _('Edit event')}</h3>
        ${ev?.repeat_until ? `<p class="text-xs text-amber-700 mt-1">${_('Changes apply to the whole series.')}</p>` : ''}
        <label>${_('Title')} *</label><input type="text" name="title" maxlength="200" value="${esc(ev?.title || '')}">
        <label class="!inline-flex items-center gap-1 cursor-pointer"><input type="checkbox" name="all_day" ${allDay ? 'checked' : ''}> ${_('all-day')}</label>
        <div class="grid grid-cols-2 gap-2">
          <div><label>${_('Start')}${ev?.repeat_until ? ' (' + _('first event') + ')' : ''}</label>
            <input type="datetime-local" name="start_dt" value="${localInput(s)}"><input type="date" name="start_d" value="${dkey(s)}"></div>
          <div><label>${_('End')}</label>
            <input type="datetime-local" name="end_dt" value="${localInput(e)}"><input type="date" name="end_d" value="${dkey(e)}"></div>
        </div>
        <label class="!inline-flex items-center gap-1 cursor-pointer"><input type="checkbox" name="repeat" ${ev?.repeat_until ? 'checked' : ''}> ${_('repeat weekly until')}</label>
        <input type="date" name="repeat_until" value="${esc(ev?.repeat_until || '')}">
        <label>${_('Location')}</label><input type="text" name="location" maxlength="200" value="${esc(ev?.location || '')}">
        <label>${_('Only for group')} <span class="text-gray-400">(${_('filter as in the points overview; empty = all')})</span></label>
        <input type="text" name="group_filter" maxlength="200" list="cal-groups" value="${esc(ev?.group_filter || '')}"><datalist id="cal-groups">${groups}</datalist>
        <label>${_('Color')}</label>
        <div class="cal-sws">${PRESETS.map(([k, l]) => `<span class="cal-sw${k === sel ? ' sel' : ''}" data-c="${k}" title="${l || k}"><i style="background:${COLORS[k].bd}"></i>${l}</span>`).join('')}</div>
        <label>${_('Description')} <span class="text-gray-400">(${_('Markdown, optional')})</span></label>
        <textarea name="description" rows="3" maxlength="5000">${esc(ev?.description || '')}</textarea>
        <div class="flex justify-end gap-2 mt-4">
          <button class="px-3 py-1.5 text-sm border border-gray-300 rounded-md hover:bg-gray-50" data-x>${_('Cancel')}</button>
          <button class="px-3 py-1.5 text-sm text-white bg-blue-600 rounded-md hover:bg-blue-700" data-save>${_('Save')}</button>
        </div>`);
      const f = (n) => m.querySelector(`[name=${n}]`);
      let colorSel = sel;
      const sync = () => {
        const ad = f('all_day').checked;
        f('start_dt').classList.toggle('hidden', ad); f('end_dt').classList.toggle('hidden', ad);
        f('start_d').classList.toggle('hidden', !ad); f('end_d').classList.toggle('hidden', !ad);
        f('repeat_until').classList.toggle('hidden', !f('repeat').checked);
      };
      sync();
      f('all_day').onchange = sync;
      f('repeat').onchange = () => {
        if (f('repeat').checked && !f('repeat_until').value) {
          f('repeat_until').value = dkey(addDays(fromKey((f('all_day').checked ? f('start_d').value : f('start_dt').value.slice(0, 10)) || dkey(new Date())), 7 * 13));
        }
        sync();
      };
      // Startverschiebung schiebt das Ende mit (gleiche Dauer)
      let prevStart = f('start_dt').value;
      f('start_dt').onchange = () => {
        const a = new Date(prevStart), b = new Date(f('start_dt').value), en = new Date(f('end_dt').value);
        if (!isNaN(a) && !isNaN(b) && !isNaN(en)) f('end_dt').value = localInput(new Date(en.getTime() + (b - a)));
        prevStart = f('start_dt').value;
      };
      f('start_d').onchange = () => { if (f('end_d').value < f('start_d').value) f('end_d').value = f('start_d').value; };
      m.querySelectorAll('.cal-sw').forEach((x) => x.onclick = () => {
        colorSel = x.dataset.c;
        m.querySelectorAll('.cal-sw').forEach((y) => y.classList.toggle('sel', y === x));
      });
      m.querySelector('[data-x]').onclick = () => m.remove();
      f('title').focus();
      m.querySelector('[data-save]').onclick = async () => {
        const ad = f('all_day').checked;
        const data = {
          title: f('title').value,
          all_day: ad,
          start: ad ? f('start_d').value : f('start_dt').value,
          end: ad ? f('end_d').value : f('end_dt').value,
          repeat_until: f('repeat').checked ? f('repeat_until').value : null,
          location: f('location').value,
          group_filter: f('group_filter').value,
          color: colorSel || null,
          description: f('description').value,
          tz: TZ,
        };
        if (!data.title.trim()) { toast(_('Please enter a title.'), 'error'); return; }
        try {
          await api(`/api/courses/${opts.courseId}/events${isNew ? '' : `/${ev.id}`}`,
            { method: isNew ? 'POST' : 'PUT', body: JSON.stringify(data) });
          m.remove();
          if (isNew) { st.anchor = ad ? fromKey(data.start) : new Date(data.start); }
          load();
        } catch (err) { toast(err.message, 'error'); }
      };
    }

    async function openFeed() {
      let token;
      try { token = (await api('/api/calendar/feed-token')).token; } catch (err) { toast(err.message, 'error'); return; }
      const m = modal(`
        <h3 class="text-lg font-semibold text-gray-800">${_('Subscribe to calendar')}</h3>
        <p class="text-xs text-gray-500 mt-1">${_('Subscribe to the link as an internet calendar in Outlook, Google Calendar, Apple Calendar or similar. It contains the events (incl. group filter) of the selected courses and updates automatically. The link is secret — do not share it.')}</p>
        <label class="!flex items-center gap-1 cursor-pointer mt-3"><input type="checkbox" name="all" checked> <b>${_('All my courses')}</b> <span class="text-gray-400">(${_('including future ones')})</span></label>
        <div class="cal-fc cal-scroll pl-5" style="max-height:11rem">${opts.courses.map((c) => `<label class="!flex items-center gap-1 cursor-pointer !my-0.5"><input type="checkbox" value="${c.id}" checked> ${esc(c.name)}</label>`).join('')}</div>
        <label>${_('Subscription link')}</label>
        <div class="flex gap-1"><input type="text" name="url" readonly class="font-mono !text-xs"><button class="cal-btn" data-copy>${_('Copy')}</button></div>
        <label>${_('Add directly')}</label>
        <div class="flex gap-1 flex-wrap">
          <a class="cal-btn" target="_blank" rel="noopener" data-app="google">${_('Google Calendar')}</a>
          <a class="cal-btn" target="_blank" rel="noopener" data-app="o365">Outlook (Uni/Microsoft 365)</a>
          <a class="cal-btn" target="_blank" rel="noopener" data-app="outlook">Outlook.com</a>
          <a class="cal-btn" data-app="webcal" title="${_('Opens the default calendar app (e.g. Apple Calendar, Outlook desktop) — only if the operating system has one registered')}">${_('Calendar app (webcal)')}</a>
        </div>
        <p class="text-xs text-gray-400 mt-1">${_('Other apps (e.g. Thunderbird, Android): copy the link and subscribe to it there as an internet/network calendar.')}</p>
        <div class="flex items-center justify-between gap-2 mt-4 flex-wrap">
          <button class="text-xs text-red-600 hover:underline" data-regen title="${_('All previous subscription links become invalid')}">${_('Generate new link')}</button>
          <span class="flex gap-2">
            <button class="px-3 py-1.5 text-sm text-white bg-blue-600 rounded-md hover:bg-blue-700" data-x>${_('Done')}</button>
          </span>
        </div>`);
      const all = m.querySelector('[name=all]');
      const boxes = [...m.querySelectorAll('.cal-fc input')];
      const upd = () => {
        boxes.forEach((b) => { b.disabled = all.checked; if (all.checked) b.checked = true; });
        const ids = boxes.filter((b) => b.checked).map((b) => b.value);
        const url = `${location.origin}/calendar/${token}.ics${all.checked ? '' : `?courses=${ids.join(',')}`}`;
        m.querySelector('[name=url]').value = url;
        const webcal = url.replace(/^https?:/, 'webcal:'), enc = encodeURIComponent;
        const links = {
          google: `https://calendar.google.com/calendar/r?cid=${enc(webcal)}`,
          o365: `https://outlook.office.com/calendar/0/addfromweb?url=${enc(url)}&name=AICampus`,
          outlook: `https://outlook.live.com/calendar/0/addfromweb?url=${enc(url)}&name=AICampus`,
          webcal,
        };
        m.querySelectorAll('[data-app]').forEach((a) => (a.href = links[a.dataset.app]));
      };
      all.onchange = upd; boxes.forEach((b) => (b.onchange = upd)); upd();
      m.querySelector('[data-x]').onclick = () => m.remove();
      m.querySelector('[data-copy]').onclick = async () => {
        const inp = m.querySelector('[name=url]');
        try { await navigator.clipboard.writeText(inp.value); toast(_('Link copied.'), 'success'); }
        catch { inp.select(); document.execCommand('copy'); }
      };
      m.querySelector('[data-regen]').onclick = async () => {
        if (!confirm(_('Generate a new link? All previous subscription links will then stop working.'))) return;
        try { token = (await api('/api/calendar/feed-token', { method: 'POST' })).token; upd(); toast(_('New link generated.'), 'success'); }
        catch (err) { toast(err.message, 'error'); }
      };
    }

    // Dashboard: Hover über Kurs-Chip/Termin hebt diesen Kurs zusätzlich hervor
    if (!opts.courseId && matchMedia('(hover: hover)').matches) {
      const highlight = (cid) => { if (cid !== hl) { hl = cid; dim(); } };
      el.addEventListener('mouseover', (e) => highlight(e.target.closest('[data-cid]')?.dataset.cid || null));
      el.addEventListener('mouseleave', () => highlight(null));
    }

    // Liste: ‹ › springt zum vorherigen/nächsten Tag
    function scrollDay(dir) {
      const box = body.querySelector('.cal-scroll');
      if (!box) return;
      pinToday = false;
      const tops = [...box.querySelectorAll('.cal-day')].map((h) => Math.max(0, h.offsetTop - 4));
      const y = box.scrollTop;
      const t = dir > 0 ? tops.find((x) => x > y + 2) : tops.filter((x) => x < y - 2).pop();
      box.scrollTo({ top: t ?? (dir > 0 ? box.scrollHeight : 0), behavior: 'smooth' });
    }

    el.addEventListener('click', (e) => {
      const b = e.target.closest('[data-a]');
      if (!b || !el.contains(b) || body.contains(b)) return;
      const a = b.dataset.a;
      if (a === 'new') return openEditor(null);
      if (a === 'feed') return openFeed();
      if (st.view === 'list') return a === 'today' ? scrollToday() : scrollDay(a === 'next' ? 1 : -1);
      if (a === 'today') st.anchor = new Date();
      else {
        const dir = a === 'next' ? 1 : -1;
        if (st.view === 'week') st.anchor = addDays(st.anchor, 7 * dir);
        else st.anchor = new Date(st.anchor.getFullYear(), st.anchor.getMonth() + dir, 1);
      }
      load();
    });

    // Live-Update (content-live.js): Änderungen via MCP/anderen Tab → still nachladen
    if (window.aicampusWatchContent) {
      const ids = new Set([opts.courseId, ...opts.courses.map((c) => c.id)].filter(Boolean));
      ids.forEach((cid) => window.aicampusWatchContent(cid, (d) => {
        if (d.entity_type !== 'calendar' && !d.resync) return;
        if (opts.courseId && cid !== opts.courseId && !st.overlay) return;
        load();
      }));
    }

    renderOpts();
    load();
    return { reload: load };
  }

  window.mountCalendar = mountCalendar;
})();
