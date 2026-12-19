"""
Soft delete: global read filter for soft-deletable entities.

"Delete" only sets `deleted_at` (soft delete). So that deleted rows
stay invisible everywhere without having to maintain
`WHERE deleted_at IS NULL` manually in ~112 ORM query places, a
`do_orm_execute` listener automatically adds the condition to every ORM SELECT,
as far as the affected entity occurs (as selected entity, in
SELECT-FROM or in JOINs).

Bypass (restore, admin trash, purge script):
    session.get(Model, id, execution_options=SOFT_DELETE_BYPASS)
    session.exec(select(Model).where(...).execution_options(**SOFT_DELETE_BYPASS))

Only SELECTs are affected — UPDATE/DELETE/INSERT stay unchanged.
Deliberate limitation: filters in subqueries (IN (SELECT ...)) are NOT
applied; in practice the parent 404s (e.g. require_course_access)
kick in first before such a place becomes relevant.
"""

from sqlalchemy import Select, Table, event

from sqlmodel import Session

from database.models import (
    Course,
    CourseFile,
    CourseMaterial,
    CourseMedia,
    ScriptSection,
    Task,
    User,
)

# entities with a `deleted_at` column (core of the trash functionality)
SOFT_DELETE_MODELS = (User, Course, Task, CourseMaterial, ScriptSection, CourseMedia, CourseFile)

_MODEL_BY_TABLE = {m.__table__: m for m in SOFT_DELETE_MODELS}

# bypass flag for restore / admin trash / CLI purge
SOFT_DELETE_BYPASS = {"skip_soft_delete_filter": True}


def _iter_tables(f):
    """Yields the tables of a FROM object (recursively over JOINs/aliases)."""
    if isinstance(f, Table):
        yield f
        return
    # join objects: recursively over both sides; aliased: the element behind it
    for attr in ("left", "right", "element"):
        sub = getattr(f, attr, None)
        if sub is not None:
            yield from _iter_tables(sub)


def _from_objects_of(stmt: Select) -> list:
    """All FROM objects of a (SQLModel) select, regardless of how
    SQLAlchemy stores them internally (2.0.x: `_from_obj`, `_setup_joins`,
    `_raw_columns`; here `_from_objects` is often empty because the FROM part
    is only derived from the columns at compile time)."""
    objs = list(getattr(stmt, "_from_objects", ()) or ())
    objs += list(getattr(stmt, "_from_obj", ()) or ())
    for spec in getattr(stmt, "_setup_joins", ()) or ():
        # spec is a tuple (target, ON clause, …) — search all elements
        objs.extend(spec if isinstance(spec, (tuple, list)) else (spec,))
    objs += list(getattr(stmt, "_raw_columns", ()) or ())
    return objs


def _models_in_statement(stmt: Select) -> set:
    """Soft-delete entities occurring in a SELECT."""
    models = set()
    for desc in stmt.column_descriptions:
        entity = desc.get("entity")
        if entity in SOFT_DELETE_MODELS:
            models.add(entity)
    for f in _from_objects_of(stmt):
        for table in _iter_tables(f):
            m = _MODEL_BY_TABLE.get(table)
            if m:
                models.add(m)
    return models


@event.listens_for(Session, "do_orm_execute")
def _filter_soft_deleted(state):
    stmt = state.statement
    if not isinstance(stmt, Select):
        return
    if state.execution_options.get("skip_soft_delete_filter"):
        return
    models = _models_in_statement(stmt)
    if not models:
        return
    for m in models:
        stmt = stmt.where(m.deleted_at.is_(None))
    state.statement = stmt
