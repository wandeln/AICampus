"""
Database models (SQLModel).

All tables of AICampus. Each table has:
- A table model (for the DB)
- A CreateSchema (for POST/PUT)
- A ReadSchema (for responses)

This keeps the API clean and typed.
"""

from datetime import date, datetime
from typing import Optional, List
from enum import Enum
from sqlalchemy import Column, Integer, JSON, UniqueConstraint
from sqlmodel import SQLModel, Field, Relationship


# ═══════════════════════════════════════════════════════════════════
# ENUMS
# ═══════════════════════════════════════════════════════════════════

class GlobalUserRole(str, Enum):
    ADMIN = "ADMIN"
    STAFF = "STAFF"   # like USER + may create/duplicate courses (teachers)
    USER = "USER"


# ─── Import stage status (course material import) ──────────────────
# pending      not started yet
# running      job is running
# paused       paused by the user
# done         completed successfully
# skipped      deliberately skipped (user)
# error        error (details per unit in chapter_plan/file_map/report)
# cancelled    cancelled by the user
# interrupted  app restart during the job (runner restarts statelessly)
IMPORT_STAGE_STATUSES = (
    "pending", "running", "paused", "done", "skipped", "error", "cancelled", "interrupted",
)
IMPORT_STAGE_ACTIVE = ("running", "paused")
IMPORT_STAGE_ACTIVE_OR_INTERRUPTED = ("running", "paused", "interrupted")


class CourseRole(str, Enum):
    PROF = "PROF"
    TUTOR = "TUTOR"
    STUDENT = "STUDENT"


class TaskType(str, Enum):
    TEXT = "text"
    WORKSPACE = "workspace"
    MC = "mc"  # Multiple choice (several questions, immediate feedback)
    UPLOAD = "upload"  # File/zip submission (template + sample solution file)
    EXTERN = "extern"  # External grading (no submission, no LLM grading)
    APPLET = "applet"  # Interactive applet grades itself (score + feedback + state)



class SubmissionStatus(str, Enum):
    PENDING = "pending"
    GRADED = "graded"
    OVERRIDDEN = "overridden"


class FeedbackSource(str, Enum):
    LLM = "llm"
    HUMAN = "human"


# ═══════════════════════════════════════════════════════════════════
# USER
# ═══════════════════════════════════════════════════════════════════

class UserBase(SQLModel):
    username: str = Field(unique=True, index=True, max_length=100)
    email: Optional[str] = Field(default=None, max_length=200)  # NULL for anonymized (soft-deleted) accounts
    name: str = Field(max_length=200)
    role: GlobalUserRole = GlobalUserRole.USER    # Global: ADMIN, STAFF or USER
    password_hash: Optional[str] = Field(default=None)   # NULL for LDAP users
    ldap_dn: Optional[str] = Field(default=None)         # Distinguished Name
    avatar: Optional[str] = Field(default=None, max_length=255)  # relative path: avatars/<uuid>.<ext>
    profile: Optional[str] = Field(default=None)  # profile bio (Markdown), public at /u/<username>
    ui_language: Optional[str] = Field(default=None, max_length=10)  # UI language (services/i18n.py); NULL = not detected yet


class User(UserBase, table=True):
    __tablename__ = "users"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)
    
    # relationships (with back_populates, to avoid SQLAlchemy warnings)
    user_courses: List["UserCourse"] = Relationship(back_populates="user")
    created_tasks: List["Task"] = Relationship(back_populates="creator")
    submissions: List["Submission"] = Relationship(back_populates="student")
    feedback_given: List["Feedback"] = Relationship(back_populates="giver")


