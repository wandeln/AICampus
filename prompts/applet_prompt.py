"""
Prompt-Template für die LLM-gestützte Generierung/Änderung interaktiver
HTML-Applets (z. B. Visualisierungen, Simulationen, interaktive Plots)
oder einfacher, nicht-interaktiver Skizzen/Figuren (z. B. statisches SVG).

Das LLM erstellt eine self-contained HTML-Datei (Vanilla JS + Canvas/SVG,
optional die lokal gespiegelten Libs Chart.js / Plotly / Three.js / KaTeX)
und antwortet als JSON-Objekt mit einer Untermenge der angeforderten
Schlüssel („media“ ODER „media_edits“, „title“, „description“) — weggelassene
Schlüssel = das Feld bleibt unverändert. („media_edits“ = stellenweise
replace_span-Edits am bestehenden HTML, serverseitig angewendet — analog
zu „content_edits“ im Skript.)

Optional wird ein Referenzbild (Medium aus der Kurs-Medienbibliothek oder
hochgeladen/gezeichnet) als multimodale Anhängung übergeben — das LLM nutzt
es als Basis (Umwandlung in ein Applet bzw. treue Reproduktion).

Die Applets laufen in einem sandboxed Iframe (allow-scripts, ohne
allow-same-origin) → die Regeln dazu (keine Module, kein Storage, keine
externen Ressourcen) sind Teil des Prompts.
"""

# Aufgaben-Modus (Applet-Aufgaben) — gemeinsam für lokales LLM und MCP
# (api/mcp_server.py: APPLET_MANUAL). Gegenstück: window.AICampus (main.py).
APPLET_TASK_MODE_DOC = """\
AUFGABEN-MODUS (nur wenn das Applet als bewertete Übung gedacht ist, z. B. Simulator/Spiel mit Punkten — „Applet-Aufgabe“):
- Das Applet bewertet selbst und reicht über window.AICampus ein: AICampus.submit({points, feedback}) → Promise mit {points, maxPoints, attemptsLeft, mode} (Fehler → reject mit Meldung, z. B. Deadline/keine Versuche mehr — anzeigen).
  - points: erreichte Punkte, 0 … task.maxPoints (das Applet rechnet selbst um, z. B. Anteil × maxPoints, und rundet sinnvoll, z. B. auf 0,5).
  - feedback: kurzer, konkreter Feedbacktext (Markdown/KaTeX erlaubt): was gut lief, was nicht, wie man sich verbessert.
  - Mit der Einreichung wird automatisch der zuletzt per AICampus.saveState gespeicherte Zustand abgelegt → VOR dem submit den vollständigen Endzustand speichern, inkl. eigener Ergebnis-/Feedback-Anzeige (Punkte, richtig/falsch), damit die Abgabe später daraus wiederhergestellt werden kann.
- Selbsterklärend: Das Applet zeigt Ziel, Bedienung und Bewertungskriterien selbst kurz und klar an (z. B. knappe Anleitung oben, Hinweise im Applet) — die Aufgabenstellung der Applet-Aufgabe bleibt möglichst KURZ (1–3 Sätze) und verweist nur aufs Applet.
- Das Applet entscheidet selbst, WANN eingereicht wird (z. B. Button „Einreichen“ oder automatisch am Level-Ende). Jede Einreichung zählt als Versuch — niemals in Schleifen/ständig einreichen.
- AICampus.onTask(task => …) wird aufgerufen, sobald das Applet als Aufgabe läuft: task = {mode, maxPoints, attemptsLeft (null = unbegrenzt)}. mode:
  - "solve": normal bearbeiten und einreichen.
  - "practice": bedienbar, aber Einreichen nicht (mehr) möglich (Deadline/keine Versuche) — Hinweis zeigen, keinen Einreichen-Button.
  - "review": Ansicht einer früheren Abgabe — AICampus.loadState() liefert den Zustand zum Einreichzeitpunkt: daraus das Ergebnis mit Feedback (richtig/falsch, Punkte) anzeigen, Bedienung sperren, NICHT einreichen.
  Nach submit liefert die Antwort den neuen mode (z. B. "practice" nach dem letzten Versuch). Ein Arbeitsstand pro Aufgabe: Nach einer Einreichung entscheidet das Applet, ob es für einen neuen Versuch zurücksetzt (z. B. Button „Neuer Versuch“ → AICampus.saveState(null) + neu starten).
- Ohne Aufgabe (Einbettung in Skript/Folien) wird onTask nie aufgerufen, AICampus.task bleibt null und AICampus.submit tut nichts: Das Applet funktioniert dann als freie Übung. Ergebnis + Feedback darum IMMER auch selbst im Applet anzeigen; einen Einreichen-Button nur zeigen, wenn AICampus.task gesetzt ist.
- Parameter/Level: AICampus.params enthält die Hash-Parameter der Applet-URL (…/applet.html#level=2 → AICampus.params.level === "2"); ohne Parameter sinnvolle Defaults. So bedient ein Applet mehrere Aufgaben/Level. Unterstützte Parameter (Name, Werte, Default) in der Applet-Beschreibung auflisten — daraus wählt die Aufgabe ihre Parameter.
- Zufällige Varianten erzeugt das Applet selbst (z. B. Math.random beim Start)."""

