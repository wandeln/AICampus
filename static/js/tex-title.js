// Inline LaTeX ($…$ or \(…\)) in titles (slide decks, exercises).
// Renders all elements with class .tex-title — including those inserted later via JS/htmx
// or changed via textContent (MutationObserver).
(function () {
  const OPTS = {
    delimiters: [
      { left: "$", right: "$", display: false },
      { left: "\\(", right: "\\)", display: false },
    ],
    throwOnError: false,
  };

  function renderEl(el) {
    // Own output unchanged → do nothing. Otherwise an endless loop with the
    // MutationObserver: auto-render replaces text with an unpaired "$" anew on
    // every call (without .katex) → new mutation → another call.
    if (el.__texOut === el.textContent) return;
    if (!el.querySelector(".katex") && /\$|\\\(/.test(el.textContent)) {
      try { renderMathInElement(el, OPTS); } catch (e) { /* title stays text */ }
    }
    el.__texOut = el.textContent;
  }

  function scan(root) {
    if (!(root instanceof Element) || typeof renderMathInElement !== "function") return;
    const t = root.closest(".tex-title");
    if (t) return renderEl(t);
    root.querySelectorAll(".tex-title").forEach(renderEl);
  }

  window.renderTexTitles = scan;

  document.addEventListener("DOMContentLoaded", () => {
    scan(document.body);
    new MutationObserver((muts) => {
      for (const m of muts) {
        // Text in a title changed → re-render only this title
        const t = m.target instanceof Element && m.target.closest(".tex-title");
        if (t) renderEl(t);
        m.addedNodes.forEach(scan);
      }
    }).observe(document.body, { childList: true, subtree: true });
  });
})();