class UserIdentity(SQLModel, table=True):
    """External login identity (e.g. OIDC/Shibboleth) → AICampus user.

    Mapping ONLY via (provider, subject), never via the username — university ID and
    LDAP/AICampus names can collide without being the same person.
    Multiple identities per user possible (later: account linking, SAML).
    """

    __tablename__ = "user_identities"
    __table_args__ = (UniqueConstraint("provider", "subject", name="uq_identity_provider_subject"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    provider: str = Field(max_length=255)     # issuer URL of the IdP (OIDC "iss")
    subject: str = Field(max_length=255)      # stable "sub" claim of the IdP
    created_at: datetime = Field(default_factory=datetime.now)


class AvatarHistoryEntry(SQLModel, table=True):
    """Version of a profile picture (history) — allows undoing changes.

    File lives like the current profile picture under avatars/<uuid>.<ext>.
    """

    __tablename__ = "avatar_history"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    file_path: str = Field(max_length=255)  # relative path: avatars/<uuid>.<ext>
    created_at: datetime = Field(default_factory=datetime.now)


class UserCreate(UserBase):
    plain_password: str = Field(min_length=6, max_length=128)


class UserRead(UserBase):
    id: int
    username: str


class UserInDB(UserBase):
    id: int
    password_hash: Optional[str]


# ═══════════════════════════════════════════════════════════════════
# COURSE
# ═══════════════════════════════════════════════════════════════════

class CourseBase(SQLModel):
    name: str = Field(max_length=200)
    description: str = Field(default="", max_length=2000)
    short_info: str = Field(default="", max_length=50)  # optional, e.g. "WS 2025/26" or module number
    toc_visible: bool = Field(default=True)  # table of contents visible to students
    language: str = Field(default="en", max_length=10)  # course language (content labels, LLM output), see services/i18n.py


class Course(CourseBase, table=True):
    __tablename__ = "courses"
    
    # AUTOINCREMENT: prevents reuse of deleted course IDs.
    # Otherwise a new course with a reused ID inherits all orphaned
    # leftover data of the deleted course (see _migrate_courses_autoincrement).
    id: Optional[int] = Field(
        default=None,
        sa_column=Column(Integer, primary_key=True, autoincrement=True),
    )
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)
    teaser_media_id: Optional[int] = Field(default=None)  # teaser medium from the course media (dashboard/join)
    # lifecycle (see services/enrollment_service.py, docs/LLM-plans/course-lifecycle.md)
    enroll_open: bool = Field(default=False)                # self-enrollment allowed ("release course")
    enroll_until: Optional[datetime] = Field(default=None)  # optional enrollment deadline
    max_participants: Optional[int] = Field(default=None)   # max. STUDENT members (null = unlimited)
    archived_at: Optional[datetime] = Field(default=None)   # archived from here on (may lie in the future)

    # relationships
    course_members: List["UserCourse"] = Relationship(back_populates="course")
    tasks: List["Task"] = Relationship(back_populates="course")
    materials: List["CourseMaterial"] = Relationship(back_populates="course")
    script_sections: List["ScriptSection"] = Relationship(back_populates="course")
    media: List["CourseMedia"] = Relationship(back_populates="course")
    references: List["CourseReference"] = Relationship(back_populates="course")
    settings: Optional["CourseSettings"] = Relationship(back_populates="course")
    channels: List["ForumChannel"] = Relationship(back_populates="course")


class CourseCreate(CourseBase):
    pass


class CourseRead(CourseBase):
    id: int
    created_by: int
    created_at: datetime


# ═══════════════════════════════════════════════════════════════════
# USER-COURSE (M:N with role in the course)
# ═══════════════════════════════════════════════════════════════════

class UserCourseBase(SQLModel):
    user_id: int = Field(foreign_key="users.id")
    course_id: int = Field(foreign_key="courses.id")
    role_in_course: CourseRole


class UserCourse(UserCourseBase, table=True):
    __tablename__ = "user_courses"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    # free note by PROF/tutors per member (e.g. "exercise group 2").
    # Editable in the member overview, usable as an
    # annotation filter in the points overview.
    annotation: Optional[str] = Field(default=None)

    user: User = Relationship(back_populates="user_courses")
    course: Course = Relationship(back_populates="course_members")


class CourseDeparture(SQLModel, table=True):
    """A student leaving a course (membership was deleted).

    Learning/exercise data is tied to user_id and is kept on leaving.
    This row allows re-joining at any time (even without approval)
    and restores the exercise group (annotation).
    """

    __tablename__ = "course_departures"
    __table_args__ = (UniqueConstraint("user_id", "course_id", name="uq_departure_user_course"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    left_at: datetime = Field(default_factory=datetime.now)
    annotation: Optional[str] = Field(default=None)


class UserCourseCreate(SQLModel):
    user_ids: List[int] = Field(default=[])   # IDs of the users to add
    role_in_course: CourseRole


class UserCourseRead(SQLModel):
    id: int
    user_id: int
    course_id: int
    role_in_course: CourseRole
    annotation: Optional[str] = None
    user: Optional[UserRead] = None


# ═══════════════════════════════════════════════════════════════════
# TASK
# ═══════════════════════════════════════════════════════════════════

class TaskBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id")
    title: str = Field(max_length=300)     # e.g. "Sheet3-01: Recursion"
    task_type: TaskType
    description: str                        # task statement
    model_solution: Optional[str] = Field(default=None)  # sample solution (optional, hidden for students)
    max_points: int = Field(ge=0)
    max_attempts: Optional[int] = Field(default=None)  # NULL = unlimited
    deadline: Optional[str] = Field(default=None)      # ISO format: "2025-02-15T23:59"
    text_template: Optional[str] = Field(default=None) # For text tasks: answer scaffold (cloze, table, …) as Markdown
    is_visible: bool = Field(default=False)            # visible to students (default: hidden)
    display_order: int = Field(default=0)              # display order in the course
    hints_enabled: bool = Field(default=True)          # Socratic hints for students
    auto_grading_enabled: bool = Field(default=True)   # automatic LLM grading on submission (default: ON; MC is always graded deterministically)
    solution_release: str = Field(default="never", max_length=10)  # sample solution for students: never | closed (when no longer editable) | always
    # workspace tasks (task_type=workspace):
    # script-based model: run/tests/init run via task files
    # (run.sh, test.sh, .test_private.sh, .init.sh, .init_hidden.sh, .test_solution.sh);
    # the environment is configured here via simple fields.
    workspace_timeout: int = Field(default=900)                 # run timeout (s, 1–7200)
    workspace_cpu: float = Field(default=2.0)                   # CPU limit of the student container
    workspace_memory: str = Field(default="4g", max_length=10)  # memory limit ("512m", "4g", …)
    workspace_disk_quota: float = Field(default=1.0)            # disk quota of the student volume in GB (0 = no limit)
    workspace_internet: bool = Field(default=False)             # internet for student runs (build always has it)
    workspace_main_file: Optional[str] = Field(default=None, max_length=200)  # editor main file (relative)
    workspace_assets_status: Optional[str] = Field(default=None)  # JSON per agent: assets + task_image status
    # compute engines + image specs:
    workspace_engines: Optional[str] = Field(default=None)      # JSON list of engine names (ordered) — pool for routing/prebuild
    workspace_image: Optional[str] = Field(default=None, max_length=50)  # image spec name (course scope > global)
    workspace_preview_root_ports: Optional[str] = Field(default=None)  # DISCARDED (subdomain preview) — column stays, unused
    # multiple-choice tasks (task_type=mc):
    # JSON: {"penalty_enabled": bool, "questions": [{"question": str, "points": int,
    #   "multi_select": bool, "options": [{"text": str, "correct": bool, "feedback": str}]}]}
    # max_points = sum of the question points (kept in sync server-side).
    mc_data: Optional[str] = Field(default=None)
    # upload tasks (task_type=upload): original file names; disk path is
    # deterministic data/upload_tasks/{task_id}/<name> (file as uploaded).
    upload_template: Optional[str] = Field(default=None, max_length=500)      # template file (download for students)
    upload_solution_file: Optional[str] = Field(default=None, max_length=500)  # sample solution file (hidden, LLM grading)
    # applet tasks (task_type=applet): applet medium incl. optional
    # parameters as hash, e.g. "/media/3/<uuid>.html#level=2"
    applet_src: Optional[str] = Field(default=None, max_length=500)


class Task(TaskBase, table=True):
    __tablename__ = "tasks"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)
    
    # relationships
    course: Course = Relationship(back_populates="tasks")
    creator: User = Relationship(back_populates="created_tasks")
    submissions: List["Submission"] = Relationship(back_populates="task")
    hint_exchanges: List["HintExchange"] = Relationship(back_populates="task")
    workspace_files: List["TaskWorkspaceFile"] = Relationship(back_populates="task")


class TaskDraft(SQLModel, table=True):
    """Draft (autosave) of a text task per student: unsaved
    intermediate state in the editor, independent of submissions (not an attempt —
    doesn't count toward max_attempts, appears nowhere in history/tutor view).
    Analogous to the workspace autosave (there: per-student volume on
    the compute engine, here: one row per (task, user)).
    New table is created at app start via create_all."""
    __tablename__ = "task_drafts"

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: int = Field(foreign_key="tasks.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    solution: str = Field(default="")
    updated_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("task_id", "user_id", name="uq_draft_task_user"),)


class Challenge(SQLModel, table=True):
    """Named, saved task filter per course (e.g. "Coding Hero"
    = search "exercise task" + type workspace). In "Your
    score" students see own points/avg/percentile per challenge over the
    matching tasks (semantics: task_filter.py — multi_keyword_matches +
    parse_type_filter). New table is created at app start via create_all.
    """
    __tablename__ = "challenges"

    id: Optional[int] = Field(default=None, primary_key=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    name: str = Field(max_length=100)
    filter_text: str = Field(default="")
    type_filter: str = Field(default="", max_length=100)
    display_order: int = Field(default=0)  # order (drag & drop; tie → name)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("course_id", "name", name="uq_challenge_course_name"),)


class ChallengeRead(SQLModel):
    id: int
    name: str
    filter_text: str
    type_filter: str
    display_order: int
    created_at: datetime
    updated_at: datetime


class TaskCreate(SQLModel):
    course_id: int
    title: str
    task_type: TaskType
    description: str
    model_solution: Optional[str] = Field(default=None)
    max_points: int = Field(ge=0)
    max_attempts: Optional[int] = Field(default=None)
    deadline: Optional[str] = Field(default=None)
    text_template: Optional[str] = Field(default=None)
    is_visible: bool = Field(default=False)
    display_order: int = Field(default=0)
    hints_enabled: bool = Field(default=True)
    auto_grading_enabled: bool = Field(default=True)
    solution_release: str = Field(default="never", max_length=10)
    # workspace tasks (see TaskBase)
    workspace_timeout: int = Field(default=900)
    workspace_cpu: float = Field(default=2.0)
    workspace_memory: str = Field(default="4g", max_length=10)
    workspace_disk_quota: float = Field(default=1.0)
    workspace_internet: bool = Field(default=False)
    workspace_main_file: Optional[str] = Field(default=None, max_length=200)
    workspace_assets_status: Optional[str] = Field(default=None)
    workspace_engines: Optional[str] = Field(default=None)
    workspace_image: Optional[str] = Field(default=None, max_length=50)
    mc_data: Optional[str] = Field(default=None)
    # upload tasks (see TaskBase)
    upload_template: Optional[str] = Field(default=None, max_length=500)
    upload_solution_file: Optional[str] = Field(default=None, max_length=500)
    applet_src: Optional[str] = Field(default=None, max_length=500)


class TaskRead(TaskBase):
    id: int
    created_by: int
    created_at: datetime
    updated_at: datetime


class TaskUpdate(SQLModel):
    """Partial update — all fields optional"""
    title: Optional[str] = None
    task_type: Optional[TaskType] = None
    description: Optional[str] = None
    model_solution: Optional[str] = None
    max_points: Optional[int] = None
    max_attempts: Optional[int] = None
    deadline: Optional[str] = None
    text_template: Optional[str] = None
    is_visible: Optional[bool] = None
    display_order: Optional[int] = None
    hints_enabled: Optional[bool] = None
    # workspace tasks (see TaskBase)
    workspace_timeout: Optional[int] = None
    workspace_cpu: Optional[float] = None
    workspace_memory: Optional[str] = None
    workspace_disk_quota: Optional[float] = None
    workspace_internet: Optional[bool] = None
    workspace_main_file: Optional[str] = None
    # upload tasks (see TaskBase)
    upload_template: Optional[str] = None
    upload_solution_file: Optional[str] = None
    applet_src: Optional[str] = None
    workspace_assets_status: Optional[str] = None
    workspace_engines: Optional[str] = None
    workspace_image: Optional[str] = None
    mc_data: Optional[str] = None


# ═══════════════════════════════════════════════════════════════════
# IMAGE SPEC ("recipe" for workspace images)
# ═══════════════════════════════════════════════════════════════════

class ImageSpec(SQLModel, table=True):
    """Image spec: plain Dockerfile (name as its own column) for building
    a workspace image on the compute engines. (scope, name) is
    unique; dockerfile is the single source of truth.
    GPU rules belong to the compute engine (compute_agents JSON, key gpus)."""
    __tablename__ = "image_specs"

    id: Optional[int] = Field(default=None, primary_key=True)
    scope: str = Field(max_length=50, index=True)     # "global" | str(course_id)
    name: str = Field(max_length=50, index=True)      # slug (e.g. "python-ml")
    dockerfile: str = Field(default="")
    created_by: Optional[int] = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("scope", "name", name="uq_image_spec_scope_name"),)


class ImageSpecRead(SQLModel):
    id: int
    scope: str
    name: str
    dockerfile: str
    created_at: datetime
    updated_at: datetime


# ═══════════════════════════════════════════════════════════════════
# TASK WORKSPACE FILE (files of a workspace task)
# ═══════════════════════════════════════════════════════════════════

class TaskWorkspaceFile(SQLModel, table=True):
    """Metadata of a workspace file. The content lives on disk:
    data/workspaces/{task_id}/<path>

    # access classes (see docs/user-guide.md §3.3):
    `access` is the EXPLICIT class of the file (NULL = inherit from the
    folder ancestors). Effective class = most restrictive of (own,
    all folder ancestors): hidden > readonly > edit.
    """
    __tablename__ = "task_workspace_files"

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: int = Field(foreign_key="tasks.id", index=True)
    path: str = Field(max_length=500)        # relative path (e.g. main.py, data/mnist.csv)
    size: int = Field(default=0)
    checksum: Optional[str] = Field(default=None, max_length=64)  # SHA256 of the content
    access: Optional[str] = Field(default=None, max_length=16)    # NULL=inherit; "readonly"|"hidden"
    is_binary: bool = Field(default=False)   # dataset/binary vs. text file
    sort_order: Optional[int] = Field(default=None)  # manual order per folder
    updated_at: datetime = Field(default_factory=datetime.now)

    task: Optional[Task] = Relationship(back_populates="workspace_files")


class TaskWorkspaceFolder(SQLModel, table=True):
    """Explicit workspace folder (access class applies via inheritance to
    all files/subfolders below it).

    One row = the folder is explicit (persisted, even if it stays
    empty). ``access=None`` (NULL) = explicitly "edit"; "readonly"/
    "hidden" set a more restrictive class. Without a row the
    folder only inherits from its ancestors.
    """
    __tablename__ = "task_workspace_folders"

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: int = Field(foreign_key="tasks.id", index=True)
    path: str = Field(max_length=500)                 # relative folder path (without trailing slash)
    access: Optional[str] = Field(default=None, max_length=16)  # NULL=edit | "readonly" | "hidden"
    updated_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("task_id", "path", name="uq_ws_folder_task_path"),)


class TaskWorkspaceOrder(SQLModel, table=True):
    """Display order per folder for folders and [init] artifacts.

    Files keep ``task_workspace_files.sort_order``; folders (regardless of whether
    with an access class) and [init] artifacts (virtual, no file row)
    live here. Purely cosmetic — affects neither disk/sync nor
    grading.
    """
    __tablename__ = "task_workspace_orders"

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: int = Field(foreign_key="tasks.id", index=True)
    path: str = Field(max_length=500)        # relative path (folder or [init] file)
    sort_order: int = Field(default=0)

    __table_args__ = (UniqueConstraint("task_id", "path", name="uq_ws_order_task_path"),)


class TaskWorkspaceFileRead(SQLModel):
    id: int
    task_id: int
    path: str
    size: int
    checksum: Optional[str] = None
    access: Optional[str] = None
    is_binary: bool
    updated_at: datetime


# ═══════════════════════════════════════════════════════════════════
# COURSE MATERIAL (lecture script & slides)
# ═══════════════════════════════════════════════════════════════════

class MaterialType(str, Enum):
    SCRIPT = "script"
    SLIDES = "slides"


class CourseMaterialBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    title: str = Field(max_length=300)
    material_type: MaterialType
    content: str = Field(default="")              # Markdown (slides: slides separated by `---`)
    is_visible: bool = Field(default=True)        # visible to students
    display_order: int = Field(default=0)         # order (important for multiple slide decks)
    summary: str = Field(default="")              # internal LLM summary (NOT for students; consistency between decks)


class CourseMaterial(CourseMaterialBase, table=True):
    __tablename__ = "course_materials"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)

    # relationships
    course: Course = Relationship(back_populates="materials")


