"""
Soft Delete (Papierkorb) für Kurs-Inhalte: Task, Material, Kapitel, Medium.

- `soft_delete` / `restore` setzen nur `deleted_at` (reversibel, Dateien
  bleiben auf der Platte, Kinder-Zeilen unangetastet).
- `hard_delete_*` = endgültige Kaskade inkl. Dateien, extrahiert aus den
  alten Lösch-Endpoints. Wird NICHT aus dem UI aufgerufen — nur vom
  CLI-Purge (scripts/purge_trash.py).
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


# ─── Soft Delete / Restore ─────────────────────────────────────────────


def soft_delete(session: Session, entity) -> None:
    """Entity in den Papierkorb legen (nur `deleted_at` setzen)."""
    entity.deleted_at = datetime.now()
    session.add(entity)
    session.commit()


def restore(session: Session, entity) -> None:
    """Entity aus dem Papierkorb wiederherstellen."""
    entity.deleted_at = None
    session.add(entity)
    session.commit()


# ─── Endgültige Löschung (nur CLI-Purge) ──────────────────────────────


def run_cleanups(cleanups: list) -> None:
    """Datei-/Agent-Aufräumen NACH dem Commit ausführen (best effort: die Daten
    sind in der DB bereits weg — ein Fehler hinterlässt höchstens Dateireste)."""
    for cleanup in cleanups:
        try:
            cleanup()
        except Exception as e:  # noqa: BLE001
            logger.warning("Purge: Datei-Aufräumen fehlgeschlagen: %s", e)


def delete_task_rows(session: Session, task: Task) -> list:
    """Alle DB-Zeilen einer Aufgabe löschen (Workspace, Einreichungen inkl.
    Feedback, Hints, Entwürfe, Versionen, Task) — OHNE Commit.

    Dateien und Agent-Ressourcen werden hier nur eingesammelt: Die zurück-
    gegebenen Funktionen führt der Aufrufer erst NACH dem Commit aus
    (`run_cleanups`). Scheitert der Commit, bleibt die Aufgabe damit
    vollständig (inkl. Dateien) im Papierkorb wiederherstellbar.
    """
    task_id = task.id
    cleanups = [partial(upload_service.cleanup_task, task_id)]
    # Workspace-Zeilen können auch bei nicht-Workspace-Typen vorhanden sein
    # (z. B. per Typ-Wechsel verwaist) — dann ebenfalls aufräumen, sonst
    # bricht session.delete(task) mit IntegrityError ab.
    task_has_workspace_rows = session.exec(
        select(TaskWorkspaceFile.id).where(TaskWorkspaceFile.task_id == task_id)
    ).first() is not None
    if task.task_type.value == "workspace" or task_has_workspace_rows:
        cleanups.append(workspace_service.cleanup_plan(session, task, final=True))
        workspace_service.delete_task_db_rows(session, task)

    # Handschrift-Nutzungsprotokoll (reine Metadaten, Begleitforschung) nur
    # lösen statt löschen — wie beim Löschen einer Einreichung (api/student)
    session.exec(update(HandwritingConversion)
                 .where(HandwritingConversion.task_id == task_id).values(task_id=None))
    session.exec(update(HandwritingConversion)
                 .where(HandwritingConversion.submission_id.in_(  # type: ignore[union-attr]
                     select(Submission.id).where(Submission.task_id == task_id)))
                 .values(submission_id=None))
    session.exec(delete(TaskDraft).where(TaskDraft.task_id == task_id))
    # Media-Usages der Aufgabe (FK nach tasks.id) + Applet-Zustände
    session.exec(delete(MediaUsage).where(MediaUsage.task_id == task_id))
    session.exec(delete(AppletState).where(AppletState.ctx == f"task:{task_id}"))

    for sub in task.submissions:
        # Upload-Datei, Extraktions-Cache, Workspace-Snapshot der Einreichung
        cleanups.append(partial(shutil.rmtree, SUBMISSION_DIR / str(sub.id), ignore_errors=True))
        for fb in sub.feedback_list:
            session.delete(fb)
        session.delete(sub)
    for hint in task.hint_exchanges:
        session.delete(hint)

    # Versions-History der Aufgabe inkl. Datei-Snapshots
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
    """Aufgabe endgültig löschen (Workspace-Ressourcen, Uploads, alle
    Einreichungen inkl. Feedback, Hints, Versionen, DB-Row)."""
    task_course_id = task.course_id
    cleanups = delete_task_rows(session, task)
    session.commit()
    run_cleanups(cleanups)
    sync_media_usages(session, task_course_id)


def hard_delete_material(session: Session, material: CourseMaterial) -> None:
    """Material (Slide-Deck) endgültig löschen (Versionen + Usages + DB-Row)."""
    course_id = material.course_id

    # Slide-Decks: Versions-History mit löschen (Skripte nutzen Kapitel, nicht Material)
    if material.material_type == MaterialType.SLIDES:
        session.exec(
            delete(ContentVersion)
            .where(ContentVersion.entity_type == "slide_deck")
            .where(ContentVersion.entity_id == material.id)
        )

    # Fragen (inkl. Antworten) + private Notizen zu diesem Deck löschen
    qids = [q.id for q in session.exec(select(ScriptQuestion).where(ScriptQuestion.deck_id == material.id)).all()]
    if qids:
        session.exec(delete(ScriptQuestionResponse).where(ScriptQuestionResponse.question_id.in_(qids)))  # type: ignore[union-attr]
        session.exec(delete(ScriptQuestion).where(ScriptQuestion.id.in_(qids)))  # type: ignore[union-attr]
    session.exec(delete(ScriptNote).where(ScriptNote.deck_id == material.id))
    session.exec(delete(ScriptQASeen).where(ScriptQASeen.deck_id == material.id))  # type: ignore[arg-type]

    # Media-Usages des Materials vorher entfernen (FK nach course_materials.id)
    session.exec(delete(MediaUsage).where(MediaUsage.material_id == material.id))

    session.delete(material)
    session.commit()
    sync_media_usages(session, course_id)


def hard_delete_section(session: Session, section) -> None:
    """Skriptkapitel endgültig löschen (Fragen → „Allgemein“, Versionen, DB-Row)."""
    course_id = section.course_id

    # Fragen auf dieses Kapitel bleiben als „Allgemein“ (sonst FK-Verstoß)
    for q in session.exec(
        select(ScriptQuestion).where(ScriptQuestion.section_id == section.id)
    ).all():
        q.section_id = None
        session.add(q)
    # Private Notizen ebenso → „Allgemein“
    for n in session.exec(
        select(ScriptNote).where(ScriptNote.section_id == section.id)
    ).all():
        n.section_id = None
        session.add(n)

    # Versions-History des Kapitels mit löschen
    session.exec(
        delete(ContentVersion)
        .where(ContentVersion.entity_type == "script_section")
        .where(ContentVersion.entity_id == section.id)
    )

    session.delete(section)
    session.commit()
    sync_media_usages(session, course_id)


def hard_delete_media(session: Session, media: CourseMedia) -> None:
    """Medium endgültig löschen (Versionen + Usages + DB-Row + Datei)."""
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
    # Teaser-Verweis auflösen, wenn dieses Medium der Kurs-Teaser war
    course = session.get(Course, course_id)
    if course and course.teaser_media_id == media.id:
        course.teaser_media_id = None
    session.commit()

    media_service.delete_file(media.file_path)
    # Live-Update: offene Medien-Listen/Studio-Tabs entfernen die Kachel.
    notifications.push_content_updated(
        session, course_id, "applet" if media.media_type == "applet" else "media", media.id)
