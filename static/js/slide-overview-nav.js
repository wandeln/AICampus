// ─────────────────────────────────────────────────────────────────────
// Reveal overview: scroll through the deck (mouse wheel/touchpad) and drag
// by touch — instead of "one slide per swipe". Reading order: stack from top to
// bottom, then the next stack; if there is no neighbor in y direction, it
// continues in x direction.
//   aicampusOverviewNav({ get, scoped })
//     get():  current Reveal instance (or null) — reads at event time, survives remounts
//     scoped: true → only events inside the Reveal element (embedded preview);
//             false → everywhere except on toolbar/shortcuts panel (presentation)
// Used by slides_present.html and slides_edit.html (preview).
// ─────────────────────────────────────────────────────────────────────
function aicampusOverviewNav({ get, scoped = false }) {
  const ovr = (e) => {
    const r = get();
    if (!r || !r.isOverview()) return null;
    if (e && e.target && e.target.closest) {
      if (e.target.closest(".present-shortcuts, .present-toolbar")) return null;
      if (scoped && !r.getRevealElement().contains(e.target)) return null;
    }
    return r;
  };

  // One step: axis "x" (left/right) or "y" (up/down), dir = ±1
  function step(axis, dir) {
    const r = get();
    if (!r) return;
    const rt = r.availableRoutes();
    if (axis === "y" && (dir > 0 ? rt.down : rt.up)) return dir > 0 ? r.down() : r.up();
    if (dir > 0 ? !rt.right : !rt.left) return;
    if (axis === "x") return dir > 0 ? r.right() : r.left();
    // y without neighbor: first slide of the next stack or last of the previous
    const i = r.getIndices().h + dir;
    const col = r.getHorizontalSlides()[i];
    r.slide(i, dir > 0 ? 0 : Math.max(0, col.querySelectorAll(":scope > section").length - 1));
  }
  const steps = (axis, n) => { for (let i = 0; i < Math.min(5, Math.abs(n)); i++) step(axis, Math.sign(n)); };

  // ── Mouse wheel / touchpad ─────────────────────────────────────────
  const WHEEL_STEP = 80;       // px of scroll distance per slide (one wheel notch ≈ 100)
  let acc = { x: 0, y: 0 }, lastWheel = 0;
  document.addEventListener("wheel", (e) => {
    if (e.ctrlKey || !ovr(e)) return;
    e.preventDefault();
    if (e.timeStamp - lastWheel > 250) acc = { x: 0, y: 0 };   // pause → discard remainder
    lastWheel = e.timeStamp;
    const k = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
    acc.x += e.deltaX * k;
    acc.y += e.deltaY * k;
    for (const ax of ["y", "x"]) {
      const n = Math.trunc(acc[ax] / WHEEL_STEP);
      if (n) { acc[ax] -= n * WHEEL_STEP; steps(ax, n); }
    }
  }, { passive: false });

  // ── Touch drag ─────────────────────────────────────────────────────
  // Distance between two tiles on screen (tile + border) = drag distance per slide
  function pitch(r) {
    const { h, v } = r.getIndices();
    const cur = r.getCurrentSlide().getBoundingClientRect();
    let w = cur.width * 1.1, ht = cur.height * 1.1;
    const hs = r.getHorizontalSlides(), nb = hs[h + 1] || hs[h - 1];
    if (nb) w = Math.abs(nb.getBoundingClientRect().left - hs[h].getBoundingClientRect().left) || w;
    const vs = [...hs[h].querySelectorAll(":scope > section")], nv = vs[v + 1] || vs[v - 1];
    if (nv) ht = Math.abs(nv.getBoundingClientRect().top - vs[v].getBoundingClientRect().top) || ht;
    return { w: Math.max(40, w), h: Math.max(40, ht) };
  }
  let t = null, noClick = false;
  document.addEventListener("touchstart", (e) => {
    t = null;
    const r = ovr(e);
    if (!r || e.touches.length !== 1) return;
    const p = e.touches[0];
    t = { x: p.clientX, y: p.clientY, nx: 0, ny: 0, drag: false, pitch: pitch(r) };
  }, { capture: true, passive: true });
  document.addEventListener("touchmove", (e) => {
    if (!t || !get() || !get().isOverview()) return;
    const p = e.touches[0], dx = p.clientX - t.x, dy = p.clientY - t.y;
    if (!t.drag && Math.hypot(dx, dy) < 12) return;
    t.drag = true;
    e.preventDefault();
    e.stopImmediatePropagation();     // suppress Reveal's one-slide swipe
    // Finger left/up = forward; steps according to total drag distance since touch start
    const nx = Math.trunc(-dx / t.pitch.w), ny = Math.trunc(-dy / t.pitch.h);
    if (ny !== t.ny) { steps("y", ny - t.ny); t.ny = ny; }
    if (nx !== t.nx) { steps("x", nx - t.nx); t.nx = nx; }
  }, { capture: true, passive: false });
  const endTouch = () => {
    if (t && t.drag) { noClick = true; setTimeout(() => { noClick = false; }, 400); }   // drag ≠ click on a tile
    t = null;
  };
  document.addEventListener("touchend", endTouch, true);
  document.addEventListener("touchcancel", endTouch, true);
  document.addEventListener("click", (e) => { if (noClick) { e.stopPropagation(); e.preventDefault(); } }, true);
}
