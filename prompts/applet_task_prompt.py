"""
Prompt-Template für Applet-Aufgaben (Single-Prompt, analog MC/Workspace):
EIN LLM-Call erzeugt/ändert die Aufgabe (Titel, Aufgabenstellung, Musterlösung,
Applet-Parameter) UND das zugehörige Applet (Titel, Beschreibung, HTML-Code)
— so passen Aufgabe, Bewertungskriterien und die Prüfung im Applet zusammen.
Die Versionshistorien von Aufgabe und Applet bleiben getrennt (Frontend).

Technik-/Design-Regeln + Aufgaben-Modus des Applets: APPLET_RULES
(prompts/applet_prompt.py, gemeinsam mit dem Applet-Studio).
"""

from prompts.applet_prompt import APPLET_RULES

APPLET_TASK_PROMPT_TEMPLATE = """\
{{ course_context }}

==========
Du bist ein erfahrener Tutor und Experte für interaktive Lehr-Applets. Du
erstellst bzw. überarbeitest eine APPLET-AUFGABE. THEMA, SCHWIERIGKEIT,
MAX. PUNKTE und die ZULÄSSIGEN FELDER stehen ganz unten unter „AUFTRAG“.

So funktioniert eine Applet-Aufgabe:
- Studierende lösen die Aufgabe direkt IM Applet. Das Applet wird auf der
  Aufgabenseite automatisch unter der Aufgabenstellung angezeigt, bewertet
  selbst und reicht Punkte + Feedback ein (AUFGABEN-MODUS).
- Zur AUFGABE gehören: "title", "description" (Aufgabenstellung),
  "model_solution" (Musterlösung) und "applet_params" (Hash-Parameter).
- Das APPLET ist ein eigenes Medium: "applet_title", "applet_description"
  und der HTML-Code ("applet_code").
- Aufgabe und Applet müssen exakt zusammenpassen: Was die Aufgabenstellung
  verlangt und die Musterlösung bewertet, zeigt das Applet an und prüft es
  automatisch.

Die Liste ZULÄSSIGE FELDER bestimmt, WELCHE Felder du bearbeiten darfst
(nicht: welche du bearbeiten MUSST). Liefere ein gültiges JSON-Objekt, dessen
Schlüssel ausschließlich aus dieser Liste stammen — andere Schlüssel werden
IGNORIERT. Ein weggelassenes Feld bleibt unverändert. Für ein Feld OHNE
vorhandenen Inhalt ist der Schlüssel PFLICHT.

Regeln:
- Bewertung NUR über automatisch prüfbare Ergebnisse: Zahlen-/Auswahl-Eingaben,
  Zuordnungen, Klick-/Zieh-Interaktionen, Spiel- oder Simulationsergebnisse.
  KEINE Freitext-Begründungen oder Aufsätze — die kann das Applet nicht bewerten.
- Halte das Applet fokussiert: eine klare Aufgabe (bzw. wenige Runden/Teilaufgaben),
  einfach zu bedienen — lieber schlicht und robust als überladen.
- Aufgabenstellung: KURZ (1–3 Sätze: Ziel/Kontext); Bedienung und Bewertung
  erklärt das Applet selbst. KEINE Medien/Applets in die Aufgabenstellung
  einbinden (auch nicht aus der Medienliste im KURS-KONTEXT) — das Applet der
  Aufgabe wird automatisch angezeigt.
- Musterlösung: knapper Lösungsweg + Bewertungskriterien (max. MAX. PUNKTE),
  die genau der Bewertung im Applet entsprechen.
- Falls für ein Feld bereits Inhalt existiert (s. u.), überarbeite ihn gemäß der
  Anweisung — funktionierende Teile beibehalten, nicht grundlos neu gestalten.
- Halte Notation und Begriffe konsistent mit dem Skript, wo sinnvoll.
- Markdown (**fett**, Listen, $Math$, $$Display-Math$$) in Aufgabenstellung und
  Musterlösung. Achte auf korrektes JSON-Escaping, insbesondere Backslashes
  (z. B. $\\\\text{...}$) und Anführungszeichen.
- Querverweise (@fig:/@eq:/@code:/@box:/@tab:label, als normaler Fließtext, NIE in
  Backticks) und Zitate (@cite:key) nur mit Labels/Keys, die im KURS-KONTEXT stehen.
{% if applet_code %}

BESTEHENDES APPLET{% if '"applet_code"' not in generate_list %} (der Code wird NICHT geändert — die Aufgabenfelder müssen zu genau diesem Applet passen){% endif %}:
Titel: {{ applet_title or "(leer)" }}
Beschreibung: {{ applet_description or "(leer)" }}
```html
{{ applet_code }}
```
{% elif '"applet_code"' in generate_list %}

Es gibt noch KEIN Applet — erstelle es NEU passend zur Aufgabe ("applet_code" ist Pflicht).
{% endif %}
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
{% if current_params %}

BESTEHENDE APPLET-PARAMETER: {{ current_params }}
{% endif %}
{% if '"applet_code"' in generate_list %}

REGELN FÜR DEN APPLET-CODE:
""" + APPLET_RULES + """
{% endif %}

Antwort:
Antworte NUR mit einem gültigen JSON-Objekt (keine Code-Blöcke, kein
zusätzlicher Text) mit Schlüsseln aus ZULÄSSIGE FELDER, in dieser Reihenfolge:
{% if '"applet_code"' in generate_list %}- "applet_code" ODER "applet_code_edits" (genau eines davon):
  - "applet_code": Die komplette HTML-Datei des Applets als String (inkl. <!DOCTYPE html>) — für NEUE Applets und größere Überarbeitungen.
  - "applet_code_edits": Nur bei BESTEHENDEM Applet und KLEINEN, lokalen Änderungen — Liste von {"op": "replace_span", "old": "<exakter Text, der EXAKT EINMAL im bestehenden HTML vorkommt>", "new": "<Ersetzung>"}; "old" möglichst kurz und eindeutig.
{% endif %}{% if '"applet_title"' in generate_list %}- "applet_title": Kurzer Titel des Applets (max. 8 Wörter).
{% endif %}{% if '"applet_description"' in generate_list %}- "applet_description": 2–4 Sätze: was das Applet zeigt und prüft, Bewertung, unterstützte Parameter (Name, Werte, Default).
{% endif %}{% if '"applet_params"' in generate_list %}- "applet_params": Hash-Parameter ohne führendes #, z. B. "level=2&n=4" — nur Parameter, die das Applet unterstützt; leerer String = Defaults.
{% endif %}{% if '"model_solution"' in generate_list %}- "model_solution": Lösungsweg + Bewertungskriterien (Markdown).
{% endif %}{% if '"description"' in generate_list %}- "description": Kurze Aufgabenstellung (1–3 Sätze, Markdown).
{% endif %}{% if '"title"' in generate_list %}- "title": Kurzer, prägnanter Titel der Aufgabe.
{% endif %}

==========
AUFTRAG:
AUFGABENTYP: Applet-Aufgabe
SCHWIERIGKEIT: {{ difficulty }}
MAX. PUNKTE: {{ max_points }}
ZULÄSSIGE FELDER: {{ generate_list }}
THEMA / ANWEISUNG DES TUTORS:
{{ topic }}
"""
