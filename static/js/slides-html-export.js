// ─────────────────────────────────────────────────────────────────────
// Export slide deck as HTML (ZIP) — runs on /courses/{c}/slides/{d}/html
// (slides_present.html with EXPORT_HTML). After mount: wait for applet heights,
// freeze the fitted deck (#reveal-slides), remove Reveal state
// and package with a minimal Reveal init as index.html
// (static/js/html-export.js → server).
//   - Speaker notes (<aside class="notes">): tutor/prof only, Reveal notes plugin (S)
//   - Pen notes (?withnotes=1): one image overlay per slide + fragment step,
//     whiteboard pages as additional slides at the end
// See docs/LLM-plans/html-export.md.
// ─────────────────────────────────────────────────────────────────────
(function () {
  let status = null;

  function showStatus(text, retry) {
    if (!status) {
      status = document.createElement("div");
      status.style.cssText = "position:fixed;left:50%;top:12px;transform:translateX(-50%);z-index:100002;background:#1e40af;color:#fff;"
        + "padding:8px 14px;border-radius:10px;font:14px sans-serif;display:flex;gap:10px;align-items:center;box-shadow:0 4px 14px rgba(0,0,0,.3)";
      document.body.appendChild(status);
    }
    status.innerHTML = "";
    status.append(text);
    if (retry) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = _("Download again");
      b.style.cssText = "background:#fff;color:#1e40af;border:0;border-radius:6px;padding:3px 10px;font-weight:600;cursor:pointer";
      b.addEventListener("click", retry);
      status.appendChild(b);
    }
  }

  function waitAppletHeights() {
    const own = [...document.querySelectorAll("iframe.aicampus-applet")]
      .filter((f) => f.src.startsWith(location.origin + "/media/"));
    const t0 = Date.now();
    return new Promise((res) => {
      const iv = setInterval(() => {
        if (own.every((f) => f.__appletHApplied) || Date.now() - t0 > 10000) { clearInterval(iv); res(); }
      }, 200);
    });
  }

  // Image (PNG) from a canvas drawing function
  function toImg(draw, W, H, cls) {
    const cv = document.createElement("canvas");
    draw(cv);
    const img = document.createElement("img");
    img.src = cv.toDataURL("image/png");
    if (cls) img.className = cls;
    img.style.cssText = `position:absolute;left:0;top:0;width:${W}px;height:${H}px;pointer-events:none;z-index:30`;
    return img;
  }

  // Build pen notes + whiteboard into the clone
  async function addNotes(clone, o) {
    const N = window.aicampusNotesPrint;
    const rows = N && (await N.load(o.courseId, o.deckId));
    if (!rows) return;
    const white = o.board === "whiteboard";
    const { slideW: W, slideH: H } = o;
    for (const r of rows) {
      if (r.mode !== 0 || r.uid === N.WB || !N.hasInk(r)) continue;
      const sec = clone.querySelector(`section[data-slide-uid="${CSS.escape(r.uid)}"]`);
      if (!sec) continue;
      const img = toImg((cv) => N.paint(cv, r.events, 0, white, W, H), W, H, "aic-note");
      img.dataset.f = r.f;
      img.hidden = true;
      sec.appendChild(img);
    }
    const pages = rows.filter((r) => r.uid === N.WB && r.mode === 1 && N.hasInk(r)).sort((a, b) => a.f - b.f);
    for (const r of pages) {
      const sec = document.createElement("section");
      sec.setAttribute("data-aic-whiteboard", "");
      sec.style.padding = "0";
      const bg = document.createElement("div");
      bg.style.cssText = `position:absolute;left:0;top:0;width:${W}px;height:${H}px;overflow:hidden;background:url("${o.boardBg}") repeat`;
      bg.appendChild(toImg((cv) => N.drawGrid(cv, W, H, window.aicampusLiveViewer.GRIDS[white ? "whiteboard" : "chalkboard"]), W, H));
      bg.appendChild(toImg((cv) => N.paint(cv, r.events, 1, white, W, H), W, H));
      const label = document.createElement("div");
      label.textContent = _("Whiteboard – page {n}", { n: r.f + 1 });
      label.style.cssText = `position:absolute;right:14px;bottom:10px;font:14px sans-serif;color:${white ? "#888" : "#bbb"}`;
      bg.appendChild(label);
      sec.appendChild(bg);
      clone.appendChild(sec);
    }
  }

  // Remove Reveal runtime state from the clone (Reveal rebuilds it in the export)
  function stripReveal(clone, speakerNotes) {
    clone.querySelectorAll("section").forEach((s) => {
      s.classList.remove("present", "past", "future");
      s.removeAttribute("hidden");
      s.removeAttribute("aria-hidden");
      s.style.removeProperty("display");
    });
    clone.querySelectorAll(".fragment").forEach((f) => f.classList.remove("visible", "current-fragment"));
    if (!speakerNotes) clone.querySelectorAll("aside.notes").forEach((n) => n.remove());
  }

  // Reveal init in the export (core options like slides_present.html)
  function bodyScripts(o) {
    const cfg = {
      embedded: true, hash: true, controls: true, progress: true, center: false,
      transition: "slide", slideNumber: true, width: o.slideW, height: o.slideH, margin: 0.04,
    };
    return '<script src="/static/vendor/reveal/reveal.js"></script>\n'
      + (o.speakerNotes ? '<script src="/static/vendor/reveal/plugin/notes/notes.js"></script>\n' : "")
      + "<script>\n"
      // Take helpers from slides.js 1:1 (per-slide transition, bg zoom, auto-animate)
      + `const SLIDE_TRANSITION_CLASSES = ${JSON.stringify(SLIDE_TRANSITION_CLASSES)};\n`
      + `const AUTOANIMATE_TEXT_NODES = ${AUTOANIMATE_TEXT_NODES};\n`
      + wirePerSlideTransitions + "\n" + wireBgZoom + "\n" + aicampusAutoAnimateMatcher + "\n"
      + `const deck = new Reveal(document.getElementById("reveal-root"), Object.assign(${JSON.stringify(cfg)}, { autoAnimateMatcher: aicampusAutoAnimateMatcher, plugins: ${o.speakerNotes ? "[RevealNotes]" : "[]"} }));\n`
      + "// Stift-Notizen: Overlay der aktuellen Folie + Fragment-Stufe (ohne Fragment = -1)\n"
      + "function aicNotes() {\n"
      + "  const s = deck.getCurrentSlide(), f = deck.getIndices().f;\n"
      + "  const cur = typeof f === 'number' ? f : -1;\n"
      + "  document.querySelectorAll('img.aic-note').forEach((i) => { i.hidden = !(i.parentElement === s && +i.dataset.f === cur); });\n"
      + "}\n"
      + "['ready', 'slidechanged', 'fragmentshown', 'fragmenthidden'].forEach((e) => deck.on(e, aicNotes));\n"
      + "deck.initialize().then(() => { wirePerSlideTransitions(deck, document.getElementById('reveal-root')); wireBgZoom(deck); });\n"
      + "</script>\n";
  }

  async function run(o) {
    showStatus(_("HTML export: loading applets …"));
    await waitAppletHeights();
    await new Promise((r) => setTimeout(r, 600));
    try { fitSlides(o.slidesEl, o.slideW, o.slideH); } catch (e) { /* fit is optional */ }
    showStatus(_("HTML export: creating ZIP …"));
    try {
      await window.aicampusHtmlExport({
        courseId: o.courseId,
        root: o.slidesEl,
        filename: o.filename,
        prepare: async (clone) => {
          stripReveal(clone, o.speakerNotes);
          if (o.withNotes) await addNotes(clone, o);
        },
        wrap: (html) => `<main class="flex-1"><div class="present-shell" id="present-shell"><div class="${o.revealClass}" id="reveal-root">${html}</div></div></main>`,
        body: bodyScripts(o),
      });
      showStatus("✓ " + _("HTML export downloaded"), () => run(o));
    } catch (e) {
      showStatus(_("Error: {msg}", { msg: e && e.message ? e.message : e }), () => run(o));
    }
  }

  window.aicampusSlidesHtmlExport = run;
})();