class CourseMaterialCreate(SQLModel):
    title: str
    material_type: MaterialType
    content: str = ""
    is_visible: bool = True


class CourseMaterialRead(CourseMaterialBase):
    id: int
    created_by: int
    created_at: datetime
    updated_at: datetime


class CourseSlidesTheme(SQLModel, table=True):
    """Design (theme) for the slide decks of a course (one row per course)."""
    __tablename__ = "course_slides_theme"

    course_id: int = Field(foreign_key="courses.id", primary_key=True)
    theme: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    updated_at: datetime = Field(default_factory=datetime.now)


# ═══════════════════════════════════════════════════════════════════
# SCRIPT SECTIONS (lecture script as multiple Markdown chapters)
# ═══════════════════════════════════════════════════════════════════

class ScriptSectionBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    title: str = Field(max_length=300)         # e.g. "Recursion" (number is displayed automatically)
    content: str = Field(default="")           # Markdown (with LaTeX/Mermaid); chapter label = {#sec:label} as its own line at the start
    is_visible: bool = Field(default=False)    # unlocked for students
    display_order: int = Field(default=0)      # order in the script
    summary: str = Field(default="")           # internal LLM summary (NOT for students; consistency between chapters)


class ScriptSection(ScriptSectionBase, table=True):
    __tablename__ = "course_script_sections"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)

    # relationships
    course: Course = Relationship(back_populates="script_sections")


# ═══════════════════════════════════════════════════════════════════
# CONTENT VERSIONS (version history for editable elements)
# ═══════════════════════════════════════════════════════════════════
# Generic over (entity_type, entity_id), so the same history logic can be
# reused for script chapters, slide decks and (later) applets/tasks.
# `snapshot` is a JSON dict with the editable fields
# (currently: {title, content, summary}); per entity type the
# adapter (services/version_service.py) decides which fields are
# applied to the element.
class ContentVersion(SQLModel, table=True):
    __tablename__ = "content_versions"

    id: Optional[int] = Field(default=None, primary_key=True)
    entity_type: str = Field(max_length=50, index=True)   # e.g. "script_section", "slide_deck"
    entity_id: int = Field(index=True)
    # version name; empty = default (timestamp of last edit, updated_at)
    name: str = Field(default="", max_length=200)
    # snapshot of the editable fields at the time of the last autosave
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    # optional snapshot of the workspace file tree (only task versions with
    # task type workspace): relative path
    # version_snapshots/{version_id}/workspace.tar.gz (+ meta.json next to it)
    file_snapshot: Optional[str] = Field(default=None, max_length=300)
    created_by: int = Field(foreign_key="users.id")
    # created = start of the editing session; updated_at = last autosave
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


# ═══════════════════════════════════════════════════════════════════
# COURSE MEDIA (images/applets per course)
# ═══════════════════════════════════════════════════════════════════

class CourseMediaBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    title: str = Field(max_length=300)
    file_path: str = Field(max_length=500, unique=True)  # relative to MEDIA_DIR: course_1/<uuid>.png
    media_type: str = Field(default="image", max_length=50)  # image (later: applet, figure)
    mime_type: str = Field(default="image/png", max_length=100)
    file_size: int = Field(default=0)
    content_hash: Optional[str] = Field(default=None, max_length=64, index=True)  # SHA256 of the source file (media import dedup)
    llm_description: Optional[str] = Field(default=None, max_length=2000)  # what does the medium show? (for LLM pipeline)


class CourseMedia(CourseMediaBase, table=True):
    __tablename__ = "course_media"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)

    # relationships
    course: Course = Relationship(back_populates="media")
    usages: List["MediaUsage"] = Relationship(back_populates="media")


class AppletState(SQLModel, table=True):
    """Saved state of an applet per user (AICampus.saveState/loadState).
    ctx separates embeddings: "task:<id>" in the task context, otherwise the
    parameter hash of the applet ("" = without parameters). New table → create_all."""
    __tablename__ = "applet_states"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    media_id: int = Field(foreign_key="course_media.id", index=True)
    ctx: str = Field(default="", max_length=300)
    state: str = Field(default="null")  # JSON
    updated_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("user_id", "media_id", "ctx", name="uq_applet_state"),)


class CourseMediaRead(CourseMediaBase):
    id: int
    created_by: int
    created_at: datetime


# ═══════════════════════════════════════════════════════════════════
# COURSE REFERENCE (source library, BibTeX-like, PROF/TUTOR/Admin)
# ═══════════════════════════════════════════════════════════════════

class CourseReferenceBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    key: str = Field(max_length=100)            # BibTeX key (unique per course; @cite:{key})
    entry_type: str = Field(default="misc", max_length=50)   # article/book/inproceedings/...
    authors: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    title: str = Field(default="", max_length=500)
    year: str = Field(default="", max_length=10)
    venue: str = Field(default="", max_length=300)   # journal / conference / publisher
    detail: str = Field(default="", max_length=200)   # volume(issue), pages, edition ...
    address: str = Field(default="", max_length=200)
    doi: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=500)      # link to the source (lookup)
    note: str = Field(default="", max_length=500)
    description: str = Field(default="")   # content/key points — when should the source be cited?
    display_order: int = Field(default=0)  # order = global citation number (stable per course)


class CourseReference(CourseReferenceBase, table=True):
    __tablename__ = "course_references"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)

    # relationships
    course: Course = Relationship(back_populates="references")


class CourseReferenceRead(CourseReferenceBase):
    id: int
    created_by: int
    created_at: datetime


# ═══════════════════════════════════════════════════════════════════
# MEDIA USAGE (where a medium is embedded — derived from Markdown)
# ═══════════════════════════════════════════════════════════════════

class MediaUsage(SQLModel, table=True):
    """Derived from the Markdown content (single source of truth = task/material).

    Rebuilt by services.media_service.sync_media_usages() on every
    change of tasks/materials/media.
    """
    __tablename__ = "media_usages"

    id: Optional[int] = Field(default=None, primary_key=True)
    media_id: int = Field(foreign_key="course_media.id", index=True)
    task_id: Optional[int] = Field(default=None, foreign_key="tasks.id", index=True)
    material_id: Optional[int] = Field(default=None, foreign_key="course_materials.id", index=True)
    location: str = Field(default="", max_length=500)  # e.g. "Task: Sheet3-01" / "Script: Chapter 2"

    # relationships
    media: CourseMedia = Relationship(back_populates="usages")


# ═══════════════════════════════════════════════════════════════════
# HINT EXCHANGE (Socratic Hint Dialog)
# ═══════════════════════════════════════════════════════════════════

class HintExchangeBase(SQLModel):
    task_id: int = Field(foreign_key="tasks.id")
    student_id: int = Field(foreign_key="users.id")
    question: str
    llm_response: str = Field(default="")
    current_solution: str = Field(default="")      # Current content in the editor at time of request


class HintExchange(HintExchangeBase, table=True):
    __tablename__ = "hint_exchanges"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.now)
    response_at: Optional[datetime] = None          # Timestamp when LLM responded

    # relationships
    task: Task = Relationship(back_populates="hint_exchanges")


class HintExchangeCreate(SQLModel):
    task_id: int
    question: str
    current_solution: str = Field(default="")


class HintExchangeRead(SQLModel):
    id: int
    task_id: int
    student_id: int
    question: str
    llm_response: str
    current_solution: str
    created_at: datetime
    response_at: Optional[datetime] = None


# ═══════════════════════════════════════════════════════════════════
# SUBMISSION
# ═══════════════════════════════════════════════════════════════════

