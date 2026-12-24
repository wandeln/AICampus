"""
User settings: change name / password, manage profile picture, delete account.

- PATCH  /api/auth/settings      → update own settings
- POST   /api/auth/settings/avatar → upload/replace profile picture
- POST   /api/auth/settings/avatar/edit → edit profile picture via Qwen-Image-Edit
- DELETE /api/auth/settings/avatar → remove profile picture
- DELETE /api/auth/settings/account → delete own account (username confirmation)
"""

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from config import BASE_DIR
from database.base import get_session
from database.models import AvatarHistoryEntry, GlobalUserRole, User
from services import image_service, media_service, user_service
from services.auth_service import (
    get_current_user,
    hash_password,
    verify_password,
)
from services.settings_resolver import get_effective_llm_config
from services.i18n import tr
from services.timeutil import utc_iso

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/settings", tags=["User-Settings"])

# Result size of the avatar edit (displayed small — 512 px suffice)
AVATAR_EDIT_SIZE = "512x512"

# Fixed preset instruction for the "Apply AICampus style" button:
# own head + look of the default avatar (blue 3D studio background,
# studio light) + Pixar film style.
AVATAR_CAMPUS_STYLE_PROMPT = (
    "Stylisiere den Kopf auf dem Bild im Stil eines Pixar-Film-3D-Charakters: "
    "stylisiert, kinoreif, weiche glänzende Materialien. Gesichtszüge und "
    "Wiedererkennung des Menschen bleiben klar erhalten. Hintergrund und "
    "Beleuchtung wie bei einem sauberen 3D-Produktrender: glatter blauer "
    "Verlauf als Studio-Hintergrund, weiches professionelles Studio-Licht. "
    "Kopf und Schultern, zentriert, quadratische Komposition."
)


class SettingsUpdate(BaseModel):
    current_password: str = Field(default="", max_length=128)
    new_name: str = Field(default="", max_length=200)
    new_password: str = Field(default="", max_length=128)


class DeleteAccountRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)


@router.patch("/")
async def update_settings(
    data: SettingsUpdate,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Update own settings.

    - `new_name` → change name (no password needed)
    - `new_password` → change password (current password required as confirmation)
    """
    name_changed = False
    password_changed = False

    # ─── Change name ───────────────────────────────────────────
    if data.new_name:
        stripped = data.new_name.strip()
        if not stripped:
            raise HTTPException(400, tr("Name must not be empty."))
        if stripped != user.name:
            user.name = stripped
            name_changed = True

    # ─── Change password ───────────────────────────────────────
    if data.new_password:
        if not data.current_password:
            raise HTTPException(
                400,
                tr("The current password is required to change the password."),
            )

        # LDAP users have no DB password hash
        if not user.password_hash:
            raise HTTPException(
                400,
                tr("Your account uses LDAP authentication. Password changes are not possible here."),
            )

        if not verify_password(data.current_password, user.password_hash):
            raise HTTPException(
                400,
                tr("The current password is wrong."),
            )

        if data.new_password != data.current_password:
            user.password_hash = hash_password(data.new_password)
            password_changed = True

    if not name_changed and not password_changed:
        return {"message": tr("No changes made.")}

    session.add(user)
    session.commit()
    session.refresh(user)

    messages = []
    if name_changed:
        messages.append(tr("Name has been updated."))
    if password_changed:
        messages.append(tr("Password has been changed."))

    display_role = "Admin" if user.role == GlobalUserRole.ADMIN else "User"
    return {
        "message": " ".join(messages),
        "user": _user_dict(user, display_role),
    }


@router.get("/profile")
async def get_profile(user: User = Depends(get_current_user)):
    """Own bio (live update, see aicampusWatchProfile in base.html).
    Saved via the versions API (entity type "profile")."""
    return {"profile": user.profile or ""}


class ProfileVisibility(BaseModel):
    public: bool


@router.put("/profile/visibility")
async def set_profile_visibility(
    data: ProfileVisibility,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Make the own profile public or private (default)."""
    user.profile_public = data.public
    session.add(user)
    session.commit()
    return {"public": data.public,
            "message": tr("Your profile is now public.") if data.public else tr("Your profile is now private.")}


def _user_dict(user: User, display_role: str) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "name": user.name,
        "role": display_role,
        "avatar": media_service.avatar_url(user.avatar),
    }