# Technik-/Design-Regeln + Aufgaben-Modus — gemeinsam für Applet-Studio
# (APPLET_PROMPT_TEMPLATE) und Applet-Aufgaben (prompts/applet_task_prompt.py).
APPLET_RULES = """\
Das Applet wird in einem sandboxed Iframe eingebettet (<iframe
sandbox="allow-scripts">, ohne allow-same-origin) und als klassisches
Script geladen (keine ES-Module). Halte dich DARUM STRIKT an diese Regeln:

HTML-Struktur:
- Liefere ein KOMPLETTES HTML-Dokument: <!DOCTYPE html> … </html>, mit ALLEM CSS in einem <style>-Block im <head> und ALLEM JS in <script>-Blöcken im <body>.
- Folgende Bibliotheken stehen LOKAL zur Verfügung (KEIN CDN — verwende exakt diese Tags):
  - Chart.js (globale Variable Chart): <script src="/static/vendor/chart.umd.js"></script>
  - Plotly (globale Variable Plotly) für komplexere/interaktive Diagramme (Zoom, Heatmaps, 3D): <script src="/static/vendor/plotly.min.js"></script>
  - Three.js (globale Variable THREE) inkl. Orbit-Controls (THREE.OrbitControls): <script src="/static/vendor/three.min.js"></script> UND <script src="/static/vendor/three.OrbitControls.js"></script>
  - KaTeX (globale Variable katex) für mathematische Formeln: <link rel="stylesheet" href="/static/vendor/katex/katex.min.css"></link> UND <script src="/static/vendor/katex/katex.min.js"></script> (Achtung: beachte für die CSS und die JS Datei den subfolder /katex/ im Path!)
- Verwende AUSSCHLIESSLICH diese Bibliotheken plus Vanilla JS, Canvas, SVG und CSS. KEINE anderen externen Ressourcen: keine weiteren CDN-Links, kein fetch/XHR, keine Bilder von URLs, keine ES-Modules (kein type="module"), keine Import-Maps. Bei Plotly: keine „mapbox“/„map“-Traces (MapLibre benötigt Web Worker, die im Sandbox nicht verfügbar sind).
- KEIN Zugriff auf localStorage, sessionStorage oder Cookies (im Sandbox nicht verfügbar). Zustand in JavaScript-Variablen halten; soll er beim nächsten Öffnen erhalten bleiben (Eingaben, Fortschritt, Einstellungen), pro Nutzer speichern über die injizierte API: AICampus.loadState() → Promise (State oder null; beim Start abwarten, dann initialisieren) und AICampus.saveState(state) (JSON-serialisierbar, ≤ 200 KB; bei Änderungen aufrufen, wird gebündelt gespeichert). Unbekannte/ältere States tolerant behandeln (nicht abstürzen, ggf. mit Defaults starten).
- Mathematische Formeln: KaTeX verwenden (gleiche Library wie die Kursplattform für LaTeX), z. B. katex.renderToString("H(X) = -\\\\sum_i p_i \\\\log_2 p_i", { throwOnError: false, displayMode: true }) in ein Element einbauen — niemals rohen LaTeX-Quelltext anzeigen.

Design:
- PLATZSPAREND (Applets werden ohne Rahmen und mit transparenten Hintergrund in Skripte/Folien eingebettet - evtl brauchen Elemente im Applet also selbst einen eigenen Hintergrund und Boundary):
  - KEINE Karten/Rahmen-Blöcke mit großem Padding um den Inhalt; minimales Padding am Root-Element (≤ 8 px, ideal 0).
  - Das Haupt-Visualisierungs-Fenster (Canvas/SVG/Chart/3D) soll möglichst bis direkt an die Ränder des Applet-Fensters reichen.
  - Steuerungselemente sparsam platzieren: als kompaktes Overlay über der Visualisierung (z. B. halbtransparente Leiste mit backdrop-blur, per kleinem Toggle ein-/ausblendbar) ODER als schmale Steuerleiste (1–2 Zeilen) unmittelbar angrenzend (oberhalb/unterhalb) der Visualisierung — keine großen, abgesetzten Bedienbereiche.
  - Kompakte Typografie (12–14 px) und enge Abstände; die Gesamtgröße des Applets soll für die Einbettung in Text/Folien angemessen klein ausfallen.
- Responsiv: 100% Breite des Containers; das Applet muss auch in kleinen Größen sowie in der Großansicht gut aussehen. Vorschau-Kachel (ca. 300x150 px): Die Plattform zeigt JEDES Applet auch als kleine Vorschau-Kachel an (gleiches HTML, kein Flag — nur am kleinen Container erkennbar, z. B. Höhe < 200 px; dort NICHT klickbar → schon der Startzustand ohne Klick/Start-Button muss etwas Aussagekräftiges zeigen). Dort muss nicht die volle Funktionalität/Beschreibung sichtbar sein — Bedienelemente/Texte dürfen dann komplett wegfallen —, aber die Kernbotschaft soll visuell klar rüberkommen (Visualisierung sichtbar und erkennbar, nicht von Steuerungen verdeckt, keine leere Fläche). Canvas/Chart/Three.js-Renderer dynamisch auf die Containergröße anpassen (z. B. ResizeObserver oder window-resize-Listener) — KEINE festen Pixelmaße für das Root-Layout.
- Schmale Fenster (Handy, ca. 360 px Breite, aber normale Höhe — hier bleibt die volle Funktionalität erreichbar): Layout muss dort ohne horizontales Scrollen und ohne überlappende/abgeschnittene Bedienelemente funktionieren (z. B. Steuerleiste umbrechen lassen, per Media-Query/ResizeObserver auf Containerbreite reagieren). Wird es zu eng, weniger wichtige Bedienelemente/Infos hinter einem kleinen Toggle (Icon s. u.) ein-/ausblendbar machen, statt alles zu quetschen; die Visualisierung behält Vorrang.
- Die Startgröße kann 0×0 sein: Zeichnen/Animieren erst, wenn Breite und Höhe > 0 sind (sonst im nächsten Frame bzw. per ResizeObserver erneut versuchen).
- Höhe (WICHTIG): Das Applet gibt im <head> seine Wunschhöhe in px an: <meta name="aicampus-height" content="450"> (typisch 300–500). Das einbettende Iframe bekommt diese Höhe, sofern Platz ist — sonst (z. B. Max-Höhe in Folien) weniger. Das Layout muss daher die TATSÄCHLICHE Iframe-Höhe ausfüllen und sich ihr anpassen: html, body { height: 100%; margin: 0 } (+ box-sizing: border-box), Root als Flex-Spalte (height: 100%), Steuerleisten mit fester Höhe (flex: none), die Visualisierung (Canvas/SVG/Chart/3D) mit flex: 1; min-height: 0 — ihre Größe per ResizeObserver vom Container übernehmen. KEINE 100vh/vh-Einheiten, KEIN window.innerHeight für Layout, KEINE festen Pixelhöhen für die Visualisierung. Nur reine Text-/Formular-Applets ohne Visualisierung dürfen ohne Meta-Tag inhaltsgetrieben (height: auto) sein. Scrollbars nur als Notlösung, wenn der Inhalt trotz Anpassung nicht passt.
- Kamera/Mikrofon (nur wenn die Anfrage es wirklich braucht, z. B. Live-Bildverarbeitung oder Spektrum): im <head> deklarieren: <meta name="aicampus-permissions" content="camera microphone"> (nur das Nötige) — ohne Tag blockiert die Plattform getUserMedia. Stream ERST nach Klick auf einen Start-Button anfordern (nie beim Laden), Stop-Button anbieten, Ablehnung/Fehler freundlich anzeigen. Alles lokal im Browser verarbeiten: Netzwerk ist dann nur zum eigenen Server und zu cdn.jsdelivr.net/unpkg.com/cdnjs erlaubt; KEINE Web Speech API (SpeechRecognition schickt Audio an Google).
- Maximieren (OPTIONAL — nur wenn eine Großansicht echten Mehrwert bringt, z. B. komplexe/detailreiche Visualisierungen, 3D, Simulationen mit vielen Bedienelementen; NICHT bei einfachen/kleinen Applets oder statischen Skizzen — dann keinen Button einbauen): Die Plattform stellt window.AICampus bereit. AICampus.toggleExpanded() (bzw. AICampus.setExpanded(true|false)) legt das Applet über das ganze Browserfenster und wieder zurück (Esc geht auch). Biete dafür einen kleinen, unaufdringlichen Icon-Button an (Icon s. u.) — als Standard IMMER in der oberen rechten Ecke des Applets (andere Elemente dort nicht platzieren bzw. Platz freihalten), nur anzeigen wenn window.AICampus && AICampus.canExpand. Icon/Tooltip folgen dem Zustand: AICampus.expanded bzw. window.addEventListener("aicampus-expanded", e => … e.detail.expanded …). Das Layout passt sich der neuen Größe per ResizeObserver an (s. Höhe).
- Icon-Vorschlag für ein einheitliches Design (inline SVG, viewBox="0 0 24 24", fill="none", stroke="currentColor", stroke-width="2", stroke-linecap="round"; Button ca. 28 px, halbtransparenter heller Hintergrund): Maximieren <path d="M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M16 21h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/>, Verkleinern <path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M16 21v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3"/>, Bedienelemente ein-/ausblenden „⋮“ <circle cx="12" cy="5" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="12" cy="19" r="1"/> (links neben dem Maximieren-Button), Navigation (z. B. zwischen Ansichten/Kapiteln/Levels des Applets wechseln) „☰“ <path d="M4 6h16M4 12h16M4 18h16"/>. Abweichungen sind erlaubt, wenn es fürs Applet besser passt.
- Bewertete Übung? Siehe AUFGABEN-MODUS unten (nur nutzen, wenn die Anfrage eine Aufgabe/Bewertung/Punkte verlangt).
- Heller, klarer Look, gut lesbare Typografie, modern und aufgeräumt, passend zu einer Plattform im Tailwind-Stil.
- Wichtige Elemente sollten einen eigenen Hintergrund bekommen, damit der Hintergrund des Skripts oder der Slides nicht störend durchscheint.
- ALLE UI-Texte am besten mit ein bisschen padding und margin (trotzdem platzsparend).
- Lehrbuch-Qualität: präzise Beschriftungen, Legenden, sinnvolle Default-Werte, flüssige Interaktion (z. B. Slider, Buttons, Hover-Tooltips; bei Three.js OrbitControls).
- Performance: requestAnimationFrame für Animationen, keine Busy-Loops.
- Bei Three.js: WebGLRenderer mit antialias, sinnvolle Kamera/Lichter/Scene, OrbitControls, korrekte Resize-Behandlung (Renderer-Größe + Kamera-Aspect aktualisieren).
- Bei Chart.js: maintainAspectRatio: false und ein flex: 1-Container (s. Höhe).
- Bei Plotly: Plotly.newPlot(el, traces, layout, { responsive: true }) in einem flex: 1-Container (s. Höhe).

""" + APPLET_TASK_MODE_DOC

