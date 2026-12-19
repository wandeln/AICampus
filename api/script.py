"""
Script chapters: lecture script from multiple Markdown files.

Rules (analogous to the exercise tasks):
- Order via display_order (drag and drop → PATCH .../reorder).
- is_visible = released for students (default: off).
- Create/edit/order/visibility/delete: PROF/TUTOR.
- LLM generation: POST .../ai-generate (title/content).
- After every content change: sync_media_usages() (media embedding).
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

# Label/object scanner: services/script_scan.py (pure functions).
from services.script_scan import (  # noqa: F401 (partly re-export for api/slides.py)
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


# ─── LLM edits: partial changes to existing content ────────────
# For local changes the LLM may return a list of edit objects
# ("content_edits") instead of the full text. These are applied server-side
# (services.content_edits) to the existing content — the anchor
# (heading or short snippet) must be unique. Edits that cannot be applied
# are skipped and reported as a warning, the others are
# applied anyway; only if none at all is applicable does the content stay
# unchanged (HTTP 400).

def _apply_content_edits(content: str, edits: object) -> tuple[str, int, list[str]]:
    """HTTP wrapper around content_edits.apply_content_edits (ContentEditError →
    HTTP 400; the content stays unchanged). Returns
    (new_content, applied_count, warnings)."""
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
    if include_summary:  # only for tutor/PROF/admin — students do not see them
        d["summary"] = s.summary or ""
    return d


def _get_membership(session: Session, user: User, course_id: int) -> Optional[UserCourse]:
    if user.role == GlobalUserRole.ADMIN:
        return None  # Admin needs no membership
    return session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()


def _check_member(user: User, session: Session, course_id: int) -> None:
    """Every course member (or admin) may read."""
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
    """PROF/TUTOR check for routes without course_id in the path. Admin always may."""
    if user.role == GlobalUserRole.ADMIN:
        return
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership or membership.role_in_course not in (CourseRole.PROF, CourseRole.TUTOR):
        raise HTTPException(403, tr("No permission to edit this chapter."))


# ─── Reading ────────────────────────────────────────────────────────

@router.get("/courses/{course_id}/script-sections")
async def list_sections(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Chapters of the script (students + preview only released ones, optionally with content)."""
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
    """Single chapter incl. Markdown content."""
    section = session.get(ScriptSection, section_id)
    if not section:
        raise HTTPException(404, tr("Chapter not found."))
    enrollment_service.read_access(session, user, section.course_id)  # Member or preview

    is_tutor = user.role == GlobalUserRole.ADMIN or (
        (m := _get_membership(session, user, section.course_id))
        is not None
        and m.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    )
    if not is_tutor and not section.is_visible:
        raise HTTPException(404, tr("Chapter not found or not released yet."))

    return _section_to_dict(section, include_content=True, include_summary=is_tutor)