class SubmissionBase(SQLModel):
    task_id: int = Field(foreign_key="tasks.id")
    student_id: int = Field(foreign_key="users.id")
    solution: str = Field(default="")          # for text tasks
    mc_answers: str = Field(default="")        # MC answers (mc:v1:<json> payload)
    attempt_number: int = Field(default=1)
    solve_time_seconds: float = Field(default=0.0)  # time in seconds until submission
    workspace_snapshot: Optional[str] = Field(default=None, max_length=500)  # path to workspace.tar.gz (workspace tasks)
    mc_result: Optional[str] = Field(default=None)  # MC: persisted grading result (JSON)
    upload_file: Optional[str] = Field(default=None, max_length=500)  # upload tasks: original file name (data/submissions/{id}/<name>)
    applet_result: Optional[str] = Field(default=None)  # applet tasks: JSON {score, feedback, state}


class Submission(SubmissionBase, table=True):
    __tablename__ = "submissions"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    submitted_at: datetime = Field(default_factory=datetime.now)
    status: SubmissionStatus = SubmissionStatus.PENDING
    
    # relationships
    task: Task = Relationship(back_populates="submissions")
    student: User = Relationship(back_populates="submissions")
    feedback_list: List["Feedback"] = Relationship(back_populates="submission")


class SubmissionCreate(SQLModel):
    task_id: int
    solution: str = Field(default="")
    mc_answers: str = Field(default="")
    solve_time_seconds: float = Field(default=0.0)
    workspace_snapshot: Optional[str] = Field(default=None, max_length=500)
    upload_file: Optional[str] = Field(default=None, max_length=500)


class SubmissionRead(SubmissionBase):
    id: int
    submitted_at: datetime
    status: SubmissionStatus
    solve_time_seconds: float = Field(default=0.0)
    feedback_list: List["FeedbackRead"] = []


# ═══════════════════════════════════════════════════════════════════
# WORKSPACE RUN (run history of workspace executions)
# ═══════════════════════════════════════════════════════════════════

class WorkspaceRunStatus(str, Enum):
    RUNNING = "running"
    DONE = "done"
    TIMEOUT = "timeout"
    KILLED = "killed"


class WorkspaceRun(SQLModel, table=True):
    """History of the run jobs of a workspace task (useful for tutor debugging).
    stdout/stderr are truncated to ~1 MB on write (log tail).
    submission_id: set on grading/tutor rerun (link to a submission);
    student runs in their own workspace have submission_id = None.
    """
    __tablename__ = "workspace_runs"

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: str = Field(max_length=64, index=True)  # run_id of the compute agent
    task_id: int = Field(foreign_key="tasks.id", index=True)
    student_id: int = Field(foreign_key="users.id", index=True)
    submission_id: Optional[int] = Field(default=None, foreign_key="submissions.id", index=True)
    command: str = Field(default="")
    started_at: datetime
    finished_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    status: WorkspaceRunStatus = WorkspaceRunStatus.RUNNING
    stdout: str = Field(default="")
    stderr: str = Field(default="")


class WorkspaceRunRead(SQLModel):
    id: int
    run_id: str
    task_id: int
    student_id: int
    command: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    exit_code: Optional[int] = None
    status: WorkspaceRunStatus
    stdout: str = ""
    stderr: str = ""


# ═══════════════════════════════════════════════════════════════════
# FEEDBACK (LLM + manual)
# ═══════════════════════════════════════════════════════════════════

class FeedbackBase(SQLModel):
    submission_id: int = Field(foreign_key="submissions.id")
    source: FeedbackSource
    points_earned: float = Field(ge=0)
    comment: str


class Feedback(FeedbackBase, table=True):
    __tablename__ = "feedback"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    giver_id: Optional[int] = Field(default=None, foreign_key="users.id")  # NULL for LLM
    created_at: datetime = Field(default_factory=datetime.now)
    
    # relationships
    submission: Submission = Relationship(back_populates="feedback_list")
    giver: Optional[User] = Relationship(back_populates="feedback_given")


class FeedbackCreate(SQLModel):
    source: FeedbackSource
    points_earned: float = Field(ge=0)
    comment: str
    giver_id: Optional[int] = None


class FeedbackRead(FeedbackBase):
    id: int
    giver_id: Optional[int]
    created_at: datetime
    giver: Optional[UserRead] = None


# ================================================================
# GLOBAL SETTINGS (LLM config, LDAP, prompts — instance-wide)
# ================================================================
#
# This table has exactly one row and forms the global base
# configuration.  course_settings can override individual fields per
# course.
#
# Priority (highest → lowest):
#   1. course_settings  (course override)
#   2. global_settings   (admin dashboard)
#   3. .env              (environment variables)
#   4. config.py default (hardcoded fallback)
#

class GlobalSettings(SQLModel, table=True):
    __tablename__ = "global_settings"

    id: int = Field(default=1, primary_key=True)   # Always id=1, exactly one row
    llm_api_url: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_model: Optional[str] = None
    grading_prompt: Optional[str] = None
    # Public endpoint for non-sensitive tasks (e.g. task/sample solution generation).
    # Empty = private endpoint (llm_api_url) is used.
    llm_api_url_public: Optional[str] = None
    llm_api_key_public: Optional[str] = None
    llm_model_public: Optional[str] = None
    # Image endpoint (create/edit images, e.g. Qwen-Image via vLLM-Omni).
    llm_image_api_url: Optional[str] = None
    llm_image_api_key: Optional[str] = None
    llm_image_model: Optional[str] = None
    use_ldap: bool = Field(default=False)
    ldap_server: Optional[str] = None
    ldap_base_dn: Optional[str] = None
    ldap_bind_dn: Optional[str] = None
    ldap_bind_pw: Optional[str] = None
    ldap_user_search: Optional[str] = None
    # OIDC (university Shibboleth via OpenID Connect) — login button on /login
    use_oidc: bool = Field(default=False)
    oidc_discovery_url: Optional[str] = None   # …/.well-known/openid-configuration
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[str] = None
    oidc_scopes: Optional[str] = None          # empty = "openid profile email"
    oidc_allowed_affiliations: Optional[str] = None  # comma-separated, empty = all
    oidc_button_label: Optional[str] = None    # empty = "Sign in with university ID"
    # compute/workspaces: connection to compute agents (per-student Docker containers)
    compute_enabled: bool = Field(default=False)
    # JSON list: [{"name": ..., "url": ..., "key": ..., "gpu": true/false}]
    compute_agents: Optional[str] = None
    compute_idle_timeout: int = Field(default=1200)   # seconds until container abort on inactivity
    workspace_gpu_enabled: bool = Field(default=False)
    compute_gpu_max_jobs: int = Field(default=8)       # parallel GPU jobs per agent (don't fully utilize the GPU)


class GlobalSettingsUpdate(SQLModel):
    llm_api_url: Optional[str] = None
    llm_api_key: Optional[str] = None
    llm_model: Optional[str] = None
    grading_prompt: Optional[str] = None
    llm_api_url_public: Optional[str] = None
    llm_api_key_public: Optional[str] = None
    llm_model_public: Optional[str] = None
    llm_image_api_url: Optional[str] = None
    llm_image_api_key: Optional[str] = None
    llm_image_model: Optional[str] = None
    use_ldap: Optional[bool] = None
    ldap_server: Optional[str] = None
    ldap_base_dn: Optional[str] = None
    ldap_bind_dn: Optional[str] = None
    ldap_bind_pw: Optional[str] = None
    ldap_user_search: Optional[str] = None
    use_oidc: Optional[bool] = None
    oidc_discovery_url: Optional[str] = None
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[str] = None
    oidc_scopes: Optional[str] = None
    oidc_allowed_affiliations: Optional[str] = None
    oidc_button_label: Optional[str] = None
    compute_enabled: Optional[bool] = None
    compute_agents: Optional[str] = None
    compute_idle_timeout: Optional[int] = None
    workspace_gpu_enabled: Optional[bool] = None
    compute_gpu_max_jobs: Optional[int] = None


class GlobalSettingsRead(SQLModel, from_attributes=True):
    id: int
    llm_api_url: Optional[str]
    llm_api_key: Optional[str]
    llm_model: Optional[str]
    grading_prompt: Optional[str]
    llm_api_url_public: Optional[str]
    llm_api_key_public: Optional[str]
    llm_model_public: Optional[str]
    llm_image_api_url: Optional[str]
    llm_image_api_key: Optional[str]
    llm_image_model: Optional[str]
    use_ldap: bool
    ldap_server: Optional[str]
    ldap_base_dn: Optional[str]
    ldap_bind_dn: Optional[str]
    ldap_user_search: Optional[str]
    compute_enabled: bool
    compute_agents: Optional[str]
    compute_idle_timeout: int
    workspace_gpu_enabled: bool
    compute_gpu_max_jobs: int


# ═══════════════════════════════════════════════════════════════════
# COURSE SETTINGS (per course: LLM config, LDAP, prompts)
# ═══════════════════════════════════════════════════════════════════

class CourseSettingsBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", unique=True)
    llm_api_url: Optional[str] = None          # override global LLM URL
    llm_model: Optional[str] = None            # override global LLM model
    grading_prompt: Optional[str] = None       # custom grading prompt
    use_ldap: bool = Field(default=False)
    ldap_server: Optional[str] = None
    ldap_base_dn: Optional[str] = None
    ldap_bind_dn: Optional[str] = None
    ldap_bind_pw: Optional[str] = None
    ldap_user_search: Optional[str] = None  # e.g. (uid={username}) or (sAMAccountName={username})
    # compute/workspace overrides (None = follow global settings, see settings_resolver)
    compute_enabled: Optional[bool] = None         # workspace tasks in the course (override)
    compute_gpu_enabled: Optional[bool] = None     # GPU passthrough in the course (override)
    compute_agents: Optional[str] = None           # JSON list [{name,url,key,gpu}] (override)


