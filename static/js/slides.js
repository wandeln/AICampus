/*
 * Folien: Client-Spiegel von services/slides_service.py.
 *
 * - parseSlides(content)   → lenientes Parsen (Folientrenner `---` und
 *                            Unterfolien-Trenner `--` fence-aware, Direktiven,
 *                            Spaltentrenner `||`). Ein Block mit ≥2 `--`-Seg-
 *                            menten wird zu einem Stack: leere Eltern-Folie mit
 *                            `children` (vertikale Unterfolien für Reveal).
 *                            Ungültige Direktiven bleiben als Text stehen (der
 *                            Server meldet bei Speichern die genaue Meldung).
 *                            (async) Am Ende wird eine auto-Quellen-Folie
 *                            angehängt, wenn Zitate (@cite:/@citet:/@citep:)
 *                            vorkommen — analog options.bibliography im Skript
 *                            (nur zitierte Quellen, nach kursweiter Nummer);
 *                            manuell geschriebene "class: quellen"-Folien
 *                            (altes Import-Prompt-Format) werden verworfen.
 * - aicampusRegisterSlideReveal(rootEl, inst) → registriert die Reveal-
 *                            Instanz pro .reveal-Root (WeakMap), damit der
 *                            globale Zitations-Click-Handler embeddede
 *                            Instanzen (Kacheln, Editor-Vorschau) navigieren
 *                            kann: @cite:-Links (data-refkey) springen zur
 *                            auto-Quellen-Folie desselben Decks und flashen
 *                            den jeweiligen Eintrag.
 * - countSlides(slides)    → Anzahl anzeigbarer (Blatt-)Folien: jeder Stack
 *                            zählt seine Unterfolien (wie Reveal's Zähler).
 * - renderSlideInto(slide, el) → rendert eine Folie (Markdown via
 *                            renderMarkdown, bleibt in .markdown-preview).
 * - renderSlideThumb(slide, thumbEl, themeClass) → Kachel-Vorschau:
 *                            Folie in 960×(960/Ratio) rendern und per
 *                            transform auf die Kachelbreite skalieren.
 *                            (Ratio = --slides-aspect des Themes.)
 *                            — nicht mehr in Verwendung (Kacheln und
 *                            Design-Vorschau nutzen echte Reveal-Instanzen).
 * - fitSlides(slidesEl, W, H) / fitSlideSection / aicampusRefitSlideOf →
 *                            Auto-Fit: Folienkörper (alles nach der ersten
 *                            Überschrift) wird per --slides-body-scale auf
 *                            die Folie herunterskaliert. Pro Folie ein
 *                            Fit-Cache (Geometrie + CSS-Modus + Font-Epoche)
 *                            → gleichbleibende Folien kosten bei Refit-
 *                            Pässen 0 bzw. 1 Layout (Details: Kommentar im
 *                            Hauptteil).
 * - buildSlideSection(slide, footerText, slidePos) → <section> für Reveal
 *                            (Inhalt + Sprechernotiz als <aside class="notes");
 *                            slidePos = { deckId, h } (Folien-Block-Index) →
 *                            wird mit v (Unterfolien-Index) an renderMarkdown
 *                            weitergereicht (S-Nummern unlabeled
 *                            Subfigure-Komplexe, s. slides-refmap `figures`);
 *                            Standard-Transition ist "autoanimate"
 *                            (data-auto-animate); "transition: fade|slide|
 *                            zoom|none" setzt eine klassische Transition.
 *                            Gezoomte Applets ({zoom=X}) überspringt das
 *                            Auto-Animate per autoAnimateMatcher-Config
 *                            (siehe aicampusAutoAnimateMatcher) — der
 *                            transform-Zoom bleibt erhalten.
 */

const SLIDE_LAYOUTS = new Set(["center", "topleft", "default"]);
const SLIDE_TRANSITIONS = new Set(["fade", "slide", "zoom", "none", "autoanimate"]);
const SLIDE_DEFAULT_TRANSITION = "autoanimate";

const SLIDE_FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/;
const SLIDE_DIRECTIVE = /^(layout|transition|class|notes|background):\s*(\S.*)$/;
const SLIDE_CLASS = /^[A-Za-z0-9_-]+$/;
// background: Markdown-Bild-/Applet-Snippet ![Titel](/media/…) ohne Zusätze
// (kein Label/Attribute) — der Pfad darf kein Whitespace und kein { enthalten
// (sonst würde ein falsch platziertes {zoom=X} innerhalb der Klammer still-
//  schweigend als Pfadteil verschluckt; ungültige Zeile bleibt stattdessen
//  literal sichtbar). Parität mit slides_service._BG_IMAGE.
// Optionaler {zoom=X} (führender Punkt optional) gilt NUR für Applet-/Website-
// (Iframe-)Backgrounds — Reveal kennt kein natives Bg-Zoom, s. wireBgZoom.
const SLIDE_BG_IMAGE = /^!\[([^\]]*)\]\(([^)\s{]+)\)(?:[ \t]*\{\.?zoom=([\d.]+)\})?$/;
// ?print-pdf-Modus: dort liegt das Folien-Bg als Element in der Folie (pro
// PDF-Seite, interaktiv vor dem Druck) — Reveal's natives Bg-System
// (data-background-*) ist im Print-Modus ausgeblendet und funktioniert
// nicht pro Seite.
const SLIDES_IS_PRINT_PDF = /print-pdf/.test(window.location.search);

/**
 * Teilt den Inhalt an Zeilen mit exakt `---` (Folientrenner) und exakt `--`
 * (Unterfolien-Trenner, nur innerhalb einer Folie) — beides fence-aware.
 * Liefert eine Liste von Folien-Blöcken; jeder Block ist eine Liste von
 * Segmente-Strings (1 Segment = normale Folie, ≥2 = vertikal gestapelte
 * Unterfolien). Exakter Zeilenabgleich (trim === "--"/"---"), damit `--`
 * nie die ersten beiden Zeichen von `---` matcht.
 */
function _splitSlideBlocks(content) {
  const blocks = [];
  let segments = [];
  let current = [];
  let fenceChar = "";
  let fenceLen = 0;

  // Invariante: `segments` = abgeschlossene Segmente des aktuellen Blocks,
  // `current` = aktive (noch nicht in segments enthaltene) Zeilen.
  const newSegment = () => {
    segments.push(current);
    current = [];
  };
  const newBlock = () => {
    segments.push(current);
    blocks.push(segments);
    segments = [];
    current = [];
  };

  for (const line of (content || "").split(/\r?\n/)) {
    if (fenceChar) {
      current.push(line);
      const lead = line.length - line.trimStart().length;
      const rest = line.trim();
      if (
        lead <= 3 &&
        rest.length >= fenceLen &&
        rest.length > 0 &&
        new Set(rest).size === 1 &&
        rest[0] === fenceChar
      ) {
        fenceChar = "";
      }
    } else {
      const t = line.trim();
      if (t === "---") {
        newBlock();
        continue;
      }
      if (t === "--") {
        newSegment();
        continue;
      }
      const m = line.match(SLIDE_FENCE_OPEN);
      if (m) {
        fenceChar = m[1][0];
        fenceLen = m[1].length;
      }
      current.push(line);
    }
  }
  segments.push(current);
  blocks.push(segments);
  return blocks.map((segs) => segs.map((l) => l.join("\n")));
}

function _parseSlideBlock(block, index) {
  const slide = {
    layout: "default",
    transition: null,
    css_class: null,
    notes: null,
    background: null,
    columns: [""],
    children: [], // nur bei Stacks (`--`) befüllt
  };
  const lines = block.split("\n");
  const seen = new Set();
  let i = 0;
  while (i < lines.length && !lines[i].trim()) i++;

  while (i < lines.length) {
    const m = lines[i].match(SLIDE_DIRECTIVE);
    if (!m) break;
    const key = m[1];
    const value = m[2].trim();
    let consumed = false;
    if (!seen.has(key)) {
      if (key === "layout" && SLIDE_LAYOUTS.has(value)) {
        slide.layout = value;
        consumed = true;
      } else if (key === "transition" && SLIDE_TRANSITIONS.has(value)) {
        slide.transition = value;
        consumed = true;
      } else if (key === "class" && SLIDE_CLASS.test(value)) {
        slide.css_class = value;
        consumed = true;
      } else if (key === "background") {
        const bm = value.match(SLIDE_BG_IMAGE);
        if (bm) {
          const zoom = bm[3] !== undefined ? parseFloat(bm[3]) : null;
          // Zoom nur für Applet/Website (Iframe) — bei Bildern bleibt die
          // Zeile literal (ungültige Schreibweise fällt so auf, s. 1e).
          if (zoom === null || isAppletSrc(bm[2])) {
            slide.background = { alt: bm[1], src: bm[2], zoom };
            consumed = true;
          }
        }
      } else if (key === "notes") {
        slide.notes = value;
        consumed = true;
      }
    }
    if (!consumed) break; // ungültig/doppelt → als Text stehen lassen
    seen.add(key);
    i++;
  }

  // Spalten werden hier NICHT geparsed (das alte twocol + "||" ist weg):
  // die @startcolumn … @nextcolumn … @endcolumn-Marker sind Renderer-Seite
  // (markdown-renderer.js) — der Folientext bleibt ein einziger Part.
  const body = lines.slice(i);
  slide.columns = [body.join("\n").trim()];
  return slide;
}

/** Alle Zitations-Keys des Decks (@cite:/@citet:/@citep:, fence-aware,
 *  eindeutig, in Reihenfolge des ersten Vorkommens) — Basis der
 *  auto-Quellen-Folie. Das alte manuelle Quellen-Folie-Format "[@cite:key] …"
 *  wird vom selben Regex erwischt (das @cite: in den Klammern). */
