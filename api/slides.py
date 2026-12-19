"""
Slides API: slide theme (design) per course + LLM deck generation.

- GET /api/courses/{cid}/slides-theme: resolved theme + logo URL (all members)
- PUT /api/courses/{cid}/slides-theme: set theme (PROF/TUTOR)
- POST /api/courses/{cid}/slides/ai-generate: LLM generates/changes a slide deck (PROF/TUTOR)

The theme is a JSON object (validated: services.slides_service.validate_theme);
resolution to template defaults is handled by resolve_theme().
"""

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlmodel import Session, select

from api.script import (
    _get_membership,
    _scan_box_labels,
    _scan_code_labels,
    _scan_figures,
    _scan_labels,
    _scan_eq_labels,
    _scan_previews,
    _scan_tables,
)
from database.base import get_session
from database.models import (
    Course,
    CourseMaterial,
    CourseMedia,
    CourseRole,
    CourseSlidesTheme,
    GlobalUserRole,
    MaterialType,
    ScriptSection,
    User,
    UserCourse,
)
from services import enrollment_service
from services import media_service, slide_invite_service
from services.auth_service import get_current_user, get_optional_user, require_course_access
from services.i18n import tr
from services.llm_service import LLMService
from services.llm_context import tutor_course_context
from services.settings_resolver import get_effective_llm_config
from services.slides_service import (
    SlideError,
    THEME_TEMPLATES,
    apply_slide_edits,
    numbered_slide_content,
    parse_slides,
    resolve_theme,
    validate_theme,
)

router = APIRouter(prefix="/api", tags=["Folien"])
llm_service = LLMService()


def _check_member(user: User, session: Session, course_id: int) -> None:
    """Every course member (or admin) may read."""
    if user.role == GlobalUserRole.ADMIN:
        return
    membership = session.exec(
        select(UserCourse)
        .where(UserCourse.user_id == user.id)
        .where(UserCourse.course_id == course_id)
    ).first()
    if not membership:
        raise HTTPException(403, tr("You are not a member of this course."))


def _logo_url(session: Session, course_id: int, theme: dict) -> Optional[str]:
    """URL of the stored logo (only for a valid image medium of the same course)."""
    logo_id = theme.get("logo_media_id")
    if not logo_id:
        return None
    media = session.get(CourseMedia, logo_id)
    if media and media.course_id == course_id and media.media_type == "image":
        return media_service.media_url(media)
    return None


def _slide_md_parts(slide) -> list[str]:
    """Markdown parts of a leaf slide in visual order (at most one
    part: the non-empty slide text; columns are on the renderer side) —
    for label counting."""
    return [col for col in slide.columns if col]