@router.post("/avatar")
async def upload_avatar(
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Upload profile picture (PNG/JPG/WebP/GIF, max. 2 MB). Replaces an existing picture."""
    data = await file.read()
    rel_path, _mime = media_service.save_avatar(file.filename or "avatar.png", data)

    # old picture stays on disk — it now belongs to the history
    if user.avatar:
        media_service.record_avatar_version(session, user.id, user.avatar)

    user.avatar = rel_path
    session.add(user)
    session.commit()
    session.refresh(user)

    display_role = "Admin" if user.role == GlobalUserRole.ADMIN else "User"
    return {"message": tr("Profile picture has been updated."), "user": _user_dict(user, display_role)}


class AvatarEditRequest(BaseModel):
    instruction: str = Field(default="", max_length=2000)
    campus_style: bool = False


@router.post("/avatar/edit")
async def edit_avatar(
    data: AvatarEditRequest,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Edit profile picture via Qwen-Image-Edit (replaces the current picture).

    - `instruction`: free-form instruction (e.g. "add sunglasses")
    - `campus_style`: preset — head in AICampus look (blue 3D background,
      studio light, Pixar style), own facial features are preserved.
    Source image is the own profile picture; without an own picture the
    default profile picture is edited and the result becomes the own one.
    """
    prompt = (
        AVATAR_CAMPUS_STYLE_PROMPT
        if data.campus_style
        else data.instruction.strip()
    )
    if not prompt:
        raise HTTPException(400, tr("Please enter an editing instruction."))

    # Source image: own profile picture, otherwise the default profile picture
    if user.avatar:
        path = media_service.resolve_avatar_path(user.avatar.rsplit("/", 1)[-1])
        if path is None:
            raise HTTPException(404, tr("Profile picture file not found."))
        base_bytes = path.read_bytes()
        base_mime = media_service.ALLOWED_MEDIA.get(Path(user.avatar).suffix, "image/png")
    else:
        base_bytes = (BASE_DIR / "static" / "default-avatar.png").read_bytes()
        base_mime = "image/png"
    base_bytes, ds_mime = image_service.downscale_for_edit(base_bytes)
    if ds_mime:
        base_mime = ds_mime

    llm_cfg = dict(get_effective_llm_config(session))
    session.rollback()  # Release DB connection for the (long) AI call
    result = await image_service.edit_image(
        prompt=prompt,
        base_image=(base_bytes, base_mime),
        size=AVATAR_EDIT_SIZE,
        config=llm_cfg,
    )
    if not result.get("success"):
        raise HTTPException(502, tr("Image error: {error}", error=result.get('error') or tr("Unknown error")))
    png_bytes = result["data"]["png_bytes"]

    rel_path, _ = media_service.save_avatar("avatar.png", png_bytes)
    if user.avatar:
        # back up only the OWN picture (stays on disk as a history file);
        # the default picture is a shared static file and does not belong in the history
        media_service.record_avatar_version(session, user.id, user.avatar)
    user.avatar = rel_path
    session.add(user)
    session.commit()
    session.refresh(user)

    display_role = "Admin" if user.role == GlobalUserRole.ADMIN else "User"
    return {"message": tr("Profile picture has been edited."), "user": _user_dict(user, display_role)}


@router.delete("/avatar")
async def delete_avatar(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Remove profile picture (stays in the history — restorable via history)."""
    if not user.avatar:
        return {"message": tr("No profile picture available."), "user": _user_dict(user, "Admin" if user.role == GlobalUserRole.ADMIN else "User")}

    # File stays on disk — it now belongs to the history
    media_service.record_avatar_version(session, user.id, user.avatar)
    user.avatar = None
    session.add(user)
    session.commit()
    session.refresh(user)

    display_role = "Admin" if user.role == GlobalUserRole.ADMIN else "User"
    return {"message": tr("Profile picture has been removed."), "user": _user_dict(user, display_role)}


@router.get("/avatar/history")
async def list_avatar_history(
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """History of own profile pictures (newest first)."""
    entries = session.exec(
        select(AvatarHistoryEntry)
        .where(AvatarHistoryEntry.user_id == user.id)
        .order_by(AvatarHistoryEntry.id.desc())
    ).all()
    return {"items": [
        {
            "id": e.id,
            "url": media_service.avatar_url(e.file_path),
            "created_at": utc_iso(e.created_at),
        }
        for e in entries
    ]}


@router.post("/avatar/history/{entry_id}/restore")
async def restore_avatar_history(
    entry_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Set history entry as profile picture again (current picture moves to the history)."""
    entry = session.get(AvatarHistoryEntry, entry_id)
    if not entry or entry.user_id != user.id:
        raise HTTPException(404, tr("History entry not found."))
    path = media_service.resolve_avatar_path(entry.file_path.rsplit("/", 1)[-1])
    if path is None:
        session.delete(entry)
        session.commit()
        raise HTTPException(410, tr("The image file is missing — the entry has been removed."))
    # current picture stays on disk — it now belongs to the history
    if user.avatar and user.avatar != entry.file_path:
        media_service.record_avatar_version(session, user.id, user.avatar)
    user.avatar = entry.file_path
    session.delete(entry)
    session.add(user)
    session.commit()
    session.refresh(user)

    display_role = "Admin" if user.role == GlobalUserRole.ADMIN else "User"
    return {"message": tr("Profile picture has been restored."), "user": _user_dict(user, display_role)}


@router.delete("/avatar/history/{entry_id}")
async def delete_avatar_history_entry(
    entry_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Permanently remove a history entry (row + file)."""
    entry = session.get(AvatarHistoryEntry, entry_id)
    if not entry or entry.user_id != user.id:
        raise HTTPException(404, tr("History entry not found."))
    rel = entry.file_path
    session.delete(entry)
    session.commit()
    media_service.delete_avatar_file(rel)
    return {"message": tr("History entry has been removed.")}


@router.delete("/account")
async def delete_account(
    data: DeleteAccountRequest,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """
    Delete own account (soft delete + anonymization, GDPR-compliant).

    Personal data (forum posts, submissions, tokens, …) is
    permanently deleted, the account is anonymized. Courses and course
    contents created by the user are retained (institute data).

    Security: the username must be sent along as confirmation.
    Admin accounts cannot delete themselves (last-admin
    lockout — possible in the admin area by another admin).
    """
    if user.role == GlobalUserRole.ADMIN:
        raise HTTPException(
            403,
            tr("Admin accounts cannot delete themselves. Please have another admin remove your account."),
        )

    if data.username.strip() != user.username:
        raise HTTPException(
            400,
            tr("The username you entered does not match your account."),
        )

    username = user_service.soft_delete_user(session, user)
    logger.info("[Account] User '%s' deleted their own account.", username)
    return {
        "message": tr("Your account has been anonymized and your personal data deleted. "
                      "Courses and course content you created are kept.")
    }