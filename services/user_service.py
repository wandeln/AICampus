"""
User deletion (soft delete + anonymization, GDPR-compliant):

- `soft_delete_user`: the user row remains as an anonymized FK anchor
  (the user's courses/content survive at the institute — that was the biggest
  risk of the old full cascade), personal data is HARD-deleted
  (Art. 17): forum posts, submissions (solutions!), hints, runs,
  feedback, tracking, tokens.
- `restore_user`: only sets `deleted_at=NULL` (stays anonymized;
  username/name/email are re-entered by the admin via the edit dialog).

A real full cascade (incl. own courses) deliberately no longer exists in the app
code — only via CLI/support if needed.

Order matters: NOT NULL FKs without relationship cascade (e.g.
workspace_runs.submission_id) require children to be deleted
before parents. Files (avatar, snapshots, import staging) are removed
best-effort after the commit.
"""

import logging
import shutil
from datetime import datetime

from sqlmodel import Session, delete, select

from config import SUBMISSION_DIR
from database.models import (
    AiChat,
    AiMessage,
    AvatarHistoryEntry,
    ContentVersion,
    CourseImport,
    Feedback,
    ForumChannelReadState,
    ForumMessage,
    HandwritingConversion,
    HintExchange,
    ImageSpec,
    LLMDebugEntry,
    McpClientContext,
    McpEvent,
    McpOAuthCode,
    McpOAuthGrantCourse,
    McpOAuthToken,
    McpToken,
    CalendarFeedToken,
    McpTokenCourse,
    Notification,
    PageView,
    ScriptNote,
    ScriptQASeen,
    ScriptQuestion,
    ScriptQuestionResponse,
    Submission,
    TaskDraft,
    AppletState,
    User,
    UserCourse,
    CourseDeparture,
    UserIdentity,
    WorkspaceRun,
)
from services import ai_workspace, import_service, media_service

logger = logging.getLogger(__name__)


