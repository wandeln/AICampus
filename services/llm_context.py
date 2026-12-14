"""
Gemeinsame Kurs-Kontexte für LLM-Prompts.

- script_chapters_context: Skript-Kapitel als Titel + interne Zusammenfassung
  + deterministischer Label-Index (services/script_scan.label_index_lines).
  Die Labels kommen aus dem gespeicherten Inhalt — nicht aus der LLM-Summary.
- student_course_context: KURS-KONTEXT-Block für studentische Flows
  (Aufgaben-Hinweis, Skript-/Folien-Frage, Follow-up) inkl. Ansprechpartner
  (Profs/Tutoren als @username, nur lokales LLM). Steht GANZ VORNE im
  Prompt und ist für alle diese Flows eines Kurses byte-identisch → der
  LLM-Server kann den KV-Cache (Prefix-Caching) wiederverwenden. Deshalb:
  feste Reihenfolge, keine anfrage-spezifischen Inhalte hier hinein.
- tutor_course_context: dasselbe Prinzip für Tutor-Flows (Aufgaben-, Skript-
  und Folien-Generierung): ALLE Kapitel/Medien/Aufgaben + Quellen, ganz vorne
  im Prompt, für alle diese Flows eines Kurses byte-identisch.
"""

from sqlmodel import Session, select

from database.models import CourseRole, ScriptSection, Task, User, UserCourse
from services.media_service import (
    all_media_for_course,
    student_media_context,
    unused_media_for_script,
)
from services.references_service import build_references_text
from services.script_scan import label_index_lines
from services.username_service import MENTION_RE

# Einheitlicher System-Prompt der studentischen Flows (Prefix-Caching:
# Hinweis (JSON-Call) und Skript-Frage (Plain-Call) teilen sonst keinen Präfix).
STUDENT_SYSTEM_PROMPT = "Du bist ein hilfsbereiter Tutor."

REFERENCE_RULES = (
    "QUERVERWEISE: Auf Objekte aus dem Skript verweist du per @fig:label / @eq:label / "
    "@tab:label / @box:label / @code:label / @sec:label — verwende NUR Labels, die in diesem "
    "Prompt tatsächlich vorkommen (sonst ist die Referenz kaputt) und lege KEINE neuen Labels an.\n"
    "WICHTIG: Diese Referenzen sind KEIN Code — schreibe sie IMMER als normalen Fließtext, "
    "NIEMALS in Backticks (`...`), Code-Blöcke oder Anführungszeichen. Nur so werden sie zu "
    "klickbaren Referenzen. Richtig: „wie in @eq:shannon gezeigt“ — Falsch: „wie in `@eq:shannon` gezeigt“.\n"
    "Halte Notation, Schreibweisen und Begriffswahl konsistent mit dem Skript, wo dies sinnvoll ist."
)


def script_chapters_context(session: Session, course_id: int, visible_only: bool) -> str:
    """Kapitel als Kontext-Text: Titel, Zusammenfassung, Label-Index ("" wenn keine)."""
    q = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if visible_only:
        q = q.where(ScriptSection.is_visible == True)  # noqa: E712
    blocks = []
    for sec in session.exec(
        q.order_by(ScriptSection.display_order.asc(), ScriptSection.id.asc())  # type: ignore[attr-defined]
    ).all():
        parts = [f"### {sec.title}"]
        if (sec.summary or "").strip():
            parts.append(sec.summary.strip())
        labels = label_index_lines(sec.content or "")
        if labels:
            parts.append("Beschriftete Objekte:\n" + "\n".join(labels))
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


def student_course_context(session: Session, course_id: int) -> str:
    """KURS-KONTEXT für studentische Flows (nur für Studierende Sichtbares)."""
    chapters = script_chapters_context(session, course_id, visible_only=True)
    parts = [
        "KURS-KONTEXT (Hintergrund für deine Antwort; die eigentliche Anfrage folgt weiter unten)",
        "SKRIPT-KAPITEL (für Studierende sichtbar; interne Zusammenfassung + beschriftete Objekte):\n"
        + (chapters or "(keine sichtbaren Kapitel)"),
        REFERENCE_RULES,
    ]
    media = student_media_context(session, course_id)
    if media:
        parts.append(media)
    staff = staff_contacts_context(session, course_id)
    if staff:
        parts.append(staff)
    return "\n\n".join(parts)


