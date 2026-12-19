"""
Auth-Endpoints: Login, Logout, Session-Status.

- POST /api/auth/login  → JWT in httpOnly-Cookie setzen
- POST /api/auth/logout → Cookie löschen
- GET  /api/auth/me     → Aktueller User
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlmodel import Session
import logging

from database.base import get_session
from database.models import User, GlobalUserRole, UserCreate
from services.i18n import tr
from services.auth_service import (
    authenticate_user, create_access_token, hash_password,
    get_current_user, global_role_label, set_auth_cookie,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["Authentifizierung"])


class LoginRequest:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password


@router.post("/login")
async def login(
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
):
    """
    Login via Username + Password.
    
    Setzt JWT-Token in httpOnly-Cookie.
    Prüft LDAP (wenn aktiviert) oder DB-Hash.
    """
    body = await request.json()
    username = body.get("username", "").strip()
    password = body.get("password", "")
    
    if not username or not password:
        raise HTTPException(400, tr("Username and password required."))

    from services import login_guard
    wait = login_guard.retry_after(request, username)
    if wait:
        raise HTTPException(429, tr("Too many failed attempts. Please try again in {n} minutes.", n=wait // 60 + 1))

    # LDAP-Setting via Resolver (global_settings > course_settings > .env)
    from services.settings_resolver import get_effective_ldap_config
    ldap_cfg = get_effective_ldap_config(session)

    user = await authenticate_user(
        username, password, session,
        use_ldap=ldap_cfg["use_ldap"],
        ldap_server=ldap_cfg["ldap_server"],
        ldap_base_dn=ldap_cfg["ldap_base_dn"],
        ldap_bind_dn=ldap_cfg["ldap_bind_dn"],
        ldap_bind_pw=ldap_cfg["ldap_bind_pw"],
        ldap_user_search=ldap_cfg["ldap_user_search"],
    )

    login_guard.record(request, username, success=bool(user))
    if not user:
        raise HTTPException(
            status_code=401,
            detail=tr("Invalid username or password."),
        )
    
    # JWT-Token erstellen und in Cookie setzen (kein role im Token)
    token_data = {
        "sub": user.id,
        "username": user.username,
    }
    token = create_access_token(token_data)
    
    set_auth_cookie(response, token)
    
    # Rolle anzeigen: Admin bleibt "Admin", User zeigt generisch "User"
    display_role = global_role_label(user)
    return {
        "message": tr("Successfully logged in."),
        "user": {
            "id": user.id,
            "username": user.username,
            "name": user.name,
            "role": display_role,
        },
    }


@router.post("/logout")
async def logout(response: Response):
    """Löscht das Session-Cookie."""
    response.delete_cookie(key="access_token", path="/")
    return {"message": tr("Successfully logged out.")}


@router.get("/me")
async def get_me(user: User = Depends(get_current_user)):
    """Gibt den aktuellen User zurück."""
    display_role = global_role_label(user)
    return {
        "id": user.id,
        "username": user.username,
        "name": user.name,
        "email": user.email,
        "role": display_role,
    }


@router.post("/register")
async def register(
    data: UserCreate,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),  # Nur Admin kann registrieren
):
    """
    Neue User registrieren (nur für Admin).
    
    Bei LDAP: Nur Username, Email, Name, Role speichern (kein Password).
    """
    # Prüfen, ob Username schon existiert
    from services.username_service import username_error, username_taken
    if err := username_error(data.username):
        raise HTTPException(400, err)
    if username_taken(session, data.username):
        raise HTTPException(400, tr("Username '{name}' already exists.", name=data.username))
    
    pw_hash = hash_password(data.plain_password)
    
    new_user = User(
        username=data.username,
        email=data.email,
        name=data.name,
        role=GlobalUserRole.USER,
        password_hash=pw_hash,
    )
    
    session.add(new_user)
    session.commit()
    session.refresh(new_user)
    
    display_role = global_role_label(new_user)
    return {
        "message": tr("User '{name}' created.", name=data.username),
        "user": {
            "id": new_user.id,
            "username": new_user.username,
            "name": new_user.name,
            "role": display_role,
        },
    }