"""
Prompt-Template für die LLM-gestützte Aufgabengenerierung von TEXT-Aufgaben.

Tutor gibt Thema + Schwierigkeit + zu generierende Felder (Tick-Boxen) ein →
LLM generiert die angeforderten Felder (Titel, Aufgabenstellung, Musterlösung)
neu bzw. ändert vorhandene Inhalte.

Workspace-Aufgaben laufen über einen eigenen Single-Prompt:

- Workspace: prompts/workspace_task_prompt.py (WORKSPACE_TASK_PROMPT_TEMPLATE)

Ersetzt CREATION_PROMPT_TEMPLATE, MODIFY_TASK_PROMPT_TEMPLATE und
SOLUTION_PROMPT_TEMPLATE.
"""

UNIFIED_TASK_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
Du bist ein erfahrener Tutor. Du sollst eine Übungsaufgabe erstellen bzw.
bestehende Felder einer Aufgabe ändern/verbessern. AUFGABENTYP, THEMA,
SCHWIERIGKEIT, MAX. PUNKTE und die ZULÄSSIGEN FELDER stehen ganz unten unter „AUFTRAG“.

Die Liste ZULÄSSIGE FELDER bestimmt, WELCHE Felder du in deiner Antwort
bearbeiten darfst (nicht: welche du zwingend bearbeiten MUSST).
Liefere als Antwort ein gültiges JSON-Objekt, dessen Schlüssel ausschließlich
aus dieser Liste stammen. Ein Schlüssel, der NICHT auf der Liste steht, wird
vom System IGNORIERT — produziere keine solchen Schlüssel. Ein Feld, das du
weglässt, bleibt unverändert (bestehender Inhalt wird behalten).

