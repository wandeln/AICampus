"""
Skript-Kapitel: Vorlesungsskript aus mehreren Markdown-Dateien.

Regeln (analog zu den Übungsaufgaben):
- Reihenfolge per display_order (Drag-and-Drop → PATCH .../reorder).
- is_visible = für Studenten freigeschaltet (Default: aus).
- Anlegen/Bearbeiten/Reihenfolge/Sichtbarkeit/Löschen: PROF/TUTOR.
- LLM-Generierung: POST .../ai-generate (Titel/Inhalt).
- Nach jeder Content-Änderung: sync_media_usages() (Medien-Einbindung).
"""

from datetime import datetime, timezone
from typing import Optional, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlmodel import Session, select

from database.base import get_session
from database.models import (

    Course,
    CourseReference,
    CourseRole,
    FeedbackSource,
    GlobalUserRole,
    ScriptQuestion,
    ScriptSection,
    Submission,
    Task,
    User,
    UserCourse,
)
from services import enrollment_service
from services import bibtex as bib
from services import content_edits
from services import slide_invite_service
from services import version_service
from services.auth_service import get_current_user, get_optional_user, require_course_access
from services.content_edits import ContentEditError
from services.llm_context import tutor_course_context
from services.llm_service import LLMService
from services import trash_service
from services.media_service import sync_media_usages
from services.settings_resolver import get_effective_llm_config
from services.i18n import tr
from services.timeutil import utc_iso

router = APIRouter(prefix="/api", tags=["Skript"])
llm_service = LLMService()

# Label-/Objekt-Scanner: services/script_scan.py (reine Funktionen).
from services.script_scan import (  # noqa: F401 (teils Re-Export für api/slides.py)
    _scan_figures,
    _scan_labels,
    _scan_eq_labels,
    _scan_code_labels,
    _scan_box_labels,
    _scan_tables,
    _scan_previews,
    _clean_heading_title,
    _scan_headings,
    _local_section_numbers,
    _chapter_label,
)


# ─── LLM-Edits: stellenweise Änderungen am bestehenden Inhalt ────────────
# Das LLM darf für lokale Änderungen statt des Volltexts eine Liste von
# Edit-Objekten liefern („content_edits“). Diese werden serverseitig
# (services.content_edits) auf den bestehenden Inhalt angewendet — der Anker
# (Heading bzw. kurzes Snippet) muss dabei eindeutig sein. Nicht anwendbare
# Edits werden übersprungen und als Warnung gemeldet, die übrigen werden
# trotzdem angewendet; erst wenn gar keines anwendbar ist, bleibt der Inhalt
# unverändert (HTTP 400).

def _apply_content_edits(content: str, edits: object) -> tuple[str, int, list[str]]:
    """HTTP-Wrapper um content_edits.apply_content_edits (ContentEditError →
    HTTP 400; der Inhalt bleibt unverändert). Gibt
    (neuer_content, applied_count, warnings)."""
    try:
        return content_edits.apply_content_edits(content, edits)
    except ContentEditError as e:
        raise HTTPException(400, str(e))




def _section_to_dict(s: ScriptSection, include_content: bool = False, include_summary: bool = False) -> dict:
    d = {
        "id": s.id,
        "title": s.title,
        "is_visible": s.is_visible,
        "display_order": s.display_order,
        "updated_at": utc_iso(s.updated_at),
    }
    if include_content:
        d["content"] = s.content
    if include_summary:  # nur für Tutor/PROF/Admin — Studenten sehen sie nicht
        d["summary"] = s.summary or ""
    return d


def _get_membership(session: Session, user: User, course_id: int) -> Optional[UserCourse]:
    if user.role == GlobalUserRole.ADMIN:
        return None  # Admin braucht keine Membership
    return session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()


def _check_member(user: User, session: Session, course_id: int) -> None:
    """Jedes Kurs-Mitglied (oder Admin) darf lesen."""
    if user.role == GlobalUserRole.ADMIN:
        return
    if not _get_membership(session, user, course_id):
        raise HTTPException(403, tr("You are not a member of this course."))



def _next_order(session: Session, course_id: int) -> int:
    rows = session.exec(
        select(ScriptSection)
        .where(ScriptSection.course_id == course_id)
        .order_by(ScriptSection.display_order.desc())  # type: ignore[attr-defined]
    ).all()
    return rows[0].display_order + 1 if rows else 0


