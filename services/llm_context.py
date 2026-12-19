"""
Shared course contexts for LLM prompts.

- script_chapters_context: script chapters as title + internal summary
  + deterministic label index (services/script_scan.label_index_lines).
  The labels come from the stored content — not from the LLM summary.
- student_course_context: COURSE CONTEXT block for student flows
  (task hint, script/slides question, follow-up) incl. contact persons
  (profs/tutors as @username, local LLM only). Sits at the VERY START of the
  prompt and is byte-identical for all these flows of a course → the
  LLM server can reuse the KV cache (prefix caching). Therefore:
  fixed order, no request-specific content in here.
- tutor_course_context: same principle for tutor flows (task, script
  and slides generation): ALL chapters/media/tasks + references, at the very
  start of the prompt, byte-identical for all these flows of a course.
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

# Uniform system prompt of the student flows (prefix caching:
# hint (JSON call) and script question (plain call) would share no prefix otherwise).
STUDENT_SYSTEM_PROMPT = "You are a helpful tutor."

REFERENCE_RULES = (
    "CROSS-REFERENCES: You refer to objects from the script via @fig:label / @eq:label / "
    "@tab:label / @box:label / @code:label / @sec:label — use ONLY labels that actually appear "
    "in this prompt (otherwise the reference is broken) and do NOT create new labels.\n"
    "IMPORTANT: These references are NOT code — ALWAYS write them as normal running text, "
    "NEVER in backticks (`...`), code blocks or quotation marks. Only then do they become "
    "clickable references. Correct: 'as shown in @eq:shannon' — Wrong: 'as shown in `@eq:shannon`'.\n"
    "Keep notation, spelling and terminology consistent with the script where sensible."
)


def script_chapters_context(session: Session, course_id: int, visible_only: bool) -> str:
    """Chapters as context text: title, summary, label index ("" if none)."""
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
            parts.append("Labeled objects:\n" + "\n".join(labels))
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)


def student_course_context(session: Session, course_id: int) -> str:
    """COURSE CONTEXT for student flows (only what is visible to students)."""
    chapters = script_chapters_context(session, course_id, visible_only=True)
    parts = [
        "COURSE CONTEXT (background for your answer; the actual request follows further below)",
        "SCRIPT CHAPTERS (visible to students; internal summary + labeled objects):\n"
        + (chapters or "(no visible chapters)"),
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
    """Profs/tutors of the course as @username contact persons ("" if none).

    Only for the local LLM (do NOT expose via MCP — privacy).
    Usernames that cannot be an @-mention (spaces/@) are omitted.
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
        "COURSE CONTACT PERSONS (profs/tutors):\n" + "\n".join(lines) + "\n"
        "If a question needs a human (organization, grades, exam, grading, "
        "personal matters), you may refer to suitable contact persons via @username "
        "(running text, no backticks; clicking opens a direct-message chat). Only use usernames from "
        "this list, do not invent any — and only when it fits the content."
    )


def summary_with_labels(summary: str, content: str) -> str:
    """Single-entry context line (import): summary + "Labels:" block
    from the stored content (the import label rules refer to the
    "Labels:" lines of the other chapters)."""
    labels = label_index_lines(content or "")
    if not labels:
        return (summary or "").strip()
    return (summary or "").strip() + "\n  Labels:\n" + "\n".join("  " + l for l in labels)


def tutor_course_context(session: Session, course_id: int) -> str:
    """COURSE CONTEXT for tutor flows (task/script/slides generation):
    all chapters (summary + label index), all media (with a note whether
    used in the script), all tasks (ID — title) and references."""
    chapters = script_chapters_context(session, course_id, visible_only=False)
    unused = {m["url"] for m in unused_media_for_script(session, course_id)}
    media = [
        f"- {m['title']}{' — ' + ' '.join(m['description'].split()) if m['description'] else ''}"
        f"{'' if m['url'] in unused else ' (already used in the script)'} | ![{m['title']}]({m['url']})"
        for m in all_media_for_course(session, course_id)
    ]
    tasks = session.exec(
        select(Task).where(Task.course_id == course_id)
        .order_by(Task.display_order.asc(), Task.id.asc())  # type: ignore[attr-defined]
    ).all()
    references = build_references_text(session, course_id)
    parts = [
        "COURSE CONTEXT (all contents of the course — background; the actual instruction follows further below)",
        "SCRIPT CHAPTERS OF THE COURSE (internal summary + labeled objects, label: shortened content):\n"
        + (chapters or "(no chapters yet)"),
        "COURSE MEDIA (title — description | embed snippet; media with .html extension are "
        "interactive applets):\n" + ("\n".join(media) or "(none)"),
        "COURSE EXERCISES (ID — title):\n"
        + ("\n".join(f"- {t.id} — {t.title}" for t in tasks) or "(none)"),
        "COURSE BIBLIOGRAPHY (citation keys, authors, title, key points):\n"
        + (references or "(no references)"),
    ]
    return "\n\n".join(parts)