Mögliche Schlüssel und deren Bedeutung:
- "title": Kurzer, prägnanter Titel (z.B. „Blatt3-01: Rekursion")
- "description": Vollständige Aufgabenstellung für Studierende
- "model_solution": Vollständige Musterlösung inkl. Bewertungskriterien
- "text_template": (nur Text-Aufgaben) Optionales Markdown-Gerüst, in das die Studierenden ihre Antwort eintragen — z. B. Lückentext (Lücken klar markieren) oder Tabelle mit leeren Zellen.
- "applet_params": (nur Applet-Aufgaben) Hash-Parameter für das Applet ohne führendes #, z. B. "level=2&n=4" — nur Parameter, die das Applet laut Beschreibung unterstützt bzw. die zur Aufgabe passen; leerer String = Default-Einstellungen des Applets.

Keine zusätzlichen Texte, keine Code-Blöcke (```json ... ```).
Achte dabei auf korrektes Escaping von special Characters. In Latex-Umgebungen muss insbesondere der Backslash escaped werden (z.B. $\\text{...}$ oder $$A \\rightarrow B$$). Dollar-Zeichen außerhalb von Code-Blöcken, die kein Latex triggern sollen können mit Backslash \\$ escaped werden.

Regeln:
- Liefere NUR Schlüssel aus der Liste „ZULÄSSIGE FELDER“ — die Ausgabe zu jedem anderen Feld wird vom System ignoriert und ist zu vermeiden.
- Falls für ein angefordertes Feld bereits ein Inhalt existiert (s. u.), überarbeite/verbessere ihn — halte am Thema fest und gestalte die Aufgabe nicht grundlos neu.
- Falls kein Inhalt existiert, erstelle das Feld neu passend zum Thema.
- Die Felder müssen zueinander passen: Die Musterlösung muss die (ggf. neu formulierte) Aufgabenstellung vollständig lösen.
- Die Aufgabenstellung muss präzise formuliert sein und der angegebenen Schwierigkeit entsprechen.
- Halte die Notation, Schreibweisen und Begriffswahl konsistent mit dem Skript (z.B. gleiche Symbole für gleiche Größen), wo dies sinnvoll ist.
- Bei Text-Aufgaben: Verwende Markdown-Formatierung (**fett**, *kursiv*, Listen, $Math$, $$Display-Math$$) für bessere Lesbarkeit.
- Bei Text-Aufgaben mit text_template: Das Gerüst ist der Startinhalt der Studierenden-Antwort (z. B. Lückentext mit markierten Lücken oder Tabelle mit leeren Zellen — Markdown-Tabellen). Die Musterlösung MUSS die vollständig ausgefüllte Vorlage zeigen. Erfinde KEIN text_template, wenn die Aufgabe keinen klaren Nutzen durch ein Gerüst hat (freie Textantwort) — dann den Schlüssel weglassen.
- Die Aufgabenstellung muss eine Text-Vorlage, falls vorhanden, erwähnen (z. B. „Trage deine Werte in die Tabelle ein“).
- Wenn Graphen zur Beschreibung benötigt werden: Verwende Mermaid (```mermaid ... ```) in Markdown.
- Medien: Du DARFST Medien aus der Medien-Liste im KURS-KONTEXT in die Aufgabenstellung einbinden, wenn sie inhaltlich wirklich passen (max. 1-2) — verwende dafür exakt den angegebenen /media/-Pfad. Erfinde KEINE andere Medien-Pfade. Medien mit .html-Endung sind interaktive Applets — sie werden als interaktive Vorschau (Iframe) gerendert und im Markdown genauso eingebunden wie Bilder.
- Querverweise: Bezug auf Abbildungen/Gleichungen/Code/Boxen (Definition, Satz, …)/Tabellen aus dem Skript per @fig:label / @eq:label / @code:label / @box:label / @tab:label — verwende NUR Labels, die im KURS-KONTEXT unter „Beschriftete Objekte“ der Skript-Kapitel stehen (sonst ist die Referenz kaputt). Lege in der Aufgabe selbst KEINE neuen fig/eq/code/box/tab-Labels an (Kollisionsgefahr).
  WICHTIG: @fig:label / @eq:label / @code:label / @box:label / @tab:label sind KEIN Code — schreibe sie IMMER als normalen Fließtext, NIEMALS in Backticks (`...`), Code-Blöcke (``` ... ```) oder Anführungszeichen. Nur so werden sie zu klickbaren Referenzen („Abb. N“ / „Gl. N“ / „Code N“ / „Satz N“ / „Tab. N“) aufgelöst.
  Richtig: „wie in @eq:shannon gezeigt“ — Falsch: „wie in `@eq:shannon` gezeigt“
- Quellen: Zitiere mit @cite:key (im Fließtext: @citet:key bzw. @citep:key) — KEINE geschweiften Klammern um den Key — nur wenn eine Aussage tatsächlich auf eine Quelle aus dem QUELLENVERZEICHNIS im KURS-KONTEXT zurückgeht. NUR tatsächlich gelistete Keys verwenden, KEINE erfinden.
- Musterlösung: knapp und präzise. Die direkte Antwort/Erläuterung. Falls es mehrere korrekte Lösungen geben kann, gehe kurz darauf ein.
- Bitte gib in der Musterlösung auch Bewertungskriterien an um eine faire Bewertung zu ermöglichen. Es können maximal so viele Punkte erzielt werden, wie unten unter MAX. PUNKTE angegeben.
- Die Bewertungskriterien sollten (abgesehen von standard good practice) keine Punkte enthalten, die aus der Aufgabenstellung nicht ersichtlich sind.
{% if current_title %}

BESTEHENDER TITEL:
{{ current_title }}
{% endif %}
{% if current_description %}

BESTEHENDE AUFGABENSTELLUNG:
{{ current_description }}
{% endif %}
{% if current_model_solution %}

BESTEHENDE MUSTERLÖSUNG:
{{ current_model_solution }}
{% endif %}
{% if current_text_template %}

BESTEHENDE TEXT-VORLAGE:
{{ current_text_template }}
{% endif %}

==========
AUFTRAG:
AUFGABENTYP: {{ task_type_description }}
SCHWIERIGKEIT: {{ difficulty }}
MAX. PUNKTE: {{ max_points }}
ZULÄSSIGE FELDER: {{ generate_list }}
THEMA / ANWEISUNG DES TUTORS:
{{ topic }}
"""
