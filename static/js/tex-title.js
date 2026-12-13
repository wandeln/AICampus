// Inline-LaTeX ($…$ bzw. \(…\)) in Titeln (Slide-Decks, Übungsaufgaben).
// Rendert alle Elemente mit Klasse .tex-title — auch nachträglich per JS/htmx
// eingefügte oder per textContent geänderte (MutationObserver).
(function () {
  const OPTS = {
    delimiters: [
      { left: "$", right: "$", display: false },
      { left: "\\(", right: "\\)", display: false },
    ],
    throwOnError: false,
  };

  function renderEl(el) {
    if (el.querySelector(".katex") || !/\$|\\\(/.test(el.textContent)) return;
    try { renderMathInElement(el, OPTS); } catch (e) { /* Titel bleibt Text */ }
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
        // Text in einem Titel geändert → nur diesen Titel neu rendern
        const t = m.target instanceof Element && m.target.closest(".tex-title");
        if (t) renderEl(t);
        m.addedNodes.forEach(scan);
      }
    }).observe(document.body, { childList: true, subtree: true });
  });
})();