class CourseSettings(CourseSettingsBase, table=True):
    __tablename__ = "course_settings"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    course: Course = Relationship(back_populates="settings")


class CourseSettingsCreate(SQLModel):
    llm_api_url: Optional[str] = None
    llm_model: Optional[str] = None
    grading_prompt: Optional[str] = None
    use_ldap: bool = False
    ldap_server: Optional[str] = None
    ldap_base_dn: Optional[str] = None
    ldap_bind_dn: Optional[str] = None
    ldap_bind_pw: Optional[str] = None
    ldap_user_search: Optional[str] = None


class CourseSettingsRead(CourseSettingsBase):
    id: int


class CourseSettingsUpdate(SQLModel):
    llm_api_url: Optional[str] = None
    llm_model: Optional[str] = None
    grading_prompt: Optional[str] = None
    use_ldap: Optional[bool] = None
    ldap_server: Optional[str] = None
    ldap_base_dn: Optional[str] = None
    ldap_bind_dn: Optional[str] = None
    ldap_bind_pw: Optional[str] = None
    ldap_user_search: Optional[str] = None
    # compute overrides: null = back to global (handled in the endpoint via raw body)
    compute_enabled: Optional[bool] = None
    compute_gpu_enabled: Optional[bool] = None
    compute_agents: Optional[str] = None


# ═══════════════════════════════════════════════════════════════════
# COURSE INVITE (invite link)
# ═══════════════════════════════════════════════════════════════════

class CourseInviteBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id")
    token: str = Field(unique=True, index=True, max_length=100)
    expires_at: Optional[datetime] = None  # NULL = no expiry
    max_uses: Optional[int] = None  # NULL = unlimited
    used_count: int = Field(default=0)
    role: CourseRole = Field(default=CourseRole.STUDENT)  # role with which one joins


class CourseInvite(CourseInviteBase, table=True):
    __tablename__ = "course_invites"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)

    course: "Course" = Relationship()


class CourseInviteCreate(SQLModel):
    expires_days: int = 7
    max_uses: Optional[int] = None


class CourseInviteRead(SQLModel):
    id: int
    course_id: int
    token: str
    expires_at: Optional[datetime]
    max_uses: Optional[int]
    used_count: int
    created_by: int
    created_at: datetime

    class Config:
        from_attributes = True


# ═══════════════════════════════════════════════════════════════════
# FORUM (course forum: chat in channels, open to all course roles)
# ═══════════════════════════════════════════════════════════════════

class ForumChannelBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    name: str = Field(max_length=100)
    description: str = Field(default="", max_length=300)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)


class ForumChannel(ForumChannelBase, table=True):
    __tablename__ = "forum_channels"

    id: Optional[int] = Field(default=None, primary_key=True)

    course: Optional["Course"] = Relationship(back_populates="channels")
    messages: List["ForumMessage"] = Relationship(back_populates="channel")


class ForumChannelCreate(SQLModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=300)


class ForumChannelUpdate(SQLModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=300)


class ForumMessageBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    channel_id: Optional[int] = Field(default=None, foreign_key="forum_channels.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    content: str = Field(max_length=5000)
    created_at: datetime = Field(default_factory=datetime.now)


class ForumMessage(ForumMessageBase, table=True):
    __tablename__ = "forum_messages"

    id: Optional[int] = Field(default=None, primary_key=True)

    user: Optional["User"] = Relationship()
    course: Optional["Course"] = Relationship()
    channel: Optional["ForumChannel"] = Relationship(back_populates="messages")


class ForumMessageCreate(SQLModel):
    content: str = Field(min_length=1, max_length=5000)


class ForumMessageRead(SQLModel):
    id: int
    course_id: int
    channel_id: Optional[int] = None
    user_id: int
    content: str
    created_at: datetime
    username: str
    name: str
    role: str
    avatar: Optional[str] = None
    can_delete: bool = False


class ForumChannelReadState(SQLModel, table=True):
    """Last read message state per user and forum channel.

    Basis for the unread counters: all messages with
    id > last_read_message_id are unread (0 = channel never read).
    New table is created at app start via create_all.
    """

    __tablename__ = "forum_channel_read_state"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    channel_id: int = Field(foreign_key="forum_channels.id", index=True)
    last_read_message_id: int = Field(default=0)

    __table_args__ = (UniqueConstraint("user_id", "channel_id"),)


class ForumChannelMute(SQLModel, table=True):
    """Forum channels a user has muted (no bell notifications).

    The mute is purely personal: the user can still read the channel
    (the unread counter stays visible in the sidebar, gray instead of red),
    but no longer receives forum_message notifications and the channel
    doesn't count toward the forum tab badge. New table is created at app start
    via create_all.
    """

    __tablename__ = "forum_channel_mutes"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    channel_id: int = Field(foreign_key="forum_channels.id", index=True)
    created_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("user_id", "channel_id"),)


# ═══════════════════════════════════════════════════════════════════
# MESSAGING (direct messages + group chats, platform-wide;
# architecture basis: course forum, see docs/LLM-plans/messaging.md)
# ═══════════════════════════════════════════════════════════════════

class DmChatBase(SQLModel):
    # NULL = 1:1 chat (title is derived from the counterpart)
    name: Optional[str] = Field(default=None, max_length=100)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)


class DmChat(DmChatBase, table=True):
    __tablename__ = "dm_chats"

    id: Optional[int] = Field(default=None, primary_key=True)

    members: List["DmChatMember"] = Relationship()
    messages: List["DmMessage"] = Relationship()


