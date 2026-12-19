"""
Version history API (generic for all element types).

Element types: entity_type + entity_id (currently "script_section", "slide_deck";
later e.g. applets/tasks — adapters in services/version_service.py).

The endpoints are also the autosave path: create/update apply the
snapshot to the element (element is saved) AND create or
update the version. → 1 request per autosave.

- GET    /api/versions/{entity_type}/{entity_id}   List (newest first)
- POST   /api/versions/{entity_type}/{entity_id}   new version (session start)
- PUT    /api/versions/{version_id}                snapshot update (autosave)
- PATCH  /api/versions/{version_id}/name           rename
- DELETE /api/versions/{version_id}                delete
- POST   /api/versions/{version_id}/restore        restore

Only PROF/TUTOR/Admin of the respective element's course.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session

from database.base import get_session
from database.models import User
from services.auth_service import get_current_user
from services import version_service
from services.i18n import tr

router = APIRouter(prefix="/api", tags=["Versions-History"])


class SnapshotBody(BaseModel):
    snapshot: dict = {}


class NameBody(BaseModel):
    name: str = ""


def _entity_or_404(entity_type: str, entity_id: int) -> None:
    if entity_type not in version_service.ADAPTERS:
        raise HTTPException(400, tr("Unknown element type."))


# ─── Reading ────────────────────────────────────────────────────────

@router.get("/versions/{entity_type}/{entity_id}")
async def list_versions(
    entity_type: str,
    entity_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """All versions of an element (newest first)."""
    _entity_or_404(entity_type, entity_id)
    return {"versions": version_service.list_versions(session, user, entity_type, entity_id)}


@router.get("/versions/{entity_type}/{entity_id}/current")
async def current_snapshot(
    entity_type: str,
    entity_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Current state (same fields as a version snapshot) — so that
    an open editor can silently pick up external changes."""
    _entity_or_404(entity_type, entity_id)
    return {"snapshot": version_service.current_snapshot(session, user, entity_type, entity_id)}


# ─── Management ───────────────────────────────────────────────────
# IMPORTANT: /versions/{version_id}/restore MUST be registered before the generic
# POST /versions/{entity_type}/{entity_id}, otherwise
# Starlette matches the path against {entity_type}/{entity_id} first
# (entity_id="restore" is not an int → 422).

@router.post("/versions/{version_id}/restore")
async def restore_version(
    version_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Restore version (element is set to the snapshot;
    the restore is stored as the new current version)."""
    return {"version": version_service.restore_version(session, user, version_id)}


# ─── Autosave (save element + version) ───────────────────────

@router.post("/versions/{entity_type}/{entity_id}")
async def create_version(
    entity_type: str,
    entity_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Create a new version (editing session starts); element is
    saved with the snapshot."""
    _entity_or_404(entity_type, entity_id)
    body = await request.json()
    snapshot = body.get("snapshot") or {}
    return {"version": version_service.create_version(session, user, entity_type, entity_id, snapshot)}


@router.put("/versions/{version_id}")
async def update_version(
    version_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Update the current version (autosave); element is saved with the
    snapshot."""
    body = await request.json()
    snapshot = body.get("snapshot") or {}
    return {"version": version_service.update_version(session, user, version_id, snapshot)}


# ─── Management ───────────────────────────────────────────────────

@router.patch("/versions/{version_id}/name")
async def rename_version(
    version_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Rename version (empty name → back to the timestamp default)."""
    body = await request.json()
    return {"version": version_service.rename_version(session, user, version_id, body.get("name") or "")}


@router.delete("/versions/{version_id}")
async def delete_version(
    version_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    return version_service.delete_version(session, user, version_id)
