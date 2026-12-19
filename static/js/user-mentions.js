/*
 * User references in markdown (@name / @profile:name).
 *
 * The renderer (markdown-renderer.js) sets static placeholders
 * (.aicampus-user / .aicampus-usercard with data-username, text "@name") and
 * then calls aicampusUserMentions.hydrate(root). Here: ONE batch request
 * to /api/users/lookup (cache per username, the editor preview re-renders on
 * every keystroke) → name, profile picture, DM icon.
 *
 * - Inline: name + 💬; click only opens the DM panel (page stays). Unknown →
 *   "@name" stays normal text (e.g. @Eric, @property).
 * - Card: click → profile (new tab), 💬 on the right → DM panel.
 * - Guests: name + profile picture, but no DMs and no profile link.
 * - Print/PDF/HTML export: no DM icons.
 */
(function () {
  const known = new Map();    // username → User | null (null = unknown/deleted)
  const pending = new Map();  // username → promise (running request)

  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isStatic = () =>
    /print-pdf/.test(location.search) || /\/(print|html)$/.test(location.pathname);
  // dmStartChat only exists for logged-in users (dm-panel.js)
  const canDm = (u) => u && !u.self && typeof window.dmStartChat === "function" && !isStatic();
  const DM_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>';

  function fetchBatch(names) {
    const req = fetch(`/api/users/lookup?usernames=${encodeURIComponent(names.join(","))}`,
      { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then((d) => d.users || {});
    names.forEach((n) => pending.set(n, req.then(
      (users) => { known.set(n, users[n] || null); pending.delete(n); },
      () => { pending.delete(n); },  // network error: fallback "@name" stays, next render retries
    )));
  }

  function fill(el, u) {
    const name = el.dataset.username;
    el.dataset.hydrated = "1";
    if (!u) {
      if (el.classList.contains("aicampus-usercard")) {
        el.classList.add("aicampus-user-unknown");
        el.title = _("Unknown user");
      }
      return;
    }
    const dmBtn = (inner) =>
      `<button type="button" class="aicampus-user-dm" data-username="${esc(name)}" ` +
      `title="${_("Message to {name}", { name: esc(u.name) })}">${inner}${DM_ICON}</button>`;
    if (el.classList.contains("aicampus-user")) {
      // Inline: the whole name is the DM button (no profile link)
      const label = `<span class="aicampus-user-name">${esc(u.name)}</span>`;
      el.innerHTML = canDm(u) ? dmBtn(label) : label;
      return;
    }
    const dm = canDm(u) ? dmBtn("") : "";
    // Card: profile link only for logged-in users (u.username is missing for guests)
    const link = u.username && !isStatic()
      ? `<a class="aicampus-usercard-link" href="/u/${encodeURIComponent(u.username)}" target="_blank" ` +
        `title="${_("Profile of {name}", { name: esc(u.name) })}" aria-label="${_("Profile of {name}", { name: esc(u.name) })}"></a>`
      : "";
    el.innerHTML =
      `<img class="aicampus-usercard-avatar" src="${esc(u.avatar)}" alt="">` +
      `<span class="aicampus-usercard-text"><span class="aicampus-usercard-name">${esc(u.name)}</span>` +
      (u.username ? `<span class="aicampus-usercard-handle">@${esc(u.username)}</span>` : "") +
      `</span>${dm}${link}`;
  }

  function hydrate(root) {
    const els = [...(root || document).querySelectorAll(
      ".aicampus-user[data-username]:not([data-hydrated]), .aicampus-usercard[data-username]:not([data-hydrated])")];
    if (!els.length) return;
    const missing = [...new Set(els.map((e) => e.dataset.username))]
      .filter((n) => !known.has(n) && !pending.has(n));
    for (let i = 0; i < missing.length; i += 50) fetchBatch(missing.slice(i, i + 50));
    els.forEach((el) => {
      const n = el.dataset.username;
      if (known.has(n)) fill(el, known.get(n));  // immediately → no flicker in the editor preview
      else pending.get(n)?.then(() => { if (known.has(n) && el.isConnected) fill(el, known.get(n)); });
    });
  }

  // 💬 → open DM panel (page stays); do not trigger the card/profile link
  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest(".aicampus-user-dm");
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    window.dmStartChat({ username: btn.dataset.username });
  });

  window.aicampusUserMentions = { hydrate };
})();
