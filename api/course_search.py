"""
Kurs-Suche (Info-Tab): Keyword-Suche über Skript-Abschnitte, Formeln,
einzelne Folien, Übungsaufgaben, Zusatzmaterialien (Dateinamen) und Mitglieder.

Bewusst ohne Index: Kurs-Inhalte sind klein (< 1 MB Markdown), ein Scan
pro Anfrage dauert wenige ms. Semantik wie die Aufgaben-Filter: alle
Leerzeichen-getrennten Begriffe müssen vorkommen (AND, case-insensitive).
Studenten sehen nur freigeschaltete Inhalte; Musterlösungen werden nie
durchsucht.
"""

import re

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from database.base import get_session
from database.models import (
    CourseMaterial,
    CourseRole,
    FeedbackSource,
    GlobalUserRole,
    MaterialType,
    ScriptSection,
    Submission,
    Task,
    User,
    UserCourse,
)
from services import course_files_service, media_service
from services.auth_service import get_current_user
from services.i18n import tr
from services.content_edits import mask_code_blocks
from services.slides_service import _DIRECTIVE, _split_slides, _split_vertical
from services.timeutil import deadline_iso

router = APIRouter(prefix="/api", tags=["Kurs-Suche"])

MAX_PER_KIND = 30

_HEADING = re.compile(r"^(#{1,6})\s+(\S.*?)\s*$", re.MULTILINE)
_SEC_LABEL = re.compile(r"\s*\{#sec:([\w-]+)\}\s*$")
_DISPLAY_MATH = re.compile(r"\$\$([\s\S]*?)\$\$")
_EQ_LABEL = re.compile(r'''\s*\{#eq:([\w-]+)(?:\s+tag=(?:"[\w '*+.-]+"|[\w'*+.-]+))?\}''')


_INLINE_MATH = re.compile(r"(\$[^$\n]+?\$)")


def _plain(md: str) -> str:
    """Markdown grob zu Fließtext (für Matching + Snippet). Inline-Math ($…$)
    bleibt unverändert (sonst kaputtes LaTeX, z.B. |x| oder a^*)."""
    t = re.sub(r"```[\s\S]*?```", " ", md or "")
    t = re.sub(r"\$\$[\s\S]*?\$\$", " ", t)
    t = re.sub(r"^\s*(?:#{1,6}|>|[-+*]|\d+\.|:::+\S*)\s+", "", t, flags=re.MULTILINE)
    # Konstrukte, die selbst $…$ enthalten können (Bild-Captions, Link-Texte,
    # Box-Titel), VOR dem Abtrennen der Inline-Math behandeln
    # Alt-/Link-Text darf eine Ebene [..] enthalten (z.B. $[\phi_0, \phi_1]$)
    t = re.sub(r"!\[(?:[^\[\]]|\[[^\[\]]*\])*\]\([^)]*\)(?:[ \t]*\{[^}\n]*\})*", " ", t)
    t = re.sub(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"\{[#.][^}]*\}", " ", t)
    t = re.sub(r"@start\w+(?::[\w-]+)?(?:\[([^\]]*)\])?", r" \1 ", t)
    t = re.sub(r"@(?:end\w+|nextcolumn)", " ", t)
    parts = _INLINE_MATH.split(t)
    for i in range(0, len(parts), 2):  # gerade Indizes = Text außerhalb von $…$
        x = re.sub(r"<[^>]+>", " ", parts[i])
        parts[i] = re.sub(r"\*\*|__|`|\*|\|", "", x)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def _matches(text: str, terms: list[str]) -> bool:
    cf = text.casefold()
    return all(t in cf for t in terms)


