// ─────────────────────────────────────────────────────────────────────
// Live-Update: Kurs-Inhalte ändern sich (via MCP) → die offene Seite
// lädt NUR den betroffenen Inhalt nach, ohne Page-Reload.
//
// Nutzt den bestehenden User-Event-Stream der Glocke
// (/api/notifications/stream, s. base.html): Das Event dient nur als
// TRIGGER (course_id + entity_type + entity_id, OHNE Inhalt) — der
// Client holt sich den Inhalt über die normale API, d. h. Rechte
// bleiben enforced. Pro Page ein geteilter EventSource (aicampusStream, base.html).
//
// Usage (pro Content-Page):
//   aicampusWatchContent(courseId, (data) => {
//     // data = { course_id, entity_type, entity_id }
//   });
//
// Verpasste Events (Tab eingefroren, Verbindung weg) liefert der Server beim
// Reconnect nach. Ist die Lücke unbekannt (Server-Neustart, zu lange weg),
// kommt EIN Sammel-Event { entity_type: "*", resync: true } → der Handler
// lädt seinen Inhalt komplett (still) neu.
// ─────────────────────────────────────────────────────────────────────
(function () {
  const DEBOUNCE_MS = 700; // MCP-Edit-Serien → ein Refetch
  // Timer/Pending PRO Handler (mehrere Watcher pro Seite, z. B. Skript +
  // content-qa.js) — geteilt würde der zweite den Timer des ersten löschen.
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
      if (document.hidden) h.pending.set(key, data); // erst, wenn der Tab wieder sichtbar ist
      else run(h, data);
    }, DEBOUNCE_MS));
  }

  // Tab wieder sichtbar → währenddessen eingegangene Events nachholen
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
      const es = window.aicampusStream();   // geteilter EventSource (base.html); in Iframes null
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
          return; // fremdes/ungültiges Event (z. B. Glocke)
        }
        if (data.event !== "content_updated" || data.course_id !== courseId) return;
        // Aufgabe/Quelle geändert → Refmap-Cache veraltet (lazy, kein Re-Render;
        // neue @task:/@cite-Verweise lösen beim nächsten Render korrekt auf)
        if ((data.entity_type === "task" || data.entity_type === "reference") &&
            typeof invalidateCourseRefMap === "function") invalidateCourseRefMap();
        if (data.entity_type === "task" && window.aicampusTaskMc) window.aicampusTaskMc.invalidate(data.entity_id);
        if (data.entity_type === "task" && window.aicampusTaskApplet) window.aicampusTaskApplet.invalidate(data.entity_id);
        // Eingebettetes Applet geändert → Bust-Eintrag für den Renderer:
        // beim Re-Render bekommt die Medien-URL einen ?v=-Suffix. Ohne das
        // liefert Chromes Bild-Memory-Cache (keyed pro URL) beim in-place
        // Re-Render stummen Stale-Content — Cache-Header (no-cache/no-store)
        // werden für die bereits geladene URL nicht beachtet.
        if (data.origin_media) {
          (window.aicampusMediaBusts = window.aicampusMediaBusts || {})[data.origin_media] = Date.now();
        }
        schedule(h, data);
      });
    } catch { /* EventSource unsupported → kein Live-Update */ }
  };
})();
