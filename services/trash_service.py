"""
Soft delete (trash) for course content: task, material, chapter, medium.

- `soft_delete` / `restore` only set `deleted_at` (reversible, files
  stay on disk, child rows untouched).
- `hard_delete_*` = permanent cascade incl. files, extracted from the
  old delete endpoints. NOT called from the UI — only from the
  CLI purge (scripts/purge_trash.py).
"""

import logging
import shutil
from datetime import datetime
from functools import partial

from sqlmodel import Session, delete, select, update

from config import SUBMISSION_DIR, VERSION_SNAPSHOT_DIR
from database.models import (
    AppletState,
    ContentVersion,
    Course,
    CourseMaterial,
    CourseMedia,
    HandwritingConversion,
    MediaUsage,
    MaterialType,
    ScriptNote,
    ScriptQASeen,
    ScriptQuestion,
    ScriptQuestionResponse,
    Submission,
    Task,
    TaskDraft,
    TaskWorkspaceFile,
)
from services import media_service, notifications, upload_service
from services.media_service import sync_media_usages
from services.workspace_service import workspace_service

logger = logging.getLogger(__name__)


# ─── Soft delete / restore ─────────────────────────────────────────────


def soft_delete(session: Session, entity) -> None:
    """Put the entity into the trash (only set `deleted_at`)."""
    entity.deleted_at = datetime.now()
    session.add(entity)
    session.commit()


def restore(session: Session, entity) -> None:
    """Restore the entity from the trash."""
    entity.deleted_at = None
    session.add(entity)
    session.commit()


# ─── Permanent deletion (CLI purge only) ──────────────────────────────


def run_cleanups(cleanups: list) -> None:
    """Run file/agent cleanup AFTER the commit (best effort: the data
    is already gone from the DB — an error leaves at most file leftovers)."""
    for cleanup in cleanups:
        try:
            cleanup()
        except Exception as e:  # noqa: BLE001
            logger.warning("Purge: File cleanup failed: %s", e)


def delete_task_rows(session: Session, task: Task) -> list:
    """Delete all DB rows of a task (workspace, submissions incl.
    feedback, hints, drafts, versions, task) — WITHOUT commit.

    Files and agent resources are only collected here: the returned
    functions are run by the caller only AFTER the commit
    (`run_cleanups`). If the commit fails, the task thus remains
    fully restorable (incl. files) from the trash.
    """
    task_id = task.id
    cleanups = [partial(upload_service.cleanup_task, task_id)]
    # Workspace rows can also exist for non-workspace types
    # (e.g. orphaned by a type change) — clean them up too, otherwise
    # session.delete(task) aborts with IntegrityError.
    task_has_workspace_rows = session.exec(
        select(TaskWorkspaceFile.id).where(TaskWorkspaceFile.task_id == task_id)
    ).first() is not None
    if task.task_type.value == "workspace" or task_has_workspace_rows:
        cleanups.append(workspace_service.cleanup_plan(session, task, final=True))
        workspace_service.delete_task_db_rows(session, task)

    # Handwriting usage log (pure metadata, accompanying research) only
    # detach instead of delete — as when deleting a submission (api/student)
    session.exec(update(HandwritingConversion)
                 .where(HandwritingConversion.task_id == task_id).values(task_id=None))
    session.exec(update(HandwritingConversion)
                 .where(HandwritingConversion.submission_id.in_(  # type: ignore[union-attr]
                     select(Submission.id).where(Submission.task_id == task_id)))
                 .values(submission_id=None))
    session.exec(delete(TaskDraft).where(TaskDraft.task_id == task_id))
    # Media usages of the task (FK to tasks.id) + applet states
    session.exec(delete(MediaUsage).where(MediaUsage.task_id == task_id))
    session.exec(delete(AppletState).where(AppletState.ctx == f"task:{task_id}"))

    for sub in task.submissions:
        # upload file, extraction cache, workspace snapshot of the submission
        cleanups.append(partial(shutil.rmtree, SUBMISSION_DIR / str(sub.id), ignore_errors=True))
        for fb in sub.feedback_list:
            session.delete(fb)
        session.delete(sub)
    for hint in task.hint_exchanges:
        session.delete(hint)

    # Version history of the task incl. file snapshots
    for version in session.exec(
        select(ContentVersion)
        .where(ContentVersion.entity_type == "task")
        .where(ContentVersion.entity_id == task_id)
    ).all():
        if version.file_snapshot:
            cleanups.append(partial(
                shutil.rmtree, VERSION_SNAPSHOT_DIR / str(version.id), ignore_errors=True))
        session.delete(version)

    session.delete(task)
    return cleanups


