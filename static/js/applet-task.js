// ─── Applet host: per-user state + task mode ────────────────────────────
// Counterpart to the injected applet API (window.AICampus, main.py). Applies to
// ALL iframe.aicampus-applet on the page (script, slides, tasks, studio).
//   Applet → Host: aicampus-task-hello / aicampus-state-load {id} /
//                  aicampus-state-save {state} / aicampus-task-submit {id, points, feedback, state?}
//   Host → Applet: aicampus-task-init {task} / aicampus-reply {id, …|error}
// State: stored per user, applet file and ctx (/api/student/courses/…/applet-state);
// ctx = "task:<id>" (cfg.stateCtx) or the parameter hash of the applet URL.
// Without a server mapping (srcdoc, test, no login) only in memory.
// AppletTask.mount(container, src, cfg) creates a task iframe:
//   cfg.info() → {mode: "solve"|"practice"|"review", maxPoints, attemptsLeft}
//   cfg.stateCtx   — ctx for the work state (e.g. "task:12")
//   cfg.state      — review: state of the submission (loadState returns it, save = no-op)
//   cfg.memoryState — true: state only in memory (test preview)
//   cfg.onSubmit({points, feedback, state}) → Promise {points, maxPoints, attemptsLeft, mode}
(function () {
  const SAVE_DELAY = 1000;
  const cache = new Map();    // key → last known state
  const pending = new Map();  // key → {timer, url, state}
  const dead = new Set();     // keys without server access (401/403/404)

  function post(f, msg) {
    try { f.contentWindow.postMessage(msg, "*"); } catch (e) { /* iframe gone */ }
  }
  function sendInit(f) {
    if (f.__appletTask) post(f, { source: "aicampus-task-init", task: f.__appletTask.info() });
  }
  function frameOf(win) {
    return [...document.querySelectorAll("iframe.aicampus-applet")].find((f) => f.contentWindow === win);
  }
  function isReview(f) {
    const cfg = f.__appletTask;
    return !!(cfg && cfg.info().mode === "review");
  }

  // Server target of the state: {key, url} or null (memory only)
  function stateTarget(f) {
    const cfg = f.__appletTask || {};
    if (cfg.memoryState || !f.getAttribute("src")) return null;
    let u;
    try { u = new URL(f.getAttribute("src"), location.href); } catch (e) { return null; }
    const m = u.origin === location.origin && u.pathname.match(/^\/media\/(\d+)\/([A-Za-z0-9._-]+\.html?)$/i);
    if (!m) return null;
    const ctx = cfg.stateCtx != null ? String(cfg.stateCtx) : decodeURIComponent(u.hash.slice(1));
    const url = `/api/student/courses/${m[1]}/applet-state/${m[2]}?ctx=${encodeURIComponent(ctx)}`;
    return { key: url, url };
  }

  async function loadState(f) {
    if (isReview(f)) return f.__appletTask.state ?? null;
    const t = stateTarget(f);
    if (!t) return f.__mem ?? null;
    if (cache.has(t.key)) return cache.get(t.key);
    if (dead.has(t.key)) return null;
    try {
      const r = await fetch(t.url, { credentials: "same-origin" });
      if (!r.ok) { dead.add(t.key); return null; }
      const state = (await r.json()).state ?? null;
      if (!cache.has(t.key)) cache.set(t.key, state);  // saved in the meantime → newer wins
      return cache.get(t.key);
    } catch (e) {
      return null;
    }
  }

  function put(url, state, keepalive) {
    return fetch(url, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ state }),
      credentials: "same-origin",
      keepalive: !!keepalive,
    }).then((r) => { if (!r.ok) console.warn("Applet-State nicht gespeichert:", r.status); })
      .catch(() => { /* offline → next save */ });
  }
  function flush(keepalive) {
    for (const [key, p] of pending) {
      clearTimeout(p.timer);
      pending.delete(key);
      put(p.url, p.state, keepalive);
    }
  }

  function saveState(f, state) {
    if (isReview(f)) return;
    const t = stateTarget(f);
    if (!t) { f.__mem = state; return; }
    cache.set(t.key, state);
    if (dead.has(t.key)) return;
    const p = pending.get(t.key);
    if (p) clearTimeout(p.timer);
    pending.set(t.key, {
      url: t.url, state,
      timer: setTimeout(() => { pending.delete(t.key); put(t.url, state); }, SAVE_DELAY),
    });
  }
  function currentState(f) {
    const t = stateTarget(f);
    return t ? (cache.get(t.key) ?? null) : (f.__mem ?? null);
  }

  addEventListener("pagehide", () => flush(true));
  document.addEventListener("visibilitychange", () => { if (document.hidden) flush(true); });

  window.addEventListener("message", async (e) => {
    const d = e.data;
    if (!d || typeof d.source !== "string") return;
    if (!/^aicampus-(task-hello|task-submit|state-load|state-save)$/.test(d.source)) return;
    const f = frameOf(e.source);
    if (!f) return;
    const reply = (m) => post(f, { source: "aicampus-reply", id: d.id, ...m });
    if (d.source === "aicampus-task-hello") { sendInit(f); return; }
    if (d.source === "aicampus-state-load") { reply({ state: await loadState(f) }); return; }
    if (d.source === "aicampus-state-save") { saveState(f, d.state ?? null); return; }

    const cfg = f.__appletTask;
    if (!cfg || !cfg.onSubmit || cfg.info().mode !== "solve") {
      reply({ error: _("Submitting is not possible here.") });
      return;
    }
    if (cfg.busy) { reply({ error: _("A submission is already in progress.") }); return; }
    cfg.busy = true;
    try {
      const state = d.state !== undefined ? d.state : currentState(f);
      reply(await cfg.onSubmit({ points: d.points, feedback: d.feedback, state }));
    } catch (err) {
      reply({ error: (err && err.message) || _("Submission failed.") });
    } finally {
      cfg.busy = false;
    }
  });

  window.AppletTask = {
    /** Create an applet iframe in container and register it as task host. */
    mount(container, src, cfg) {
      const f = document.createElement("iframe");
      f.className = "aicampus-applet";
      f.setAttribute("sandbox", "allow-scripts");
      if (cfg.lazy) f.loading = "lazy";
      f.title = cfg.title || "Applet";
      f.__appletTask = cfg;
      f.addEventListener("load", () => sendInit(f));
      f.src = src;
      container.replaceChildren(f);
      return f;
    },
    /** Attach host config to an existing iframe (e.g. studio preview). */
    attach(f, cfg) {
      f.__appletTask = cfg;
      f.addEventListener("load", () => sendInit(f));
    },
    /** Review view of a submission (read-only, with the submitted state). */
    review(container, src, state, maxPoints) {
      return this.mount(container, src, {
        title: _("Submission"), lazy: true, state,
        info: () => ({ mode: "review", maxPoints, attemptsLeft: 0 }),
      });
    },
    /** Test host (studio/tutor editor): only display submissions, do not save. */
    testConfig(getMaxPoints) {
      return {
        memoryState: true,
        info: () => ({ mode: "solve", maxPoints: getMaxPoints(), attemptsLeft: null, test: true }),
        onSubmit: async (r) => {
          const maxPoints = getMaxPoints();
          const points = Math.round(Number(r.points) * 10) / 10;
          if (!(points >= 0 && points <= maxPoints)) throw new Error(_("points must be between 0 and {max}.", { max: maxPoints }));
          if (window.showToast) {
            showToast("🧪 " + _("Test submission (not saved): {points} / {max} points", { points, max: maxPoints }) +
              (r.feedback ? ` — ${String(r.feedback).slice(0, 200)}` : ""), "info");
          }
          console.info("Applet-Test-Einreichung", r);
          return { points, maxPoints, attemptsLeft: null, mode: "solve" };
        },
      };
    },
  };
})();
