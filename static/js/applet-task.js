// ─── Applet-Host: State pro User + Aufgaben-Modus ────────────────────────
// Gegenstück zur injizierten Applet-API (window.AICampus, main.py). Gilt für
// ALLE iframe.aicampus-applet der Seite (Skript, Folien, Aufgaben, Studio).
//   Applet → Host: aicampus-task-hello / aicampus-state-load {id} /
//                  aicampus-state-save {state} / aicampus-task-submit {id, points, feedback, state?}
//   Host → Applet: aicampus-task-init {task} / aicampus-reply {id, …|error}
// State: pro User, Applet-Datei und ctx gespeichert (/api/student/courses/…/applet-state);
// ctx = "task:<id>" (cfg.stateCtx) oder der Parameter-Hash der Applet-URL.
// Ohne Server-Zuordnung (srcdoc, Test, kein Login) nur im Speicher.
// AppletTask.mount(container, src, cfg) erzeugt ein Aufgaben-Iframe:
//   cfg.info() → {mode: "solve"|"practice"|"review", maxPoints, attemptsLeft}
//   cfg.stateCtx   — ctx für den Arbeitsstand (z. B. "task:12")
//   cfg.state      — review: State der Abgabe (loadState liefert ihn, save = No-op)
//   cfg.memoryState — true: State nur im Speicher (Test-Vorschau)
//   cfg.onSubmit({points, feedback, state}) → Promise {points, maxPoints, attemptsLeft, mode}
(function () {
  const SAVE_DELAY = 1000;
  const cache = new Map();    // key → zuletzt bekannter State
  const pending = new Map();  // key → {timer, url, state}
  const dead = new Set();     // keys ohne Server-Zugriff (401/403/404)

  function post(f, msg) {
    try { f.contentWindow.postMessage(msg, "*"); } catch (e) { /* Iframe weg */ }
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

  // Server-Ziel des States: {key, url} oder null (nur Speicher)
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
      if (!cache.has(t.key)) cache.set(t.key, state);  // inzwischen gespeichert → neuer gewinnt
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
      .catch(() => { /* offline → nächster Save */ });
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
    /** Applet-Iframe in container erzeugen und als Aufgaben-Host anmelden. */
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
    /** Host-Config an ein bestehendes Iframe hängen (z. B. Studio-Vorschau). */
    attach(f, cfg) {
      f.__appletTask = cfg;
      f.addEventListener("load", () => sendInit(f));
    },
    /** Review-Ansicht einer Abgabe (read-only, mit dem eingereichten State). */
    review(container, src, state, maxPoints) {
      return this.mount(container, src, {
        title: _("Submission"), lazy: true, state,
        info: () => ({ mode: "review", maxPoints, attemptsLeft: 0 }),
      });
    },
    /** Test-Host (Studio/Tutor-Editor): Einreichungen nur anzeigen, nicht speichern. */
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