function _collectCitedKeys(content) {
  const keys = [];
  const seen = new Set();
  let fenceChar = "";
  let fenceLen = 0;
  for (const line of (content || "").split(/\r?\n/)) {
    if (fenceChar) {
      const lead = line.length - line.trimStart().length;
      const rest = line.trim();
      if (
        lead <= 3 &&
        rest.length >= fenceLen &&
        rest.length > 0 &&
        new Set(rest).size === 1 &&
        rest[0] === fenceChar
      ) {
        fenceChar = "";
      }
      continue;
    }
    const m = line.match(SLIDE_FENCE_OPEN);
    if (m) {
      fenceChar = m[1][0];
      fenceLen = m[1].length;
      continue;
    }
    for (const cm of line.matchAll(/@(citep|citet|cite):([\p{L}0-9_-]+)/gu)) {
      if (!seen.has(cm[2])) {
        seen.add(cm[2]);
        keys.push(cm[2]);
      }
    }
  }
  return keys;
}

/** Übertitel („Brotkrumen“): Beginnt eine Folie mit einer Überschrift der
 *  Ebene L, bekommt sie `crumbs` = Titel der zuletzt gesehenen Überschriften
 *  der Ebenen < L (z. B. „H1 > H2“ für eine H3-Folie). Renderer zeigt sie
 *  klein über dem Titel (slides.css, .aicampus-crumbs). Folien ohne führende
 *  Überschrift ändern nichts. */