def _check_course_tutor(user: User, course_id: int, session: Session) -> None:
    """PROF/TUTOR-Check für Routen ohne course_id im Path. Admin darf immer."""
    if user.role == GlobalUserRole.ADMIN:
        return
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to edit this chapter."))


# ─── Lesen ────────────────────────────────────────────────────────

@router.get("/courses/{course_id}/script-sections")
async def list_sections(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kapitel des Skripts (Studenten + Vorschau nur freigeschaltene, optional mit Content)."""
    enrollment_service.read_access(session, user, course_id)
    is_tutor = user.role == GlobalUserRole.ADMIN or (
        (m := _get_membership(session, user, course_id))
        is not None
        and m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    )

    q = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if not is_tutor:
        q = q.where(ScriptSection.is_visible == True)  # noqa: E712
    sections = session.exec(q.order_by(ScriptSection.display_order.asc())).all()  # type: ignore[attr-defined]

    include_content = request.query_params.get("include_content") in ("1", "true")
    return [
        _section_to_dict(s, include_content=include_content, include_summary=is_tutor)
        for s in sections
    ]


@router.get("/script-sections/{section_id}")
async def get_section(
    section_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Einzelnes Kapitel inkl. Markdown-Content."""
    section = session.get(ScriptSection, section_id)
    if not section:
        raise HTTPException(404, tr("Chapter not found."))
    enrollment_service.read_access(session, user, section.course_id)  # Mitglied oder Vorschau

    is_tutor = user.role == GlobalUserRole.ADMIN or (
        (m := _get_membership(session, user, section.course_id))
        is not None
        and m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    )
    if not is_tutor and not section.is_visible:
        raise HTTPException(404, tr("Chapter not found or not released yet."))

    return _section_to_dict(section, include_content=True, include_summary=is_tutor)


class _RefmapChapter(TypedDict):
    """Kapitel-Beitrag der Refmap (s. _process_refmap_chapter)."""

    maxFig: int
    maxEq: int
    maxCode: int
    maxBox: int
    maxTab: int
    label: str
    sections: list[dict[str, object]]
    figures: list[dict[str, object]]
    codes: list[dict[str, object]]
    tables: list[dict[str, object]]


def _process_refmap_chapter(
    s: ScriptSection,
    ch_num: int,
    counters: dict[str, int],
    labels: dict[str, dict[str, object]],
) -> _RefmapChapter:
    """Ein Kapitel der Refmap — Single Source of Truth für script_refmap UND
    den Dry-Run-Endpoint script_refmap_chapter (ungespeicherte Kapitel-Inhalte).

    Scannt s.content, erhöht die laufenden Zähler (counters, mutiert) und
    registriert die Kapitel-Labels in `labels` (mutiert; pro Kind gewinnt das
    erste Vorkommen). Liefert die Kapitel-Beiträge: Max-Werte (neue
    Zähler-Positionen), Kapitel-Label, Sections (TOC) und die
    figures/codes/tables-Entries (mit globalen Nummern).
    """
    fig_pairs = _scan_figures(s.content)  # (Caption, Label, Inners) in Vorkommensreihenfolge
    eqs = _scan_eq_labels(s.content)  # (Label, Tag|None)
    code_items = _scan_code_labels(s.content)  # (Label, Caption) in Vorkommensreihenfolge
    box_items = _scan_box_labels(s.content)  # (Label, Typ) in Vorkommensreihenfolge
    tab_items = _scan_tables(s.content)  # (Caption, Label) in Vorkommensreihenfolge
    previews = _scan_previews(s.content)  # "kind:label" → Hover-Preview (Tooltip)

    figures: list[dict[str, object]] = []
    codes: list[dict[str, object]] = []
    tables: list[dict[str, object]] = []
    for caption, label, inners in fig_pairs:
        counters["fig"] += 1
        if label and f"fig:{label}" not in labels:
            entry = {"kind": "fig", "sectionId": s.id, "num": counters["fig"]}
            if p := previews.get(f"fig:{label}"):
                entry["preview"] = p
            labels[f"fig:{label}"] = entry
        figures.append({"num": counters["fig"], "caption": caption, "label": label, "sectionId": s.id})
        # Gelabelte Subfigure-Inners: eigene Refmap-Entries (ebenfalls
        # kind "fig" — @fig:label), num = Nummer des Parent-Komplexes
        # (beim ersten Claim), sub = Letter (a, b, …) → „Abb. N a)".
        if inners:
            for i, (sub_label, _inner_cap) in enumerate(inners):
                if not sub_label or f"fig:{sub_label}" in labels:
                    continue
                sub = {
                    "kind": "fig", "sectionId": s.id,
                    "num": counters["fig"], "sub": chr(97 + i),
                }
                if p := previews.get(f"fig:{sub_label}"):
                    sub["preview"] = p
                labels[f"fig:{sub_label}"] = sub
    for label, tag in eqs:
        # Duplikat (gleiches Label = wiederholte Gleichung) → keine neue Nummer;
        # Custom-Tag ({#eq:x tag=Ex}) ersetzt die Nummer und zählt nicht mit.
        if f"eq:{label}" not in labels:
            if not tag:
                counters["eq"] += 1
            entry = {"kind": "eq", "sectionId": s.id, "num": tag or counters["eq"]}
            if p := previews.get(f"eq:{label}"):
                entry["preview"] = p
            labels[f"eq:{label}"] = entry
    for label, caption in code_items:
        counters["code"] += 1
        if f"code:{label}" not in labels:
            entry = {"kind": "code", "sectionId": s.id, "num": counters["code"]}
            if p := previews.get(f"code:{label}"):
                entry["preview"] = p
            labels[f"code:{label}"] = entry
        codes.append({"num": counters["code"], "caption": caption, "label": label, "sectionId": s.id})
    for label, box_type in box_items:
        counters["box"] += 1
        if f"box:{label}" not in labels:
            entry = {"kind": "box", "type": box_type, "sectionId": s.id, "num": counters["box"]}
            if p := previews.get(f"box:{label}"):
                entry["preview"] = p
            labels[f"box:{label}"] = entry
    for caption, label in tab_items:
        counters["tab"] += 1
        if f"tab:{label}" not in labels:
            entry = {"kind": "tab", "sectionId": s.id, "num": counters["tab"]}
            if p := previews.get(f"tab:{label}"):
                entry["preview"] = p
            labels[f"tab:{label}"] = entry
        tables.append({"num": counters["tab"], "caption": caption, "label": label, "sectionId": s.id})
    # Sections (h2–h6): kapitellokale Nummerierung, Labels, Anker fürs TOC
    headings = _scan_headings(s.content)
    ch_label = _chapter_label(s.content)
    # Kapitel-Label ({#sec:label} als eigene Zeile) wird VOR den Section-Labels
    # registriert, damit @sec:label auf das Kapitel („Kap. N“) zeigt, falls eine
    # Section denselben Namen trägt.
    if ch_label and f"sec:{ch_label}" not in labels:
        labels[f"sec:{ch_label}"] = {
            "kind": "sec", "sectionId": s.id, "num": ch_num,
            "chapter": True, "preview": s.title,
        }
    sec_entries = []
    for h, local in zip(headings, _local_section_numbers(headings)):
        full_num = f"{ch_num}.{local}"
        sec_entries.append({
            "num": full_num,
            "level": h["level"],
            "title": _clean_heading_title(h["title"]),
            "label": h["label"],
            "anchor": f"sec:{h['label']}" if h["label"] else f"sec:{s.id}-{full_num}",
        })
        if h["label"] and f"sec:{h['label']}" not in labels:
            labels[f"sec:{h['label']}"] = {
                "kind": "sec", "sectionId": s.id, "num": full_num,
                "preview": _clean_heading_title(h["title"]),
            }
    return {
        "maxFig": counters["fig"],
        "maxEq": counters["eq"],
        "maxCode": counters["code"],
        "maxBox": counters["box"],
        "maxTab": counters["tab"],
        "label": ch_label,
        "sections": sec_entries,
        "figures": figures,
        "codes": codes,
        "tables": tables,
    }


def _references_map(session: Session, course_id: int) -> dict[str, dict]:
    """Quellen für @cite:/@citet:/@citep: (alle Rollen; Nummer = display_order)."""
    references: dict[str, dict] = {}
    for num, ref in enumerate(
        session.exec(
            select(CourseReference)
            .where(CourseReference.course_id == course_id)
            .order_by(CourseReference.display_order.asc())  # type: ignore[attr-defined]
            .order_by(CourseReference.id.asc())  # type: ignore[attr-defined]
        ).all(),
        start=1,
    ):
        refs = ref.authors or []
        references[ref.key] = {
            "key": ref.key,
            "num": num,
            "authors": refs,
            "year": ref.year or "",
            "title": ref.title or "",
            "venue": ref.venue or "",
            "detail": ref.detail or "",
            "doi": ref.doi or "",
            "url": ref.url or "",
            "entry": bib.format_entry(
                refs, ref.title or "", ref.year or "",
                ref.venue or "", ref.detail or "", ref.doi or "", ref.url or "",
            ),
        }
    return references


@router.get("/courses/{course_id}/script-refmap")
async def script_refmap(
    course_id: int,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    user: Optional[User] = Depends(get_optional_user),
):
    """Live-berechnete Nummerierungs-Map für Querverweise (ohne DB-Speicherung).

    Die Nummerierung ist ein abgeleiteter Wert (wie LaTeX zur Kompilierzeit):
    Jedes beschriftete Objekt erhält eine durchlaufende Nummer über das
    gesamte Skript. Studenten sehen nur freigeschaltete Kapitel → saubere
    „veröffentlichte“ Nummerierung.

    Payload:
        mode:     "reading" (Student) bzw. "edit" (PROF/TUTOR/Admin) — beeinflusst nur das
                  Layout der @task:-Boxen (Querverweise verlinken alle auf die Skript-Seite)
        courseId: Kurs-ID
        chapters: {id: {title, label, num, visible, maxFig, maxEq, maxCode, maxBox, maxTab,
                        sections: [{num, title, label, anchor}]}}
                  # num = Kapitelnummer (rollenabhängig), sections = h2–h6-Liste fürs TOC
                  # maxFig/maxEq/maxCode/maxBox/maxTab = Preview-Fallback (neue, ungespeicherte Labels)
        labels:   {"<kind>:<label>": {kind, sectionId, num, chapter?, type?, sub?, preview?}}  # globale Nummer, bei Duplikaten: erstes Vorkommen gewinnt (pro Kind)
                  # keys sind kind-prefixed ("eq:test" ≠ "box:test"), kinds: fig / eq / sec / code / box / tab (sec: num = "N.M…"-String, eq: num = Tag-String bei {#eq:x tag=…}, box: type = Box-Typ,
                  # z. B. "satz" → Referenz-Text „Satz N"; fig: sub = Letter a/b/… bei gelabelten
                  # Subfigure-Innern, num = Nummer des Parent-Komplexes → Referenz „Abb. N a)")
                  # als erste nicht-leere Zeile im Inhalt → sec-Entry mit chapter: true und num = Kapitelnummer
                  # preview: gekürzter Objektinhalt für Hover-Tooltips (eq: LaTeX, code: Code,
                  # box: Text, fig: Caption, sec: Titel)
        tocVisible: Inhaltsverzeichnis für Studenten sichtbar (Tutor/Prof sehen es immer)
        chapterOrder: Kapitel-IDs in Display-Reihenfolge (JSON-Keys werden bei
                  numerischen IDs vom Parser numerisch sortiert → Reihenfolge nur hier)
        figures:  [{num, caption, label, sectionId}]  # Abbildungsverzeichnis fürs TOC
        codes:    [{num, caption, label, sectionId}]  # Codes-Tabelle fürs TOC
                  # ({#code:label} in der öffnenden Zeile eines Fenced-Blocks)
        tables:   [{num, caption, label, sectionId}]  # Tabellenverzeichnis fürs TOC
                  # ({#tab:label} in der Zeile direkt unter der Pipe-Tabelle)
        tasks:    {id: {id, title, taskType, maxPoints, myPoints, attemptsUsed, maxAttempts, deadline}}
                   # für @task:{id}-Referenzen. Student: nur freigeschaltete Aufgaben +
                   # eigene Punkte (analog Aufgabenübersicht); PROF/TUTOR/Admin: alle.
        hiddenTasks: {id: {wie tasks-Value}}  # nur für Studierende (sonst leer):
                   # existierende, aber NICHT freigeschaltete Aufgaben. Das Frontend
                   # rendert @task:{id}-Referenzen darauf als dieselbe Karte, aber
                   # geschlossen: geschlossenes Auge + ausgegrauter Titel (kein Link),
                   # Hover „Inhalt noch nicht freigegeben“ — statt als ❓-Fehler.
        references: {key: {key, num, authors, year, title, venue, detail, url, entry}}
                   # für @cite:{key} / @citet:{key} / @citep:{key}. num = kursweite
                   # stabile Zitations-Nummer (display_order-Reihenfolge) — alle Rollen.
        hiddenLabels: {"<kind>:<label>": {chapter?, type?}}  # nur für Studierende (sonst
                   # leer): Labels, die existieren aber in NICHT freigeschalteten
                   # Kapiteln liegen (ohne Nummerierung — die „veröffentlichte“
                   # Zählung bleibt unangetastet). Das Frontend rendert @kind:label-
                   # Referenzen darauf als „Kap./Abb./… + geschlossenes Auge“
                   # (Hover: „Inhalt noch nicht freigegeben“) statt als ❓-Fehler.
    """
    # Live-berechneter abgeleiteter Wert → niemals cachen (Browser/Proxy)
    response.headers["Cache-Control"] = "no-store"
    course = session.get(Course, course_id)
    # Gäste (Einladungslink): wie Studierende, aber ohne eigene Punkte und ohne Kapitel-Titel/Sections
    guest = slide_invite_service.guest_for(request, session, user, course_id)
    # Vorschau (Nicht-Mitglied, Kurs entdecken): wie Studierende, aber ALLE Aufgaben
    # gelten als nicht freigegeben (→ hiddenTasks, geschlossene Karte)
    preview = not guest and enrollment_service.read_access(session, user, course_id)
    is_tutor = not guest and (user.role == GlobalUserRole.ADMIN or (
        (m := _get_membership(session, user, course_id))
        is not None
        and m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    ))

    q = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if not is_tutor:
        q = q.where(ScriptSection.is_visible == True)  # noqa: E712
    sections = session.exec(q.order_by(ScriptSection.display_order.asc())).all()  # type: ignore[attr-defined]

    chapters: dict[str, dict[str, object]] = {}
    labels: dict[str, dict[str, object]] = {}
    figures: list[dict[str, object]] = []
    codes: list[dict[str, object]] = []
    tables: list[dict[str, object]] = []
    counters = {"fig": 0, "eq": 0, "code": 0, "box": 0, "tab": 0}
    for ch_num, s in enumerate(sections, start=1):
        c = _process_refmap_chapter(s, ch_num, counters, labels)
        figures.extend(c["figures"])
        codes.extend(c["codes"])
        tables.extend(c["tables"])
        chapters[str(s.id)] = {
            "title": s.title,
            "label": c["label"],
            "num": ch_num,
            "visible": s.is_visible,
            "maxFig": c["maxFig"],
            "maxEq": c["maxEq"],
            "maxCode": c["maxCode"],
            "maxBox": c["maxBox"],
            "maxTab": c["maxTab"],
            "sections": c["sections"],
        }

    # Labels in NICHT freigeschalteten Kapiteln (nur Studierende): Key-Liste
    # plus Anzeige-Attribute (Kapitel-Flag, Box-Typ) — KEINE Nummerierung
    # (würde die „veröffentlichte“ Zählung verfälschen). Querverweise darauf
    # rendert das Frontend als „Kap./Abb./… + geschlossenes Auge“ statt ❓.
    hidden_labels: dict[str, dict[str, object]] = {}
    if not is_tutor:
        hidden_counters = {"fig": 0, "eq": 0, "code": 0, "box": 0, "tab": 0}
        hidden_sections = session.exec(
            select(ScriptSection)
            .where(ScriptSection.course_id == course_id)
            .where(ScriptSection.is_visible == False)  # noqa: E712
            .order_by(ScriptSection.display_order.asc())  # type: ignore[attr-defined]
        ).all()
        for hs in hidden_sections:
            _process_refmap_chapter(hs, 0, hidden_counters, hidden_labels)
    hidden = {
        k: {
            **({"chapter": True} if e.get("chapter") else {}),
            **({"type": e["type"]} if e.get("type") else {}),
        }
        for k, e in hidden_labels.items()
    }

    # Aufgaben für @task:{id}-Referenzen (Datenquelle der Aufgaben-Box).
    # Student: freigeschaltete → tasks_map, nicht freigeschaltete →
    # hidden_tasks (gleiches Format; Frontend rendert sie als geschlossene
    # Karte: Auge + ausgegraut, „Inhalt noch nicht freigegeben“).
    tasks_map: dict[str, dict] = {}
    hidden_tasks: dict[str, dict] = {}
    for task in session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all():
        my_points = 0.0
        attempts_used = 0
        if not is_tutor and not guest and not preview and task.id is not None:
            # Eigene Punkte: wie in der Aufgabenübersicht (my-points-Endpoint) —
            # letzte Abgabe, menschliche Bewertung schlägt LLM-Bewertung.
            subs = session.exec(
                select(Submission)
                .where(Submission.task_id == task.id)
                .where(Submission.student_id == user.id)
                .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
            ).all()
            attempts_used = len(subs)
            if subs:
                human_points = 0.0
                llm_points = 0.0
                override_exists = False
                for fb in subs[0].feedback_list:
                    if fb.source == FeedbackSource.HUMAN:
                        human_points = max(human_points, fb.points_earned)
                        override_exists = True
                    else:
                        llm_points = max(llm_points, fb.points_earned)
                my_points = human_points if override_exists else llm_points
        entry = {
            "id": task.id,
            "title": task.title,
            "taskType": task.task_type.value,
            "maxPoints": task.max_points,
            "myPoints": round(my_points, 1),
            "attemptsUsed": attempts_used,
            "maxAttempts": task.max_attempts,
            "deadline": task.deadline,
            "visible": task.is_visible,  # Tutor/Prof: Auge zum Freischalten an der Box
        }
        if is_tutor or (task.is_visible and not preview):
            tasks_map[str(task.id)] = entry
        else:
            hidden_tasks[str(task.id)] = entry

    references = _references_map(session, course_id)

    return {
        "mode": "edit" if is_tutor else "reading",
        "courseId": course_id,
        "tocVisible": course.toc_visible,
        "chapterOrder": [] if guest else [str(s.id) for s in sections],
        "chapters": {} if guest else chapters,
        "labels": labels,
        "hiddenLabels": hidden,
        "figures": figures,
        "codes": codes,
        "tables": tables,
        "tasks": tasks_map,
        "hiddenTasks": hidden_tasks,
        "references": references,
    }


@router.post("/courses/{course_id}/script-refmap-chapter")
async def script_refmap_chapter(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Refmap-Dry-Run für EIN Kapitel (nur PROF/TUTOR).

    Berechnet die Nummerierung/Labels für (ggf. noch ungespeicherten)
    Inhalt, als wäre er bei section_id gespeichert (null = am Ende).
    Body: {"section_id": int|null, "content": str, "title": str}

    Damit kann der Client die in-memory-Refmap beim Bearbeiten aktualisieren
    (s. syncRefMapChapter in markdown-renderer.js), so dass Querverweise in
    den Live-Previews — v. a. in der internen Zusammenfassung — direkt
    aufgelöst werden, ohne erst zu speichern.
    """
    body = await request.json()
    section_id = body.get("section_id")
    content = body.get("content") or ""
    title = (body.get("title") or "").strip()

    sections = session.exec(
        select(ScriptSection)
        .where(ScriptSection.course_id == course_id)
        .order_by(ScriptSection.display_order.asc())  # type: ignore[attr-defined]
    ).all()

    # Zähler = Offset aller VORHERIGEN Kapitel; das bearbeitete Kapitel wird
    # übersprungen (sein Inhalt wird durch den Draft ersetzt).
    counters = {"fig": 0, "eq": 0, "code": 0, "box": 0, "tab": 0}
    labels: dict[str, dict[str, object]] = {}
    ch_num = 0
    draft_title = ""
    found = section_id is None
    for s in sections:
        ch_num += 1
        if s.id == section_id:
            draft_title = s.title
            found = True
            break
        _process_refmap_chapter(s, ch_num, counters, labels)
    if not found:
        raise HTTPException(404, tr("Chapter not found."))

    # Draft-Objekt nur zum Scannen (wird NICHT in der Session persistiert).
    draft = ScriptSection(
        id=section_id,  # type: ignore[arg-type]
        course_id=course_id,
        title=title or draft_title,
        content=content,
        created_by=0,  # type: ignore[arg-type]
    )
    if section_id is None:
        ch_num += 1  # neues Kapitel → am Ende
    c = _process_refmap_chapter(draft, ch_num, counters, labels)
    return {
        "sectionId": section_id,
        "chapterNum": ch_num,
        "maxFig": c["maxFig"],
        "maxEq": c["maxEq"],
        "maxCode": c["maxCode"],
        "maxBox": c["maxBox"],
        "maxTab": c["maxTab"],
        "label": c["label"],
        "sections": c["sections"],
        "figures": c["figures"],
        "codes": c["codes"],
        "tables": c["tables"],
        "labels": {k: v for k, v in labels.items() if v.get("sectionId") == section_id},
    }


# ─── Schreiben (PROF/TUTOR) ─────────────────────────────────────────────

@router.post("/courses/{course_id}/script-sections")
async def create_section(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Neues Skript-Kapitel anlegen (am Ende der Reihenfolge)."""
    user, _ = user_and_course
    body = await request.json()

    title = (body.get("title") or "").strip()
    if not title:
        raise HTTPException(400, tr("Title must not be empty."))

    section = ScriptSection(
        course_id=course_id,
        title=title,
        content=body.get("content") or "",
        is_visible=bool(body.get("is_visible", False)),
        display_order=_next_order(session, course_id),
        summary=body.get("summary") or "",
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(section)
    session.commit()
    session.refresh(section)
    sync_media_usages(session, course_id)
    v = version_service.mark_created(session, user, "script_section", section.id)

    return {
        "message": tr("Chapter \"{title}\" created.", title=section.title),
        "section": _section_to_dict(section) | ({"version_id": v["id"]} if v else {}),
    }


@router.put("/script-sections/{section_id}")
async def update_section(
    section_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kapitel aktualisieren (Titel, Content, Sichtbarkeit)."""
    section = session.get(ScriptSection, section_id)
    if not section:
        raise HTTPException(404, tr("Chapter not found."))
    _check_course_tutor(user, section.course_id, session)
    body = await request.json()

    if "title" in body:
        title = (body.get("title") or "").strip()
        if not title:
            raise HTTPException(400, tr("Title must not be empty."))
        section.title = title
    if "content" in body:
        section.content = body.get("content") or ""
    if "is_visible" in body:
        section.is_visible = bool(body.get("is_visible"))
    if "summary" in body:
        section.summary = body.get("summary") or ""

    section.updated_at = datetime.now(timezone.utc)
    session.add(section)
    session.commit()
    session.refresh(section)
    sync_media_usages(session, section.course_id)

    return {"message": tr("Chapter updated."), "section": _section_to_dict(section)}


@router.patch("/script-sections/{section_id}/visibility")
async def toggle_section_visibility(
    section_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kapitel für Studenten freischalten/verstecken."""
    section = session.get(ScriptSection, section_id)
    if not section:
        raise HTTPException(404, tr("Chapter not found."))
    _check_course_tutor(user, section.course_id, session)
    body = await request.json()

    section.is_visible = bool(body.get("is_visible", not section.is_visible))
    section.updated_at = datetime.now(timezone.utc)
    session.add(section)
    session.commit()
    session.refresh(section)

    return {"message": tr("Visibility updated."), "is_visible": section.is_visible}


@router.patch("/courses/{course_id}/script-toc-visibility")
async def toggle_toc_visibility(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Inhaltsverzeichnis für Studenten ein-/ausblenden."""
    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))
    _check_course_tutor(user, course_id, session)
    body = await request.json()

    course.toc_visible = bool(body.get("is_visible", not course.toc_visible))
    session.add(course)
    session.commit()
    session.refresh(course)

    return {"message": tr("Table of contents updated."), "is_visible": course.toc_visible}


@router.delete("/script-sections/{section_id}")
async def delete_section(
    section_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Kapitel in den Papierkorb legen (nur PROF/TUTOR).

    Reversibel: nur `deleted_at` wird gesetzt; Fragen behalten die
    Zuordnung zum Kapitel (bei Restore wieder zugeordnet), Versionen und
    Dateien bleiben erhalten. Wiederherstellung: Kurs-Settings → Papierkorb.
    Endgültige Löschung nur via CLI-Purge.
    """
    section = session.get(ScriptSection, section_id)
    if not section:
        raise HTTPException(404, tr("Chapter not found."))
    _check_course_tutor(user, section.course_id, session)

    section_course_id = section.course_id
    section_title = section.title

    trash_service.soft_delete(session, section)
    sync_media_usages(session, section_course_id)

    return {"message": tr("Chapter \"{title}\" moved to the trash.", title=section_title)}


@router.patch("/courses/{course_id}/script-sections/reorder")
async def reorder_sections(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Reihenfolge der Kapitel ändern (nur PROF/TUTOR)."""
    body = await request.json()
    section_ids = body.get("section_ids")
    if not isinstance(section_ids, list) or not section_ids:
        raise HTTPException(400, tr("section_ids must be a non-empty list."))

    sections = session.exec(
        select(ScriptSection).where(ScriptSection.course_id == course_id)
    ).all()
    by_id = {s.id: s for s in sections}

    for idx, sid in enumerate(section_ids):
        s = by_id.get(sid)
        if not s:
            raise HTTPException(404, tr("Chapter {id} not found.", id=sid))
        s.display_order = idx
        session.add(s)
    session.commit()

    return {"message": tr("Order updated.")}


@router.post("/courses/{course_id}/script-sections/ai-generate")
async def ai_generate_section(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """
    LLM generiert/ändert die angeforderten Felder eines Skript-Kapitels.

    Request:
        {
            "topic": "Rekursion / Füge ein Beispiel mit Baumdiagramm hinzu",
            "section_id": 3,            // optional: aktuell bearbeitetes Kapitel
            "current_title": "...",
            "current_content": "...",
            "generate_fields": {"title": true, "content": true, "summary": true}
        }

    Response:
        {
            // Leeres Feld = LLM hat das Feld nicht geändert (bestehender Wert bleibt).
            "title": "...", "content": "...", "summary": "...",
            "edits_applied": 0,   // Anzahl tatsächlich angewendeter „content_edits“
            "warnings": [],       // z.B. fehlgeschlagene Edits, entfernte/doppelte fig/eq-Labels
            "latency_ms": 123
        }
    """
    body = await request.json()
    gen = body.get("generate_fields", {}) or {}
    generate_fields = [f for f in ("title", "content", "summary") if gen.get(f)]
    if not generate_fields:
        raise HTTPException(400, tr("No fields requested."))

    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    # Kursweiter KURS-KONTEXT (alle Kapitel inkl. Label-Index, Medien, Aufgaben,
    # Quellen) — ganz vorne im Prompt, für alle Tutor-Flows des Kurses gleich
    # (KV-Cache-Wiederverwendung, s. services/llm_context.py).
    course_context = tutor_course_context(session, course_id)

    current_title = (body.get("current_title") or "").strip()
    current_content = (body.get("current_content") or "").strip()
    llm_cfg = get_effective_llm_config(session, course_id)

    # DB-Connection vor dem langen LLM-Call freigeben (sonst hält die
    # Session sie die gesamte Generierung; s. database/base.py). Der
    # Rollback beendet nur das Read-Transaction — ORM-Objekte bleiben nutzbar.
    session.rollback()

    result = await llm_service.generate_script_section(
        course_name=course.name,
        topic=(body.get("topic") or "").strip(),
        generate_fields=generate_fields,
        current_title=current_title,
        current_content=current_content,
        course_context=course_context,
        config=llm_cfg,
    )
    if not result.get("success"):
        raise HTTPException(502, tr("LLM error: {error}", error=result.get("error") or tr("Unknown error")))

    data = result.get("data") or {}
    response = {"title": "", "content": "", "summary": "", "edits_applied": 0, "warnings": []}
    if "title" in generate_fields:
        response["title"] = (data.get("title") or "").strip()
    if "content" in generate_fields:
        new_content = (data.get("content") or "").strip()
        content_edits = data.get("content_edits")
        if new_content:
            response["content"] = new_content
        elif content_edits:
            # Stellenweise Bearbeitung: Edits serverseitig auf den bestehenden
            # Inhalt anwenden (Anker müssen eindeutig sein, sonst HTTP 400).
            if not current_content:
                raise HTTPException(400, tr("The LLM returned partial edits („content_edits“), but there is no content to edit. Please try again."))
            merged, applied, warnings = _apply_content_edits(current_content, content_edits)
            response["content"] = merged
            response["edits_applied"] = applied
            response["warnings"] = warnings
        # sonst: LLM hat weder „content“ noch „content_edits“ geliefert → ""
    if "summary" in generate_fields:
        response["summary"] = (data.get("summary") or "").strip()
    response["latency_ms"] = result.get("latency_ms", 0)
    return response
