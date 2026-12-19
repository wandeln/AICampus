/*
 * @task_applet:{id} — interaktive Applet-Aufgabe in Skript/Folien.
 *
 * Analog zu @task_mc: (task-mc.js): Der Renderer setzt
 * <div class="aicampus-taskapplet" data-task-id> um die normale Aufgaben-Box
 * (Fallback für Druck/Export/Fehler) und ruft danach hydrate(root) auf.
 * Das Applet läuft über AppletTask (applet-task.js) als Aufgaben-Host:
 * - Student: Einreichungen werden gespeichert (wie auf der Aufgabenseite);
 *   nach dem Einreichen Motivations-Popup mit Feedback (motivation.js),
 *   erneut öffnen per Klick auf die Punkte oben rechts.
 * - Tutor/Prof: Test-Modus (Einreichungen werden nicht gespeichert) +
 *   „📊 Live“: Punkte-Histogramm aus live-applet-stats (Polling, optional
 *   nach Gruppe gefiltert) — analog zur Antwortverteilung bei @task_mc.
 */
(function () {
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isStatic = () =>
    /print-pdf/.test(location.search) || /\/(print|html)$/.test(location.pathname);
  const md = (el, text) => {
    el.textContent = text || "";
    if (text && typeof renderMarkdown === "function") renderMarkdown(text, el).catch(() => {});
  };

  // Daten-Cache (Editor-Preview rendert bei jedem Tippen neu)
  const TTL = 15000;
  const cache = new Map();  // taskId → { at, promise }
  function load(id) {
    const c = cache.get(id);
    if (c && Date.now() - c.at < TTL) return c.promise;
    const promise = fetch(`/api/student/tasks/${id}/applet-inline`, { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)));
    promise.catch(() => cache.delete(id));
    cache.set(id, { at: Date.now(), promise });
    return promise;
  }
  const invalidate = (id) => (id == null ? cache.clear() : cache.delete(String(id)));  // ohne id: alle (resync)
  const POLL = 5000;
  const liveStates = new Map();  // taskId → {live, group, stats} (überlebt Neuaufbau)
  const refit = (w) => window.aicampusRefitSlideOf && w.isConnected && window.aicampusRefitSlideOf(w);

  function hydrate(root) {
    if (isStatic() || !window.AppletTask) return;
    root.querySelectorAll(".aicampus-taskapplet[data-task-id]:not([data-hydrated])").forEach((el) => {
      el.dataset.hydrated = "1";
      load(el.dataset.taskId)
        .then((d) => { if (d.applet_src) build(el, d); })
        .catch(() => { /* Fallback-Box bleibt */ });
    });
  }

  function build(el, d) {
    const hidden = d.is_tutor && d.is_visible === false;  // Auge → freischalten (markdown-renderer.js)
    const w = document.createElement("div");
    w.className = "tmc" + (hidden ? " tmc-hidden" : "");
    w.innerHTML =
      `<div class="tmc-head"><span aria-hidden="true">🎮</span>` +
      (hidden && typeof taskUnhideBtn === "function" ? taskUnhideBtn(d.id) : "") +
      `<a class="tmc-title tex-title aicampus-xref" href="/courses/${d.course_id}/tasks/${d.id}">${esc(d.title)}</a>` +
      `<span class="tmc-meta"></span>` +
      (d.is_tutor
        ? `<input type="text" class="tmc-btn tmc-group" placeholder="${_("Group, e.g. G-1")}"` +
          ` title="${_("Filter live statistics by group (annotation) — empty = all")}">` +
          `<button type="button" class="tmc-btn tmc-live" title="${_("Show live points distribution")}">📊 ${_("Live")}</button>`
        : "") +
      `</div>` +
      (d.description ? `<div class="tmc-desc"></div>` : "") +
      `<div class="tapp-frame"></div>` +
      (d.is_tutor ? `<div class="tapp-stats" hidden></div>` : "");
    el.replaceChildren(w);
    if (d.description) md(w.querySelector(".tmc-desc"), d.description);
    // Tasten/Wischgesten nicht an reveal.js durchreichen (würden die Folie wechseln)
    ["keydown", "touchstart", "touchmove"].forEach((ev) =>
      w.addEventListener(ev, (e) => e.stopPropagation()));

    const left = () => (d.max_attempts == null ? null : Math.max(d.max_attempts - d.attempts_used, 0));
    const mode = () => (!d.deadline_expired && !d.course_archived && left() !== 0 ? "solve" : "practice");
    const showStatus = () => {
      let meta = _("{n} pts", { n: d.max_points });
      if (d.last) {
        meta = `<button type="button" class="tapp-last ${d.last.points >= d.max_points ? "tmc-good" : ""}"` +
          ` title="${_("Show feedback of the last submission")}">${_("{n}/{max} pts", { n: d.last.points, max: d.max_points })}</button>`;
      }
      if (!d.is_tutor && d.max_attempts != null) meta += " · " + _("Attempt {n}/{max}", { n: d.attempts_used, max: d.max_attempts });
      if (!d.is_tutor && d.course_archived) meta += " · 🗄️ " + _("Course archived");
      else if (!d.is_tutor && d.deadline_expired) meta += " · ⏰ " + _("Deadline expired");
      w.querySelector(".tmc-meta").innerHTML = meta;
      w.querySelector(".tapp-last")?.addEventListener("click", () => popup(false));
    };
    // Ergebnis + Feedback als Popup (Box behält ihre Größe); animate: Partikel
    const popup = (animate) => window.AICampusMotivation && AICampusMotivation.show({
      points: d.last.points, maxPoints: d.max_points, feedback: d.last.feedback, animate,
    });
    showStatus();

    const box = w.querySelector(".tapp-frame");
    // Applet-Datei live geändert → Cache-Bust (content-live.js: aicampusMediaBusts)
    const fname = d.applet_src.split("#")[0].split("/").pop();
    const bust = (window.aicampusMediaBusts || {})[fname];
    const src = bust ? d.applet_src.replace(/(#|$)/, `?v=${bust}$1`) : d.applet_src;
    if (d.is_tutor) {
      AppletTask.mount(box, src, { title: d.title, ...AppletTask.testConfig(() => d.max_points) });
      wireLive(w, d);
      return;
    }
    let t0 = Date.now();
    AppletTask.mount(box, src, {
      title: d.title,
      stateCtx: `task:${d.id}`,  // Arbeitsstand (geteilt mit der Aufgabenseite)
      info: () => ({ mode: mode(), attemptsLeft: left(), maxPoints: d.max_points }),
      onSubmit: async (r) => {
        const res = await fetch(`/api/student/tasks/${d.id}/submit`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({ applet_result: r, solve_time_seconds: (Date.now() - t0) / 1000 }),
        });
        const j = await res.json().catch(() => ({}));
        if (!res.ok) {
          if (window.showToast) showToast(j.detail || _("Submission failed."), "error");
          throw new Error(j.detail || _("Submission failed."));
        }
        t0 = Date.now();
        d.attempts_used += 1;
        d.last = { points: j.points, feedback: j.comment || "" };
        showStatus();
        popup(true);
        if (typeof invalidateCourseRefMap === "function") invalidateCourseRefMap();  // Punkte in @task:-Karten
        return { points: j.points, maxPoints: d.max_points, attemptsLeft: left(), mode: mode() };
      },
    });
  }

  // ── Tutor: Live-Punkteverteilung ──────────────────────────────────
  function wireLive(w, d) {
    const id = String(d.id);
    if (!liveStates.has(id)) liveStates.set(id, { live: false, group: "", stats: null });
    const st = liveStates.get(id);
    const group = w.querySelector(".tmc-group");
    group.value = st.group;
    w.querySelector(".tmc-live").addEventListener("click", () => {
      st.live = !st.live; renderStats(w, st); if (st.live) poll(w, d, st);
    });
    let t;
    group.addEventListener("input", () => {
      clearTimeout(t);
      t = setTimeout(() => {
        st.group = group.value.trim(); st.stats = null; renderStats(w, st); loadStats(w, d, st);
      }, 300);
    });
    renderStats(w, st);
    if (st.live) poll(w, d, st);
  }

  // pollt, solange Live an und Widget im DOM; abgefragt nur, wenn sichtbar
  function poll(w, d, st) {
    if (w._tappPoll) return;
    const tick = async () => {
      if (w.isConnected) w._tappSeen = true;
      if (!st.live || (w._tappSeen && !w.isConnected)) { w._tappPoll = null; return; }
      if (w.isConnected && !document.hidden && w.offsetParent !== null) await loadStats(w, d, st);
      w._tappPoll = setTimeout(tick, POLL);
    };
    w._tappPoll = setTimeout(tick, 0);
  }

  async function loadStats(w, d, st) {
    const group = st.group;
    const qs = new URLSearchParams({ task_id: d.id });
    if (group) qs.set("annotation_filter", group);
    let stats;
    try {
      const r = await fetch(`/api/courses/${d.course_id}/live-applet-stats?${qs}`, { credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      stats = r.ok ? j : { error: j.detail || _("Statistics not available") };
    } catch (e) {
      stats = { error: _("Statistics not available") };
    }
    if (st.group !== group) return;  // Gruppe inzwischen gewechselt → veraltet
    st.stats = stats;
    if (w.isConnected) renderStats(w, st);
  }

  function renderStats(w, st) {
    const s = st.live ? st.stats : null;
    const box = w.querySelector(".tapp-stats");
    const h0 = w.offsetHeight;
    w.querySelector(".tmc-live").classList.toggle("tmc-active", st.live);
    w.classList.toggle("tmc-live-on", st.live);  // Gruppen-Feld nur im Live-Modus
    const info = !s ? _("loading …")
      : s.error ? s.error
      : s.available ? _("{n}/{m} submitted", { n: s.submitted, m: s.count }) + (s.avg != null ? " · " + _("Ø {avg} · median {median} pts", { avg: s.avg, median: s.median }) : "")
      : st.group ? _("No participants in this group") : _("No participants yet");
    box.hidden = !st.live;
    if (!box.hidden) {
      const max = Math.max(1, ...((s && s.bins) || [0]));
      box.innerHTML = `<div class="tmc-info">${esc(info)}</div>` + (!(s && s.available) ? "" : `<div class="tapp-hist">` + s.bins.map((n, i) =>
        `<div class="tapp-col" title="${esc(s.labels[i])}: ${n}">` +
        `<span class="tapp-n">${n || ""}</span>` +
        `<span class="tapp-barw"><i style="height:${(n / max) * 100}%"></i></span>` +
        `<span class="tapp-x">${esc(s.labels[i])}</span></div>`).join("") +
        `</div><div class="tapp-axis">${s.max_points <= 20 ? _("Points (last submission)") : _("Share of points (last submission)")}</div>`);
    }
    if (w.offsetHeight !== h0) refit(w);
  }

  window.aicampusTaskApplet = { hydrate, invalidate };
})();