class _RefmapChapter(TypedDict):
    """Chapter contribution to the refmap (see _process_refmap_chapter)."""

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
    """One chapter of the refmap — single source of truth for script_refmap AND
    the dry-run endpoint script_refmap_chapter (unsaved chapter contents).

    Scans s.content, increments the running counters (counters, mutated) and
    registers the chapter labels in `labels` (mutated; per kind the
    first occurrence wins). Returns the chapter contributions: max values (new
    counter positions), chapter label, sections (TOC) and the
    figures/codes/tables entries (with global numbers).
    """
    fig_pairs = _scan_figures(s.content)  # (caption, label, inners) in order of occurrence
    eqs = _scan_eq_labels(s.content)  # (label, tag|None)
    code_items = _scan_code_labels(s.content)  # (label, caption) in order of occurrence
    box_items = _scan_box_labels(s.content)  # (label, type) in order of occurrence
    tab_items = _scan_tables(s.content)  # (caption, label) in order of occurrence
    previews = _scan_previews(s.content)  # "kind:label" → hover preview (tooltip)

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
        # Labelled subfigure inners: own refmap entries (also
        # kind "fig" — @fig:label), num = number of the parent complex
        # (on first claim), sub = letter (a, b, …) → "Fig. N a)".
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
        # Duplicate (same label = repeated equation) → no new number;
        # custom tag ({#eq:x tag=Ex}) replaces the number and does not count.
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
    # Sections (h2–h6): chapter-local numbering, labels, anchors for the TOC
    headings = _scan_headings(s.content)
    ch_label = _chapter_label(s.content)
    # Chapter label ({#sec:label} as its own line) is registered BEFORE the section labels,
    # so that @sec:label points to the chapter ("Ch. N") if a
    # section has the same name.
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
    """References for @cite:/@citet:/@citep: (all roles; number = display_order)."""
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
    """Live-computed numbering map for cross-references (without DB storage).

    The numbering is a derived value (like LaTeX at compile time):
    every captioned object gets a running number across the
    entire script. Students only see released chapters → clean
    "published" numbering.

    Payload:
        mode:     "reading" (student) or "edit" (PROF/TUTOR/admin) — only affects the
                  layout of the @task: boxes (cross-references all link to the script page)
        courseId: course ID
        chapters: {id: {title, label, num, visible, maxFig, maxEq, maxCode, maxBox, maxTab,
                        sections: [{num, title, label, anchor}]}}
                  # num = chapter number (role-dependent), sections = h2–h6 list for the TOC
                  # maxFig/maxEq/maxCode/maxBox/maxTab = preview fallback (new, unsaved labels)
        labels:   {"<kind>:<label>": {kind, sectionId, num, chapter?, type?, sub?, preview?}}  # global number, for duplicates: first occurrence wins (per kind)
                  # keys are kind-prefixed ("eq:test" ≠ "box:test"), kinds: fig / eq / sec / code / box / tab (sec: num = "N.M…" string, eq: num = tag string for {#eq:x tag=…}, box: type = box type,
                  # e.g. "satz" → reference text "Theorem N"; fig: sub = letter a/b/… for labelled
                  # subfigure inners, num = number of the parent complex → reference "Fig. N a)")
                  # as first non-empty line in the content → sec entry with chapter: true and num = chapter number
                  # preview: shortened object content for hover tooltips (eq: LaTeX, code: code,
                  # box: text, fig: caption, sec: title)
        tocVisible: table of contents visible to students (tutor/prof always see it)
        chapterOrder: chapter IDs in display order (JSON keys are sorted numerically
                  by the parser for numeric IDs → order only here)
        figures:  [{num, caption, label, sectionId}]  # list of figures for the TOC
        codes:    [{num, caption, label, sectionId}]  # codes table for the TOC
                  # ({#code:label} in the opening line of a fenced block)
        tables:   [{num, caption, label, sectionId}]  # list of tables for the TOC
                  # ({#tab:label} in the line directly below the pipe table)
        tasks:    {id: {id, title, taskType, maxPoints, myPoints, attemptsUsed, maxAttempts, deadline}}
                   # for @task:{id} references. Student: only released tasks +
                   # own points (analogous to the task overview); PROF/TUTOR/admin: all.
        hiddenTasks: {id: {like tasks value}}  # for students only (otherwise empty):
                   # existing but NOT released tasks. The frontend
                   # renders @task:{id} references to them as the same card, but
                   # closed: closed eye + grayed-out title (no link),
                   # hover "Content not yet released" — instead of as a ❓ error.
        references: {key: {key, num, authors, year, title, venue, detail, url, entry}}
                   # for @cite:{key} / @citet:{key} / @citep:{key}. num = course-wide
                   # stable citation number (display_order order) — all roles.
        hiddenLabels: {"<kind>:<label>": {chapter?, type?}}  # for students only (otherwise
                   # empty): labels that exist but lie in NOT released
                   # chapters (without numbering — the "published"
                   # count stays untouched). The frontend renders @kind:label
                   # references to them as "Ch./Fig./… + closed eye"
                   # (hover: "Content not yet released") instead of as a ❓ error.
    """
    # Live-computed derived value → never cache (browser/proxy)
    response.headers["Cache-Control"] = "no-store"
    course = session.get(Course, course_id)
    # Guests (invite link): like students, but without own points and without chapter titles/sections
    guest = slide_invite_service.guest_for(request, session, user, course_id)
    # Preview (non-member, discover course): like students, but ALL tasks
    # count as not released (→ hiddenTasks, closed card)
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

    # Labels in NOT released chapters (students only): key list
    # plus display attributes (chapter flag, box type) — NO numbering
    # (would distort the "published" count). The frontend renders cross-references to them
    # as "Ch./Fig./… + closed eye" instead of ❓.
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

    # Tasks for @task:{id} references (data source of the task box).
    # Student: released → tasks_map, not released →
    # hidden_tasks (same format; frontend renders them as a closed
    # card: eye + grayed out, "Content not yet released").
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
            # Own points: as in the task overview (my-points endpoint) —
            # latest submission, human grading beats LLM grading.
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
            "visible": task.is_visible,  # Tutor/prof: eye icon on the box to release it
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
    """Refmap dry run for ONE chapter (PROF/TUTOR only).

    Computes the numbering/labels for (possibly still unsaved)
    content as if it were saved at section_id (null = at the end).
    Body: {"section_id": int|null, "content": str, "title": str}

    This lets the client update the in-memory refmap while editing
    (see syncRefMapChapter in markdown-renderer.js), so that cross-references in
    the live previews — especially in the internal summary — are resolved
    directly without saving first.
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

    # Counters = offset of all PRECEDING chapters; the edited chapter is
    # skipped (its content is replaced by the draft).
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

    # Draft object only for scanning (NOT persisted in the session).
    draft = ScriptSection(
        id=section_id,  # type: ignore[arg-type]
        course_id=course_id,
        title=title or draft_title,
        content=content,
        created_by=0,  # type: ignore[arg-type]
    )
    if section_id is None:
        ch_num += 1  # new chapter → at the end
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


# ─── Writing (PROF/TUTOR) ─────────────────────────────────────────────

@router.post("/courses/{course_id}/script-sections")
async def create_section(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Create a new script chapter (at the end of the order)."""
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
    """Update chapter (title, content, visibility)."""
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
    """Release/hide chapter for students."""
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
    """Show/hide table of contents for students."""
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
    """Move chapter to the trash (PROF/TUTOR only).

    Reversible: only `deleted_at` is set; questions keep their
    assignment to the chapter (reassigned on restore), versions and
    files are retained. Restore: course settings → trash.
    Permanent deletion only via CLI purge.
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
    """Change the order of the chapters (PROF/TUTOR only)."""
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
    LLM generates/changes the requested fields of a script chapter.

    Request:
        {
            "topic": "Recursion / Add an example with a tree diagram",
            "section_id": 3,            // optional: chapter currently being edited
            "current_title": "...",
            "current_content": "...",
            "generate_fields": {"title": true, "content": true, "summary": true}
        }

    Response:
        {
            // Empty field = LLM did not change the field (existing value stays).
            "title": "...", "content": "...", "summary": "...",
            "edits_applied": 0,   // number of "content_edits" actually applied
            "warnings": [],       // e.g. failed edits, removed/duplicate fig/eq labels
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

    # Course-wide COURSE CONTEXT (all chapters incl. label index, media, tasks,
    # references) — at the very front of the prompt, identical for all tutor flows of the course
    # (KV cache reuse, see services/llm_context.py).
    course_context = tutor_course_context(session, course_id)

    current_title = (body.get("current_title") or "").strip()
    current_content = (body.get("current_content") or "").strip()
    llm_cfg = get_effective_llm_config(session, course_id)

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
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
            # Partial editing: apply edits server-side to the existing
            # content (anchors must be unique, otherwise HTTP 400).
            if not current_content:
                raise HTTPException(400, tr("The LLM returned partial edits („content_edits“), but there is no content to edit. Please try again."))
            merged, applied, warnings = _apply_content_edits(current_content, content_edits)
            response["content"] = merged
            response["edits_applied"] = applied
            response["warnings"] = warnings
        # otherwise: LLM delivered neither "content" nor "content_edits" → ""
    if "summary" in generate_fields:
        response["summary"] = (data.get("summary") or "").strip()
    response["latency_ms"] = result.get("latency_ms", 0)
    return response