def _snippet(text: str, terms: list[str], before: int = 70, after: int = 170) -> str:
    """Ausschnitt um den ersten Treffer; schneidet Inline-Math ($…$) nicht an."""
    cf = text.casefold()
    idx = min((i for i in (cf.find(t) for t in terms) if i >= 0), default=0)
    start = max(0, idx - before)
    end = min(len(text), idx + after)
    if start > 0:  # an Wortgrenze beginnen
        sp = text.find(" ", start)
        if 0 <= sp < idx:
            start = sp + 1
    if end < len(text):  # an Wortgrenze enden (keine halben @sec:-Verweise)
        sp = text.find(" ", end)
        end = len(text) if sp < 0 else sp
    for m in _INLINE_MATH.finditer(text):  # Grenzen nie in $…$ legen
        if m.start() < start < m.end():
            start = m.start()
        if m.start() < end < m.end():
            end = m.end()
    return ("…" if start > 0 else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _script_hits(sections, terms, course_id):
    """Ein Treffer pro Heading-Abschnitt (Anker wie markdown-renderer.js:
    sec:label bzw. sec:{sectionId}-{num}) + gelabelte Formeln."""
    hits, eqs = [], []
    for num, s in sections:
        content = s.content or ""
        # Vorfilter: Kapitel ohne alle Begriffe gar nicht erst zerlegen
        if not _matches(f"{s.title} {content}", terms):
            continue
        heads = list(_HEADING.finditer(mask_code_blocks(content)))
        counters = [0] * 7
        spans = [(None, None, 0, heads[0].start() if heads else len(content))]
        for i, h in enumerate(heads):
            lvl = len(h.group(1))
            title = content[h.start(2):h.end(2)]
            label = None
            m = _SEC_LABEL.search(title)
            if m:
                label = m.group(1)
                title = title[: m.start()]
            anchor = None
            if lvl >= 2:
                counters[lvl] += 1
                for k in range(lvl + 1, 7):
                    counters[k] = 0
                n = ".".join(str(x) for x in [num, *counters[2: lvl + 1]])
                anchor = f"sec:{label}" if label else f"sec:{s.id}-{n}"
            elif label:
                anchor = f"sec:{label}"
            end = heads[i + 1].start() if i + 1 < len(heads) else len(content)
            spans.append((title.strip(), anchor, h.end(), end))

        for heading, anchor, a, b in spans:
            body = _plain(content[a:b])
            match_text = f"{heading or s.title} {body}"
            if _matches(match_text, terms):
                hits.append({
                    "section_id": s.id,
                    "chapter_num": num,
                    "chapter_title": s.title,
                    "heading": heading,
                    "url": f"/courses/{course_id}/script#{anchor or f'chapter-{s.id}'}",
                    "snippet": _snippet(body or heading or "", terms),
                })

        for m in _DISPLAY_MATH.finditer(content):
            lm = _EQ_LABEL.match(content, m.end())
            if not lm:
                continue
            latex, label = m.group(1).strip(), lm.group(1)
            # Fenster ab Zeilenanfang (Inline-Math bricht nie über Zeilen)
            start = content.rfind("\n", 0, max(0, m.start() - 300)) + 1
            if content.count("$$", 0, start) % 2:  # nicht in $$…$$ beginnen
                start = content.find("$$", start) + 2
            context = _plain(content[start: m.start()])
            cut = max(0, len(context) - 160)
            if context[:cut].count("$") % 2:  # Inline-Math nicht anschneiden
                cut = context.find("$", cut) + 1
            context = context[cut:]
            if _matches(f"{label} {latex} {context}", terms):
                eqs.append({
                    "section_id": s.id,
                    "chapter_num": num,
                    "chapter_title": s.title,
                    "label": label,
                    "latex": latex,
                    "context": ("…" if context else "") + context,
                    "url": f"/courses/{course_id}/script#eq:{label}",
                })
    return hits, eqs


def _slide_hits(decks, terms, course_id):
    hits = []
    for d in decks:
        if not _matches(f"{d.title} {d.content or ''}", terms):
            continue
        no = 0
        for h, block in enumerate(_split_slides(d.content or "")):
            for v, seg in enumerate(_split_vertical(block)):
                no += 1
                md = "\n".join(l for l in seg.splitlines() if not _DIRECTIVE.match(l))
                hm = _HEADING.search(mask_code_blocks(md))
                title = _SEC_LABEL.sub("", hm.group(2)).strip() if hm else None
                body = _plain(md)
                if body and _matches(f"{d.title} {body}", terms):
                    hits.append({
                        "deck_id": d.id,
                        "deck_title": d.title,
                        "slide_no": no,
                        "title": title,
                        "url": f"/courses/{course_id}/slides/{d.id}/present#/{h}/{v}",
                        "snippet": _snippet(body, terms),
                    })
    return hits


def _task_status(session: Session, task: Task, user_id: int) -> dict:
    """Stand des Studenten wie in der Aufgabenliste (neueste Einreichung)."""
    subs = session.exec(
        select(Submission)
        .where(Submission.task_id == task.id)
        .where(Submission.student_id == user_id)
        .order_by(Submission.submitted_at.desc())  # type: ignore[attr-defined]
    ).all()
    human = llm = 0.0
    override = has_feedback = False
    if subs:
        for fb in subs[0].feedback_list:
            has_feedback = True
            if fb.source == FeedbackSource.HUMAN:
                human, override = max(human, fb.points_earned), True
            else:
                llm = max(llm, fb.points_earned)
    return {
        "attempts_used": len(subs),
        "my_points": human if override else llm,
        "has_feedback": has_feedback,
    }


@router.get("/courses/{course_id}/search")
async def course_search(
    course_id: int,
    q: str = "",
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    is_admin = user.role == GlobalUserRole.ADMIN
    if not membership and not is_admin:
        raise HTTPException(403, tr("You are not a member of this course."))
    is_tutor = is_admin or membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)

    terms = [t.casefold() for t in q.split()]
    empty = {"script": [], "equations": [], "slides": [], "tasks": [], "files": [], "members": []}
    if not terms or len(q.strip()) < 2:
        return empty

    # Skript (Kapitelnummer rollenabhängig wie im Skript-Tab)
    sections = session.exec(
        select(ScriptSection)
        .where(ScriptSection.course_id == course_id)
        .order_by(ScriptSection.display_order.asc())  # type: ignore[attr-defined]
    ).all()
    if not is_tutor:
        sections = [s for s in sections if s.is_visible]
    script, equations = _script_hits(list(enumerate(sections, start=1)), terms, course_id)

    decks = session.exec(
        select(CourseMaterial)
        .where(CourseMaterial.course_id == course_id)
        .where(CourseMaterial.material_type == MaterialType.SLIDES)
        .order_by(CourseMaterial.display_order.asc())  # type: ignore[attr-defined]
    ).all()
    slides = _slide_hits([d for d in decks if is_tutor or d.is_visible], terms, course_id)

    tasks = []
    for t in session.exec(
        select(Task)
        .where(Task.course_id == course_id)
        .order_by(Task.display_order.asc())  # type: ignore[attr-defined]
    ).all():
        if not is_tutor and not t.is_visible:
            continue
        body = _plain(t.description or "")
        if not _matches(f"{t.title} {body}", terms):
            continue
        item = {
            "id": t.id,
            "title": t.title,
            "task_type": t.task_type.value,
            "max_points": t.max_points,
            "max_attempts": t.max_attempts,
            "deadline": deadline_iso(t.deadline),
            "is_visible": t.is_visible,
            "snippet": _snippet(body, terms),
        }
        if not is_tutor:
            item.update(_task_status(session, t, user.id))
        tasks.append(item)
        if len(tasks) >= MAX_PER_KIND:
            break

    files = []
    nodes = course_files_service.all_nodes(session, course_id)
    by_id = {n.id: n for n in nodes}
    for n in nodes:
        if n.is_folder:
            continue
        path = course_files_service.path_of(by_id, n)
        if _matches(f"{path} {n.name}", terms):
            files.append({"id": n.id, "name": n.name, "path": path, "size": n.size,
                          "url": course_files_service.download_url(n)})

    members = []
    for uc in session.exec(select(UserCourse).where(UserCourse.course_id == course_id)).all():
        u = uc.user
        if not u:
            continue
        text = f"{u.name} {u.username}" if is_tutor else u.name
        if _matches(text, terms):
            members.append({
                "user_id": u.id,
                "name": u.name,
                "username": u.username,
                "avatar": media_service.avatar_url(u.avatar),
                "role": uc.role_in_course.value,
                "is_self": u.id == user.id,
            })
    members.sort(key=lambda m: m["name"].casefold())

    return {
        "script": script[:MAX_PER_KIND],
        "equations": equations[:MAX_PER_KIND],
        "slides": slides[:MAX_PER_KIND],
        "tasks": tasks,
        "files": files[:MAX_PER_KIND],
        "members": members[:MAX_PER_KIND],
    }
