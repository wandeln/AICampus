"""
Prompt-Template für die LLM-gestützte Generierung/Änderung von
Slide-Decks (Vorlesungsfolien) eines Kurses.

Das LLM erhält: ganz vorne den kursweiten KURS-KONTEXT
(services/llm_context.tutor_course_context — KV-Cache-freundlich: Kapitel mit
Label-Index, Medien, Aufgaben, Quellen), dann Regeln, die Skript-Kapitel mit
(gekürztem) Inhalt, das bestehende Deck und ganz am Ende Thema/Anweisung und
Dauer. Über den Label-Index kennt es die vorhandenen fig/eq/code/box/sec-Labels (damit das LLM dieselben Labels
für dieselben Objekte wiederverwendet → gleiche Nummerierung wie im Skript
+ Verlinkung der Folien-Nummer zum Skript), die Medien des Kurses
(Skript- und Folien-Medien dürfen sich überlappen) und die Übungsaufgaben.
Es liefert ein JSON-Objekt mit den Schlüsseln "title", "content" und "summary"
(weggelassener Schlüssel = das Feld bleibt unverändert) — für lokale
Änderungen an vorhandenem Inhalt darf dabei „content_edits“ (Liste
stellenweiser Edit-Objekte) statt „content“ geliefert werden.

Format-Regeln und Edits-Spezifikation kommen als Template-Variablen aus
prompts/markdown_manual.py ({{ markdown_manual }} = SLIDES_MARKDOWN_MANUAL,
{{ edits_spec }} = SLIDES_CONTENT_EDITS_SPEC) — beim .render() übergeben.
"""

SLIDES_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
Du bist ein erfahrener Professor. Du sollst ein Slide-Deck (Vorlesungsfolien) für eine Präsentation erstellen bzw. das bestehende Deck ändern/verbessern.
KURS, THEMA / ANWEISUNG DES TUTORS, DAUER und die ZULÄSSIGEN FELDER stehen ganz unten unter „AUFTRAG“.

Plane die Anzahl der Folien passend zur DAUER (Richtwert: 1,5–2 Minuten pro Inhaltsfolie): zuerst eine Titelfolie (mit der Direktive "layout: center"), dann ggf. kurze Folien mit Abschnitts-Überschrift, danach die Inhaltsfolien und zum Abschluss eine Zusammenfassungsfolie.

ZULÄSSIGE FELDER — gib als Antwort ein gültiges JSON-Objekt. Erlaubt sind NUR die unter „AUFTRAG“ genannten Schlüssel — jeder andere Schlüssel wird vom System IGNORIERT.
Jeder Schlüssel der Liste ist OPTIONAL: Wenn die Anweisung ein Feld inhaltlich NICHT betrifft und das Feld bereits einen Inhalt hat, lass den Schlüssel einfach WEG — der vorhandene Wert bleibt dann unverändert. Wenn das Feld geändert werden soll, liefere den aktualisierten Wert. Für Felder OHNE vorhandenen Inhalt ist der Schlüssel PFLICHT.
{% if current_content and '"content"' in generate_list %}
Außerdem: Bei rein lokalen Änderungen an vorhandenem Inhalt darf der Schlüssel "content" durch "content_edits" ersetzt werden (Format siehe unten, „Stellenweise Bearbeitung“).
{% endif %}

Mögliche Schlüssel und deren Bedeutung:
- "title": Kurzer, prägnanter Decktitel (z. B. „Kapitel 3: Rekursion“ — OHNE Foliennummern)
- "content": Das KOMPLETTE Slide-Deck im Folien-Format (Format siehe unten)
{% if current_content and '"content"' in generate_list %}
- "content_edits": NUR als Alternative zu "content" (nie beide zusammen in einer Antwort), wenn die Anweisung nur lokale Änderungen am vorhandenen Inhalt verlangt — eine Liste stellenweiser Edit-Objekte (Format siehe unten, „Stellenweise Bearbeitung“)
{% endif %}
- "summary": Interne Zusammenfassung des Decks in 2-5 Sätzen: zentrale Inhalte, verwendete Notation, wichtige Definitionen/Sätze. KEINE Label-Liste — die Labels des Decks werden automatisch aus dem Inhalt ermittelt. Sie dient NUR der internen Konsistenz zwischen den Decks und wird den Studenten NICHT angezeigt.

Keine weiteren Schlüssel, keine zusätzlichen Texte, keine Code-Blöcke (```json ... ```).
JSON-Escaping: Jeder Backslash im Text muss im JSON-String verdoppelt werden, auch in LaTeX. Richtig: "$\\\\theta = \\\\frac{1}{2}$", "$$A \\\\rightarrow B$$", Dollar-Zeichen ohne LaTeX: "\\\\$". Falsch: "$\\theta$" (JSON liest \\t als Tabulator, aus \\theta wird „heta“).

FORMAT DES SLIDE-DECKS ("content") — strikt einhalten, sonst wird das Deck abgelehnt:
{{ markdown_manual }}

Medien (aus der Medienbibliothek des Kurses):
- Du DARFST Medien aus der Medien-Liste im KURS-KONTEXT einbinden — verwende dafür exakt den angegebenen /media/-Pfad: ![Titel](/media/…). Erfinde KEINE anderen Medien-Pfade.
- Medien, die auch im Skript vorkommen (Vermerk „bereits im Skript verwendet“), darfst du in den Folien wiederverwenden — referenziere sie dabei mit demselben @fig:-Label wie im Skript.
- Ein eingebundenes Medium IMMER auch im Fließtext per @fig:-Label referenzieren (nicht nur einbinden, sondern z. B. „wie in @fig:baum dargestellt“), damit die Abbildung nummeriert und verlinkt wird.

