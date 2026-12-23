// Search/filter bar .scroll-toolbar (CSS: main.css): scrolling up shows it, scrolling down hides it —
// but only once it has been docked for at least its own height (otherwise its original spot is left
// as an empty gap; small threshold against trackpad jitter) and not while searching.
// The bar must be the first child of its container.
document.querySelectorAll('.scroll-toolbar').forEach((bar) => {
  const search = bar.querySelector('input[type="search"]');
  let lastY = window.scrollY;
  window.addEventListener('scroll', () => {
    const y = window.scrollY;
    if (Math.abs(y - lastY) < 8) return;
    const past = parseFloat(getComputedStyle(bar).top) - bar.parentElement.getBoundingClientRect().top;  // px scrolled since docking
    const searching = search && (document.activeElement === search || search.value);
    bar.classList.toggle('tb-hidden', y > lastY && past > bar.offsetHeight + 16 && !searching);
    lastY = y;
  }, { passive: true });
});
