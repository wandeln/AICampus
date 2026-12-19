/*
 * @task_mc:{id} — interactive multiple-choice task in script/slides.
 *
 * The renderer (markdown-renderer.js) wraps the normal task box in <div class="aicampus-taskmc"
 * data-task-id> (fallback for print/export/
 * errors) and then calls aicampusTaskMc.hydrate(root).
 *
 * - One question visible, paging via ‹ › / dots (all questions sit in the
 *   same grid cell → height = tallest question, the slide does not jump).
 * - Student: answer + submit (POST /api/student/tasks/{id}/submit),
 *   then result per question, "Try again" as long as allowed.
 * - Tutor/Prof: "📊 Live" (answer distribution from live-mc-stats, polling
 *   while visible) and "✓ Resolve" per question (default: hidden).
 * State (question, selection, toggles) survives re-renders (map per task).
 */
(function () {
  const TTL = 15000;      // data cache (editor preview re-renders on every keystroke)
  const POLL = 5000;      // live statistics
  const cache = new Map();   // taskId → { at, promise }
  const states = new Map();  // taskId → widget state
  let uid = 0;
  const ICONS = window.AICAMPUS_ICONS || {};  // standard chevrons (partials/icons.html, base.html)

  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const toast = (msg, type) => (window.showToast ? window.showToast(msg, type) : alert(msg));
  // Print/PDF/HTML export: keep the static task box
  const isStatic = () =>
    /print-pdf/.test(location.search) || /\/(print|html)$/.test(location.pathname);

  function load(id, force) {
    const c = cache.get(id);
    if (!force && c && Date.now() - c.at < TTL) return c.promise;
    const promise = fetch(`/api/student/tasks/${id}/mc-inline`, { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)));
    promise.catch(() => cache.delete(id));
    cache.set(id, { at: Date.now(), promise });
    return promise;
  }

  function stateFor(id) {
    if (!states.has(id)) {
      states.set(id, { qi: 0, answers: {}, retry: false, live: false, reveal: new Set(), t0: null });
    }
    return states.get(id);
  }

  function mdRender(el, text) {
    el.textContent = text || "";
    if (text && typeof renderMarkdown === "function") return renderMarkdown(text, el).catch(() => {});
    return Promise.resolve();
  }

  // Slides: height changed after the initial auto-fit → re-fit (slides.js)
  const refit = (w) => window.aicampusRefitSlideOf && w.isConnected && window.aicampusRefitSlideOf(w);

  function hydrate(root) {
    if (isStatic()) return;
    root.querySelectorAll(".aicampus-taskmc[data-task-id]:not([data-hydrated])").forEach((el) => {
      el.dataset.hydrated = "1";
      load(el.dataset.taskId).then((d) => build(el, d)).catch(() => { /* fallback box stays */ });
    });
  }

  // ── Build ─────────────────────────────────────────────────────────
  function build(el, d) {
    const st = stateFor(String(d.id));
    const qs = d.questions || [];
    if (!qs.length) return;
    if (st.qi >= qs.length) st.qi = 0;
    const res = !d.is_tutor && !st.retry ? d.last_result : null;
    const canSubmit = !d.is_tutor && !d.deadline_expired && !d.course_archived &&
      (d.max_attempts == null || d.attempts_used < d.max_attempts);
    const name = "tmc" + (++uid);

    let meta = _("{n} P", { n: d.max_points });
    if (res) meta = `<b class="${res.total >= res.total_max ? "tmc-good" : ""}">${_("{n}/{m} P", { n: res.total, m: res.total_max })}</b>`;
    if (!d.is_tutor && d.max_attempts != null) meta += " · " + _("Attempt {n}/{m}", { n: d.attempts_used, m: d.max_attempts });

    const panes = qs.map((q, qi) => {
      const rq = res && res.questions ? res.questions[qi] : null;
      let opts;
      if (d.is_tutor) {
        opts = q.options.map((o, oi) =>
          `<div class="tmc-opt" data-oi="${oi}"><span class="tmc-mark"></span><span class="tmc-otext"></span>` +
          `<span class="tmc-stat"><span class="tmc-bar"><i></i></span><span class="tmc-votes"></span></span></div>`).join("");
      } else if (rq) {
        opts = rq.options.map((o) => {
          const fb = o.feedback || (o.status === "tn" ? "" : (o.correct ? _("Correct") : _("Wrong")));
          const showFb = rq.multi_select ? !!fb : o.selected;
          return `<div class="tmc-opt tmc-st-${o.status}"><input type="${rq.multi_select ? "checkbox" : "radio"}"` +
            `${o.selected ? " checked" : ""} disabled tabindex="-1"><div class="tmc-ocol"><span class="tmc-otext"></span>` +
            (showFb ? `<div class="tmc-fb"></div>` : "") + `</div></div>`;
        }).join("");
      } else {
        opts = q.options.map((text, oi) => {
          const orig = q.order && q.order[oi] != null ? q.order[oi] : oi;
          const checked = (st.answers[qi] || []).includes(orig);
          return `<label class="tmc-opt tmc-choice${checked ? " tmc-sel" : ""}"><input type="${q.multi_select ? "checkbox" : "radio"}"` +
            ` name="${name}-${qi}" value="${orig}"${checked ? " checked" : ""}${canSubmit ? "" : " disabled"}>` +
            `<span class="tmc-otext"></span></label>`;
        }).join("");
      }
      const head = _("Question {n}/{m}", { n: qi + 1, m: qs.length }) + " · " + _("{n} P", { n: q.points }) + (q.multi_select ? " · " + _("multiple possible") : "") +
        (rq ? (rq.correct ? " · ✅" : " · ❌") : "");
      return `<div class="tmc-pane${qi === st.qi ? " tmc-on" : ""}" data-qi="${qi}">` +
        `<div class="tmc-qhead">${head}</div><div class="tmc-qtext"></div><div class="tmc-opts">${opts}</div></div>`;
    }).join("");

    const nav = qs.length > 1
      ? `<button type="button" class="tmc-btn tmc-prev" title="${_("Previous question")}">${ICONS.chevronLeft || "‹"}</button>` +
        `<span class="tmc-dots">${qs.map((_q, i) => `<button type="button" class="tmc-dot" data-qi="${i}" title="${_("Question {n}", { n: i + 1 })}"></button>`).join("")}</span>` +
        `<button type="button" class="tmc-btn tmc-next" title="${_("Next question")}">${ICONS.chevronRight || "›"}</button>`
      : "";
    let actions = "";
    if (d.is_tutor) {
      actions =
        `<span class="tmc-info"></span>` +
        `<input type="text" class="tmc-btn tmc-group" placeholder="${_("Group, e.g. TG-1")}" value="${esc(st.group || "")}"` +
        ` title="${_("Filter live statistics by group (annotation) — empty = all")}">` +
        `<button type="button" class="tmc-btn tmc-live" title="${_("Show answer distribution live")}">📊 ${_("Live")}</button>` +
        `<button type="button" class="tmc-btn tmc-reveal" title="${_("Show the correct answers to this question")}">✓ ${_("Reveal")}</button>`;
    } else if (res) {
      actions = canSubmit ? `<button type="button" class="tmc-btn tmc-primary tmc-retry">🔄 ${_("Try again")}</button>` : "";
    } else if (canSubmit) {
      actions = `<span class="tmc-info"></span><button type="button" class="tmc-btn tmc-primary tmc-submit">📤 ${_("Submit")}</button>`;
    } else {
      actions = `<span class="tmc-info">${d.course_archived ? "🗄️ " + _("Course archived") : d.deadline_expired ? "⏰ " + _("Deadline expired") : _("No attempts left")}</span>`;
    }

    // Fresh element per build → no stacked listeners/polls
    const hidden = d.is_tutor && d.is_visible === false;  // eye → unlock (markdown-renderer.js)
    const w = document.createElement("div");
    w.className = "tmc" + (hidden ? " tmc-hidden" : "");
    w.innerHTML =
      `<div class="tmc-head"><span aria-hidden="true">🎯</span>` +
      (hidden && typeof taskUnhideBtn === "function" ? taskUnhideBtn(d.id) : "") +
      `<a class="tmc-title tex-title aicampus-xref" href="/courses/${d.course_id}/tasks/${d.id}">${esc(d.title)}</a>` +
      `<span class="tmc-meta">${meta}</span></div>` +
      (d.description ? `<div class="tmc-desc"></div>` : "") +
      `<div class="tmc-qs">${panes}</div>` +
      `<div class="tmc-foot">${nav}<span class="tmc-spacer"></span>${actions}</div>`;
    el.replaceChildren(w);

    // Markdown/LaTeX in task text, questions, options, feedback
    const renders = [];
    const md = (target, text) => renders.push(mdRender(target, text));
    if (d.description) md(w.querySelector(".tmc-desc"), d.description);
    w.querySelectorAll(".tmc-pane").forEach((pane, qi) => {
      const q = qs[qi];
      md(pane.querySelector(".tmc-qtext"), q.question);
      const rq = res && res.questions ? res.questions[qi] : null;
      pane.querySelectorAll(".tmc-opt").forEach((row, oi) => {
        if (rq) {
          const o = rq.options[oi];
          md(row.querySelector(".tmc-otext"), o.text);
          const fbEl = row.querySelector(".tmc-fb");
          if (fbEl) md(fbEl, o.feedback || (o.correct ? _("Correct") : _("Wrong")));
        } else {
          md(row.querySelector(".tmc-otext"), d.is_tutor ? q.options[oi].text : q.options[oi]);
        }
      });
    });

    wire(w, el, d, st);
    update(w, d, st);
    Promise.all(renders).then(() => { if (w.parentElement === el) { sizer(w); refit(w); } });  // not if rebuilt in the meantime
  }

  // Invisible copy of the box with ALL questions stacked, in the same grid cell
  // as the box (CSS .tmc-sizer): reserves the height of the tallest question —
  // the visible box is only as tall as the current question. Real layout
  // → scales with the slide auto-fit and is measured by it.
  function sizer(w) {
    const el = w.parentElement;
    if (!el) return;
    const c = w.cloneNode(true);
    c.classList.add("tmc-sizer");
    c.setAttribute("aria-hidden", "true");
    c.inert = true;
    // no duplicate IDs/radio groups (a cloned checked radio with the
    // same name would deselect the original), no duplicate applets
    c.querySelectorAll("[id]").forEach((n) => n.removeAttribute("id"));
    c.querySelectorAll("input[name]").forEach((n) => n.removeAttribute("name"));
    c.querySelectorAll("iframe").forEach((f) => {
      const d = document.createElement("div");
      d.style.cssText = f.style.cssText;
      f.replaceWith(d);
    });
    el.querySelectorAll(":scope > .tmc-sizer").forEach((n) => n.remove());
    el.appendChild(c);
  }

  // ── Interaction ────────────────────────────────────────────────────
  function wire(w, el, d, st) {
    const qs = d.questions;
    // Do not pass keys/swipe gestures through to reveal.js (they would change the slide)
    ["keydown", "touchstart", "touchmove"].forEach((ev) =>
      w.addEventListener(ev, (e) => e.stopPropagation()));
    const go = (qi) => { st.qi = (qi + qs.length) % qs.length; update(w, d, st); };
    w.querySelector(".tmc-prev")?.addEventListener("click", () => go(st.qi - 1));
    w.querySelector(".tmc-next")?.addEventListener("click", () => go(st.qi + 1));
    w.querySelectorAll(".tmc-dot").forEach((b) => b.addEventListener("click", () => go(+b.dataset.qi)));

    w.addEventListener("change", (e) => {
      const input = e.target.closest("input");
      if (!input || !input.closest(".tmc-choice")) return;
      const pane = input.closest(".tmc-pane");
      const qi = +pane.dataset.qi;
      st.answers[qi] = [...pane.querySelectorAll("input:checked")].map((i) => +i.value);
      pane.querySelectorAll(".tmc-choice").forEach((l) =>
        l.classList.toggle("tmc-sel", l.querySelector("input").checked));
      if (st.t0 == null) st.t0 = Date.now();
      update(w, d, st);
    });

    w.querySelector(".tmc-submit")?.addEventListener("click", (e) => submit(el, d, st, e.currentTarget));
    w.querySelector(".tmc-retry")?.addEventListener("click", () => {
      st.retry = true; st.answers = {}; st.qi = 0; st.t0 = null; build(el, d);
    });
    w.querySelector(".tmc-live")?.addEventListener("click", () => {
      st.live = !st.live; update(w, d, st); if (st.live) poll(w, d, st);
    });
    let groupTimer;
    w.querySelector(".tmc-group")?.addEventListener("input", (e) => {
      clearTimeout(groupTimer);
      groupTimer = setTimeout(() => {
        st.group = e.target.value.trim(); st.stats = null; update(w, d, st); loadStats(w, d, st);
      }, 300);
    });
    w.querySelector(".tmc-reveal")?.addEventListener("click", () => {
      st.reveal.has(st.qi) ? st.reveal.delete(st.qi) : st.reveal.add(st.qi);
      update(w, d, st);
    });
    if (d.is_tutor && st.live) poll(w, d, st);
  }

  // Visible question, dots, buttons, (tutor) markers + bars
  function update(el, d, st) {
    const outer = el.parentElement || el;  // wrapper (height = box with the tallest question)
    const h0 = outer.offsetHeight;
    _update(el, d, st);
    if (!el.classList.contains("tmc-sizer")) sizer(el);  // keep the copy current (live bars, selection)
    if (outer.offsetHeight !== h0) refit(el);
  }

  function _update(el, d, st) {
    const qs = d.questions;
    el.querySelectorAll(".tmc-pane").forEach((p) => p.classList.toggle("tmc-on", +p.dataset.qi === st.qi));
    el.querySelectorAll(".tmc-dot").forEach((b) => {
      const qi = +b.dataset.qi;
      b.classList.toggle("tmc-on", qi === st.qi);
      b.classList.toggle("tmc-done", !d.is_tutor && (st.answers[qi] || []).length > 0);
    });
    const info = el.querySelector(".tmc-info");
    const submitBtn = el.querySelector(".tmc-submit");
    if (submitBtn) {
      const done = qs.filter((_q, qi) => (st.answers[qi] || []).length).length;
      submitBtn.disabled = done < qs.length;
      info.textContent = _("{n}/{m} answered", { n: done, m: qs.length });
    }
    if (!d.is_tutor) return;

    el.querySelector(".tmc-live").classList.toggle("tmc-active", st.live);
    el.classList.toggle("tmc-live-on", st.live);  // group dropdown only in live mode
    el.querySelector(".tmc-reveal").classList.toggle("tmc-active", st.reveal.has(st.qi));
    const stats = st.live ? st.stats : null;
    if (info) {
      info.textContent = !st.live ? "" : !stats ? _("loading …")
        : stats.error ? stats.error
        : stats.available ? _("{n}/{m} submitted", { n: stats.submitted, m: stats.count })
        : st.group ? _("No participants in the group") : _("No participants yet");
    }
    el.querySelectorAll(".tmc-pane").forEach((pane) => {
      const qi = +pane.dataset.qi;
      const shown = st.reveal.has(qi);
      const sq = stats && stats.available && stats.questions ? stats.questions[qi] : null;
      const maxVotes = sq ? Math.max(1, ...sq.options.map((o) => o.votes)) : 1;
      pane.querySelectorAll(".tmc-opt").forEach((row, oi) => {
        const correct = qs[qi].options[oi].correct;
        row.classList.toggle("tmc-ok", shown && correct);
        row.classList.toggle("tmc-bad", shown && !correct);
        row.querySelector(".tmc-mark").textContent = shown ? (correct ? "✓" : "✗") : "";
        const so = sq && sq.options[oi];
        row.classList.toggle("tmc-has-stat", !!so);
        if (so) {
          row.querySelector(".tmc-bar i").style.width = Math.round(so.votes / maxVotes * 100) + "%";
          row.querySelector(".tmc-votes").textContent = `${so.votes} (${so.pct} %)`;
        }
      });
    });
  }

  // Live statistics: polls while live is on and the widget is in the DOM (slides are
  // possibly attached only after the render → end only after detaching);
  // queried only when visible (Reveal hides other slides).
  function poll(el, d, st) {
    if (el._tmcPoll) return;
    const tick = async () => {
      if (el.isConnected) el._tmcSeen = true;
      if (!st.live || (el._tmcSeen && !el.isConnected)) { el._tmcPoll = null; return; }
      if (el.isConnected && !document.hidden && el.offsetParent !== null) await loadStats(el, d, st);
      el._tmcPoll = setTimeout(tick, POLL);
    };
    el._tmcPoll = setTimeout(tick, 0);
  }

  async function loadStats(el, d, st) {
    const group = st.group || "";
    const qs = new URLSearchParams({ task_id: d.id });
    if (group) qs.set("annotation_filter", group);
    let stats;
    try {
      const r = await fetch(`/api/courses/${d.course_id}/live-mc-stats?${qs}`, { credentials: "same-origin" });
      const j = await r.json().catch(() => ({}));
      stats = r.ok ? j : { error: j.detail || _("Statistics not available") };
    } catch (e) {
      stats = { error: _("Statistics not available") };
    }
    if ((st.group || "") !== group) return;  // group changed in the meantime → stale
    st.stats = stats;
    if (el.isConnected) update(el, d, st);
  }

  async function submit(el, d, st, btn) {
    btn.disabled = true;
    try {
      const r = await fetch(`/api/student/tasks/${d.id}/submit`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({
          mc_answers: d.questions.map((_q, qi) => st.answers[qi] || []),
          solve_time_seconds: st.t0 ? (Date.now() - st.t0) / 1000 : 0,
        }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || _("Submission failed"));
      d.last_result = j.mc_result;
      d.attempts_used += 1;
      cache.delete(String(d.id));
      st.retry = false; st.answers = {}; st.qi = 0; st.t0 = null;
      if (typeof invalidateCourseRefMap === "function") invalidateCourseRefMap();  // points in @task:-cards
      build(el, d);
      // Motivation popup (motivation.js); feedback is color-coded in the box
      if (window.AICampusMotivation && j.points != null) {
        AICampusMotivation.show({
          points: j.points, maxPoints: d.max_points,
          actions: [{ label: _("View result"), primary: true }],
        });
      }
    } catch (e) {
      toast(e.message, "error");
      btn.disabled = false;
    }
  }

  // Live update (content-live.js): changed task → reload on next render
  const invalidate = (id) => (id == null ? cache.clear() : cache.delete(String(id)));  // without id: all (resync)
  window.aicampusTaskMc = { hydrate, invalidate };
})();