Übungsaufgaben (optional):
- Du KANNST passende Übungsaufgaben aus der Liste ÜBUNGSAUFGABEN im KURS-KONTEXT einbinden (z.B. eine eigene Folie „Übung“ nach der passenden Erklärung oder am Deckende) — max. 1–2 im ganzen Deck. Schreibe dafür @task:{id} als EIGENE ZEILE (dann wird eine Aufgaben-Box gerendert). Für Multiple-Choice-Aufgaben (Typ mc) kannst du stattdessen @task_mc:{id} als EIGENE ZEILE schreiben → interaktive Abstimmung direkt auf der Folie (eigene Folie dafür verwenden); für Applet-Aufgaben (Typ applet) analog @task_applet:{id} → Applet direkt auf der Folie lösbar. Verwende NUR IDs aus dieser Liste — andere IDs erscheinen als kaputte Referenz (❓).
- WICHTIG: @task:{id} ist KEIN Code — als normalen Fließtext schreiben, NIEMALS in Backticks (`...`) oder Code-Blöcke (``` ... ```) setzen, sonst wird die Aufgabenbox NICHT gerendert. Richtig: „Übe das mit @task:5“ — Falsch: „Übe das mit `@task:5`“.

Regeln:
- Das Deck ist reine Vorlesungsfolien: KEINE kompletten Übungsaufgaben-Formulierungen im Folientext (nur Referenzen @task:{id}, s. o.).
- Das Deck soll für sich allein verständlich sein (Titelfolie mit Kursnamen, kurze Einordnung), darf aber auf das Skript verweisen (z.B. „Details im Skript, Abs. @sec:…“).
- Halte die Notation, Schreibweisen und Begriffswahl konsistent mit dem Skript, wo dies sinnvoll ist (gleiche Symbole für gleiche Größen).
- Die „summary“ ist wie die anderen Felder OPTIONAL: aktualisiere sie nur, wenn die Anweisung sie direkt betrifft oder wenn die Änderung zentrale Inhalte, Notation oder Definitionen/Sätze betrifft — bei kleinen, lokalen Änderungen weglassen (der vorhandene Wert bleibt).
- Quellen: Zitiere mit @cite:key (im Fließtext: @citet:key bzw. @citep:key) — KEINE geschweiften Klammern um den Key — nur wenn eine Aussage tatsächlich auf eine Quelle aus dem QUELLENVERZEICHNIS im KURS-KONTEXT zurückgeht. NUR tatsächlich gelistete Keys verwenden, KEINE erfinden.

{% if chapters %}
SKRIPT-KAPITEL MIT INHALT (gekürzt — daraus baust du die Folien; ihre Labels stehen im KURS-KONTEXT unter „Beschriftete Objekte“ — dieselben Objekte mit DEMSELBEN Label referenzieren/wiederverwenden):
{% for ch in chapters %}
### {{ ch.title }}
{{ ch.content }}
{% endfor %}
{% endif %}
{% if current_title %}

BESTEHENDER TITEL:
{{ current_title }}
{% endif %}
{% if current_content %}

BESTEHENDER INHALT (das aktuelle Slide-Deck):
{% if '"content"' in generate_list %}
Die Marker „%% Folie N %%“ zeigen die Foliennummern an — sie sind KEIN Teil des Deck-Inhalts und dürfen NIEMALS im ausgelieferten „content“ bzw. in „content_edits“ vorkommen.
{% endif %}
{{ current_content }}

Wenn ein bestehendes Deck vorhanden ist: überarbeite/verbessere es gemäß der Anweisung — bewahre die vorhandene Struktur und die Labels bei, soweit die Anweisung nichts anderes vorschreibt; gestalte das Deck nicht grundlos neu.{% if '"content"' in generate_list %} Bei lokalen Änderungen nutze den Mechanismus „Stellenweise Bearbeitung“ („content_edits“), damit die übrigen Folien garantiert unverändert bleiben.{% endif %}
{% endif %}
{% if current_content and '"content"' in generate_list %}

STELLENWEISE BEARBEITUNG ("content_edits") — für lokale Änderungen am bestehenden Inhalt:
Wenn die Anweisung nur LOKALE Änderungen am bestehenden Deck verlangt (z.B. eine Folie korrigieren oder ergänzen, eine Folie einfügen oder löschen, ein paar Worte auf einer Folie ändern), gib STATT "content" den Schlüssel "content_edits" mit einer LISTE von Edit-Objekten zurück. Die übrigen Folien bleiben dabei unverändert — dadurch kann an anderen Stellen nichts versehentlich geändert oder verloren gehen.
Verwende weiterhin "content" (Volltext) für: Decks ohne bestehenden Inhalt und für globale Überarbeitungen (z.B. Neugestaltung, Umstrukturierung, „kürzer fassen“, Änderungen auf vielen Folien).
In der Antwort darf genau EINER der Schlüssel "content" bzw. "content_edits" vorkommen — nie beide.
{{ edits_spec }}
{% endif %}

==========
AUFTRAG:
KURS: {{ course_name }}
DAUER DER PRÄSENTATION: ca. {{ minutes }} Minuten
ZULÄSSIGE FELDER: {{ generate_list }}
THEMA / ANWEISUNG DES TUTORS:
{{ topic }}
"""
