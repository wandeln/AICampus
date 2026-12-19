// ─────────────────────────────────────────────────────────────────────
// Download-Button (Icon: partials/icons.html download_icon) mit kleinem Menü: PDF oder HTML (ZIP).
//   <button data-download-menu data-pdf="/…/print" data-html="/…/html">…</button>
// Öffnet die gewählte Export-Seite in einem neuen Tab. Optik wie das
// Zugriffs-Menü der Slides (deck-access-menu.js). Event-Delegation →
// funktioniert auch für dynamisch erzeugte Buttons.
// ─────────────────────────────────────────────────────────────────────
(function () {
  const ITEMS = [
    { key: "pdf", icon: "📄", title: "PDF", desc: _("For printing/reading; applets as still images.") },
    { key: "html", icon: "🌐", title: "HTML (ZIP)", desc: _("Open offline in the browser; applets stay interactive.") },
  ];
  let menu = null;

  function closeMenu() {
    if (!menu) return;
    menu.remove();
    menu = null;
    document.removeEventListener("keydown", onKey, true);
  }
  const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); closeMenu(); } };

  function openMenu(btn) {
    closeMenu();
    menu = document.createElement("div");
    menu.style.cssText = "position:fixed;z-index:100001;width:270px;background:#fff;border:1px solid #e5e7eb;border-radius:10px;"
      + "box-shadow:0 10px 30px rgba(0,0,0,.18);padding:4px;font-family:inherit";
    for (const it of ITEMS) {
      const url = btn.dataset[it.key];
      if (!url) continue;
      const a = document.createElement("a");
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener";
      a.style.cssText = "display:flex;gap:10px;align-items:flex-start;padding:8px 10px;border-radius:8px;text-decoration:none";
      a.onmouseenter = () => { a.style.background = "#f3f4f6"; };
      a.onmouseleave = () => { a.style.background = "transparent"; };
      a.innerHTML = '<span style="font-size:15px;line-height:1.2">' + it.icon + "</span>"
        + '<span><span style="display:block;font-size:13px;font-weight:600;color:#111827">' + it.title + "</span>"
        + '<span style="display:block;font-size:12px;color:#6b7280">' + it.desc + "</span></span>";
      a.addEventListener("click", closeMenu);
      menu.appendChild(a);
    }
    document.body.appendChild(menu);
    const r = btn.getBoundingClientRect();
    const w = menu.offsetWidth, h = menu.offsetHeight;
    menu.style.left = Math.max(8, Math.min(window.innerWidth - w - 8, r.left)) + "px";
    // unterhalb des Buttons; passt es nicht in den Viewport → darüber
    menu.style.top = (r.bottom + 6 + h > window.innerHeight - 8 ? Math.max(8, r.top - h - 6) : r.bottom + 6) + "px";
    document.addEventListener("keydown", onKey, true);
  }

  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest("[data-download-menu]");
    if (btn) {
      e.preventDefault();
      e.stopPropagation();
      if (menu) closeMenu(); else openMenu(btn);
      return;
    }
    if (menu && !menu.contains(e.target)) closeMenu();
  });
})();
