/* AICampus Service Worker (M3: Web Push via FCM)
 *
 * Runs on / (scope = whole app). Responsible for:
 * - push: decrypt the push payload (the browser does this itself) and show it as a
 *   browser notification — unless an AICampus tab is currently
 *   visible (then the bell shows it via SSE → an OS popup would be a duplicate).
 * - notificationclick: mark the notification as read (the SW fetch is
 *   same-origin → the access_token cookie is sent automatically) and
 *   focus or open the target tab.
 * - pushsubscriptionchange: rotation of the push keys → report the new subscription
 *   to the backend (same dedupe key: endpoint).
 */

const ICON = "/static/aicampus_icon_bg_white.png";

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = (event.data && event.data.json()) || {};
  } catch (e) {
    data = {};
  }
  const options = {
    icon: ICON,
    body: data.body || "",
    tag: data.tag ? String(data.tag) : undefined,
    data: { url: data.url || "/", id: data.id || null },
  };

  event.waitUntil(
    self.clients
      .matchAll({ type: "window", includeUncontrolled: false })
      .then((clients) => {
        const visible = clients.some((client) => {
          try {
            return client.visibilityState === "visible";
          } catch (e) {
            return false;
          }
        });
        // Visible AICampus tab → bell (SSE) is current, no OS popup.
        if (!visible) {
          return self.registration.showNotification(data.title || "AICampus", options);
        }
      })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const nData = event.notification.data || {};
  const url = nData.url || "/";

  event.waitUntil(
    (async () => {
      if (nData.id) {
        try {
          await fetch(`/api/notifications/${nData.id}/read`, { method: "POST" });
        } catch (e) {
          /* Session expired or similar — notification stays in the bell */
        }
      }
      const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const existing = clients.find((c) => c.url === url);
      if (existing) {
        await existing.focus();
        return;
      }
      await self.clients.openWindow(url);
    })()
  );
});

self.addEventListener("pushsubscriptionchange", (event) => {
  event.waitUntil(
    (async () => {
      const sub = await self.registration.pushManager.getSubscription();
      if (!sub) return;
      try {
        await fetch("/api/push/subscribe", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(sub),
        });
      } catch (e) {
        /* Backend briefly unreachable — will be reported on next start/refresh */
      }
    })()
  );
});