function _assignCrumbs(slides) {
  const titles = []; // titles[level] = Text der letzten Überschrift dieser Ebene
  const visit = (slide) => {
    if (slide.children.length) return slide.children.forEach(visit);
    const m = (slide.columns[0] || "").match(/^(#{1,6})[ \t]+(.+)/);
    if (!m) return;
    const level = m[1].length;
    const crumbs = titles.slice(1, level).filter(Boolean);
    if (crumbs.length) slide.crumbs = crumbs;
    // Kurztitel: „# Langer Titel {short: Kurz}“ → Folgefolien zeigen „Kurz“;
    // leer („{short:}“ / „{short: }“) → die Überschrift fehlt im Übertitel.
    let text = m[2].replace(/\s*\{#sec:[^}]*\}\s*$/, "");
    const sm = text.match(/\s*\{short:\s*(.*?)\}\s*$/);
    if (sm) text = sm[1];
    // Formeln ($…$) unangetastet lassen (sonst gehen _ und * verloren).
    titles[level] = text
      .replace(/\s*\{[^}]*\}\s*$/, "") // übriger Attribut-/Label-Suffix {#…}
      .split(/(\$[^$]+\$)/)
      .map((part, k) =>
        k % 2
          ? part
          : part
              .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1") // Links → Text
              .replace(/<br\s*\/?>/gi, " ")
              .replace(/<[^>]*>/g, "") // übrige HTML-Tags
              .replace(/[*_`]/g, "")
      )
      .join("")
      .replace(/\s+/g, " ")
      .trim();
    titles.length = level + 1; // tiefere Ebenen verwerfen
  };
  slides.forEach(visit);
}

// Chevron wie partials/icons.html (chevron 'right').
const _CRUMB_CHEVRON =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"></polyline></svg>';

function _crumbsEl(crumbs) {
  const el = document.createElement("span");
  el.className = "aicampus-crumbs";
  crumbs.forEach((t, i) => {
    if (i) el.insertAdjacentHTML("beforeend", _CRUMB_CHEVRON);
    const span = el.appendChild(document.createElement("span"));
    // Inline-Formeln ($…$) rendern, Rest als Text.
    t.split(/(\$[^$]+\$)/).forEach((part) => {
      if (/^\$[^$]+\$$/.test(part) && typeof renderLatexInline === "function") {
        span.insertAdjacentHTML("beforeend", renderLatexInline(part.slice(1, -1)));
      } else {
        span.append(part);
      }
    });
  });
  return el;
}

async function parseSlides(content, slideUids) {
  if (!content || !content.trim()) return [];
  // Manuell geschriebene Quellen-Folien (altes Import-Prompt-Format,
  // "class: quellen") verwerfen — die auto-Quellen-Folie unten ersetzt sie
  // (sonst würden beide erscheinen).
  // Live-Notizen: slideUids = vom Server gelieferte uids je Blatt-Folie (in
  // Block-/Segment-Reihenfolge, VOR dem Verwerfen alter Quellen-Folien).
  // Längen-Mismatch → keine uids (Notizen für dieses Deck aus).
  const blocks = _splitSlideBlocks(content);
  const leafTotal = blocks.reduce((n, segs) => n + segs.length, 0);
  const uids = Array.isArray(slideUids) && slideUids.length === leafTotal ? slideUids : null;
  if (slideUids && !uids) console.warn("[slides] slide_uids passen nicht zum Deck — Live-Notizen deaktiviert.");
  let leaf = 0;
  let slides = blocks
    .map((segs, i) => {
      const s = segs.length === 1
        ? _parseSlideBlock(segs[0], i + 1)
        : _parseStackBlock(segs, i + 1);
      if (uids) {
        if (segs.length === 1) s.uid = uids[leaf];
        else s.children.forEach((c, j) => { c.uid = uids[leaf + j]; });
      }
      leaf += segs.length;
      return s;
    })
    .map((s) => {
      if (!s.children.length || s.css_class === "quellen") return s;
      const kept = s.children.filter((c) => c.css_class !== "quellen");
      return kept.length === s.children.length ? s : { ...s, children: kept };
    })
    .filter((s) => s.css_class !== "quellen");
  _assignCrumbs(slides);
  // Auto-Quellen-Folie am Deck-Ende (analog options.bibliography im Skript):
  // nur die tatsächlich zitierten Quellen, in kursweiter Nummernreihenfolge;
  // die Einträge rendert @bibentry: im Design des Skript-Quellenverzeichnisses.
  // Zitations-Links verweisen per Click-Handler (unten) auf die jeweilige
  // Quelle auf dieser Folie — der Quellen-Tab ist für Studenten nicht erreichbar.
  const citedKeys = _collectCitedKeys(content);
  if (citedKeys.length) {
    const refMap = await getCourseRefMap();
    const refs = (refMap && refMap.references) || {};
    citedKeys.sort(
      (a, b) => ((refs[a] && refs[a].num) || 0) - ((refs[b] && refs[b].num) || 0)
    );
    slides.push({
      layout: "topleft",
      transition: null,
      css_class: "quellen",
      uid: uids ? "auto-sources" : undefined,
      notes: null,
      background: null,
      columns: ["# " + _c("References") + "\n\n" + citedKeys.map((k) => "- @bibentry:" + k).join("\n")],
      children: [],
    });
  }
  return slides;
}

/** Inhalts-Signatur einer Folie für den inkrementellen Rebuild (Editor-
 *  Preview): alles, was ins Rendering einfließt. h ist TEIL der Signatur —
 *  positionsabhängige Nummerierung (unlabeled Figures, S-Nummern,
 *  Cross-Slide-Links) ändert sich, wenn Folien dazwischen eingeffügt/
 *  entfernt werden; ein Hit gilt also nur für unveränderte Position. */
function slideSignature(slide, h) {
  const parts = [
    h,
    slide.layout,
    slide.transition || "",
    slide.css_class || "",
    slide.notes || "",
    (slide.crumbs || []).join("\u0001"),
    slide.background ? slide.background.src + "|" + slide.background.alt + "|" + slide.background.zoom : "",
  ];
  if (slide.children && slide.children.length) {
    for (const c of slide.children) parts.push(slideSignature(c, h));
  } else {
    parts.push((slide.columns || []).join("\n"));
  }
  return parts.join("\u0000");
}

// ─── Zitations-Links → auto-Quellen-Folie ─────────────────────────────────
// Die auto-Quellen-Folie (parseSlides) trägt die Einträge mit id + data-refkey.
// Zitations-Links (@cite: etc., data-refkey) navigieren zur jeweiligen Quelle
// im selben Deck — der Quellen-Tab ist für Studenten nicht erreichbar und
// ein Cross-Page-Anker unnötig. Embedded Reveal-Instanzen (Kachel-Vorschau,
// Editor, Präsentation) haben keinen globalen Reveal-Zugriff → Instanzen pro
// .reveal-Root im WeakMap (aicampusRegisterSlideReveal beim Initialisieren).
const _slideReveals = new WeakMap();
function aicampusRegisterSlideReveal(rootEl, inst) {
  if (rootEl) _slideReveals.set(rootEl, inst);
}

document.addEventListener("click", (e) => {
  // Klick auf Link-Text: e.target kann ein Text-Node sein → Element holen.
  const t = e.target;
  const el = t instanceof Element ? t : (t && t.parentElement) || null;
  const a = el ? el.closest("a[data-refkey]") : null;
  if (!a) return;
  const revealEl = a.closest(".reveal");
  if (!revealEl) return; // kein Reveal (z. B. Kachel-Canvas) → Default-Anker
  e.preventDefault();
  const slidesEl = revealEl.querySelector(".slides");
  if (!slidesEl) return;
  const tops = Array.from(slidesEl.children).filter((el) => el.tagName === "SECTION");
  const h = tops.findIndex((el) => el.classList.contains("quellen"));
  const key = a.getAttribute("data-refkey");
  if (h !== -1) {
    // Mini-Vorschau ohne Quellen-Folie (h === -1): nichts tun — das volle
    // Deck (nach dem Upgrade) enthält sie als letzte Folie.
    const inst = _slideReveals.get(revealEl);
    if (inst) {
      try { inst.slide(h, 0); } catch (err) { /* ältere Instanz */ }
    }
    // Lazy-Deck: Quellen-Folie ggf. erst rendern, dann den Eintrag flashen
    const secs = [tops[h], ...tops[h].querySelectorAll("section")];
    Promise.all(secs.map(fillSlideSection)).then(() => _flashRefEntry(slidesEl, key));
    return;
  }
  _flashRefEntry(slidesEl, key);
});

function _flashRefEntry(slidesEl, key) {
  if (!key) return;
  const entry = slidesEl.querySelector('.aicampus-bibentry[data-refkey="' + key + '"]');
  if (!entry) return;
  entry.classList.remove("ref-flash");
  void entry.offsetWidth; // Reflow, damit ein erneutes Hinzufügen den Fade neu startet
  entry.classList.add("ref-flash");
  clearTimeout(entry._refFlashTimer);
  entry._refFlashTimer = setTimeout(() => entry.classList.remove("ref-flash"), 1500);
  entry.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

/** Block mit ≥2 `--`-Segmenten → Stack: reiner (leerer) Container-Eltern
 *  mit `children` — jede Unterfolie wird wie eine normale Folie geparsed
 *  (eigene Direktiven, Layout, Notiz, Hintergrund; Spiegel von parse_slides
 *  in slides_service.py). */
function _parseStackBlock(segments, index) {
  const stack = _parseSlideBlock("", index);
  stack.children = segments.map((seg) => _parseSlideBlock(seg, index));
  return stack;
}

/** Anzahl anzeigbarer (Blatt-)Folien: normale Folie zählt 1, Stack zählt
 *  seine Unterfolien (stimmt mit Reveal's Folienzähler überein). */
function countSlides(slides) {
  return slides.reduce((n, s) => n + (s.children.length > 0 ? s.children.length : 1), 0);
}

/** Rendert eine Folie in ein Element (<section> oder .slides-canvas).
 *  slideMode: true → slide-eigene Gleichungs-Labels bekommen (S1), (S2), …
 *  und Skript-Labels verlinken zur Gleichung im Skript. */
async function renderSlideInto(slide, container, slidePos) {
  container.innerHTML = "";
  // Teil-Index (p) pari zu _slide_md_parts in api/slides.py: höchstens ein
  // (nicht-leerer) Teil → p = 0 (Spalten sind Renderer-Seite, s. oben).
  // Nur relevant, wenn slidePos gesetzt ist (S-Nummern unlabeled
  // Subfigure-Komplexe aus der slides-refmap).
  const md = slide.columns[0] || "";
  if (md) await renderMarkdown(md, container, { slideMode: true, slidePos: slidePos ? { ...slidePos, p: 0 } : null });
  if (md) {
    // Folienkörper in einen Flex-Container hüllen (.aicampus-slide-body,
    // s. slides.css): layout "default" zentriert ihn im verbleibenden
    // Folienraum, und der Auto-Fit (fitSlideSection unten) skaliert ihn
    // per --slides-body-scale auf die Folie — für ALLE Layouts (center
    // bleibt zentriert, der zentrierte Block wird nur ggf. kleiner).
    // Normalfall: alles NACH der ersten Überschrift (der Titel bleibt in
    // voller Größe). Ohne führende Überschrift: der GANZE Inhalt ist der
    // Körper (kein Titel zu erhalten) → Auto-Fit greift auch dort.
    // Nur eine Überschrift ohne weiteren Inhalt: nichts zu skalieren.
    const mp = container.querySelector(".markdown-preview");
    const first = mp && mp.children[0];
    if (mp && first) {
      const isHeading = /^H[1-6]$/.test(first.tagName);
      if (isHeading && slide.crumbs) first.prepend(_crumbsEl(slide.crumbs));
      if (isHeading && mp.children.length > 1) {
        const body = document.createElement("div");
        body.className = "aicampus-slide-body";
        while (mp.children.length > 1) body.appendChild(mp.children[1]);
        mp.appendChild(body);
      } else if (!isHeading) {
        const body = document.createElement("div");
        body.className = "aicampus-slide-body";
        while (mp.children.length > 0) body.appendChild(mp.children[0]);
        mp.appendChild(body);
      }
    }
  }
}

/* ─── Auto-Fit: Folienkörper (alles nach der ersten Überschrift) skaliert
 *  automatisch auf die Folie — der Titel bleibt in voller Größe.
 *
 *  Skalierung über die Body-Fontsize (--slides-body-scale): Alle Typografie
 *  und Medien-Caps im Körper sind em-basiert → skalieren mit, und die
 *  Layout-Höhe schrumpft WIRKLICH (transform: scale() würde sie nicht
 *  ändern → Reveal's setupPDF blätterte die Folie auf mehrere PDF-Seiten).
 *
 *  Die Skala wird NICHT einmalig aus der Scale-1-Messung berechnet — das
 *  Skalieren ändert Zeilenumbrüche (Stufenfunktion, SUPERlinear: kleinere
 *  Schrift packt mehr Zeichen pro Zeile → weniger Zeilen → die Höhe fällt
 *  schneller als linear). Lineare Korrektur (s·avail/h) würde deshalb
 *  deutlich unter dem Optimum landen (Text unnötig klein). Stattdessen:
 *  Grobsuche nach einer passenden Obergrenze (×0.8-Schritte), dann
 *  Bisektion gegen die größte passende Skala. Die angelegte Skala wurde
 *  immer tatsächlich gemessen als passend (oder MIN-Clamp als Letztausgang
 *  → Fallback: On-Screen safe-center, PDF fließt über, s. slides.css).
 *
 *  Der ganze Loop ist synchrones DOM (Inline-Style + scrollHeight-Read =
 *  gezwungenes Layout) → der Browser malt erst nach dem JS-Task: Der
 *  Nutzer sieht nur den finalen, gefitteten Zustand (kein Settle/Pop).
 *  Nicht-aktive Folien sind display:none (Reveal) → unmaßbar an Ort und
 *  Stelle: Die Messung läuft in einer temporären Offscreen-Box am selben
 *  Element (visibility:hidden behält das Layout → messbar, wird nicht
 *  gemalt; die !important-Inline-Styles schlagen Reveal's CSS).
 */
// Dichte Folien (großes Applet + mehrzeiliger Titel + viele Formeln)
// brauchen deutlich kleinere Skalen, um überhaupt zu passen — Letztausgang,
// bevor der Inhalt über die Folie ragt.
const SLIDE_FIT_MIN = 0.3;
// Bisektions-Schritte zwischen „zu groß" und „passt". Das Bracket kommt
// aus der 2-Punkte-Schätzung (deutlich enger als die alte Grobsuche ab 1.0)
// → 4 Schritte reichen für ~1–2% Skala-Genauigkeit. Jeder Schritt = 1
// gezwungenes Layout einer 960×540-Box.
const SLIDE_FIT_BISECT = 4;
// Zweiter Messpunkt der 2-Punkte-Höhenschätzung (s. fitSlideSection).
const SLIDE_FIT_S2 = 0.6;

// Fit-Epochen: ein Font-Load-Batch (loadingdone) ändert die Glyphen-Metriken
// → alle gemessenen Inhaltshöhen sind potenziell veraltet. Der Fit-Cache
// (pro Section-Element, s. u.) ist u. a. auf diese Epoche keyen; Image-Load
// und Applet-Höhen invalidieren dagegen nur die betroffene Folie.
let slideFitFontEpoch = 0;

/** Fit-Cache einer Folie invalidieren — bei asynchronen Inhalts-/Höhen-
 *  änderungen, die der Cache nicht kennt (Image-Load, Applet-Höhen-
 *  Message). Das nächste fitSlideSection macht dann einen vollen Fit. */
function aicampusInvalidateSlideFit(el) {
  const section = el && el.closest ? el.closest("section") : null;
  if (section) delete section.__aicampusFit;
}

function _slideFitAvailable(section, title) {
  const cs = getComputedStyle(section);
  let avail = section.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
  if (title) {
    const tcs = getComputedStyle(title);
    avail -= title.offsetHeight + parseFloat(tcs.marginTop) + parseFloat(tcs.marginBottom);
  }
  return avail;
}

/** Code-Blöcke (und Display-Formeln, .katex-display) in der Folie, deren
 *  längste Zeile breiter als die Box ist, per Fontgröße verkleinern — bis
 *  die Zeile ohne X-Scroll/Clip passt.
 *  Gilt für PRESENT und PRINT identisch: so bleibt die Code-Ansicht in
 *  beiden Modi pixelgleich (Chalkboard-Notationen aus der Präsentation
 *  übertragen 1:1 in den Print) und die Presentation verliert den
 *  horizontalen Scroll bei überbreitem Code.
 *
 *  Die Fontgröße wird in PX gesetzt (absolut): der Y-Fit
 *  (--slides-body-scale) skaliert em-Größen, px bleibt davon unberührt →
 *  ein danach wachsende Y-Skala erzeugt keinen erneuten Überlauf.
 *
 *  Nur bei {.zoom=auto} (Default): ein explizites {.zoom=X} bzw. bei
 *  Formeln {zoom=X} (Inline-Font vom Renderer) bleibt in der Präsentation
 *  fest → x-Scroll. Im PRINT wird
 *  trotzdem geshrinkt (dort kann man nicht scrollen).
 *
 *  Messen (_widthRatio): Präsentation → das <pre> scrollt (slides.css: das
 *  <code> ist max-content breit), Print → das blockige <code> läuft über.
 *
 *  Rückgabe: true, wenn sich ein Font geändert hat (→ Aufrufer fitet die
 *  Y-Skala neu). */
/** Selektor der Breiten-Fit-Elemente (s. _shrinkWideCodeIn). */
const WIDTH_FIT_SEL = "pre, .katex-display";

/** Ursprüngliche Inline-Fontgröße des <pre> (vom Renderer, z. B. {.zoom})
 *  — beim ersten Aufruf gemerkt, bevor ein Shrink sie
 *  überschreibt. */
function _codeFontOrig(pre) {
  if (pre.dataset.fsOrig === undefined) {
    pre.dataset.fsOrig = pre.style.getPropertyValue("font-size");
  }
  return pre.dataset.fsOrig;
}

/** Breiten-Verhältnis Box/Inhalt (< 1 = zu breit, sonst 1): Code → pre
 *  ODER code läuft über, Formel → die .katex-display selbst. */
function _widthRatio(el) {
  for (const e of el.nodeName === "PRE" ? [el, el.querySelector("code")] : [el]) {
    if (e && e.clientWidth > 0 && e.scrollWidth > e.clientWidth + 1) return e.clientWidth / e.scrollWidth;
  }
  return 1;
}

function _shrinkWideCodeIn(section) {
  let shrank = false;
  const print = document.documentElement.classList.contains("print-pdf");
  section.querySelectorAll(WIDTH_FIT_SEL).forEach((el) => {
    // Immer vom URSPRÜNGLICHEN Font neu berechnen (idempotent): ein
    // vorheriger Shrink (ggf. mit Fallback-Font, bevor der KaTeX-Webfont im
    // Layout aktiv war — die Fallback-Glyphen sind ~2× breiter) wäre sonst
    // eine Einweg-Entscheidung. Basis = Renderer-Inline-Font ({.zoom=X} →
    // "Xem"), NICHT leer: sonst ginge der Zoom verloren.
    const orig = _codeFontOrig(el);
    const prev = el.style.getPropertyValue("font-size");
    const prevEff = parseFloat(getComputedStyle(el).fontSize);
    if (orig) el.style.setProperty("font-size", orig, "important");
    else el.style.removeProperty("font-size");
    // Rückgabe „geändert“ = EFFEKTIVE Schriftgröße (bei der aktuellen
    // Folien-Skala) hat sich geändert — nicht der Style-String: ein Limit,
    // das bei der aktuellen Skala gar nicht greift (min(…) wählt die
    // natürliche Größe), ändert das Layout nicht → kein weiterer Y-Fit.
    // Unverändert → vorherigen Style behalten (= Zustand des Y-Fits).
    const done = () => {
      const nowEff = parseFloat(getComputedStyle(el).fontSize);
      if (Math.abs(nowEff - prevEff) <= 0.005 * prevEff) {
        if (prev) el.style.setProperty("font-size", prev, "important");
        else el.style.removeProperty("font-size");
      } else {
        shrank = true;
      }
      if (el.nodeName !== "PRE" && !orig) aicampusClipResidual(el);
    };
    if (orig && !print) return done(); // fester Zoom → x-Scroll gewollt
    if (_widthRatio(el) >= 1) return done();
    // Breiten-Limit (px) iterativ bestimmen (max. 4×): nicht alles skaliert
    // mit dem Font (px-Padding, y-Scrollbar) → ein einzelner Verhältnis-
    // Schritt lässt Rest-Überlauf.
    const scale = parseFloat(getComputedStyle(section).getPropertyValue("--slides-body-scale")) || 1;
    const base = parseFloat(getComputedStyle(el).fontSize);
    let fs = base;
    // Schritt mind. 1 %: Glyphenbreiten runden (Hinting, KaTeX-px-Teile) →
    // winzige Schritte ändern die Breite u. U. gar nicht (Rest-Scroll 1px).
    for (let i = 0, r; i < 6 && (r = _widthRatio(el)) < 1; i++) {
      fs = Math.floor(fs * Math.min(r, 0.99) * 100) / 100;
      el.style.setProperty("font-size", fs + "px", "important");
    }
    // Font = min(natürliche Größe × Folien-Skala, Breiten-Limit): das Limit
    // hängt nicht von der Y-Skala ab (Spaltenbreite fix) → der Y-Fit danach
    // macht nichts unnötig klein (bei kleiner Skala greift die natürliche
    // Größe) und nutzt frei gewordenen Platz. Stabil ohne Schleife.
    const nat1 = base / scale;
    el.style.setProperty("font-size",
      `min(calc(${nat1.toFixed(3)}px * var(--slides-body-scale, 1)), ${fs}px)`, "important");
    done();
  });
  return shrank;
}

/** Gibt es in der Folie Code, dessen längste Zeile breiter als die Box ist?
 *  (Billige X-Check für den Fit-Cache-Fast-Path — pro <pre> ein gezwungenes
 *  Layout, nur Folien mit Code sind betroffen.) */
function _hasWideCodeIn(section) {
  const print = document.documentElement.classList.contains("print-pdf");
  for (const pre of section.querySelectorAll(WIDTH_FIT_SEL)) {
    if (_codeFontOrig(pre) && !print) continue; // fester Zoom → x-Scroll gewollt
    if (_widthRatio(pre) < 1) return true;
  }
  return false;
}

/** Auto-Fit für EINE Folie: --slides-body-scale so setzen, dass der
 *  Folienkörper (inkl. aller versteckter Fragments — die bleiben im
 *  Layout) in den Folienraum unterhalb des Titels passt. Synchron.
 *
 *  Fit-Cache (section.__aicampusFit): der Fit ist teuer (mehrere
 *  erzwungene Layouts), und das Mount-Prozedere fitet ein Deck mehrfach
 *  (Present: initial + nach Font-Batches; Print: bei Class-Set +
 *  doPrint). Solange sich nichts geändert hat — Geometrie (W/H UND avail:
 *  im Print wandern die Sections vor setupPDF noch in die .pdf-page-Box,
 *  deren Padding avail ändert → Cache-Hit wäre eine zu große Skala),
 *  CSS-Modus (Print-CSS ändert alle Code-Höhen) und Font-Epoche — ist das
 *  Ergebnis gültig → Cache-Hit = 0 Layouts. Nur Font-Batches (Epoche-Bump)
 *  erfordern mehr als nichts: eine einzelne Messung bei der alten Skala —
 *  passt sie noch (und kein Code wurde durch neue Fonts breiter) → Skala
 *  behalten (font-swap verschiebt Höhen nur um paar px; re-bisektieren
 *  wäre sichtbar nichts wert). Alles andere = voller Fit.
 *
 *  Voller Fit, pro Runde: überbreite Code-Boxen shrinken (immer NEU vom
 *  ursprünglichen CSS-Font — idempotent, s. _shrinkWideCodeIn), dann Y-Fit
 *  — der Shrink macht den Körper kürzer (die Skala darf wachsen) und eine
 *  wachsende Skala kann bei em-Code neuen Breiten-Überlauf erzeugen
 *  (nächste Runde fängt ihn). Max. 3 Runden.
 *
 *  Y-Fit: 2-Punkte-Linien-Schätzung (Höhen bei Skala 1 und 0.6) liefert
 *  ein enges Bracket um das Optimum — enger als die alte ×0.8-Grobsuche
 *  ab 1.0, die auf dichten Folien 4+ Messungen brauchte. Die Höhe ist
 *  nur durch Text-Umbruch leicht superlinear → die Schätzung ist
 *  konservativ (liegt unter dem Optimum); die Bisektion im Bracket findet
 *  das echte Maximum. Extrem dichte Folien (selbst 0.6 passt nicht)
 *  fallen auf die alte Grobsuche ab. */
function fitSlideSection(section, W, H) {
  const mp = section.querySelector(":scope > .markdown-preview");
  const body = mp && mp.querySelector(":scope > .aicampus-slide-body");
  if (!body) {
    section.style.removeProperty("--slides-body-scale");
    return;
  }
  // Erstes Kind IST der Body (Slide ohne führende Überschrift: ganzer
  // Inhalt skaliert, s. renderSlideInto) → kein Titel, der Platz
  // behält.
  const title = mp.children[0] === body ? null : mp.children[0];
  const prevStyle = section.getAttribute("style");
  // Refit einer bereits layouteten Folie (sichtbar oder im viewDistance):
  // AM ORT messen — die Folie hat dort exakt W×H (height:100% des
  // Reveal-Canvases). Die Offscreen-Box würde die Folie kurz ausblenden/
  // verschieben und Applets flackern (Visibility-/Relayout → neue
  // Höhen-Message → neuer Refit → …). Der initiale Fit (display:none)
  // braucht die Offscreen-Box weiterhin.
  const cs0 = getComputedStyle(section);
  const inPlace = cs0.display !== "none" &&
    Math.abs(section.clientHeight - H) <= 1 &&
    Math.abs(section.clientWidth - W) <= 1;
  const setImp = (p, v) => section.style.setProperty(p, v, "important");
  const mode = document.documentElement.classList.contains("print-pdf") ? 1 : 0;
  // „--“-Unterfolie: ist der Stack-Container display:none (vor initialize(),
  // außerhalb der viewDistance), hilft display:block an der Unterfolie
  // nicht — alles misst 0 → falsche Skala. Container für die Messung
  // ebenfalls (unsichtbar) einblenden; Restore im finally.
  const stack = section.parentElement && section.parentElement.tagName === "SECTION" &&
    getComputedStyle(section.parentElement).display === "none" ? section.parentElement : null;
  const stackPrevStyle = stack ? stack.getAttribute("style") : null;
  if (stack) {
    stack.style.setProperty("display", "block", "important");
    stack.style.setProperty("visibility", "hidden", "important");
  }
  if (!inPlace) {
    setImp("display", "block");
    setImp("visibility", "hidden");
    setImp("position", "fixed");
    section.style.setProperty("left", "-99999px");
    section.style.setProperty("top", "0");
    setImp("width", W + "px");
    setImp("height", H + "px");
    // PRINT: bis setupPDF die Section in die .pdf-page-Box verschoben hat
    // (2 Frames nach Class-Set) matchen die Regeln „.pdf-page > section"
    // (Padding, box-sizing, text-align) und die layout-center-Flex-Regel
    // NICHT → finale Geometrie hier per Inline-Styles erzwingen (Restore
    // läuft unten über prevStyle). Sonst läuft der Fit auf falscher
    // avail/Breite: der doPrint-Pass müsste alles neu fiten, und Applets
    // melden für die falsche Boxbreite eine zu kleine Höhe.
    const parent = section.parentElement;
    if (mode === 1 && !(parent && parent.classList.contains("pdf-page"))) {
      setImp("box-sizing", "border-box");
      setImp("padding", "calc(1.5em * var(--slides-padding-scale, 1)) calc(2.5em * var(--slides-padding-scale, 1)) calc(2.4em * var(--slides-padding-scale, 1))");
      if (section.classList.contains("layout-center")) {
        setImp("display", "flex");
        setImp("flex-direction", "column");
        setImp("justify-content", "center");
        setImp("align-items", "center");
        setImp("text-align", "center");
      } else {
        setImp("text-align", "left");
      }
    }
  }
  const avail = _slideFitAvailable(section, title);
  let best = null;
  let s = 1;
  // In-place ist der Body ein gestrecktes Flex-Kind (flex:1 1 auto) →
  // scrollHeight = Boxhöhe (≈ avail, ±1px Subpixel-Rundung), NICHT die
  // Inhaltshöhe → passtende Folien würden als 1px-Überlauf erkannt und auf
  // MIN runtergeworfen. Streckung für die Messung neutralisieren (synchron,
  // Wiederherstellung vor dem Paint → kein Flicker, kein Applet-Refit).
  const flexSave = body.style.flex;
  body.style.flex = "0 0 auto";
  try {
    const fits = (sc) => {
      section.style.setProperty("--slides-body-scale", String(sc));
      return body.scrollHeight <= avail + 0.5; // +0.5px: Subpixel-Rundung
    };
    const cached = section.__aicampusFit;
    // Cache-Hit: nichts geändert (inkl. avail — s. u.) → gültig, 0 Layouts.
    if (cached && cached.mode === mode && cached.w === W && cached.h === H &&
        cached.avail === Math.round(avail) && cached.epoch === slideFitFontEpoch) {
      return;
    }
    // Nur die Font-Epoche ist neu (gleiche Geometrie/Modus): eine Messung
    // bei der alten Skala genügt — noch passt (und kein überbreiter Code,
    // und kein bereits geshrinkter Code) → behalten. (Verändertes avail ist
    // hier automatisch abgedeckt: fits() misst gegen die AKTUELLE avail.)
    // Geschrunkener Code (Inline-Font aus einem früheren Shrink) zählt NICHT:
    // seine px-Größe gilt für den Font, der beim damaligen Shrink lag — neue
    // Fonts → Shrink muss neu berechnet werden (voller Fit).
    if (cached && cached.mode === mode && cached.w === W && cached.h === H &&
        fits(cached.scale) && !_hasWideCodeIn(section) &&
        ![...section.querySelectorAll(WIDTH_FIT_SEL)].some(p => p.style.getPropertyValue("font-size") !== _codeFontOrig(p))) {
      section.__aicampusFit = { mode, w: W, h: H, avail: Math.round(avail), epoch: slideFitFontEpoch, scale: cached.scale };
      return;
    }
    // {.height=auto}-Blöcke (Höhen-Shrink s. u.; ein früherer Shrink wird
    // von _shrinkWideCodeIn auf den Original-Font zurückgesetzt)
    const autoPres = [...section.querySelectorAll("pre.aicampus-code-hauto")];
    for (let round = 0; round < 3; round++) {
      // Ab Runde 2 bei der in der Vorrunde gefundenen Skala prüfen (s. u.):
      // ändert der Breiten-Shrink dort nichts, gilt der Y-Fit → fertig.
      const shrank = _shrinkWideCodeIn(section);
      if (round > 0 && !shrank) break;
      const h1 = (section.style.setProperty("--slides-body-scale", "1"), body.scrollHeight);
      if (h1 <= avail + 0.5) {
        best = 1;
      } else {
        section.style.setProperty("--slides-body-scale", String(SLIDE_FIT_S2));
        const h2 = body.scrollHeight;
        if (h2 <= avail + 0.5) {
          // Skala 1 zu groß, S2 passt: 2-Punkte-Schätzung der Inhaltshöhe
          // (gerade Linie durch (1, h1) und (S2, h2)) → s0, dann enges
          // Bracket: passt s0 → Optimum in [s0, 1), sonst in (S2, s0].
          const slope = (h1 - h2) / (1 - SLIDE_FIT_S2);
          const s0 = slope < 0.5
            ? SLIDE_FIT_S2
            : Math.min(0.999, Math.max(SLIDE_FIT_MIN, SLIDE_FIT_S2 + (avail - h2) / slope));
          let lo, hi;
          if (fits(s0)) { lo = 1; hi = s0; } else { lo = s0; hi = SLIDE_FIT_S2; }
          // Bisektion: die Höhe ist monoton steigend in der Skala →
          // „passt" ist monoton → konvergiert gegen die größte passende
          // Skala (lo = zu groß, hi = passt, immer lo > hi).
          for (let i = 0; i < SLIDE_FIT_BISECT && lo - hi > 0.004; i++) {
            const mid = (lo + hi) / 2;
            if (fits(mid)) hi = mid; else lo = mid;
          }
          best = hi;
        } else {
          // Selbst S2 passt nicht (sehr hoher Inhalt, selten): Grobsuche
          // ABWÄRTS ab S2 (×0.8; lo = größt bekannte zu-große Skala).
          let lo = SLIDE_FIT_S2;
          let hi = null;
          while (lo > SLIDE_FIT_MIN) {
            const sc = Math.max(SLIDE_FIT_MIN, lo * 0.8);
            if (fits(sc)) { hi = sc; break; }
            lo = sc;
          }
          if (hi !== null) {
            for (let i = 0; i < SLIDE_FIT_BISECT && lo - hi > 0.002; i++) {
              const mid = (lo + hi) / 2;
              if (fits(mid)) hi = mid; else lo = mid;
            }
            best = hi;
          }
          s = SLIDE_FIT_MIN; // auch MIN zu groß → Letztausgang MIN
        }
      }
      if (!shrank) break;
      if (best !== null) section.style.setProperty("--slides-body-scale", String(best));
    }
    // Folie passt selbst auf Minimal-Skala nicht: die „frei skalierbaren“
    // Elemente — {.height=auto}-Code und Display-Formeln ohne festen Zoom —
    // GLEICHMÄSSIG weiter verkleinern (Faktor aus ihrer Gesamthöhe inkl.
    // Margins), bis die Folie passt (kein y-Overflow, auch im Print).
    // Iterativ: nicht alles skaliert mit dem Font (px-Padding, Text).
    const shrinkable = [
      ...autoPres,
      ...[...section.querySelectorAll(".katex-display")].filter((k) => !_codeFontOrig(k)),
    ];
    if (best === null && shrinkable.length) {
      section.style.setProperty("--slides-body-scale", String(SLIDE_FIT_MIN));
      for (let i = 0; i < 4; i++) {
        const over = body.scrollHeight - avail;
        if (over <= 0.5) break;
        let total = 0;
        for (const el of shrinkable) {
          const cs = getComputedStyle(el);
          total += el.offsetHeight + parseFloat(cs.marginTop) + parseFloat(cs.marginBottom);
        }
        if (total <= 0) break;
        const f = Math.max(total - over, 1) / total;
        for (const el of shrinkable) {
          const fs = parseFloat(getComputedStyle(el).fontSize) * f;
          el.style.setProperty("font-size", Math.floor(fs * 100) / 100 + "px", "important");
        }
      }
    }
  } finally {
    body.style.flex = flexSave;
    if (prevStyle !== null) section.setAttribute("style", prevStyle);
    else section.removeAttribute("style");
    if (stack) {
      if (stackPrevStyle !== null) stack.setAttribute("style", stackPrevStyle);
      else stack.removeAttribute("style");
    }
  }
  // Style-Write nur bei geänderter Skala (sonst: Reflow → Applet-Relayout
  // → neue Höhen-Message → Refit-Schleife).
  const final = String(best !== null ? best : s);
  if (section.style.getPropertyValue("--slides-body-scale") !== final) {
    section.style.setProperty("--slides-body-scale", final);
  }
  section.__aicampusFit = { mode, w: W, h: H, avail: Math.round(avail), epoch: slideFitFontEpoch, scale: parseFloat(final) };
}

/** Macrotask-Yield: Event-Loop an Eingaben/Rendering abgeben — für
 *  chunked async Pipelines, die die UI nicht einfrieren dürfen (z. B.
 *  Editor-Preview). `await` auf gecachte Promises ginge nur als
 *  Microtask → keine Event-Loop-Abgabe. */
function yieldToMain() {
  return new Promise((r) => setTimeout(r, 0));
}

/** Auto-Fit für ALLE (Blatt-)Folien eines .slides-Containers — vor
 *  reveal.initialize() aufrufen (s. o.). W/H = logische Folien-Größe
 *  (960 × 960/Ratio), unabhängig von der Viewport-Größe. */
function fitSlides(slidesEl, W, H) {
  slidesEl.dataset.slideFitW = String(W);
  slidesEl.dataset.slideFitH = String(H);
  slidesEl.querySelectorAll("section").forEach((s) => {
    if (s.querySelector(":scope > section")) return; // Stack-Eltern: kein eigener Körper
    delete s.dataset.fitPending; // Lazy-Marke (s. fitSlidesLazy) — alles wird jetzt gefitet
    fitSlideSection(s, W, H);
  });
}

/** Folie, die `el` enthält, neu fiten — für asynchrone Höhenänderungen
 *  nach dem initialen Fit (Image-Load, Applet-Höhen-Message). W/H kommen
 *  aus dem dataset von fitSlides. Cache-Invalidierung davor: die Änderung
 *  kennt der Fit-Cache nicht → voller Fit statt Cache-Hit. */
function aicampusRefitSlideOf(el) {
  const section = el && el.closest ? el.closest("section") : null;
  const slidesEl = section ? section.closest(".slides") : null;
  if (!section || !slidesEl) return;
  if (section.querySelector(":scope > section")) return;
  // Noch nicht gefitet (Lazy-Fit, fitPending): der spätere Fit misst die
  // neue Höhe ohnehin mit → kein Refit (bei vielen Bildern sonst ein voller
  // Fit pro Bild-Load während des Ladens).
  if (section.dataset.fitPending !== undefined) return;
  const W = parseFloat(slidesEl.dataset.slideFitW);
  const H = parseFloat(slidesEl.dataset.slideFitH);
  if (!isFinite(W) || !isFinite(H)) return;
  aicampusInvalidateSlideFit(section);
  fitSlideSection(section, W, H);
}

/** Lazy-Deck (Präsentation, große Decks): statt ALLE Folien vor dem ersten
 *  Paint zu rendern + fiten, nur die Folien um die Startfolie — der Rest
 *  existiert zunächst als Shell (buildSlideShell, ohne Inhalt) bzw. als
 *  fitPending markiert (display:none, s. slides.css) und wird per
 *  lazySlidesInBackground nach Abstand zur AKTUELLEN Folie nachgeliefert.
 *  ensureSlidesNear (slidechanged) fitet Ziel ±1 synchron VOR dem Paint
 *  (falls schon gerendert) und rendert fehlendes ±2 sofort nach.
 *  onFilled(leaf): Seiten-Hook nach dem Rendern einer Folie (Reveal-Sync,
 *  Highlight, Applets, Fragen-Markierungen). */
function _slideLeaves(top) {
  return top.querySelector(":scope > section") ? [...top.querySelectorAll(":scope > section")] : [top];
}
function _slideTops(slidesEl) {
  return [...slidesEl.querySelectorAll(":scope > section")];
}
// Folie (inkl. Unterfolien) als „noch zu fiten" markieren — schon beim
// Aufbau (vor dem Einhängen): markierte Folien sind display:none (slides.css)
// → Font-Loads/Reveal-Init layouten nicht das ganze Deck.
function markSlideFitPending(top) {
  for (const leaf of _slideLeaves(top)) leaf.dataset.fitPending = "1";
}
function fitSlidesLazy(slidesEl, W, H, h) {
  slidesEl.dataset.slideFitW = String(W);
  slidesEl.dataset.slideFitH = String(H);
  _slideTops(slidesEl).forEach(markSlideFitPending);
  fitPendingSlidesNear(slidesEl, W, H, h);
}
function _fitIfPending(leaf, W, H) {
  if (leaf.dataset.fitPending === undefined || !slideIsFilled(leaf)) return;
  delete leaf.dataset.fitPending;
  fitSlideSection(leaf, W, H);
}
// Synchron (vor dem Paint): gerenderte, noch nicht gefitete Folien h±1.
function fitPendingSlidesNear(slidesEl, W, H, h) {
  const tops = _slideTops(slidesEl);
  for (let i = Math.max(0, h - 1); i <= Math.min(tops.length - 1, h + 1); i++) {
    _slideLeaves(tops[i]).forEach((leaf) => _fitIfPending(leaf, W, H));
  }
}
// Folien h±r rendern (Shells füllen) — ohne Fit (vor initialize()).
async function fillSlidesNear(slidesEl, h, r, onFilled) {
  const tops = _slideTops(slidesEl);
  for (let i = Math.max(0, h - r); i <= Math.min(tops.length - 1, h + r); i++) {
    for (const leaf of _slideLeaves(tops[i])) {
      if (slideIsFilled(leaf)) continue;
      await fillSlideSection(leaf);
      if (onFilled) onFilled(leaf);
    }
  }
}
// slidechanged: Ziel ±1 sofort fiten (gerendert → synchron vor dem Paint),
// fehlendes ±2 rendern (async; Sprung auf eine ungerenderte Folie zeigt sie
// kurz leer), danach ±1 fiten.
async function ensureSlidesNear(slidesEl, W, H, h, onFilled) {
  fitPendingSlidesNear(slidesEl, W, H, h);
  await fillSlidesNear(slidesEl, h, 2, onFilled);
  fitPendingSlidesNear(slidesEl, W, H, h);
}
/** Restliche Folien rendern + fiten, jeweils die der aktuellen Folie
 *  (curH()) nächste zuerst; Yield pro Schritt (Seite bleibt bedienbar).
 *  alive() = false → abbrechen (Remount: andere Sections im DOM). */
async function lazySlidesInBackground(slidesEl, W, H, curH, alive, onFilled) {
  const tops = _slideTops(slidesEl);
  while (alive()) {
    const h = curH();
    let next = null;
    let best = Infinity;
    tops.forEach((top, i) => {
      const d = Math.abs(i - h);
      if (d >= best) return;
      for (const leaf of _slideLeaves(top)) {
        if (!slideIsFilled(leaf) || leaf.dataset.fitPending !== undefined) { next = leaf; best = d; return; }
      }
    });
    if (!next) return;
    if (!slideIsFilled(next)) {
      await fillSlideSection(next);
      if (onFilled) onFilled(next);
    } else {
      _fitIfPending(next, W, H);
    }
    await yieldToMain();
  }
}

// Image-Load: die Bildhöhe ist erst nach dem Laden bekannt → Folie neu
// fiten. "load" bubblert nicht → Capture-Phase am document.
document.addEventListener("load", (e) => {
  if (e.target instanceof HTMLImageElement) aicampusRefitSlideOf(e.target);
}, true);

// Fonts: der initiale Fit läuft VOR dem KaTeX-Webfont-Load (die Fonts werden
// erst durch das Formel-Rendering angefordert) — font-swap ändert die
// Formel-Höhen (paar px) → ohne Refit passen dichte Folien danach nicht.
// "loadingdone" feuert nach JEDEM Font-Load-Batch (fonts.ready wäre ein
// One-Shot, der vor dem KaTeX-Rendering schon gefeuert haben kann).
// Epoche bumpen: die Fit-Caches sind damit „nur Fonts veraltet" → jeder
// Refit kostet eine einzige Messung bei der alten Skala (statt voller
// Bisektion), es sei denn, die Folie passt nicht mehr / Code breiter.
if (document.fonts && document.fonts.addEventListener) {
  document.fonts.addEventListener("loadingdone", () => {
    slideFitFontEpoch++;
    // Chunked (Yield pro Folie): jeder Refit ist ein gezwungenes Layout —
    // synchron über ein großes Deck wäre das eine Freeze-Strecke (v. a.
    // beim ersten Render, wenn die KaTeX-Fonts hier nachladen).
    // Noch nicht gefitete Folien (fitPending) überspringen: ihr späterer
    // Lazy-/Background-Fit misst ohnehin mit den neuen Fonts.
    (async () => {
      for (const slidesEl of document.querySelectorAll(".slides[data-slide-fit-w]")) {
        const W = parseFloat(slidesEl.dataset.slideFitW);
        const H = parseFloat(slidesEl.dataset.slideFitH);
        if (!isFinite(W) || !isFinite(H)) continue;
        for (const s of slidesEl.querySelectorAll("section")) {
          if (s.querySelector(":scope > section")) continue;
          if (s.dataset.fitPending !== undefined) continue;
          fitSlideSection(s, W, H);
          await yieldToMain();
        }
      }
    })();
  });
}

/* Seitenverhältnis (Breite/Höhe) aus dem Theme — kommt als CSS-Variable
 * --slides-aspect von :root (bzw. inline bei der Design-Vorschau). */
function slideAspectRatio(el) {
  try {
    const v = getComputedStyle(el).getPropertyValue("--slides-aspect").trim();
    const n = parseFloat(v);
    if (isFinite(n) && n > 0) return n;
  } catch (e) { /* fall through */ }
  return 16 / 9;
}

/**
 * Kachel-Vorschau: erste Folie in 960×(960/Ratio) rendern, auf die
 * Kachelbreite skalieren. thumbEl = .slides-thumb (aspect-ratio aus Theme).
 */
async function renderSlideThumb(slide, thumbEl, themeClass) {
  thumbEl.innerHTML = "";
  const ratio = slideAspectRatio(thumbEl);
  const W = 960;
  const H = Math.round(W / ratio);
  const s = (thumbEl.clientWidth / W) || 0.3;

  const scaler = document.createElement("div");
  scaler.className = "slides-thumb-scaler";
  scaler.style.width = W + "px";
  scaler.style.height = H + "px";
  scaler.style.transform = `scale(${s})`;

  const canvas = document.createElement("div");
  canvas.className = "slides-canvas layout-" + slide.layout + (themeClass ? " theme-" + themeClass : "");
  scaler.appendChild(canvas);
  thumbEl.appendChild(scaler);

  await renderSlideInto(slide, canvas);
}

/**
 * Baut ein <section> für Reveal: Layout-Klasse, Transition, optionaler
 * Fußzeilen-Text (data-footer), gerenderte Folie + Sprechernotiz.
 *
 * Die Notiz wird als <aside class="notes"> gerendert (Nicht das
 * data-notes-Attribut): das lokale Reveal-NOTES-Plugin liest in seiner
 * sendState()-Funktion ausschließlich die aside.notes-Elemente — das
 * Attribut würde dort durch den (leeren) aside.notes-Branch überschrieben
 * und in der Speaker-View nie angezeigt.
 */
async function buildSlideSection(slide, footerText, slidePos) {
  if (!(slide.children && slide.children.length > 0)) {
    const section = buildSlideShell(slide, footerText, slidePos);
    await fillSlideSection(section);
    return section;
  }
  // Vertikaler Stack (`--`-Unterfolien): Reveal-Nest <section>
  // <section>…</section>…</section>. Der Eltern-Section ist ein reiner
  // (inhaltloser) Container ohne Layout-Klasse — Reveal erkennt am
  // <section>-Kind automatisch den Stack; jede Unterfolie wird wie eine
  // normale Folie gebaut (eigene Transition/Notiz/Hintergrund).
  const stack = document.createElement("section");
  stack.className = "slides-stack";
  for (let v = 0; v < slide.children.length; v++) {
    // v = Unterfolien-Index (Parität zur slides-refmap-Iteration).
    const pos = slidePos ? { ...slidePos, v } : null;
    stack.appendChild(await buildSlideSection(slide.children[v], footerText, pos));
    // Yield: großer Stack = eine Sync-Strecke pro Unterfolie (KaTeX) —
    // ohne Yield bliebe der Editor im Editor-Preview-Build eingefroren.
    await yieldToMain();
  }
  return stack;
}

/** Folien-Shell OHNE Inhalt (Lazy-Rendering, s. fillSlideSection): alle
 *  Attribute (Layout, Footer, uid, Hintergrund, Transition) + Sprecher-
 *  notiz — billig, kein renderMarkdown. Stacks: Container + Unterfolien-Shells. */
function buildSlideShell(slide, footerText, slidePos) {
  if (slide.children && slide.children.length > 0) {
    const stack = document.createElement("section");
    stack.className = "slides-stack";
    slide.children.forEach((child, v) => {
      stack.appendChild(buildSlideShell(child, footerText, slidePos ? { ...slidePos, v } : null));
    });
    return stack;
  }
  const section = document.createElement("section");
  section.className = "layout-" + slide.layout + (slide.css_class ? " " + slide.css_class : "");
  // Standard-Transition: Auto-Animate (Inhalte animieren zwischen den
  // Folien ineinander). "transition: fade|slide|zoom|none" setzt eine
  // klassische Transition (und damit kein data-auto-animate). Gezoomte
  // Applets ({zoom=X}) überspringt das Auto-Animate per
  // autoAnimateMatcher-Config (siehe aicampusAutoAnimateMatcher) — sie
  // faden ein/aus, der Inline-Transform-Zoom bleibt erhalten.
  const transition = slide.transition || SLIDE_DEFAULT_TRANSITION;
  if (footerText) section.setAttribute("data-footer", footerText);
  if (slide.uid) section.setAttribute("data-slide-uid", slide.uid); // Live-Notizen (slide_uid)
  const pos = slidePos ? { ...slidePos, v: 0 } : null;
  section.__aicSlide = slide; // Inhalt rendert fillSlideSection
  section.__aicPos = pos;
  // Folien-Hintergrund (background: ![Titel](…)):
  // - Präsentation/Vorschau: Reveal's natives Hintergrund-System
  //   (data-background-image / data-background-iframe) → deckt den ganzen
  //   Viewport ab, auch die Letterbox, in die Reveal .slides skaliert.
  //   .html-Applets UND externe Websites bleiben per
  //   data-background-interactive klickbar (Reveal-Design: dann ist der
  //   Folieninhalt dieser Folie nicht klickbar).
  // - ?print-pdf: Element IN der Folie (pro PDF-Seite; Applet ist
  //   interaktiv, damit Einstellungen vor dem Druck angepasst werden
  //   können) — Reveal's Bg-System ist im Print-Modus ausgeblendet.
  //   NUR NACH renderSlideInto bauen — die setzt innerHTML und würde das
  //   Element sonst löschen.
  if (slide.background) {
    // .html-Applet oder externe Website (http(s)-URL ohne Bild-Endung)
    // → Iframe; Erkennung/Sandbox-Regeln wie in markdown-renderer.js.
    const isApplet = isAppletSrc(slide.background.src);
    if (SLIDES_IS_PRINT_PDF) {
      const bg = document.createElement(isApplet ? "iframe" : "img");
      bg.className = "aicampus-slide-bg";
      bg.src = slide.background.src;
      let appletZoom = null;
      if (isApplet) {
        bg.setAttribute("sandbox", appletSandboxAttr(slide.background.src));
        bg.title = slide.background.alt;
        bg.loading = "lazy";
        const z = slide.background.zoom;
        if (z) {
          // Zoom wie bei 6a (markdown-renderer.js): Layout-Box 1/zoom +
          // transform scale — sichtbare Fläche unverändert, Inhalt ×z
          // (oben links verankert). Inline schlägt die 100%-Regel für
          // .aicampus-slide-bg (slides.css). Bei z<1 ist die Box größer
          // als die Folie → Clip-Wrapper (s. .aicampus-slide-bg-clip).
          bg.style.width = `calc(100% / ${z})`;
          bg.style.height = `calc(100% / ${z})`;
          bg.style.transform = `scale(${z})`;
          bg.style.transformOrigin = "0 0";
          appletZoom = z;
        }
      } else {
        bg.alt = slide.background.alt;
      }
      section.classList.add("slides-has-bg");
      if (appletZoom) {
        // Sections sind im print-pdf-Modus overflow:visible → ein
        // rausgezoomtes (größerer Box) Bg würde in die Nachbar-PDF-Seiten
        // bluten. In einem foliengroßen Clip-Wrapper abschneiden.
        const clip = document.createElement("div");
        clip.className = "aicampus-slide-bg-clip";
        clip.appendChild(bg);
        section.appendChild(clip);
      } else {
        section.appendChild(bg);
      }
    } else if (isApplet) {
      section.setAttribute("data-background-iframe", slide.background.src);
      section.setAttribute("data-background-interactive", "");
      // Reveal kennt kein natives Bg-Iframe-Zoom → wireBgZoom liest den
      // Faktor aus diesem Attribut und skaliert das (lazy) angelegte Iframe.
      if (slide.background.zoom) {
        section.setAttribute("data-background-zoom", String(slide.background.zoom));
      }
    } else {
      section.setAttribute("data-background-image", slide.background.src);
    }
  }
  if (transition === "autoanimate") {
    section.setAttribute("data-auto-animate", "");
  } else {
    section.setAttribute("data-transition", transition);
  }
  if (slide.notes) {
    const aside = document.createElement("aside");
    aside.className = "notes";
    aside.textContent = slide.notes; // plain text → kein HTML-Injection-Risiko
    section.appendChild(aside);
  }
  return section;
}

/** Inhalt einer Blatt-Shell rendern (einmalig; parallele Aufrufe teilen
 *  sich dasselbe Promise). renderSlideInto setzt innerHTML → die Shell-
 *  Kinder (Print-Hintergrund, aside.notes) danach wieder anhängen —
 *  gleiche Reihenfolge wie früher (Inhalt, Hintergrund, Notiz). */
function fillSlideSection(section) {
  if (!section.__aicSlide) return Promise.resolve();
  if (!section.__aicFill) {
    section.__aicFill = (async () => {
      const keep = [...section.childNodes];
      keep.forEach((n) => n.remove());
      await renderSlideInto(section.__aicSlide, section, section.__aicPos);
      keep.forEach((n) => section.appendChild(n));
      section.__aicFilled = true;
    })();
  }
  return section.__aicFill;
}
function slideIsFilled(leaf) {
  return !leaf.__aicSlide || leaf.__aicFilled === true;
}

// transition-Werte, die reveal.css als Wrapper-Klasse kennt (s. reveal.css:
// .reveal.slide / .reveal.fade / .reveal.none / …). Mehr als wir in
// SLIDE_TRANSITIONS exponieren, damit auch fremde data-transition-Werte
// sauber geräumt/gesetzt werden.
const SLIDE_TRANSITION_CLASSES = ["none", "fade", "slide", "convex", "concave", "zoom", "linear"];

/**
 * Per-Slide-Transition (transition: fade|slide|zoom|none) intuitiv machen:
 * Reveal's data-transition wirkt CSS-seitig NUR auf die eigene Sektion —
 * die AUSSCHIEDENDE Folie animiert mit ihrer eigenen Transition bzw. (bei
 * Standard-Auto-Animate-Folien ohne data-transition) mit der GLOBALEN
 * Wrapper-Klasse (config.transition). Ohne Korrektur: hybride Übergänge
 * (Ausgang global slide + Eintreffen fade) und „transition: none“ schneidet
 * nur die Zielfolie ab, während die Ausgangsfolie noch wegglipt.
 *
 * Korrektur: Die explizite Transition der ZIEL-Folie gilt für den ganzen
 * Wechsel — beim beforeslidechange (feuert VOR updateSlides(), also noch
 * vor der past/present-Klassenänderung → ein einziger Style-Recalc mit
 * finaler Wrapper-Klasse) wird die Wrapper-Klasse auf die
 * Ziel-Transition gesetzt. Ohne explizite Ziel-Transition gilt die
 * Deck-Standard-Transition (config.transition). Auto-Animate-Paare (beide
 * Folien data-auto-animate) laufen über Reveal's AutoAnimate mit
 * disable-slide-transitions und sind von der Wrapper-Klasse unabhängig.
 *
 * Pro Reveal-Instanz aufrufen (Editor: pro renderPreview — configure()
 * räumt nur die eigene Config-Transition auf, nicht Reste älterer
 * Instanzen; deshalb setzt der Start-Reset unten die Wrapper-Klasse
 * aktiv zurück).
 */
function wirePerSlideTransitions(reveal, revealRootEl) {
  const global = reveal.getConfig().transition || "none";
  const setWrapper = (name) => {
    if (SLIDE_TRANSITION_CLASSES.indexOf(name) === -1) name = global;
    SLIDE_TRANSITION_CLASSES.forEach((c) => revealRootEl.classList.remove(c));
    revealRootEl.classList.add(name);
  };
  setWrapper(global);
  reveal.on("beforeslidechange", (ev) => {
    // Indexe je nach Reveal-Version im Event selbst oder in ev.detail
    const h = ev.indexh ?? (ev.detail && ev.detail.indexh);
    const v = ev.indexv ?? (ev.detail && ev.detail.indexv);
    if (h == null) return;
    const slidesEl = revealRootEl.querySelector(".slides");
    if (!slidesEl) return;
    let dest = slidesEl.querySelectorAll(":scope > section")[h];
    if (!dest) return;
    // Vertikaler Stack: Ziel = die aktive Unterfolie (Index aus dem
    // Event, geclamped).
    const vSlides = dest.querySelectorAll(":scope > section");
    if (vSlides.length) {
      dest = vSlides[Math.max(0, Math.min(v | 0, vSlides.length - 1))] || dest;
    }
    const t = dest.getAttribute("data-transition");
    setWrapper(SLIDE_TRANSITION_CLASSES.indexOf(t) !== -1 ? t : global);
  });
}

/**
 * Folien-Hintergrund-Zoom ({zoom=X} bei background: ![…](….html/Website)):
 * Reveal legt das Bg-Iframe mit 100%×100% an und skaliert es nicht
 * (data-background-size wirkt nur auf CSS-Background-Images) → den Zoom
 * setzen wir selbst: Layout-Box 1/zoom + transform scale(zoom) — exakt wie
 * der Applet-Zoom bei 6a (markdown-renderer.js): sichtbare Fläche bleibt
 * die Folie, der Iframe-Inhalt wird ×zoom größer (oben links verankert;
 * das Applet layoutet in der 1/zoom-großen Box und wird vergrößert).
 *
 * MÜSSE NACH `await reveal.initialize()` aufgerufen werden (wie
 * wireKatexFragmentResort): Das initiale slidechanged feuert während
 * start(), also VOR der Listener-Registrierung → die aktuelle Folie wird
 * direkt angewendet. backgrounds.update() (lazy Iframe-Anlage) läuft
 * synchron NACH dem slidechanged-Dispatch → erst im nächsten Frame greift
 * der Iframe (requestAnimationFrame).
 */
function wireBgZoom(reveal) {
  const apply = (section) => {
    if (!section) return;
    const z = parseFloat(section.getAttribute("data-background-zoom"));
    const content = section.slideBackgroundContentElement;
    const iframe = content && content.querySelector ? content.querySelector("iframe") : null;
    if (!iframe) return;
    if (!z) return; // kein Zoom → Reveal's 100%×100% bleibt wirksam
    // Reveal legt das Bg-Iframe mit max-width/max-height: 100% inline an —
    // bei z<1 würde die 1/zoom-Box damit auf die Foliengröße gekappt und
    // der Inhalt in die obere-linke Ecke geschrumpft. Caps aufheben
    // (Präzedenz: reveal.css hebt genau diese Caps für Video-Bgs auf).
    iframe.style.maxWidth = "none";
    iframe.style.maxHeight = "none";
    iframe.style.width = `calc(100% / ${z})`;
    iframe.style.height = `calc(100% / ${z})`;
    iframe.style.transform = `scale(${z})`;
    iframe.style.transformOrigin = "0 0";
  };
  // Aktuelle Folie (Deep-Link #/n: der Bg ist nach initialize() geladen).
  apply(reveal.getCurrentSlide());
  reveal.on("slidechanged", (e) => {
    requestAnimationFrame(() => apply(e.currentSlide));
  });
}

// Node-Typen von Reveal's IMPLIZITEM Auto-Animate-Text-Matching
// (h1–h6, p, li, pre — Key: nodeName + ":::" + innerText). Medien
// (img, video, iframe) werden per src gematcht und haben kein innerText.
const AUTOANIMATE_TEXT_NODES = /^(H[1-6]|P|LI|PRE)$/;

/**
 * Reveal-Config `autoAnimateMatcher`: Auto-Animate-Paare filtern und
 * gezoomte Applets (data-zoom) überspringen — sonst würde AutoAnimate den
 * Inline-Transform (scale) des Iframes animieren/zerstören. Ausgefilterte
 * Elemente werden von Reveal als nicht passende behandelt (ein-/ausfaden),
 * ihr transform-Zoom bleibt unangetastet.
 *
 * Zusätzlich: IMPLIZITE Text-Paare mit leerem innerText verwerfen.
 * innerText ist leer für unentdeckte Fragments (visibility:hidden) und
 * display:none-Inhalt (aside.notes) — solche Elemente teilen sich den
 * degenerierten Key (z. B. "LI:::") und paaren sich per Index mit den
 * leeren Elementen der Nachbarfolie → Translate- + Fontsize-Morph
 * ("driftende Einblendung") ohne jeglichen Autor-Intent. Explizite
 * Paare (data-id) bleiben unberührt; Medien-Paare (src-Key) ebenfalls.
 *
 * Wichtig: `this` ist die AutoAnimate-Instanz (Reveal ruft den Matcher per
 * matcher.call(this, fromSlide, toSlide) auf) → getAutoAnimatePairs steht
 * hier als Instanz-Methode zur Verfügung.
 */
function aicampusAutoAnimateMatcher(fromSlide, toSlide) {
  const pairs = this.getAutoAnimatePairs(fromSlide, toSlide);
  return pairs.filter((pair) => {
    if (pair.from.hasAttribute("data-zoom") || pair.to.hasAttribute("data-zoom")) return false;
    if (pair.from.hasAttribute("data-id") || pair.to.hasAttribute("data-id")) return true;
    if (AUTOANIMATE_TEXT_NODES.test(pair.from.nodeName) || AUTOANIMATE_TEXT_NODES.test(pair.to.nodeName)) {
      return (pair.from.innerText || "").trim() !== "" && (pair.to.innerText || "").trim() !== "";
    }
    return true;
  });
}

/**
 * Fragment-Schritte neu ableiten, sobald eine Folie gelayoutet ist (s.
 * aicampusResortFragments in markdown-renderer.js). Beim Markdown-Render
 * sind die Sections noch display:none (Reveal-CSS), daher kann die
 * visuelle Fragment-Reihenfolge (z. B. KaTeX-Underbraces) erst richtig
 * sortiert werden, wenn die Folie sichtbar ist — bzw. im Print-Modus,
 * noch bevor Reveal's setupPDF die Fragments auf PDF-Seiten paginiert.
 *
 * MÜSSE NACH `await reveal.initialize()` aufgerufen werden: Der Aufruf
 * läuft dann exakt zu dem Zeitpunkt, an dem Reveal's "ready" gerade
 * gefeuert hat — ein `.on("ready")`-Listener wäre zu spät registriert
 * (Reveal feuert es via setTimeout(1ms) aus start(); das Rennen mit
 * setupPDF's erstem rAF geht je nach Umgebung unterschiedlich aus, s. unten).
 *
 * @param {object} reveal initialisierte Reveal-Instanz
 * @param {HTMLElement} slidesEl Element, das die Sections enthält (.slides)
 */
function wireKatexFragmentResort(reveal, slidesEl) {
  const resort = (slide, resync) => {
    if (!slide || !slide.querySelector(".markdown-preview")) return;
    aicampusResortFragments(slide);
    // Sichtbarkeit an die (ggf. neuen) Indizes anpassen: Ohne angezeigte
    // Fragments ist data-fragment=-1 (Ausgangszustand); bei einem Deep-Link
    // (#/2/1) zeigt der alte Index auf den zugehörigen visuellen Schritt.
    // Im Print-Modus resync=false — Reveal's setupPDF verwaltet den
    // Fragment-Visibility-Zustand pro PDF-Seite selbst (ein vorheriges
    // .visible würde in die per Fragment-State geklonten Seiten wandern).
    if (resync) {
      try {
        reveal.fragments.update(
          parseInt(slide.getAttribute("data-fragment") || "-1", 10)
        );
      } catch (e) { /* ignore */ }
    }
  };
  if (/print-pdf/.test(window.location.search)) {
    // Die Ableitung muss VOR setupPDF's Fragment-Paginierung laufen (die
    // erfolgt 2 Animation-Frame nach dem Setzen von html.print-pdf).
    // Zwei Timing-Varianten: Unter Headless kann setupPDF's erster rAF
    // VOR Reveal's 1ms-Ready-Timer kommen → die Klasse ist dann beim
    // Aufruf bereits gesetzt (→ jetzt synchron ableiten; die Sections
    // sind gelayoutet und die Rects gültig). Andernfalls fängt der
    // MutationObserver das Class-Set synchron (Microtask) ab — ebenfalls
    // noch vor der Paginierung.
    const doPrintResort = () => {
      slidesEl.querySelectorAll("section").forEach((s) => {
        // Stack-Eltern (`--`-Stapel) NIEMALS als Container resorten:
        // Die [data-frag]-Sammlung würde dann über ALLE Kinder-Folien
        // hinweg laufen (flache, cross-slide-Liste) und Gates früherer
        // Unterfolien würden den Inhalt späterer Unterfolien "verschlingen"
        // → falsche Fragment-Schritte + leere Print-Seiten. Die Kinder
        // werden in derselben Schleife einzeln (korrekt) abgearbeitet.
        if (s.querySelector(":scope > section")) return;
        resort(s, false);
      });
    };
    if (document.documentElement.classList.contains("print-pdf")) {
      doPrintResort();
    } else {
      const mo = new MutationObserver(() => {
        if (!document.documentElement.classList.contains("print-pdf")) return;
        mo.disconnect();
        doPrintResort();
      });
      mo.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["class"],
      });
    }
  } else {
    // Präsentation/Vorschau: "ready" hat beim Aufruf bereits gefeuert
    // (initialize() löst genau dort auf) → direkt für die aktuelle Folie
    // ableiten; ein .on("ready")-Listener wäre zu spät registriert. Das
    // deckt auch Deep-Links (#/2/1) ab — das initiale slidechanged feuert
    // während start(), also VOR der Listener-Registrierung.
    resort(reveal.getCurrentSlide(), true);
    reveal.on("slidechanged", (e) => resort(e.currentSlide, true));
  }
}
