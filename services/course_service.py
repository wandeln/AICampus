"""
Course deletion in two stages:

- `soft_delete_course`: only sets `deleted_at` (reversible; files remain).
  Used by the admin API. Restore via `restore_course`.
- `hard_delete_course`: full cascade of all dependent data incl.
  files. NOT called from the UI — only by the CLI purge
  (scripts/purge_trash.py).
"""

import logging
import shutil
from datetime import datetime

from fastapi import HTTPException
from sqlmodel import Session, select, update

from config import MEDIA_DIR, VERSION_SNAPSHOT_DIR
from database.models import (
    AppletState,
    Challenge,
    CourseDeparture,
    CourseEvent,
    ContentVersion,
    Course,
    CourseImport,
    CourseInvite,
    CourseMaterial,
    CourseMedia,
    CourseReference,
    CourseRole,
    CourseSettings,
    CourseSlidesTheme,
    ForumChannel,
    ForumChannelMute,
    ForumChannelReadState,
    ForumMessage,
    HandwritingConversion,
    ImageSpec,
    MaterialType,
    MediaUsage,
    McpEvent,
    McpOAuthGrantCourse,
    McpTokenCourse,
    Notification,
    PageView,
    ScriptNote,
    ScriptQASeen,
    ScriptQuestion,
    ScriptQuestionResponse,
    ScriptSection,
    Task,
    User,
    UserCourse,
)
from database.soft_delete import SOFT_DELETE_BYPASS
from services import i18n
from services import course_files_service
from services import import_service
from services import media_service
from services import notifications
from services import task_clone
from services import trash_service
from services import version_service
from services.workspace_service import schedule_task_sync

logger = logging.getLogger(__name__)


def _delete_content_versions(
    session: Session,
    entity_type: str,
    entity_ids: list[int],
    snapshot_dirs: list,
) -> None:
    """Delete content versions (DB) of one type; remember task file snapshot directories
    for disk cleanup after the commit."""
    if not entity_ids:
        return
    for version in session.exec(
        select(ContentVersion).where(
            ContentVersion.entity_type == entity_type,
            ContentVersion.entity_id.in_(entity_ids),
        )
    ).all():
        if version.file_snapshot:
            snapshot_dirs.append(VERSION_SNAPSHOT_DIR / str(version.id))
        session.delete(version)


COURSE_SETTING_FIELDS = ("name", "short_info", "description", "teaser_media_id", "language")


def apply_course_settings(session: Session, course: Course, fields: dict) -> None:
    """Set basic course data (name, short_info, description, teaser_media_id)
    + commit. Only the keys contained in `fields` are changed;
    teaser_media_id None = remove teaser. Validation → HTTPException 400."""
    if "name" in fields:
        name = str(fields["name"] or "").strip()
        if not name:
            raise HTTPException(400, i18n.tr("Title must not be empty."))
        course.name = name
    if "description" in fields:
        course.description = str(fields["description"] or "").strip()
    if "short_info" in fields:
        course.short_info = str(fields["short_info"] or "").strip()[:50]
    if "language" in fields:
        lang = i18n.normalize(fields["language"])
        if not lang:
            raise HTTPException(400, i18n.tr("Unsupported language."))
        course.language = lang
        i18n.remember_course_lang(course.id, lang)  # type: ignore[arg-type]
    if "teaser_media_id" in fields:
        tid = fields["teaser_media_id"]
        if tid is None:
            course.teaser_media_id = None
        else:
            media = session.get(CourseMedia, int(tid))
            if not media or media.deleted_at is not None or media.course_id != course.id:
                raise HTTPException(400, i18n.tr("Teaser media does not belong to this course."))
            course.teaser_media_id = media.id
    session.add(course)
    session.commit()
    session.refresh(course)
    if "description" in fields or "teaser_media_id" in fields:
        media_service.sync_media_usages(session, course.id)  # type: ignore[arg-type]