def hard_delete_task(session: Session, task: Task) -> None:
    """Permanently delete a task (workspace resources, uploads, all
    submissions incl. feedback, hints, versions, DB row)."""
    task_course_id = task.course_id
    cleanups = delete_task_rows(session, task)
    session.commit()
    run_cleanups(cleanups)
    sync_media_usages(session, task_course_id)


def hard_delete_material(session: Session, material: CourseMaterial) -> None:
    """Permanently delete material (slide deck) (versions + usages + DB row)."""
    course_id = material.course_id

    # Slide decks: also delete version history (scripts use chapters, not material)
    if material.material_type == MaterialType.SLIDES:
        session.exec(
            delete(ContentVersion)
            .where(ContentVersion.entity_type == "slide_deck")
            .where(ContentVersion.entity_id == material.id)
        )

    # Delete questions (incl. replies) + private notes for this deck
    qids = [q.id for q in session.exec(select(ScriptQuestion).where(ScriptQuestion.deck_id == material.id)).all()]
    if qids:
        session.exec(delete(ScriptQuestionResponse).where(ScriptQuestionResponse.question_id.in_(qids)))  # type: ignore[union-attr]
        session.exec(delete(ScriptQuestion).where(ScriptQuestion.id.in_(qids)))  # type: ignore[union-attr]
    session.exec(delete(ScriptNote).where(ScriptNote.deck_id == material.id))
    session.exec(delete(ScriptQASeen).where(ScriptQASeen.deck_id == material.id))  # type: ignore[arg-type]

    # Remove the material's media usages first (FK to course_materials.id)
    session.exec(delete(MediaUsage).where(MediaUsage.material_id == material.id))

    session.delete(material)
    session.commit()
    sync_media_usages(session, course_id)


def hard_delete_section(session: Session, section) -> None:
    """Permanently delete a script chapter (questions → "General", versions, DB row)."""
    course_id = section.course_id

    # Questions on this chapter remain as "General" (otherwise FK violation)
    for q in session.exec(
        select(ScriptQuestion).where(ScriptQuestion.section_id == section.id)
    ).all():
        q.section_id = None
        session.add(q)
    # Private notes likewise → "General"
    for n in session.exec(
        select(ScriptNote).where(ScriptNote.section_id == section.id)
    ).all():
        n.section_id = None
        session.add(n)

    # Also delete the chapter's version history
    session.exec(
        delete(ContentVersion)
        .where(ContentVersion.entity_type == "script_section")
        .where(ContentVersion.entity_id == section.id)
    )

    session.delete(section)
    session.commit()
    sync_media_usages(session, course_id)


def hard_delete_media(session: Session, media: CourseMedia) -> None:
    """Permanently delete a medium (versions + usages + DB row + file)."""
    course_id = media.course_id

    if media.media_type == "applet":
        session.exec(
            delete(ContentVersion)
            .where(ContentVersion.entity_type == "applet")
            .where(ContentVersion.entity_id == media.id)
        )
    for u in session.exec(select(MediaUsage).where(MediaUsage.media_id == media.id)).all():
        session.delete(u)
    session.exec(delete(AppletState).where(AppletState.media_id == media.id))
    session.delete(media)
    # Resolve the teaser reference if this medium was the course teaser
    course = session.get(Course, course_id)
    if course and course.teaser_media_id == media.id:
        course.teaser_media_id = None
    session.commit()

    media_service.delete_file(media.file_path)
    # Live update: open media lists/studio tabs remove the tile.
    notifications.push_content_updated(
        session, course_id, "applet" if media.media_type == "applet" else "media", media.id)
