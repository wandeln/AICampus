// ─────────────────────────────────────────────────────────────────────
// HTML-Export (ZIP): fertig gerendertes DOM einfrieren → Server packt
// index.html + /static- und /media-Dateien (relativ umgeschrieben) als ZIP.
//
//   aicampusHtmlExport({ courseId, root, filename, head, body, files })
//     root     – Element, das (geklont) den Body bildet
//     prepare  – optional (clone) => void: Klon nachbearbeiten
//     wrap     – optional (html) => html: Klon-HTML einbetten
//     head     – zusätzliches HTML für <head> (z. B. Scripts)
//     body     – zusätzliches HTML ans Body-Ende (z. B. Reveal-Init)
//     files    – {name.js: "inhalt"} zusätzliche Dateien im ZIP
//
// Styles: alle Stylesheet-Links + alle <style>-Regeln (inkl. der von
// tailwind.js zur Laufzeit erzeugten) → im Export ist kein Tailwind nötig.
// Siehe docs/LLM-plans/html-export.md.
// ─────────────────────────────────────────────────────────────────────
(function () {
  const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;");

  function styles() {
    let out = "";
    document.querySelectorAll('head link[rel="stylesheet"], head style, body > style').forEach((el) => {
      if (el.tagName === "LINK") {
        out += `<link rel="stylesheet" href="${el.getAttribute("href")}">\n`;
        return;
      }
      let css = "";
      try { css = [...el.sheet.cssRules].map((r) => r.cssText).join("\n"); } catch (e) { css = el.textContent; }
      if (css) out += `<style>\n${css}\n</style>\n`;
    });
    return out;
  }

  function cleanClone(root) {
    const c = root.cloneNode(true);
    // Canvas-Pixel werden nicht mitgeklont → als Bild einfrieren
    const orig = root.querySelectorAll("canvas");
    c.querySelectorAll("canvas").forEach((cv, i) => {
      try {
        const img = document.createElement("img");
        img.src = orig[i].toDataURL("image/png");
        img.className = cv.className;
        img.style.cssText = cv.style.cssText;
        if (!img.style.width) img.style.width = orig[i].offsetWidth + "px";
        if (!img.style.height) img.style.height = orig[i].offsetHeight + "px";
        cv.replaceWith(img);
      } catch (e) { /* getainted Canvas: bleibt leer */ }
    });
    c.querySelectorAll("script, [data-export-skip]").forEach((n) => n.remove());
    // Eigene Applets: Sandbox ohne allow-same-origin = Origin "null" → Chrome
    // verbietet unter file:// das Nachladen lokaler Dateien (KaTeX-CSS/Fonts,
    // Vendor-Libs: „Not allowed to load local resource“). Offline-Export der
    // eigenen Inhalte → gleiche Origin erlauben.
    c.querySelectorAll('iframe[src^="/media/"][sandbox]').forEach((f) => {
      f.setAttribute("sandbox", "allow-scripts allow-same-origin");
    });
    // Links ins Kurs-System (Aufgaben, andere Kapitel, …) → absolute Online-URL;
    // In-Page-Anker und Assets (/static, /media → ZIP) bleiben.
    c.querySelectorAll("a[href]").forEach((a) => {
      const h = a.getAttribute("href");
      if (!h || h.startsWith("#") || /^\/(static|media)\//.test(h)) return;
      try { a.setAttribute("href", new URL(h, location.href).href); } catch (e) {}
    });
    return c;
  }

  window.aicampusHtmlExport = async function (opts) {
    const clone = cleanClone(opts.root);
    if (opts.prepare) await opts.prepare(clone);
    const inner = opts.wrap ? opts.wrap(clone.outerHTML) : clone.outerHTML;
    const html =
      "<!DOCTYPE html>\n" +
      `<html lang="${esc(window.courseLang || "en")}" class="${esc(document.documentElement.className)}">\n<head>\n` +
      '<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n' +
      `<title>${esc(opts.filename)}</title>\n` +
      styles() + (opts.head || "") +
      `</head>\n<body class="${esc(document.body.className)}">\n` +
      inner + "\n" + (opts.body || "") +
      "\n</body>\n</html>\n";

    const r = await fetch(`/api/courses/${opts.courseId}/html-export`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ html, filename: opts.filename, files: opts.files || {} }),
    });
    if (!r.ok) throw new Error(_("Export failed ({status})", { status: r.status }));
    const blob = await r.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = opts.filename + ".zip";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  };
})();