def update_course_settings(
    session: Session, user: User, course: Course, fields: dict, version_label: str = ""
) -> str | None:
    """Change course settings + version them (web UI and MCP).

    If there is no version yet, the initial state is saved first
    (ensure_baseline) so that the state before the first change
    can be restored. Then: change + version of the new state
    (only if something changed). Returns: version name or None."""
    version_service.ensure_baseline(session, user, "course", course.id)
    apply_course_settings(session, course, fields)
    v = version_service.snapshot_current(
        session, user, "course", course.id, name=version_label, skip_if_same_as_latest=True)
    return v["name"] if v else None


def soft_delete_course(session: Session, course: Course) -> str:
    """Soft-delete a course (only set `deleted_at`) — reversible, no
    cascade, no files. The course becomes invisible via the global
    soft-delete read filter; restore = `restore_course`."""
    name = course.name
    course.deleted_at = datetime.now()
    session.add(course)
    session.commit()
    return name


def restore_course(session: Session, course: Course) -> None:
    """Restore a soft-deleted course (children were preserved)."""
    course.deleted_at = None
    session.add(course)
    session.commit()


def create_course(session: Session, user: User, name: str, description: str = "",
                  short_info: str = "", language: str | None = None) -> Course:
    """New empty course (web admin/staff + MCP): creator becomes PROF,
    default forum channel. language: course language (default = UI language)."""
    course = Course(
        name=name,
        description=description,
        short_info=short_info,
        language=language or i18n.get_lang(),
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(course)
    session.commit()
    session.refresh(course)
    session.add(UserCourse(
        user_id=user.id,  # type: ignore[arg-type]
        course_id=course.id,  # type: ignore[arg-type]
        role_in_course=CourseRole.PROF,
    ))
    session.add(ForumChannel(
        course_id=course.id,  # type: ignore[arg-type]
        name=i18n.tr("General", lang=course.language),
        created_by=user.id,  # type: ignore[arg-type]
    ))
    session.commit()
    notifications.push_content_updated(session, course.id, "course", course.id)  # open home page (dashboard.html)
    return course


def duplicate_course_content(
    session: Session,
    user: User,
    source_course: Course,
    name: str,
    description: str,
    short_info: str,
) -> dict:
    """Create a course copy (e.g. for the next semester).

    Copies: tasks (without submissions/feedback), course settings,
    script chapters, slide decks, references, slides theme, media files and
    supplementary materials.
    Does NOT copy: members, submissions, forum. Media references in
    Markdown are rewritten to the new course ID.
    """
    # 1. New course + caller as PROF + default forum channel
    new_course = Course(
        name=name,
        description=description,
        short_info=short_info,
        language=source_course.language,
        created_by=user.id,  # type: ignore[arg-type]
    )
    session.add(new_course)
    session.commit()
    session.refresh(new_course)

    session.add(
        UserCourse(
            user_id=user.id,  # type: ignore[arg-type]
            course_id=new_course.id,  # type: ignore[arg-type]
            role_in_course=CourseRole.PROF,
        )
    )
    session.add(
        ForumChannel(
            course_id=new_course.id,  # type: ignore[arg-type]
            name=i18n.tr("General", lang=new_course.language),
            created_by=user.id,  # type: ignore[arg-type]
        )
    )
    session.commit()

    src_id = source_course.id
    dst_id: int = new_course.id  # type: ignore[assignment]
    old_prefix = f"/media/{src_id}/"
    new_prefix = f"/media/{dst_id}/"

    # 2. Tasks kopieren (ohne Submissions/Feedback)
    source_tasks = session.exec(select(Task).where(Task.course_id == src_id)).all()
    new_tasks: list[Task] = []
    for src_task in source_tasks:
        new_tasks.append(task_clone.clone_task(
            session, src_task, course_id=dst_id, created_by=user.id,  # type: ignore[arg-type]
            title=src_task.title, display_order=src_task.display_order,
            rewrite=lambda t: t.replace(old_prefix, new_prefix),
        ))
    session.commit()
    for t in new_tasks:
        version_service.mark_created(session, user, "task", t.id)  # type: ignore[arg-type]
        if task_clone.needs_workspace_sync(t):
            schedule_task_sync(t.id)  # type: ignore[arg-type]

    # 3. CourseSettings kopieren
    source_settings = session.exec(
        select(CourseSettings).where(CourseSettings.course_id == src_id)
    ).first()
    if source_settings:
        session.add(
            CourseSettings(
                course_id=dst_id,  # type: ignore[arg-type]
                llm_api_url=source_settings.llm_api_url,
                llm_model=source_settings.llm_model,
                grading_prompt=source_settings.grading_prompt,
                use_ldap=source_settings.use_ldap,
                ldap_server=source_settings.ldap_server,
                ldap_base_dn=source_settings.ldap_base_dn,
                ldap_bind_dn=source_settings.ldap_bind_dn,
                ldap_bind_pw=source_settings.ldap_bind_pw,
                ldap_user_search=source_settings.ldap_user_search,
                compute_enabled=source_settings.compute_enabled,
                compute_gpu_enabled=source_settings.compute_gpu_enabled,
                compute_agents=source_settings.compute_agents,
            )
        )
        session.commit()

    # 4. Skript-Kapitel kopieren
    source_sections = session.exec(
        select(ScriptSection).where(ScriptSection.course_id == src_id)
    ).all()
    new_sections: list[ScriptSection] = []
    for src_section in source_sections:
        s = ScriptSection(
            course_id=dst_id,  # type: ignore[arg-type]
            title=src_section.title,
            content=src_section.content.replace(old_prefix, new_prefix),
            is_visible=src_section.is_visible,
            display_order=src_section.display_order,
            summary=src_section.summary,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(s)
        new_sections.append(s)
    session.commit()
    for s in new_sections:
        version_service.mark_created(session, user, "script_section", s.id)  # type: ignore[arg-type]

    # 5. Materialien (Slide-Decks) kopieren
    source_materials = session.exec(
        select(CourseMaterial).where(CourseMaterial.course_id == src_id)
    ).all()
    new_materials: list[CourseMaterial] = []
    for src_material in source_materials:
        m = CourseMaterial(
            course_id=dst_id,  # type: ignore[arg-type]
            title=src_material.title,
            material_type=src_material.material_type,
            content=src_material.content.replace(old_prefix, new_prefix),
            is_visible=src_material.is_visible,
            display_order=src_material.display_order,
            summary=src_material.summary,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(m)
        new_materials.append(m)
    session.commit()
    for m in new_materials:
        if m.material_type == MaterialType.SLIDES:
            version_service.mark_created(session, user, "slide_deck", m.id)  # type: ignore[arg-type]

    # 6. Quellen-Referenzen + Slides-Theme kopieren
    source_references = session.exec(
        select(CourseReference).where(CourseReference.course_id == src_id)
    ).all()
    new_refs: list[CourseReference] = []
    for src_ref in source_references:
        r = CourseReference(
            course_id=dst_id,  # type: ignore[arg-type]
            key=src_ref.key,
            entry_type=src_ref.entry_type,
            authors=src_ref.authors,
            title=src_ref.title,
            year=src_ref.year,
            venue=src_ref.venue,
            detail=src_ref.detail,
            address=src_ref.address,
            doi=src_ref.doi,
            url=src_ref.url,
            note=src_ref.note,
            description=src_ref.description,
            display_order=src_ref.display_order,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(r)
        new_refs.append(r)
    source_theme = session.exec(
        select(CourseSlidesTheme).where(CourseSlidesTheme.course_id == src_id)
    ).first()
    if source_theme:
        session.add(
            CourseSlidesTheme(
                course_id=dst_id,  # type: ignore[arg-type]
                theme=source_theme.theme,
            )
        )
    session.commit()
    for r in new_refs:
        version_service.mark_created(session, user, "reference", r.id)  # type: ignore[arg-type]

    # 7. Copy media (files + DB entries)
    source_media = session.exec(
        select(CourseMedia).where(CourseMedia.course_id == src_id)
    ).all()
    new_media: list[CourseMedia] = []
    media_id_map: dict[int, int] = {}  # alte Media-ID → neue (Teaser-Remap)
    for src_m in source_media:
        fname = src_m.file_path.rsplit("/", 1)[-1]
        src_path = MEDIA_DIR / src_m.file_path
        if src_path.is_file():
            dst_dir = MEDIA_DIR / f"course_{dst_id}"
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_dir / fname)
        new_m = CourseMedia(
            course_id=dst_id,  # type: ignore[arg-type]
            title=src_m.title,
            file_path=f"course_{dst_id}/{fname}",
            media_type=src_m.media_type,
            mime_type=src_m.mime_type,
            file_size=src_m.file_size,
            content_hash=src_m.content_hash,
            llm_description=src_m.llm_description,
            created_by=user.id,  # type: ignore[arg-type]
        )
        session.add(new_m)
        new_media.append(new_m)
    session.commit()
    for src_m, new_m in zip(source_media, new_media):
        if src_m.id is not None and new_m.id is not None:
            media_id_map[src_m.id] = new_m.id

    # 7b. Redirect teaser to the copy of the medium
    new_course.teaser_media_id = media_id_map.get(source_course.teaser_media_id)
    session.add(new_course)
    session.commit()

    # 8. Re-derive media usage from the copied Markdown
    if new_media:
        media_service.sync_media_usages(session, dst_id)

    # 9. Zusatzmaterialien (Info-Tab) mitkopieren
    src_files = course_files_service.all_nodes(session, source_course.id)
    if src_files:
        by_key = {n.id: n for n in src_files}
        course_files_service.import_entries(
            session, dst_id, course_files_service.export_entries(src_files),
            lambda e: course_files_service.blob_path(by_key[e["key"]]), user.id,
        )

    return {
        "course": new_course,
        "task_count": len(source_tasks),
        "section_count": len(source_sections),
        "material_count": len(source_materials),
        "media_count": len(new_media),
    }


def hard_delete_course(session: Session, course: Course) -> str:
    """Permanently delete a course incl. all dependent data (one commit, atomic).

    Manual cascading deletes in the correct order (children first).
    flush() after each group so the delete order is guaranteed.
    Files and agent resources are removed best-effort only AFTER the commit:
    if the commit fails, the course stays fully in the trash.
    Children are collected incl. the individually soft-deleted ones (BYPASS).
    """
    course_id = course.id
    course_name = course.name
    snapshot_dirs: list = []  # VERSION_SNAPSHOT_DIR-Ordner (Datei-Snapshots)
    cleanups: list = []  # file/agent cleanup of the tasks (after the commit)

    # 1. Skript-Fragen: Antworten → Fragen → Kapitel
    questions = session.exec(
        select(ScriptQuestion).where(ScriptQuestion.course_id == course_id)
    ).all()
    for question in questions:
        responses = session.exec(
            select(ScriptQuestionResponse).where(
                ScriptQuestionResponse.question_id == question.id
            )
        ).all()
        for response in responses:
            session.delete(response)
        session.delete(question)
    for note in session.exec(select(ScriptNote).where(ScriptNote.course_id == course_id)).all():
        session.delete(note)
    for seen in session.exec(select(ScriptQASeen).where(ScriptQASeen.course_id == course_id)).all():
        session.delete(seen)
    session.flush()
    sections = session.exec(
        select(ScriptSection).where(ScriptSection.course_id == course_id)
        .execution_options(**SOFT_DELETE_BYPASS)
    ).all()
    for section in sections:
        session.delete(section)
    _delete_content_versions(session, "script_section", [s.id for s in sections], snapshot_dirs)
    _delete_content_versions(session, "course", [course_id], snapshot_dirs)
    session.flush()

    # 2. Forum: messages → read states → channels
    messages = session.exec(
        select(ForumMessage).where(ForumMessage.course_id == course_id)
    ).all()
    for message in messages:
        session.delete(message)
    session.flush()
    channels = session.exec(
        select(ForumChannel).where(ForumChannel.course_id == course_id)
    ).all()
    for channel in channels:
        read_states = session.exec(
            select(ForumChannelReadState).where(
                ForumChannelReadState.channel_id == channel.id
            )
        ).all()
        for read_state in read_states:
            session.delete(read_state)
        for mute in session.exec(
            select(ForumChannelMute).where(ForumChannelMute.channel_id == channel.id)
        ).all():
            session.delete(mute)
        session.delete(channel)
    session.flush()

    # 3. Einladungslinks
    invites = session.exec(
        select(CourseInvite).where(CourseInvite.course_id == course_id)
    ).all()
    for invite in invites:
        session.delete(invite)
    session.flush()

    # 4. Media: usages → DB entries (files on disk after the commit)
    media = session.exec(
        select(CourseMedia).where(CourseMedia.course_id == course_id)
        .execution_options(**SOFT_DELETE_BYPASS)
    ).all()
    for medium in media:
        usages = session.exec(
            select(MediaUsage).where(MediaUsage.media_id == medium.id)
        ).all()
        for usage in usages:
            session.delete(usage)
        for st in session.exec(select(AppletState).where(AppletState.media_id == medium.id)).all():
            session.delete(st)
        session.delete(medium)
    _delete_content_versions(session, "applet", [m.id for m in media], snapshot_dirs)
    session.flush()

    # 5. Materialien, Referenzen, Slides-Theme
    materials = session.exec(
        select(CourseMaterial).where(CourseMaterial.course_id == course_id)
        .execution_options(**SOFT_DELETE_BYPASS)
    ).all()
    material_ids = [material.id for material in materials]
    for material in materials:
        session.delete(material)
    _delete_content_versions(session, "slide_deck", material_ids, snapshot_dirs)
    references = session.exec(
        select(CourseReference).where(CourseReference.course_id == course_id)
    ).all()
    for reference in references:
        session.delete(reference)
    _delete_content_versions(session, "reference", [r.id for r in references], snapshot_dirs)
    theme = session.exec(
        select(CourseSlidesTheme).where(CourseSlidesTheme.course_id == course_id)
    ).first()
    if theme:
        session.delete(theme)
    session.flush()

    # 6. Tasks incl. submissions, workspace, versions (files after the commit)
    for task in session.exec(
        select(Task).where(Task.course_id == course_id)
        .execution_options(**SOFT_DELETE_BYPASS)
    ).all():
        cleanups += trash_service.delete_task_rows(session, task)
    # Media usages that reference materials (not media)
    if material_ids:
        for usage in session.exec(
            select(MediaUsage).where(MediaUsage.material_id.in_(material_ids))
        ).all():
            session.delete(usage)
    session.flush()

    # 7. Kurs-Settings + Mitgliedschaften
    settings = session.exec(
        select(CourseSettings).where(CourseSettings.course_id == course_id)
    ).first()
    if settings:
        session.delete(settings)
    memberships = session.exec(
        select(UserCourse).where(UserCourse.course_id == course_id)
    ).all()
    for mc in memberships:
        session.delete(mc)
    for model in (CourseDeparture, Challenge):
        for row in session.exec(select(model).where(model.course_id == course_id)).all():
            session.delete(row)
    # Detach handwriting usage log from the course only (see delete_task_rows)
    session.exec(update(HandwritingConversion)
                 .where(HandwritingConversion.course_id == course_id).values(course_id=None))
    session.flush()

    # 8. Course import: rows in THIS transaction (a second session would
    #    fail on the open write transaction); staging after the commit
    for imp in session.exec(select(CourseImport).where(CourseImport.course_id == course_id)).all():
        session.delete(imp)

    # 8b. MCP-Allowlisten + Tracking + Benachrichtigungen (Kurs-/Studierenden-Daten)
    for model in (McpEvent, McpTokenCourse, McpOAuthGrantCourse, Notification, PageView, CourseEvent):
        for row in session.exec(select(model).where(model.course_id == course_id)).all():
            session.delete(row)
    for spec in session.exec(
        select(ImageSpec).where(ImageSpec.scope == str(course_id))
    ).all():
        session.delete(spec)
    session.flush()

    # 8c. Supplementary materials (rows; files after the commit)
    course_files_service.hard_delete_course(session, course_id)
    session.flush()

    # 9. Finally the course itself
    session.delete(course)
    session.commit()

    # 10. Remove the course's files from disk (best effort)
    trash_service.run_cleanups(cleanups)
    shutil.rmtree(MEDIA_DIR / f"course_{course_id}", ignore_errors=True)
    shutil.rmtree(import_service.course_staging_root(course_id), ignore_errors=True)
    course_files_service.remove_course_dir(course_id)
    for d in snapshot_dirs:
        shutil.rmtree(d, ignore_errors=True)

    return course_name
