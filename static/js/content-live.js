// ─────────────────────────────────────────────────────────────────────
// Live update: course content changes (via MCP) → the open page
// reloads ONLY the affected content, without a page reload.
//
// Uses the existing user event stream of the bell
// (/api/notifications/stream, see base.html): the event serves only as a
// TRIGGER (course_id + entity_type + entity_id, WITHOUT content) — the
// client fetches the content via the normal API, i.e. permissions
// stay enforced. One shared EventSource per page (aicampusStream, base.html).
//
// Usage (per content page):
//   aicampusWatchContent(courseId, (data) => {
//     // data = { course_id, entity_type, entity_id }
//   });
//   courseId null = all courses of the user (home page)
//
// Missed events (tab frozen, connection lost) are delivered by the server on
// reconnect. If the gap is unknown (server restart, away too long),
// ONE collective event { entity_type: "*", resync: true } arrives → the handler
// reloads its content completely (silently).
// ─────────────────────────────────────────────────────────────────────
(function () {
  const DEBOUNCE_MS = 700; // MCP edit series → one refetch
  // Timer/pending PER handler (several watchers per page, e.g. script +
  // content-qa.js) — if shared, the second would clear the first one's timer.
  const handlers = [];  // { courseId, onEvent, timers, pending }

  function run(h, data) {
    try {
      h.onEvent(data);
    } catch (e) {
      console.error("[content-live] Handler-Fehler:", e);
    }
  }

  function schedule(h, data) {
    const key = data.entity_type + ":" + data.entity_id;
    clearTimeout(h.timers.get(key));
    h.timers.set(key, setTimeout(() => {
      h.timers.delete(key);
      if (document.hidden) h.pending.set(key, data); // only once the tab is visible again
      else run(h, data);
    }, DEBOUNCE_MS));
  }

  // Tab visible again → catch up on events received in the meantime
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    for (const h of handlers) {
      const events = [...h.pending.values()];
      h.pending.clear();
      for (const data of events) run(h, data);
    }
  });

  window.aicampusWatchContent = function (courseId, onEvent) {
    const h = { courseId, onEvent, timers: new Map(), pending: new Map() };
    handlers.push(h);
    try {
      const es = window.aicampusStream();   // shared EventSource (base.html); null in iframes
      if (!es) return;
      es.addEventListener("resync", () => {
        if (typeof invalidateCourseRefMap === "function") invalidateCourseRefMap();
        if (window.aicampusTaskMc) window.aicampusTaskMc.invalidate();
        if (window.aicampusTaskApplet) window.aicampusTaskApplet.invalidate();
        schedule(h, { event: "content_updated", course_id: courseId, entity_type: "*", entity_id: null, resync: true });
      });
      es.addEventListener("message", (e) => {
        let data;
        try {
          data = JSON.parse(e.data);
        } catch {
          return; // foreign/invalid event (e.g. bell)
        }
        if (data.event !== "content_updated" || (courseId !== null && data.course_id !== courseId)) return;
        // Task/source changed → refmap cache outdated (lazy, no re-render;
        // new @task:/@cite references resolve correctly on the next render)
        if ((data.entity_type === "task" || data.entity_type === "reference") &&
            typeof invalidateCourseRefMap === "function") invalidateCourseRefMap();
        if (data.entity_type === "task" && window.aicampusTaskMc) window.aicampusTaskMc.invalidate(data.entity_id);
        if (data.entity_type === "task" && window.aicampusTaskApplet) window.aicampusTaskApplet.invalidate(data.entity_id);
        // Embedded applet changed → bust entry for the renderer:
        // on re-render the media URL gets a ?v= suffix. Without it
        // Chrome's image memory cache (keyed per URL) serves silent stale content on in-place
        // re-render — cache headers (no-cache/no-store)
        // are ignored for the already loaded URL.
        if (data.origin_media) {
          (window.aicampusMediaBusts = window.aicampusMediaBusts || {})[data.origin_media] = Date.now();
        }
        // Course language changed → swap the content dictionary, then re-render everything
        if (courseId !== null && data.entity_type === "course" && data.course_lang && data.course_lang !== window.courseLang &&
            typeof window.setCourseLang === "function") {
          window.setCourseLang(data.course_lang).then(() =>
            schedule(h, { ...data, entity_type: "*", entity_id: null, resync: true }));
          return;
        }
        schedule(h, data);
      });
    } catch { /* EventSource unsupported → no live update */ }
  };
})();