def staff_contacts_context(session: Session, course_id: int) -> str:
    """Profs/Tutoren des Kurses als @username-Ansprechpartner ("" wenn keine).

    Nur für das lokale LLM (NICHT über MCP nach außen geben — Datenschutz).
    Usernamen, die kein @-Verweis sein können (Leerzeichen/@), fehlen.
    """
    rows = session.exec(
        select(User, UserCourse.role_in_course)
        .join(UserCourse, UserCourse.user_id == User.id)  # type: ignore[arg-type]
        .where(UserCourse.course_id == course_id)
        .where(UserCourse.role_in_course.in_([CourseRole.PROF, CourseRole.TUTOR]))  # type: ignore[attr-defined]
        .order_by(UserCourse.role_in_course, User.name)  # type: ignore[arg-type]
    ).all()
    lines = [
        f"- @{u.username} — {u.name} ({'Prof' if role == CourseRole.PROF else 'Tutor'})"
        for u, role in rows if MENTION_RE.fullmatch(u.username)
    ]
    if not lines:
        return ""
    return (
        "ANSPRECHPARTNER DES KURSES (Profs/Tutoren):\n" + "\n".join(lines) + "\n"
        "Wenn eine Frage einen Menschen braucht (Organisation, Noten, Prüfung, Bewertung, "
        "persönliche Anliegen), darfst du auf passende Ansprechpartner per @username verweisen "
        "(Fließtext, keine Backticks; Klick öffnet einen Direktnachrichten-Chat). Nur Usernamen aus "
        "dieser Liste verwenden, keine erfinden — und nur, wenn es inhaltlich passt."
    )


def summary_with_labels(summary: str, content: str) -> str:
    """Einzeiliger Kontext-Eintrag (Import): Zusammenfassung + „Labels:“-Block
    aus dem gespeicherten Inhalt (die Import-Label-Regeln verweisen auf
    „Labels:“-Zeilen der anderen Kapitel)."""
    labels = label_index_lines(content or "")
    if not labels:
        return (summary or "").strip()
    return (summary or "").strip() + "\n  Labels:\n" + "\n".join("  " + l for l in labels)


def tutor_course_context(session: Session, course_id: int) -> str:
    """KURS-KONTEXT für Tutor-Flows (Aufgaben-/Skript-/Folien-Generierung):
    alle Kapitel (Zusammenfassung + Label-Index), alle Medien (mit Vermerk,
    ob im Skript verwendet), alle Aufgaben (ID — Titel) und Quellen."""
    chapters = script_chapters_context(session, course_id, visible_only=False)
    unused = {m["url"] for m in unused_media_for_script(session, course_id)}
    media = [
        f"- {m['title']}{' — ' + ' '.join(m['description'].split()) if m['description'] else ''}"
        f"{'' if m['url'] in unused else ' (bereits im Skript verwendet)'} | ![{m['title']}]({m['url']})"
        for m in all_media_for_course(session, course_id)
    ]
    tasks = session.exec(
        select(Task).where(Task.course_id == course_id)
        .order_by(Task.display_order.asc(), Task.id.asc())  # type: ignore[attr-defined]
    ).all()
    references = build_references_text(session, course_id)
    parts = [
        "KURS-KONTEXT (alle Inhalte des Kurses — Hintergrund; die eigentliche Anweisung folgt weiter unten)",
        "SKRIPT-KAPITEL DES KURSES (interne Zusammenfassung + beschriftete Objekte, Label: gekürzter Inhalt):\n"
        + (chapters or "(noch keine Kapitel)"),
        "MEDIEN DES KURSES (Titel — Beschreibung | Einbindung-Snippet; Medien mit .html-Endung sind "
        "interaktive Applets):\n" + ("\n".join(media) or "(keine)"),
        "ÜBUNGSAUFGABEN DES KURSES (ID — Titel):\n"
        + ("\n".join(f"- {t.id} — {t.title}" for t in tasks) or "(keine)"),
        "QUELLENVERZEICHNIS DES KURSES (Zitations-Keys, Autoren, Titel, Kernpunkte):\n"
        + (references or "(keine Quellen)"),
    ]
    return "\n\n".join(parts)
