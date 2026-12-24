// Search/filter bar .scroll-toolbar (CSS: main.css): scrolling up shows it, scrolling down hides it —
// but only once it has been docked for at least its own height (otherwise its original spot is left
// as an empty gap; small threshold against trackpad jitter) and not while searching.
// Bars in a hidden tab (height 0) stay untouched. The bar must be the first child of its container.
function initScrollToolbar(bar) {
  const search = bar.querySelector('input[type="search"]');
  let lastY = window.scrollY;
  window.addEventListener('scroll', () => {
    const y = window.scrollY;
    if (Math.abs(y - lastY) < 8) return;
    const past = parseFloat(getComputedStyle(bar).top) - bar.parentElement.getBoundingClientRect().top;  // px scrolled since docking
    const searching = search && (document.activeElement === search || search.value);
    bar.classList.toggle('tb-hidden', y > lastY && bar.offsetHeight && past > bar.offsetHeight + 16 && !searching);
    lastY = y;
  }, { passive: true });
}
document.querySelectorAll('.scroll-toolbar').forEach(initScrollToolbar);  // bars created later (gallery.js) call it themselves