def soft_delete_user(session: Session, user: User) -> str:
    """Soft-delete a user: anonymize + hard-delete personal data.

    - The user row remains as an FK anchor (courses they created and the
      course content they created survive — institute data)
    - Personal data is HARD-deleted (Art. 17): script questions,
      forum posts, read states, hint dialogs, workspace runs, own
      submissions (solutions!), given feedback, course memberships,
      imports, MCP tokens/events, OAuth, notifications, tracking,
      created content versions
    - Login becomes impossible (password + LDAP DN → NULL); for LDAP users
      a new login provisions a fresh account (the old
      username is free through anonymization) — deliberately so

    Returns: the old username of the deleted user (for messages).
    """
    user_id = user.id
    username = user.username

    # 1. Script questions: own replies + own questions (incl. their replies)
    for resp in session.exec(
        select(ScriptQuestionResponse).where(ScriptQuestionResponse.user_id == user_id)
    ).all():
        session.delete(resp)
    for question in session.exec(
        select(ScriptQuestion).where(ScriptQuestion.student_id == user_id)
    ).all():
        for resp in session.exec(
            select(ScriptQuestionResponse).where(ScriptQuestionResponse.question_id == question.id)
        ).all():
            session.delete(resp)
        session.delete(question)
    for note in session.exec(select(ScriptNote).where(ScriptNote.user_id == user_id)).all():
        session.delete(note)
    for seen in session.exec(select(ScriptQASeen).where(ScriptQASeen.user_id == user_id)).all():
        session.delete(seen)
    session.flush()

    # 2. Tasks/materials/chapters/media/ created in other courses
    #    references remain (institute content; `created_by` points to the
    #    anonymized anchor) — this protects other students' submissions.

    # 3. Own invite links remain (institute access links).

    # 4. Forum: own messages + own read states (personal data).
    #    Created channels remain (course content) — only their own posts go.
    for message in session.exec(
        select(ForumMessage).where(ForumMessage.user_id == user_id)
    ).all():
        session.delete(message)
    session.flush()
    for read_state in session.exec(
        select(ForumChannelReadState).where(ForumChannelReadState.user_id == user_id)
    ).all():
        session.delete(read_state)
    session.flush()

    # 5. Own hint dialogs + workspace runs
    #    (runs before own submissions: workspace_runs.submission_id FK)
    for hint in session.exec(
        select(HintExchange).where(HintExchange.student_id == user_id)
    ).all():
        session.delete(hint)
    for run in session.exec(
        select(WorkspaceRun).where(WorkspaceRun.student_id == user_id)
    ).all():
        session.delete(run)
    # Handwriting log (FK to own submissions), drafts, login identities
    session.exec(delete(HandwritingConversion).where(HandwritingConversion.user_id == user_id))
    session.exec(delete(TaskDraft).where(TaskDraft.user_id == user_id))
    session.exec(delete(AppletState).where(AppletState.user_id == user_id))
    session.exec(delete(UserIdentity).where(UserIdentity.user_id == user_id))
    session.flush()

    # 6. Own submissions (incl. feedback + snapshot folder on disk)
    snapshot_dirs = []
    for sub in session.exec(select(Submission).where(Submission.student_id == user_id)).all():
        for fb in session.exec(
            select(Feedback).where(Feedback.submission_id == sub.id)
        ).all():
            session.delete(fb)
        if sub.workspace_snapshot or sub.upload_file:
            snapshot_dirs.append(SUBMISSION_DIR / str(sub.id))
        session.delete(sub)
    session.flush()

    # 7. Feedback given by the user (on others' submissions)
    for fb in session.exec(select(Feedback).where(Feedback.giver_id == user_id)).all():
        session.delete(fb)

    # 8. Course imports (DB rows; staging folder after the commit)
    staging_dirs = []
    for imp in session.exec(
        select(CourseImport).where(CourseImport.created_by == user_id)
    ).all():
        if imp.course_id is not None:  # NOT NULL per schema — defensive
            staging_dirs.append(import_service.staging_dir(imp.course_id, imp.job_id))
        session.delete(imp)

    # 8b. ICS subscription token
    for row in session.exec(select(CalendarFeedToken).where(CalendarFeedToken.user_id == user_id)).all():
        session.delete(row)

    # 9. MCP tokens (allowlist rows before the tokens)
    mcp_token_ids = [
        t.id for t in session.exec(select(McpToken).where(McpToken.user_id == user_id)).all()
    ]
    for tc in session.exec(
        select(McpTokenCourse).where(McpTokenCourse.token_id.in_(mcp_token_ids))
    ).all():
        session.delete(tc)
    session.flush()
    for token in session.exec(select(McpToken).where(McpToken.user_id == user_id)).all():
        session.delete(token)
    session.flush()

    # 10. User references that are not deleted: → NULL
    for spec in session.exec(select(ImageSpec).where(ImageSpec.created_by == user_id)).all():
        spec.created_by = None
    for entry in session.exec(
        select(LLMDebugEntry).where(LLMDebugEntry.user_id == user_id)
    ).all():
        entry.user_id = None

    # 10b. AI chats (files + sessions of the AI workspace: after the commit)
    chat_ids = select(AiChat.id).where(AiChat.user_id == user_id)
    session.exec(delete(AiMessage).where(AiMessage.chat_id.in_(chat_ids)))
    session.exec(delete(AiChat).where(AiChat.user_id == user_id))

    # 11. Course memberships (access is revoked)
    for uc in session.exec(select(UserCourse).where(UserCourse.user_id == user_id)).all():
        session.delete(uc)
    for dep in session.exec(select(CourseDeparture).where(CourseDeparture.user_id == user_id)).all():
        session.delete(dep)

    # 12. Notifications + tracking + MCP OAuth + content versions
    for note in session.exec(
        select(Notification).where(
            (Notification.user_id == user_id) | (Notification.actor_id == user_id)
        )
    ).all():
        session.delete(note)
    for pv in session.exec(select(PageView).where(PageView.user_id == user_id)).all():
        session.delete(pv)
    for ev in session.exec(select(McpEvent).where(McpEvent.user_id == user_id)).all():
        session.delete(ev)
    for gc in session.exec(
        select(McpOAuthGrantCourse).where(McpOAuthGrantCourse.user_id == user_id)
    ).all():
        session.delete(gc)
    for code in session.exec(select(McpOAuthCode).where(McpOAuthCode.user_id == user_id)).all():
        session.delete(code)
    for tok in session.exec(select(McpOAuthToken).where(McpOAuthToken.user_id == user_id)).all():
        session.delete(tok)
    for ctx in session.exec(
        select(McpClientContext).where(McpClientContext.user_id == user_id)
    ).all():
        session.delete(ctx)
    for ver in session.exec(
        select(ContentVersion).where(ContentVersion.created_by == user_id)
    ).all():
        session.delete(ver)
    session.flush()

    # 12b. Avatar history (personal image data; files after the commit)
    history_files = [
        e.file_path
        for e in session.exec(
            select(AvatarHistoryEntry).where(AvatarHistoryEntry.user_id == user_id)
        ).all()
    ]
    session.exec(delete(AvatarHistoryEntry).where(AvatarHistoryEntry.user_id == user_id))
    session.flush()

    # 13. Anonymize the user (row remains as FK anchor, login impossible)
    avatar_rel = user.avatar
    user.deleted_at = datetime.now()
    user.username = f"geloescht_{user_id}"
    user.name = "Gelöschter Account"
    user.email = ""  # column is NOT NULL in existing DBs (model: Optional)
    user.password_hash = None
    user.ldap_dn = None
    user.avatar = None
    session.add(user)
    session.commit()

    # 14. Files (best effort, after the commit)
    ai_workspace.delete_in_background(user_id)
    if avatar_rel:
        media_service.delete_avatar_file(avatar_rel)
    for rel in history_files:
        media_service.delete_avatar_file(rel)
    for d in snapshot_dirs:
        shutil.rmtree(d, ignore_errors=True)
    for d in staging_dirs:
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)

    return username


def restore_user(session: Session, user: User) -> None:
    """Restore a soft-deleted user (stays anonymized; username/
    name/email are re-entered by the admin afterwards via the edit dialog)."""
    user.deleted_at = None
    session.add(user)
    session.commit()