@router.get("/courses/{course_id}/slides-theme")
async def get_slides_theme(
    course_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Resolved slide theme (incl. template defaults) + logo URL."""
    enrollment_service.read_access(session, user, course_id)  # Member or preview
    row = session.get(CourseSlidesTheme, course_id)
    theme = resolve_theme(row.theme if row else None)
    return {
        "theme": theme,
        "logo_url": _logo_url(session, course_id, theme),
        "templates": list(THEME_TEMPLATES.keys()),
    }


@router.put("/courses/{course_id}/slides-theme")
async def put_slides_theme(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """Set slide theme (PROF/TUTOR). Body = theme JSON (see slides_service)."""
    user, _ = user_and_course
    body = await request.json()

    try:
        theme = validate_theme(body)
    except SlideError as e:
        raise HTTPException(400, str(e))

    # The logo must be an image from this course's media library
    if theme["logo_media_id"]:
        media = session.get(CourseMedia, theme["logo_media_id"])
        if not media or media.course_id != course_id or media.media_type != "image":
            raise HTTPException(400, tr("The logo must be an image from this course's media library."))

    row = session.get(CourseSlidesTheme, course_id)
    if row:
        row.theme = theme
        row.updated_at = datetime.now(timezone.utc)
    else:
        row = CourseSlidesTheme(course_id=course_id, theme=theme)
    session.add(row)
    session.commit()

    return {
        "message": tr("Slide design saved."),
        "theme": theme,
        "logo_url": _logo_url(session, course_id, theme),
    }


@router.post("/courses/{course_id}/slides/ai-generate")
async def ai_generate_slide_deck(
    course_id: int,
    request: Request,
    session: Session = Depends(get_session),
    _user_and_course: tuple[User, int] = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
):
    """
    LLM generates/changes title, content and/or internal summary of a slide deck.

    Request:
        {
            "deck_id": 5,
            "topic": "Create slides for chapter 3 (recursion)",
            "minutes": 90,
            "current_title": "...",
            "current_content": "...",
            "generate_fields": {"title": true, "content": true, "summary": true}
        }

    Response:
        {
            // Empty field = LLM did not change the field (existing value stays).
            "title": "...", "content": "...", "summary": "...",
            "edits_applied": 2,  // number of applied "content_edits" (0 = full text/no change)
            "warnings": [],
            "latency_ms": 123
        }
    """
    body = await request.json()
    gen = body.get("generate_fields", {}) or {}
    generate_fields = [f for f in ("title", "content", "summary") if gen.get(f)]
    if not generate_fields:
        raise HTTPException(400, tr("No fields requested."))

    deck_id = body.get("deck_id")
    deck = session.get(CourseMaterial, deck_id) if deck_id else None
    if not deck or deck.course_id != course_id or deck.material_type != MaterialType.SLIDES:
        raise HTTPException(404, tr("Slide deck not found."))

    course = session.get(Course, course_id)
    if not course:
        raise HTTPException(404, tr("Course not found."))

    # Course-wide COURSE CONTEXT (all chapters incl. label index, media, tasks,
    # references) — at the very front of the prompt, identical for all tutor flows of the course
    # (KV cache reuse, see services/llm_context.py).
    course_context = tutor_course_context(session, course_id)

    # Script chapters with (shortened) CONTENT — the LLM builds the slides from it
    # (max. 20 chapters; the labels are in the COURSE CONTEXT).
    chapters = [
        {"title": s.title, "content": (s.content or "")[:4000]}
        for s in session.exec(
            select(ScriptSection)
            .where(ScriptSection.course_id == course_id)
            .order_by(ScriptSection.display_order.asc(), ScriptSection.id.asc())  # type: ignore[attr-defined]
        ).all()[:20]
    ]

    try:
        minutes = int(body.get("minutes"))
    except (TypeError, ValueError):
        minutes = 90
    minutes = max(5, min(minutes, 480))

    current_title = (body.get("current_title") or "").strip()
    current_content = (body.get("current_content") or "").strip()
    # For the LLM: slides with explicit numbers ("%% Folie N %%" markers — kept
    # literally, they are stripped/parsed elsewhere), so that it can reference
    # slides reliably in "content_edits" (only if "content" is requested —
    # otherwise the marker explanation and the local-edits section are
    # missing). The raw version is kept for applying the edits server-side.
    llm_content = (
        numbered_slide_content(current_content)
        if current_content and "content" in generate_fields
        else current_content
    )
    llm_cfg = get_effective_llm_config(session, course_id)

    # Release DB connection before the long LLM call (otherwise the
    # session holds it for the entire generation; see database/base.py). The
    # rollback only ends the read transaction — ORM objects remain usable.
    session.rollback()

    result = await llm_service.generate_slide_deck(
        course_name=course.name,
        topic=(body.get("topic") or "").strip(),
        minutes=minutes,
        generate_fields=generate_fields,
        current_title=current_title,
        current_content=llm_content,
        chapters=chapters,
        course_context=course_context,
        config=llm_cfg,
    )
    if not result.get("success"):
        raise HTTPException(502, tr("LLM error: {error}", error=result.get("error") or tr("Unknown error")))

    data = result.get("data") or {}
    response = {
        "title": "", "content": "", "summary": "", "edits_applied": 0, "warnings": [],
        "latency_ms": result.get("latency_ms", 0),
    }
    if "title" in generate_fields:
        response["title"] = (data.get("title") or "").strip()
    if "content" in generate_fields:
        new_content = (data.get("content") or "").strip()
        content_edits = data.get("content_edits")
        if new_content:
            # Validate server-side so that a format error never reaches the
            # editor (parse_slides is strict and raises SlideError
            # with a localized message).
            try:
                parse_slides(new_content)
            except SlideError as e:
                raise HTTPException(400, tr("The LLM returned an invalid slide deck: {error}", error=str(e)))
            response["content"] = new_content
        elif content_edits:
            # Partial editing: apply edits server-side to the existing
            # content (anchors must be unique, otherwise HTTP 400 —
            # the content stays unchanged).
            if not current_content:
                raise HTTPException(400, tr("The LLM returned partial edits (“content_edits”), but there is no content to edit. Please try again."))
            try:
                merged = apply_slide_edits(current_content, content_edits)
            except SlideError as e:
                raise HTTPException(400, tr("LLM edits not applicable: {error}", error=str(e)))
            response["content"] = merged
            response["edits_applied"] = len(content_edits)
    if "summary" in generate_fields:
        response["summary"] = (data.get("summary") or "").strip()
    return response


@router.get("/courses/{course_id}/slides-refmap")
async def slides_refmap(
    course_id: int,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    user: Optional[User] = Depends(get_optional_user),
):
    """Live-computed reference map of the slide decks (without DB storage).

    Complements the script ref map (script-refmap): labels that occur in the script
    carry their number there and are NOT contained here (no double
    numbering). All other (slide-own) labels are numbered continuously
    with S numbers (S1, S2, …) across all slide decks in canonical deck order
    #    (display_order, id) — one counter per type (fig/eq/code/box/tab), analogous to the script
    #    numbering. The order comes
    from the DB (not from the render order) so that it stays stable when decks
    are reordered. Duplicates: first occurrence wins (like script-refmap).

    Payload:
        mode:       "edit" (PROF/TUTOR/admin) or "reading" (student)
        courseId:   course ID
        deckOrder:  deck IDs in canonical order (display_order, id)
        labels:     {"<kind>:<label>": {kind, deckId, h, v, num, type?, preview?}}
                    # Key is type-qualified, because the same label NAME in
                    # different types denotes different objects
                    # (preview: shortened object content for hover tooltips)
                    # (like the @kind:label references); kind: fig/eq/code/box/tab;
                    # box: type = box type (e.g. "satz" → reference text "Theorem S{n}");
                    # fig: sub = letter a/b/… (position of the inner in the complex) for
                    # labelled subfigure inners, num = S number of the PARENT complex
                    # → reference "Fig. S{n} a)"; num = S number (int, without "S"),
                    # eq with {#eq:x tag=…}: num = tag string (without "S");
                    # deckId/h/v = Reveal coordinates of the slide (h = block, v =
                    # stack index, 0-based) → link target:
                    # /courses/{cid}/slides/{deckId}/present#/{h}/{v}
        maxSFig/maxSEq/maxSCode/maxSBox/maxSTab: highest assigned S number per type — basis for
                    unsaved labels in the editor preview
        figures:  [{deckId, h, v, p, num}] — ONLY unlabeled subfigure complexes
                    (labelled inners, no outer {#fig:label}) with their
                    S number + position (p = part index within the
                    slide, see _slide_md_parts). The client
                    (markdown-renderer.js) renders per part and thus gets
                    the exact server number via position zip (parity with the
                    script refmap `figures`); without the list it would have to continue counting
                    after the maximum of all decks (wrong numbers).
    """
    guest = slide_invite_service.guest_for(request, session, user, course_id)   # Guest: like students
    if not guest:
        enrollment_service.read_access(session, user, course_id)  # Member or preview
    # Live-computed derived value → never cache (browser/proxy)
    response.headers["Cache-Control"] = "no-store"
    membership = None if guest else _get_membership(session, user, course_id)
    is_tutor = not guest and (user.role == GlobalUserRole.ADMIN or (
        membership is not None
        and membership.role_in_course in (CourseRole.PROF, CourseRole.TUTOR)
    ))

    # 1) Script labels PER TYPE (same visibility rules as script-refmap):
    #    Only a script label of the same type carries its number in the script and
    #    excludes — @eq:foo and @fig:foo are different objects, so
    #    a script equation label "foo" must not exclude a slide figure "foo"
    #    from the S numbering (and vice versa).
    sq = select(ScriptSection).where(ScriptSection.course_id == course_id)
    if not is_tutor:
        sq = sq.where(ScriptSection.is_visible == True)  # noqa: E712
    script_labels: dict[str, set[str]] = {"fig": set(), "eq": set(), "code": set(), "box": set(), "tab": set()}
    for s in session.exec(sq.order_by(ScriptSection.display_order.asc())).all():  # type: ignore[attr-defined]
        for _cap, label, inners in _scan_figures(s.content):
            if label:
                script_labels["fig"].add(label)
            for sub_label, _inner_cap in inners or []:
                if sub_label:
                    script_labels["fig"].add(sub_label)
        script_labels["eq"].update(_scan_labels(s.content)[1])
        script_labels["code"].update(label for label, _cap in _scan_code_labels(s.content))
        script_labels["box"].update(label for label, _typ in _scan_box_labels(s.content))
        script_labels["tab"].update(label for _cap, label in _scan_tables(s.content))

    # 2) Decks in canonical order; slide-own labels → S numbers
    #    (continuous across ALL decks, one counter per type).
    dq = select(CourseMaterial).where(
        CourseMaterial.course_id == course_id,
        CourseMaterial.material_type == MaterialType.SLIDES,
    )
    if not is_tutor:
        dq = dq.where(CourseMaterial.is_visible == True)  # noqa: E712
    decks = session.exec(
        dq.order_by(CourseMaterial.display_order.asc(), CourseMaterial.id.asc())
    ).all()  # type: ignore[attr-defined]

    labels: dict[str, dict[str, object]] = {}
    deck_order: list[str] = []
    counters = {"fig": 0, "eq": 0, "code": 0, "box": 0, "tab": 0}
    figures: list[dict[str, object]] = []  # see docstring (client zip)

    def _claim(
        kind: str,
        label: str,
        deck_id: Optional[int],
        h: int,
        v: int,
        box_type: Optional[str] = None,
        preview: Optional[str] = None,
        sub: Optional[str] = None,
        num: Optional[int | str] = None,
    ) -> Optional[int | str]:
        # Key "<kind>:<label>": the same label NAME in different types
        # (e.g. eq + fig + code "demo_1") are different objects with
        # their own S numbers — analogous to the @kind:label references.
        if label in script_labels[kind] or f"{kind}:{label}" in labels:
            return None  # Script label (same type) or duplicate → no S assignment
        if num is None:
            counters[kind] += 1
            num = counters[kind]
        entry: dict[str, object] = {"kind": kind, "deckId": deck_id, "h": h, "v": v, "num": num}
        if sub is not None:
            entry["sub"] = sub
        if box_type is not None:
            entry["type"] = box_type
        if preview:
            entry["preview"] = preview
        labels[f"{kind}:{label}"] = entry
        return num

    for deck in decks:
        try:
            slides = parse_slides(deck.content)
        except SlideError:
            slides = []  # invalid (should not occur: validated on save)
        for h, slide in enumerate(slides):
            leaves = slide.children if slide.children else [slide]
            for v, leaf in enumerate(leaves):
                for p, part in enumerate(_slide_md_parts(leaf)):
                    previews = _scan_previews(part)  # "kind:label" → Hover-Preview
                    for _cap, label, inners in _scan_figures(part):
                        snum = None
                        if label is not None:
                            snum = _claim("fig", label, deck.id, h, v, preview=previews.get(f"fig:{label}"))
                        elif inners and any(l is not None for l, _inner_cap in inners):
                            # Unlabeled complex with labelled inners: consumes an
                            # S number (parity with the script), but without its own key.
                            # Also deliver position → client zip (see docstring).
                            counters["fig"] += 1
                            snum = counters["fig"]
                            figures.append({"deckId": deck.id, "h": h, "v": v, "p": p, "num": snum})
                        # Labelled subfigure inners: own S numbering ONLY
                        # if the parent complex got an S number
                        # (slide-own label); complex labels from the script
                        # belong in the script-refmap (num = S number of the parent).
                        if inners and snum:
                            for i, (sub_label, _inner_cap) in enumerate(inners):
                                if sub_label:
                                    _claim(
                                        "fig", sub_label, deck.id, h, v,
                                        preview=previews.get(f"fig:{sub_label}"),
                                        sub=chr(97 + i), num=snum,
                                    )
                    for label, tag in _scan_eq_labels(part):
                        # Custom tag ({#eq:x tag=Ex}): num = tag (string), no S counter
                        _claim("eq", label, deck.id, h, v, preview=previews.get(f"eq:{label}"), num=tag)
                    for label, _cap in _scan_code_labels(part):
                        _claim("code", label, deck.id, h, v, preview=previews.get(f"code:{label}"))
                    for label, box_type in _scan_box_labels(part):
                        _claim("box", label, deck.id, h, v, box_type=box_type, preview=previews.get(f"box:{label}"))
                    for _cap, label in _scan_tables(part):
                        _claim("tab", label, deck.id, h, v, preview=previews.get(f"tab:{label}"))
        deck_order.append(str(deck.id))

    return {
        "mode": "edit" if is_tutor else "reading",
        "courseId": course_id,
        "deckOrder": deck_order,
        "labels": labels,
        "figures": figures,
        "maxSFig": counters["fig"],
        "maxSEq": counters["eq"],
        "maxSCode": counters["code"],
        "maxSBox": counters["box"],
        "maxSTab": counters["tab"],
    }