class DmChatMember(SQLModel, table=True):
    """Membership in a chat (N:M chat↔user).

    New table is created at app start via create_all.
    """

    __tablename__ = "dm_chat_members"

    id: Optional[int] = Field(default=None, primary_key=True)
    chat_id: int = Field(foreign_key="dm_chats.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    joined_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("chat_id", "user_id"),)


class DmMessageBase(SQLModel):
    chat_id: int = Field(foreign_key="dm_chats.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    content: str = Field(max_length=5000)
    created_at: datetime = Field(default_factory=datetime.now)


class DmMessage(DmMessageBase, table=True):
    __tablename__ = "dm_messages"

    id: Optional[int] = Field(default=None, primary_key=True)

    user: Optional["User"] = Relationship()


class DmChatReadState(SQLModel, table=True):
    """Last read message state per user and chat.

    Basis for the unread counters: all messages with
    id > last_read_message_id are unread (0 = chat never read).
    New table is created at app start via create_all.
    """

    __tablename__ = "dm_chat_read_state"

    id: Optional[int] = Field(default=None, primary_key=True)
    chat_id: int = Field(foreign_key="dm_chats.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    last_read_message_id: int = Field(default=0)

    __table_args__ = (UniqueConstraint("chat_id", "user_id"),)


class DmChatCreate(SQLModel):
    # 1:1 chat with this user (an existing one is reused); alternatively via
    # username (Markdown references @username don't know user IDs)
    member_id: Optional[int] = None
    username: Optional[str] = Field(default=None, max_length=100)


class DmGroupChatCreate(SQLModel):
    name: str = Field(min_length=1, max_length=100)
    member_ids: List[int] = Field(min_length=1, max_length=100)


class DmChatUpdate(SQLModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)


class DmMessageCreate(SQLModel):
    content: str = Field(min_length=1, max_length=5000)


class DmMessageRead(SQLModel):
    id: int
    chat_id: int
    user_id: int
    content: str
    created_at: datetime
    username: str
    name: str
    avatar: Optional[str] = None
    is_self: bool = False


class MessageReactionBase(SQLModel):
    kind: str = Field(max_length=10)  # "forum" (forum_messages.id) | "dm" (dm_messages.id)
    message_id: int = Field(index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    emoji: str = Field(max_length=16)
    created_at: datetime = Field(default_factory=datetime.now)


class MessageReaction(MessageReactionBase, table=True):
    """Emoji reaction to a forum or DM message (messenger style).

    Polymorphic via ``kind`` — no FK, since there are two different
    message tables (forum_messages / dm_messages). At most one
    reaction per user+emoji: reacting again removes it (toggle).
    New table is created at app start via create_all.
    """

    __tablename__ = "message_reactions"

    id: Optional[int] = Field(default=None, primary_key=True)

    user: Optional["User"] = Relationship()

    __table_args__ = (UniqueConstraint("kind", "message_id", "user_id", "emoji"),)


class MessageReactionToggle(SQLModel):
    """Body for the toggle endpoint: which emoji."""

    emoji: str = Field(min_length=1, max_length=16)


# ═══════════════════════════════════════════════════════════════════
# SCRIPT QUESTIONS (student questions about the script, incl. LLM +
# human answers; for tutors/profs to improve the script)
# ═══════════════════════════════════════════════════════════════════

class ScriptQuestionBase(SQLModel):
    course_id: int = Field(foreign_key="courses.id", index=True)
    # None = general question (no specific chapter / chapter deleted)
    section_id: Optional[int] = Field(default=None, foreign_key="course_script_sections.id", index=True)
    student_id: int = Field(foreign_key="users.id", index=True)
    question: str = Field(max_length=2000)
    # optional text excerpt from the script the question refers to
    quote: str = Field(default="", max_length=1000)
    # context around the quote (quote + ~120 characters before/after, normalized),
    # so the place in the script can be found unambiguously; None for older questions
    quote_ctx: Optional[str] = Field(default=None, max_length=2000)
    # start offset of the quote within quote_ctx (normalized string)
    quote_off: int = Field(default=0)
    # anonymous question: name/role/avatar are hidden from everyone except
    # the asker (student_id stays stored)
    is_anonymous: bool = Field(default=False)
    # slides instead of script (presentation): deck + slide at creation.
    # deck_id set → section_id is None; questions/notes on script and
    # slides are listed separately (API parameter deck_id).
    deck_id: Optional[int] = Field(default=None, foreign_key="course_materials.id", index=True)
    slide_uid: Optional[str] = Field(default=None, max_length=64)
    slide_h: int = Field(default=0)
    slide_v: int = Field(default=0)
    # "open" | "addressed" (switchable by tutors/profs)
    status: str = Field(default="open", max_length=20)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class ScriptQuestion(ScriptQuestionBase, table=True):
    __tablename__ = "script_questions"

    id: Optional[int] = Field(default=None, primary_key=True)

    responses: List["ScriptQuestionResponse"] = Relationship(back_populates="question")


class ScriptQuestionResponse(SQLModel, table=True):
    __tablename__ = "script_question_responses"

    id: Optional[int] = Field(default=None, primary_key=True)
    question_id: int = Field(foreign_key="script_questions.id", index=True)
    # None = LLM answer (source == "llm")
    user_id: Optional[int] = Field(default=None, foreign_key="users.id")
    # "llm" | "human"
    source: str = Field(default="human", max_length=10)
    content: str = Field(default="", max_length=8000)
    created_at: datetime = Field(default_factory=datetime.now)

    question: Optional["ScriptQuestion"] = Relationship(back_populates="responses")


class ScriptNote(SQLModel, table=True):
    """Private note/highlight in the script — visible only to its creator.

    Location in the text as with ScriptQuestion (quote + quote_ctx/quote_off).
    Empty content = pure highlight; empty quote = note without highlight.
    """
    __tablename__ = "script_notes"

    id: Optional[int] = Field(default=None, primary_key=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    # None = general note (no chapter / chapter deleted)
    section_id: Optional[int] = Field(default=None, foreign_key="course_script_sections.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    content: str = Field(default="", max_length=8000)
    quote: str = Field(default="", max_length=1000)
    quote_ctx: Optional[str] = Field(default=None, max_length=2000)
    quote_off: int = Field(default=0)
    # position of the highlight in the (normalized) chapter text at creation —
    # only for sorting the note list "by position in the text"
    pos: int = Field(default=0)
    # slides instead of script (presentation): deck + slide at creation.
    # deck_id set → section_id is None; questions/notes on script and
    # slides are listed separately (API parameter deck_id).
    deck_id: Optional[int] = Field(default=None, foreign_key="course_materials.id", index=True)
    slide_uid: Optional[str] = Field(default=None, max_length=64)
    slide_h: int = Field(default=0)
    slide_v: int = Field(default=0)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class ScriptQASeen(SQLModel, table=True):
    """When did the user last open the questions dialog (script or deck)?
    Basis for the red number on the "?" button (across devices).
    deck_id None = script questions of the course.
    """
    __tablename__ = "script_qa_seen"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    deck_id: Optional[int] = Field(default=None, foreign_key="course_materials.id", index=True)
    seen_at: datetime = Field(default_factory=datetime.now)


# ═══════════════════════════════════════════════════════════════════
# COURSE IMPORT (import course materials from a zip, PROF/admin)
# ═══════════════════════════════════════════════════════════════════

class CourseImport(SQLModel, table=True):
    """One row per zip import. Max. one import per course (deleted via API).

    The status per stage IS the control flag (no separate paused field):
    pending → running → done / error, pausable in between (paused),
    cancellable (cancelled), interrupted on app restart. The runner reads
    the status statelessly from the DB (fresh session per gate/unit) —
    pause/resume/cancel/restart all go through the same code path.

    JSON columns:
    - manifest:     [{path, type, size, read_path?, pages?, line_count?, main_tex?}]
                    (classified zip entries; read_path = file that is read
                    = sidecar (.md) for docx/pptx/pdf, otherwise the originals)
    - file_map:     {path: {status, chunks: [{start_line, end_line, summary,
                    headings: [{text, line, level}], error?}], error?}}
                    (LLM structure digests of the text files; lines 1-based, inclusive)
    - media_map:    {path: {url, urls?, media_id, media_ids?}} (imported media)
    - reference_map: {key: {entry_type, authors, title, year, venue, detail, address,
                    doi, url, note, stub?, sources: [Datei], imported_ref_id?}}
                    (detected sources from .bib files + \\cite keys; stub = key without bib data)
    - chapter_plan: [{title, enabled, description?, section_id?,
                    script_status: pending|done|error, script_error?}]
                    (script plan; description names the text source files with
                    path + line range. sources/sections (gather result) and
                    section_id (generated chapter, edit mode/order) are added
                    at runtime; older plans may additionally contain "sources"/
                    "slides" and are tolerated but ignored)
    - slides_plan:  [{title, enabled, description?, material_id?,
                    slides_status: pending|done|error, slides_error?}]
                    (slide plan; description names source files incl. pptx path
                    + slide range. sources/sections (gather result) and
                    material_id (generated deck) are added at runtime)
    - tasks_plan:   [{title, enabled, points, task_type: text|mc|workspace,
                    description?, task_id?, tasks_status: pending|done|error,
                    tasks_error?}]
                    (task plan, 1 entry = 1 exercise task; description names
                    source file + line range + task identifier. task_id (generated
                    task) is added at runtime)
    - progress:     {current: str, stages: {stage: {total, done, failed}},
                    units: {unit_key: {done, total}}}
    - report:       {warnings: [], errors: [], summary?, slides_options?: {...}}
    """
    __tablename__ = "course_imports"

    id: Optional[int] = Field(default=None, primary_key=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    # staging directory name: data/imports/course_{id}/{job_id}/
    job_id: str = Field(max_length=32, unique=True)
    zip_name: str = Field(max_length=300)
    created_by: int = Field(foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    filemap_status: str = Field(default="pending", max_length=20)
    media_status: str = Field(default="pending", max_length=20)
    references_status: str = Field(default="pending", max_length=20)
    ref_extract_status: str = Field(default="pending", max_length=20)  # LLM source extraction
    plan_status: str = Field(default="pending", max_length=20)  # script chapter planner
    slides_plan_status: str = Field(default="pending", max_length=20)  # slide planner
    script_status: str = Field(default="pending", max_length=20)
    slides_status: str = Field(default="pending", max_length=20)
    tasks_plan_status: str = Field(default="pending", max_length=20)  # task planner
    tasks_status: str = Field(default="pending", max_length=20)  # task generation

    manifest: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    file_map: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    media_map: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    reference_map: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    chapter_plan: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    slides_plan: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    tasks_plan: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    progress: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    report: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))


class LLMDebugEntry(SQLModel, table=True):
    """Persistent LLM debug log for the admin console (tab "LLM debug log").

    Each LLM call is logged with prompt type, triggering user, model/URL,
    public/private, system prompt, prompt, response, thinking, latency and
    status.
    Retention: 7 days — old entries are deleted on purge
    (services/llm_service.py). New table is created at app start via create_all.
    """
    __tablename__ = "llm_debug_entries"

    id: Optional[int] = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=datetime.now, index=True)
    label: str = Field(default="", max_length=100)
    model: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=500)
    is_public: bool = False
    user_id: Optional[int] = Field(default=None, index=True)  # triggering user (NULL = no user context)
    system_prompt: str = ""
    prompt: str = ""
    response: str = ""
    thinking: str = ""
    success: bool = True
    error: str = ""
    latency_ms: int = 0
    attempts: int = 1


# ═══════════════════════════════════════════════════════════════
# NOTIFICATIONS (in-app notifications, bell in the top bar)
# ═══════════════════════════════════════════════════════════════

class Notification(SQLModel, table=True):
    """Notification for a platform user (bell in the top bar).

    Types (type):
    - "forum_message": new forum message (all course members except the sender)
    - "script_question_answer": new answer to a script question (asker)
    - "llm_feedback": LLM feedback after submission (student; success or error)
    - "dm_message": new direct message (all chat members except the sender)

    title/body are precomputed snapshots at creation (no join needed
    for the list display). New table is created at app start via create_all.
    """

    __tablename__ = "notifications"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)  # recipient
    course_id: Optional[int] = Field(default=None, foreign_key="courses.id", index=True)
    channel_id: Optional[int] = Field(default=None, index=True)  # forum channel (forum_message only)
    chat_id: Optional[int] = Field(default=None, index=True)  # DM chat (dm_message only; auto-read on chat open)
    actor_id: Optional[int] = Field(default=None, foreign_key="users.id")  # None = system (LLM)
    # "forum_message" | "script_question_answer" | "llm_feedback" | "dm_message"
    type: str = Field(max_length=30)
    title: str = Field(max_length=200)
    body: str = Field(default="", max_length=500)
    link: str = Field(default="", max_length=300)
    read_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.now, index=True)


class PushSubscription(SQLModel, table=True):
    """Browser web push subscription (M3): one row per browser/device.

    The service worker (static/sw.js) reports the PushManager subscription
    via POST /api/push/subscribe; the endpoint URL (FCM) is unique
    per device and serves as the dedupe key. The server only needs endpoint
    + p256dh/auth to send a push message via pywebpush (VAPID JWT).
    New table is created at app start via create_all.
    """

    __tablename__ = "push_subscriptions"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    endpoint: str = Field(unique=True, max_length=500)
    p256dh: str = Field(max_length=255)  # E2E encryption (AES128GCM)
    auth: str = Field(max_length=255)
    user_agent: str = Field(default="", max_length=300)
    created_at: datetime = Field(default_factory=datetime.now)


# ═══════════════════════════════════════════════════════════════════
# ANALYTICS: PAGE VIEW TRACKING (in-house, see services/analytics.py)
# ═══════════════════════════════════════════════════════════════════

class PageView(SQLModel, table=True):
    """Usage tracking (in-house analytics): who opened which page when.

    Filled by the tracking middleware (main.py) on every call of an HTML page
    of a logged-in user and read exclusively by the analytics
    dashboard in the admin console (api/analytics.py). Deliberately without
    IP / user agent / referrer: only user ID, page, course and timestamp.
    Old entries are cleaned up at app start (RETENTION_DAYS).
    """

    __tablename__ = "page_views"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    path: str = Field(max_length=500)              # masked path (e.g. /join/<token>)
    page_key: str = Field(max_length=50, index=True)  # normalized page type (see analytics.classify_path)
    course_id: Optional[int] = Field(default=None, foreign_key="courses.id", index=True)
    created_at: datetime = Field(default_factory=datetime.now, index=True)


class HandwritingConversion(SQLModel, table=True):
    """Usage log of the handwriting → LaTeX conversion (photo / drawing).

    One row per call of POST /api/student/latex-from-image. Serves to
    evaluate how often and when students work out their solutions by hand
    (accompanying research, effectiveness analysis).

    Deliberately ONLY metadata is stored — neither the image nor the
    recognized LaTeX text. submission_id is set on the next submission of the same
    task (see api/student.submit_solution) and thereby links the
    conversions to the submission they went into.
    New table is created at app start via create_all.
    """

    __tablename__ = "handwriting_conversions"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    course_id: Optional[int] = Field(default=None, foreign_key="courses.id", index=True)
    task_id: Optional[int] = Field(default=None, foreign_key="tasks.id", index=True)
    submission_id: Optional[int] = Field(default=None, foreign_key="submissions.id", index=True)
    source: str = Field(default="unknown", max_length=10)  # "photo" | "draw" | "unknown"
    success: bool = True
    latency_ms: int = 0
    image_kb: int = 0  # size of the transferred image (metric only, the image is NOT stored)
    created_at: datetime = Field(default_factory=datetime.now, index=True)


# ═══════════════════════════════════════════════════════════════════
# MCP TOKENS (MCP connection: one token per user + course allowlist)
# ═══════════════════════════════════════════════════════════════════

class McpToken(SQLModel, table=True):
    """MCP access token (analogous to GitHub PATs).

    The token itself (format `aic_<64 hex>`) is NEVER stored — only
    its SHA-256 hash (lookup index). One token per user with a
    course allowlist (McpTokenCourse); the role is derived live per request from
    UserCourse (see services/mcp_token_service.py).

    Access per course: McpTokenCourse.access ('read'/'write'). allow_write is
    LEGACY (global write switch before 2026-12) and no longer used.
    """

    __tablename__ = "mcp_tokens"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    name: str = Field(max_length=100)
    token_hash: str = Field(max_length=64, unique=True, index=True)
    allow_write: bool = Field(default=True)
    created_at: datetime = Field(default_factory=datetime.now)
    last_used_at: Optional[datetime] = Field(default=None)
    expires_at: Optional[datetime] = Field(default=None)  # NULL = no expiry

    courses: List["McpTokenCourse"] = Relationship(back_populates="token")


class McpTokenCourse(SQLModel, table=True):
    """Allowlist entry: which course this token may address.

    access = 'read' | 'write' (no row = no access). 'write' only with
    tutor/prof role; on role downgrade → 'read' (mcp_token_service.sync_user_access).
    Access check = allowlist row AND course membership — see api/mcp_server.py.
    """

    __tablename__ = "mcp_token_courses"

    id: Optional[int] = Field(default=None, primary_key=True)
    token_id: int = Field(foreign_key="mcp_tokens.id", index=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    access: str = Field(default="read", max_length=10)  # 'read' | 'write'

    token: McpToken = Relationship(back_populates="courses")


# ═══════════════════════════════════════════════════════════════════
# MCP OAUTH (authorization code flow + PKCE for ChatGPT & co.)
# ═══════════════════════════════════════════════════════════════════

class McpOAuthClient(SQLModel, table=True):
    """OAuth client, registered via DCR (RFC 7591) by the MCP client.

    ChatGPT & co. register themselves via POST /mcp/register on the
    first connection attempt. client_secret only for confidential clients
    (token_endpoint_auth_method != 'none').
    """

    __tablename__ = "mcp_oauth_clients"

    id: Optional[int] = Field(default=None, primary_key=True)
    client_id: str = Field(max_length=100, unique=True, index=True)
    client_name: Optional[str] = Field(default=None, max_length=200)
    redirect_uris: str  # JSON list, e.g. '["https://chatgpt.com/mcp/oauth/callback"]'
    token_endpoint_auth_method: str = "none"  # 'none' (public client) etc.
    grant_types: str  # JSON list, e.g. '["authorization_code", "refresh_token"]'
    client_secret: Optional[str] = Field(default=None, max_length=255)
    created_at: datetime = Field(default_factory=datetime.now)
    last_used_at: Optional[datetime] = Field(default=None)


class McpOAuthCode(SQLModel, table=True):
    """Authorization code of the OAuth flow (one-time code, valid 10 min).

    Only the SHA-256 hash is stored — the plaintext code goes
    once into the redirect to the client. user_id stays NULL until the
    user confirms the consent page; a code without consent can't be
    redeemed. course_ids = consent decision as JSON {course_id: 'read'|'write'}
    (old: JSON list + allow_write — still tolerated on redemption).
    """

    __tablename__ = "mcp_oauth_codes"

    id: Optional[int] = Field(default=None, primary_key=True)
    code_hash: str = Field(max_length=64, unique=True, index=True)
    client_id: str = Field(max_length=100, index=True)
    user_id: Optional[int] = Field(default=None, foreign_key="users.id", index=True)
    code_challenge: Optional[str] = Field(default=None, max_length=128)  # PKCE S256
    redirect_uri: str  # URL of the client the code goes back to
    redirect_uri_explicit: bool = False  # True → token request must pass it
    state: Optional[str] = Field(default=None, max_length=512)  # is returned unchanged
    course_ids: str = "{}"  # JSON {course_id: 'read'|'write'} (consent decision)
    allow_write: bool = False  # LEGACY (before per-course access)
    expires_at: datetime
    used_at: Optional[datetime] = Field(default=None)


class McpOAuthToken(SQLModel, table=True):
    """OAuth token pair (access + refresh) per user+client.

    Access (`aio_<64 hex>`) expires after 1 h, refresh (`aioR_<64 hex>`) after
    90 days; the refresh is rotated on every use (new hash on the
    same row, the old one is immediately invalid). Exactly ONE
    valid pair exists per user+client (older ones are deleted on the next
    consent). allow_write is LEGACY — access is stored per course in
    McpOAuthGrantCourse.access.
    """

    __tablename__ = "mcp_oauth_tokens"

    id: Optional[int] = Field(default=None, primary_key=True)
    access_hash: str = Field(max_length=64, unique=True, index=True)
    refresh_hash: str = Field(max_length=64, unique=True, index=True)
    client_id: str = Field(max_length=100, index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    allow_write: bool = False
    access_expires_at: datetime
    refresh_expires_at: datetime
    created_at: datetime = Field(default_factory=datetime.now)
    last_used_at: Optional[datetime] = Field(default=None)
    # replay tolerance after refresh rotation: the old hash stays valid briefly,
    # so parallel/retrying client requests (e.g. ChatGPT) don't break the grant
    # with a 400 (RFC 6749 §10.4).
    prev_refresh_hash: Optional[str] = Field(default=None, max_length=64)
    prev_refresh_valid_until: Optional[datetime] = Field(default=None)


class McpOAuthGrantCourse(SQLModel, table=True):
    """Per-client course allowlist (OAuth): which courses this client can reach.

    Set by the consent page; editable afterwards in the user settings.
    Analogous to McpTokenCourse (incl. access 'read'/'write').
    """

    __tablename__ = "mcp_oauth_grant_courses"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    client_id: str = Field(max_length=100, index=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    access: str = Field(default="read", max_length=10)  # 'read' | 'write'


class McpEvent(SQLModel, table=True):
    """MCP usage tracking (analytics dashboard): which user called
    which tool via which client in which course with which result.

    Written on every tool call by api/mcp_server.py and
    read exclusively by api/analytics.py. As with PageView, privacy:
    only user, client name, course, tool, read/write and result — no
    content, no IPs.
    """

    __tablename__ = "mcp_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    course_id: Optional[int] = Field(default=None, foreign_key="courses.id", index=True)
    tool_name: str = Field(max_length=100, index=True)
    client: Optional[str] = Field(default=None, max_length=100)  # PAT token name or OAuth client name
    is_write: bool = Field(default=False)
    ok: bool = Field(default=True)
    error: Optional[str] = Field(default=None, max_length=500)  # error message (shortened), only when ok=False
    created_at: datetime = Field(default_factory=datetime.now, index=True)


class McpClientContext(SQLModel, table=True):
    """Current UI state of the user for the MCP tool get_user_focus
    (which page/chapter/slide is open, which text is selected).

    One row per user; the browser reports it via POST
    /api/mcp/client-context (session auth), last-write-wins — with several
    tabs the most recently active one counts (hidden tabs don't report).
    Only non-sensitive UI states (no student data); no
    logging of the content (see docs/LLM-plans/mcp-client-context.md).
    """

    __tablename__ = "mcp_client_context"

    user_id: int = Field(foreign_key="users.id", primary_key=True)
    url: str = Field(max_length=500)  # pathname of the last reported page
    selection: Optional[str] = Field(default=None, max_length=1000)
    selection_context: Optional[str] = Field(default=None, max_length=2000)
    selection_offset: Optional[int] = Field(default=None)
    section_id: Optional[int] = Field(default=None)  # script: current chapter
    slide_index: Optional[int] = Field(default=None)
    slide_count: Optional[int] = Field(default=None)
    slide_text: Optional[str] = Field(default=None, max_length=2000)
    updated_at: datetime = Field(default_factory=datetime.now, index=True)


class AiChat(SQLModel, table=True):
    """Chat of a user with the AI assistant (services/ai_chat.py).

    session_id = OpenCode session in the user's container (working context);
    the history shown in the UI lives in AiMessage. New table → create_all."""
    __tablename__ = "ai_chats"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    title: str = Field(default="", max_length=200)
    session_id: Optional[str] = Field(default=None, max_length=100)
    unread: bool = Field(default=False)  # answer finished while nobody was watching
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class AiMessage(SQLModel, table=True):
    """User message or complete answer (all steps) of the AI assistant.

    parts: [{"t": "text", "text"} | {"t": "tool", "tool", "state", …}].
    New table → create_all."""
    __tablename__ = "ai_messages"

    id: Optional[int] = Field(default=None, primary_key=True)
    chat_id: int = Field(foreign_key="ai_chats.id", index=True)
    role: str = Field(max_length=10)  # "user" | "assistant"
    parts: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    status: str = Field(default="done", max_length=10)  # running | done | stopped | error
    error: str = Field(default="", max_length=500)
    # Number of OpenCode messages before this answer (to resume after a restart)
    session_offset: Optional[int] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.now)


# ═══════════════════════════════════════════════════════════════════
# SLIDE NOTES (pen/whiteboard, live shared — docs/LLM-plans/slide-annotations-live-share.md)
# ═══════════════════════════════════════════════════════════════════
# Deliberately WITHOUT FK on course_materials: rows may survive deck
# deletions (soft delete) and don't block hard deletes.

class SlideIndex(SQLModel, table=True):
    """Slide index per deck: stable slide_uid + content hash per leaf slide
    (order = Reveal count). Notes attach to the slide_uid; the
    reconciliation happens lazily in slide_index_service.get_slide_uids()."""

    __tablename__ = "slide_indexes"

    deck_id: int = Field(primary_key=True)
    uids: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    hashes: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # [{uid, hash, at}] — slides that have disappeared but whose notes
    # still exist (revive on edit undo/restore, ≤ 30 days)
    orphans: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))


class SlideAnnotation(SQLModel, table=True):
    """Event log of a slide: mode 0 = slide pen, 1 = whiteboard
    (per fragment index f). events = list of the chalkboard events."""

    __tablename__ = "slide_annotations"
    __table_args__ = (UniqueConstraint("deck_id", "mode", "slide_uid", "f", name="uq_slide_annotation"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    deck_id: int = Field(index=True)
    mode: int = Field(default=0)
    slide_uid: str = Field(max_length=40, index=True)
    f: int = Field(default=-1)
    events: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    rev: int = Field(default=0)
    updated_at: datetime = Field(default_factory=datetime.now)


class SlideAnnotationShare(SQLModel, table=True):
    """Sharing of a deck's notes with students."""

    __tablename__ = "slide_annotation_shares"

    deck_id: int = Field(primary_key=True)
    shared: bool = Field(default=False)
    updated_at: datetime = Field(default_factory=datetime.now)
    updated_by: Optional[int] = Field(default=None)


class SlideInvite(SQLModel, table=True):
    """Invite link of a deck for externals without an account (key I in the presentation).

    Row present = link active (delete = link invalid). Guests have the same
    rights as students (deck access level: hidden/visible/with notes)."""

    __tablename__ = "slide_invites"

    deck_id: int = Field(primary_key=True)
    token: str = Field(max_length=64, unique=True, index=True)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    updated_by: Optional[int] = Field(default=None)


# ═══════════════════════════════════════════════════════════════════
# COURSE FILES (additional materials in the info tab, docs/LLM-plans/course-files.md)
# ═══════════════════════════════════════════════════════════════════

class CourseFile(SQLModel, table=True):
    """File or folder of the additional materials (tree via parent_id).

    Content on disk: data/course_files/course_{course_id}/{id}
    (rename/move only change the DB row). parent_id without FK:
    soft-deleted subtrees may be purged in any order.
    """
    __tablename__ = "course_files"

    id: Optional[int] = Field(default=None, primary_key=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    parent_id: Optional[int] = Field(default=None, index=True)  # NULL = top level
    is_folder: bool = Field(default=False)
    name: str = Field(max_length=255)
    size: int = Field(default=0)
    mime: str = Field(default="application/octet-stream", max_length=150)
    sort_order: int = Field(default=0)
    created_by: Optional[int] = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)  # soft delete (null = active)


class CourseFileDownload(SQLModel, table=True):
    """Download log of the additional materials (students only, for course analytics)."""
    __tablename__ = "course_file_downloads"

    id: Optional[int] = Field(default=None, primary_key=True)
    course_id: int = Field(index=True)
    file_id: int = Field(index=True)
    user_id: int = Field(index=True)
    created_at: datetime = Field(default_factory=datetime.now, index=True)


# ═══════════════════════════════════════════════════════════════════
# CALENDAR (events per course, see docs/LLM-plans/course-calendar.md)
# ═══════════════════════════════════════════════════════════════════

class CourseEvent(SQLModel, table=True):
    """Course event. Times = naive UTC. All-day: start/end = midnight
    (campus zone), end exclusive. repeat_until: weekly up to and including the date
    (instances are expanded on read, see services/calendar_service.py).
    group_filter: like the annotation filter of the points overview (empty = all)."""
    __tablename__ = "course_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    course_id: int = Field(foreign_key="courses.id", index=True)
    title: str = Field(max_length=200)
    start_at: datetime = Field(index=True)
    end_at: datetime
    all_day: bool = Field(default=False)
    repeat_until: Optional[date] = Field(default=None)
    location: Optional[str] = Field(default=None, max_length=200)
    group_filter: Optional[str] = Field(default=None, max_length=200)
    color: Optional[str] = Field(default=None, max_length=20)
    description: Optional[str] = Field(default=None, max_length=5000)
    created_by: Optional[int] = Field(default=None)  # without FK: user purge leaves events in place
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class CalendarFeedToken(SQLModel, table=True):
    """Secret token for the ICS subscription (/calendar/{token}.ics) — one per user."""
    __tablename__ = "calendar_feed_tokens"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", unique=True, index=True)
    token: str = Field(max_length=64, unique=True, index=True)
    created_at: datetime = Field(default_factory=datetime.now)


# ═══════════════════════════════════════════════════════════════════
# CONTENT GALLERY (media shared across courses, see docs/LLM-plans/content-gallery.md)
# ═══════════════════════════════════════════════════════════════════
# Copy semantics: sharing copies the file to data/gallery/, adopting
# copies it back into a course (new CourseMedia). Course/media IDs are
# deliberately NOT FKs (courses/media can be purged, gallery stays).
# New tables → create_all at app start.

class GalleryItem(SQLModel, table=True):
    __tablename__ = "gallery_items"

    id: Optional[int] = Field(default=None, primary_key=True)
    title: str = Field(max_length=300)
    description: str = Field(default="", max_length=2000)
    media_type: str = Field(max_length=50)                 # applet | image | video
    mime_type: str = Field(max_length=100)
    file_path: str = Field(max_length=200, unique=True)    # file name relative to GALLERY_DIR
    file_size: int = Field(default=0)
    content_hash: str = Field(max_length=64, index=True)   # SHA256 (dedup)
    owner_id: int = Field(foreign_key="users.id", index=True)  # has shared → may update/withdraw
    credits: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))  # user IDs (order = mention order)
    source_course_id: Optional[int] = Field(default=None, index=True)  # origin course (search/context)
    source_media_id: Optional[int] = Field(default=None, index=True)   # original medium (share update)
    parent_item_id: Optional[int] = Field(default=None, index=True)    # variant of
    version: int = Field(default=1)
    rights_accepted_at: datetime = Field(default_factory=datetime.now)  # CC0 consent (latest)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    deleted_at: Optional[datetime] = Field(default=None)   # withdrawn (null = active)


class GalleryLike(SQLModel, table=True):
    __tablename__ = "gallery_likes"

    id: Optional[int] = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="gallery_items.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    created_at: datetime = Field(default_factory=datetime.now)

    __table_args__ = (UniqueConstraint("item_id", "user_id", name="uq_gallery_like"),)


class GalleryImport(SQLModel, table=True):
    """Adoption of a gallery medium into a course (counter + origin of the copy)."""
    __tablename__ = "gallery_imports"

    id: Optional[int] = Field(default=None, primary_key=True)
    item_id: int = Field(foreign_key="gallery_items.id", index=True)
    item_version: int = Field(default=1)
    user_id: int = Field(foreign_key="users.id", index=True)
    course_id: int = Field(index=True)
    media_id: int = Field(index=True)   # resulting CourseMedia
    created_at: datetime = Field(default_factory=datetime.now)