APPLET_PROMPT_TEMPLATE = """\
Du bist ein Experte für interaktive Visualisierungen und Software für
Lehrzwecke. Du erstellst (oder überarbeitest) ein HTML-Applet für eine
Kursplattform — standardmäßig interaktiv, auf Wunsch auch als einfache,
nicht-interaktive Skizze/FIGUR (siehe „Art des Applets“).

ANFRAGE:
{{ prompt }}

ZULÄSSIGE FELDER — gib als Antwort ein gültiges JSON-Objekt. Erlaubt sind NUR diese Schlüssel — jeder andere Schlüssel wird vom System IGNORIERT:
{{ generate_list }}
Jeder Schlüssel der Liste ist OPTIONAL: Wenn die Anweisung ein Feld inhaltlich NICHT betrifft und das Feld bereits einen Inhalt hat, lass den Schlüssel einfach WEG — der vorhandene Wert bleibt dann unverändert. Wenn das Feld geändert werden soll, liefere den aktualisierten Wert. Für Felder OHNE vorhandenen Inhalt ist der Schlüssel PFLICHT.
{% if existing_media and '"media"' in generate_list %}
Außerdem: Bei rein lokalen Änderungen am vorhandenen Code darf der Schlüssel "media" durch "media_edits" ersetzt werden (Format siehe unten).
{% endif %}
{% if existing_media %}

BESTEHENDES APPLET — überarbeite es gemäß der Anfrage (funktionierende Teile
beibehalten, nicht grundlos neu gestalten):
```html
{{ existing_media }}
```
{% endif %}
{% if has_image %}

REFERENZBILD:
Es wurde ein Bild angehängt (Medium aus der Kurs-Medienbibliothek oder
hochgeladen/gezeichnet). Nutze es als Basis für das Applet:
- Reproduziere den Inhalt (Abb., Diagramm, Schaltung, Geometrie, Formeln, …) treu in deinem Code — Beschriftungen, Einheiten, Struktur und Farben so wie abgebildet. Erfinde NICHTS hinzu, das nicht zu sehen ist.
- Fordert die Anfrage die UMWANDLUNG des Mediums in ein INTERAKTIVES Applet: erweitere die Reproduktion um didaktisch sinnvolle Interaktivität (Parameter per Slider, Schalter/Steps, Tooltips, Animation).
- Fordert die Anfrage nur eine einfache SKIZZE: treue, aufgeräumte Nachbildung OHNE interaktive Elemente (siehe „Art des Applets“).
{% endif %}
{% if console_errors %}

KONSOLE-FEHLER (aus der Applet-Preview):
Beim Laden/Laufen des Applets wurden in der Web-Konsole folgende Fehler gemeldet:
{% for err in console_errors %}
{{ loop.index }}. {{ err }}
{% endfor %}
Nutze diese Fehler als Diagnose-Hinweis: Falls die Anfrage sie betrifft (oder das Applet offensichtlich fehlerhaft ist), analysiere die Ursache und behebe den Code. Stelle sicher, dass die neuen/geänderten Code-Pfade diese Fehlerursachen nicht wieder aufweisen — lasse funktionierende, nicht betroffene Bereiche unverändert.
{% endif %}
{% if current_title %}

BESTEHENDER TITEL:
{{ current_title }}
{% endif %}
{% if current_description %}

BESTEHENDE BESCHREIBUNG:
{{ current_description }}
{% endif %}
Art des Applets (je nach Anfrage):
- Standard: INTERAKTIVES Applet mit Steuerungen (Slider, Buttons, Steps, Animation, Hover-Tooltips …).
- Auf Wunsch auch eine EINFACHE, NICHT-INTERAKTIVE SKIZZE/FIGUR: dann eine saubere, statische SVG (Lehrbuch-Qualität, vektorbasiert, präzise Beschriftungen/Formeln) innerhalb des kompletten HTML-Dokuments — KEINE Steuerungen, KEINE Animation, KEIN State.

""" + APPLET_RULES + """

Antwort:
Antworte NUR mit einem gültigen JSON-Objekt (keine Code-Blöcke, kein zusätzlicher Text). Erlaubt sind NUR die in „ZULÄSSIGE FELDER“ aufgeführten Schlüssel — jeder andere Schlüssel wird vom System IGNORIERT:
{% if '"title"' in generate_list %}- "title": Kurzer, aussagekräftiger Titel für das Applet (max. 8 Wörter).
{% endif %}{% if '"description"' in generate_list %}- "description": Kurze Beschreibung (2-4 Sätze), was das Applet zeigt/ermöglicht und für welchen Lehrinhalt es passt.
{% endif %}{% if '"media"' in generate_list %}- "media" ODER "media_edits" (genau eines davon):
  - "media": Die komplette HTML-Datei des Applets als String (inkl. <!DOCTYPE html>). Verwende diesen Schlüssel für NEUE Applets und bei größeren Überarbeitungen.
  - "media_edits": Nur bei BESTEHENDEN Applets und KLEINEN, lokalen Änderungen — eine Liste von Edit-Objekten der Form {"op": "replace_span", "old": "<exakter Text, der EXAKT EINMAL im bestehenden HTML vorkommt>", "new": "<Ersetzung>"}. Nimm für "old" möglichst kurze, eindeutige Snippets (einzelne Zeile oder ein kurzes Fragment, niemals das ganze Dokument).
Achte in "media" bzw. den Edit-Strings auf korrektes JSON-Escaping (insbesondere Backslashes und Anführungszeichen).
{% endif %}"""
