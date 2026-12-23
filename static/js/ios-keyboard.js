/* iOS only (Safari and all other iOS browsers): the keyboard covers the page and iOS
   scrolls everything up, incl. navbar and chat header. While typing, the DM/AI panel
   therefore fills exactly the visible area above the keyboard (html.ios-keyboard in
   main.css). Android: interactive-widget in the viewport meta tag (base.html). */
(function () {
  const vv = window.visualViewport;
  if (!vv || !CSS.supports("-webkit-touch-callout", "none")) return; // not iOS
  const root = document.documentElement;
  function update() {
    const typing = !!document.activeElement?.closest(".dm-panel") && root.clientHeight - vv.height * vv.scale > 150;
    root.classList.toggle("ios-keyboard", typing);
    if (!typing) return;
    root.style.setProperty("--vv-top", vv.offsetTop + "px");
    root.style.setProperty("--vv-height", vv.height + "px");
  }
  vv.addEventListener("resize", update);
  vv.addEventListener("scroll", update);
  document.addEventListener("focusin", update);
  document.addEventListener("focusout", () => setTimeout(update)); // activeElement is set afterwards
})();
