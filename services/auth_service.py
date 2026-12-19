"""
Authentication service.

Supports two auth modes:
1. DB auth: username + bcrypt-hashed password (default)
2. LDAP auth: username + password against an LDAP server

JWT tokens are stored in httpOnly cookies.
"""

import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, status, Request
from sqlmodel import Session, select

from config import (
    SECRET_KEY, ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES, DEBUG,
    LDAP_SERVER, LDAP_BASE_DN, LDAP_USER_SEARCH,
    LDAP_BIND_DN, LDAP_BIND_PW,
)
from database.base import get_session
from database.models import Course, User, GlobalUserRole, CourseRole, UserCourse
from services.i18n import tr
import hashlib
import secrets
import logging
from contextvars import ContextVar

logger = logging.getLogger(__name__)

# ─── Current-user context (e.g. for the LLM debug log) ───────────
# Set by the auth dependencies. Propagates automatically to
# asyncio tasks started from it (import, grading jobs, …), so that every
# LLM call can be attributed to the user who triggered it.
_current_user_id: ContextVar[Optional[int]] = ContextVar("current_user_id", default=None)


def set_current_user_id(user_id: Optional[int]) -> None:
    _current_user_id.set(user_id)


def get_current_user_id() -> Optional[int]:
    return _current_user_id.get()

# ─── Password hashing (SHA-256 + salt, no passlib needed) ─────
def hash_password(password: str) -> str:
    """Hashes a password with SHA-256 + random salt.
    Format: sha256${salt}${hash}
    """
    salt = secrets.token_hex(16)
    hashed = hashlib.sha256((salt + password).encode()).hexdigest()
    return f"sha256${salt}${hashed}"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifies a password against the hash."""
    try:
        _, salt, stored_hash = hashed_password.split("$")
    except ValueError:
        return False
    computed = hashlib.sha256((salt + plain_password).encode()).hexdigest()
    return secrets.compare_digest(computed, stored_hash)


# ─── JWT Token ──────────────────────────────────────────────────

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """
    Creates a JWT token.
    
    Important: 'sub' MUST be a string (pyjwt >= 2.0 requirement).
    """
    to_encode = data.copy()
    # pyjwt >= 2.0: 'sub' must be str
    if "sub" in to_encode and not isinstance(to_encode["sub"], str):
        to_encode["sub"] = str(to_encode["sub"])
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update({"exp": expire})
    import jwt
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def set_auth_cookie(response, token: str) -> None:
    """Session-Cookie setzen (Laufzeit = Token-Laufzeit)."""
    response.set_cookie(
        key="access_token", value=token,
        httponly=not DEBUG, secure=not DEBUG, samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60, path="/",
    )


SESSION_REFRESH_AFTER_S = 3600  # Sliding session: renew token at most once per hour


def refreshed_token(token: str) -> Optional[str]:
    """Sliding session: new token if the valid token is older than 1 h.

    Only normal session tokens (sub + username) — special tokens
    (e.g. preview tickets with 'pv') are never extended.
    """
    payload = decode_access_token(token)
    if not payload or not payload.get("sub") or set(payload) - {"sub", "username", "exp"}:
        return None
    age = ACCESS_TOKEN_EXPIRE_MINUTES * 60 - (payload["exp"] - time.time())
    if age < SESSION_REFRESH_AFTER_S:
        return None
    return create_access_token({"sub": payload["sub"], "username": payload.get("username")})


def decode_access_token(token: str) -> Optional[dict]:
    """
    Decodes a JWT token.
    Returns a dict with the payload, or None for an invalid token.
    """
    import jwt
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        # 'sub' comes back as a string, convert to int
        if "sub" in payload:
            try:
                payload["sub"] = int(payload["sub"])
            except (ValueError, TypeError):
                pass
        return payload
    except jwt.ExpiredSignatureError:
        return None
    except jwt.PyJWTError:
        return None


# ─── Login Logic ────────────────────────────────────────────────

async def authenticate_user(
    username: str,
    password: str,
    session: Session = Depends(get_session),
    use_ldap: bool = False,
    ldap_server: Optional[str] = None,
    ldap_base_dn: Optional[str] = None,
    ldap_bind_dn: Optional[str] = None,
    ldap_bind_pw: Optional[str] = None,
    ldap_user_search: Optional[str] = None,
) -> Optional[User]:
    """
    Authenticates a user via DB OR LDAP.
    Returns the user, or None on failure.

    With LDAP enabled: if the user does not exist in the DB, it is created
    automatically when LDAP auth succeeds (without password_hash, i.e. the
    user must always log in via LDAP afterwards).
    """
    # 1. Load user from DB
    # exact match, otherwise case-insensitive (LDAP bind ignores case → otherwise duplicate accounts)
    from services.username_service import find_user_by_username
    user = find_user_by_username(session, username)

    if not user:
        if use_ldap:
            # LDAP-Auth versuchen — falls erfolgreich, User in DB erstellen
            user_dn = try_ldap_auth(
                username, password,
                ldap_server=ldap_server,
                ldap_base_dn=ldap_base_dn,
                ldap_bind_dn=ldap_bind_dn,
                ldap_bind_pw=ldap_bind_pw,
                ldap_user_search=ldap_user_search,
            )
            if user_dn:
                logger.info(f"[Auth] New LDAP user '{username}' is created in the DB.")
                user = User(
                    username=username,
                    email=f"{username}@ldap",
                    name=username,
                    role=GlobalUserRole.USER,
                    password_hash=None,
                    ldap_dn=user_dn,
                )
                session.add(user)
                session.commit()
                session.refresh(user)
                return user
            else:
                logger.warning(f"[Auth] LDAP-Auth fuer '{username}' fehlgeschlagen.")
                return None
        else:
            logger.warning(f"[Auth] User '{username}' not found in DB.")
            return None

    # 2. Pure SSO accounts (OIDC, without password/LDAP DN): no password login —
    #    otherwise an LDAP account of the same name could take over the account.
    if not user.password_hash and not user.ldap_dn:
        from services.oidc_service import has_identity
        if has_identity(session, user.id):
            logger.warning(f"[Auth] Password login for SSO account '{username}' rejected.")
            return None

    # 3. Auth-Modus waehlen
    if use_ldap and not user.password_hash:
        # LDAP user (no DB password) -> LDAP only
        user_dn = try_ldap_auth(
            user.username, password,
            ldap_server=ldap_server,
            ldap_base_dn=ldap_base_dn,
            ldap_bind_dn=ldap_bind_dn,
            ldap_bind_pw=ldap_bind_pw,
            ldap_user_search=ldap_user_search,
        )
        if user_dn and user.ldap_dn != user_dn:
            # DN changed (e.g. user moved in LDAP)
            user.ldap_dn = user_dn
            session.add(user)
            session.commit()
        return user if user_dn else None
    else:
        # DB-User (hat password_hash) -> DB-Auth
        return authenticate_db(user, password)


def authenticate_db(user: User, password: str) -> Optional[User]:
    """DB-Auth: bcrypt password hash"""
    if not user.password_hash:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


def try_ldap_auth(
    username: str,
    password: str,
    ldap_server: Optional[str] = None,
    ldap_base_dn: Optional[str] = None,
    ldap_bind_dn: Optional[str] = None,
    ldap_bind_pw: Optional[str] = None,
    ldap_user_search: Optional[str] = None,
) -> Optional[str]:
    """
    LDAP auth with ldap3: bind with service account, search user, then authenticate user DN + password.

    Returns the user_dn if auth succeeded, otherwise None.
    (No DB user required — suitable for automatic registration.)

    If course-specific parameters were passed, they are used.
    Otherwise falls back to the global LDAP config from .env.
    """
    from ldap3 import Server, Connection, SUBTREE, ALL

    # Course-specific settings or global config
    server = ldap_server or LDAP_SERVER
    base_dn = ldap_base_dn or LDAP_BASE_DN
    bind_dn = ldap_bind_dn or LDAP_BIND_DN
    bind_pw = ldap_bind_pw or LDAP_BIND_PW
    search_filter = ldap_user_search or LDAP_USER_SEARCH

    if not server:
        logger.error("[LDAP] Kein Server konfiguriert.")
        return None

    try:
        # 1. Server-Verbindung (ohne TLS-Verifikation fuer Dev; fuer Prod: tls=Tls(validate=ssl.CERT_REQUIRED))
        ldap_conn = None
        try:
            ldap_server_obj = Server(server, get_info=ALL)
            # First connect with bind DN (service account)
            if bind_dn and bind_pw:
                logger.info(f"[LDAP] Bind as service account: {bind_dn}")
                ldap_conn = Connection(ldap_server_obj, user=bind_dn, password=bind_pw, auto_bind=True)
            else:
                logger.info("[LDAP] Anonymous bind (no bind DN configured)")
                ldap_conn = Connection(ldap_server_obj, auto_bind=True)
        except Exception as e:
            logger.error(f"[LDAP] Bind with service account failed: {e}")
            return None

        # 2. Search user in LDAP
        user_filter = search_filter.format(username=username)
        logger.info(f"[LDAP] Searching user '{username}' with filter '{user_filter}' in {base_dn}")

        result = ldap_conn.search(base_dn, user_filter, search_scope=SUBTREE)
        entries = ldap_conn.entries

        if not result or not entries:
            logger.error(f"[LDAP] User '{username}' not found.")
            ldap_conn.unbind()
            return None

        # ldap3: entry_dn returns the DN (also for AD)
        user_dn = entries[0].entry_dn
        logger.info(f"[LDAP] Gefunden: {user_dn}")

        ldap_conn.unbind()

        # 3. Mit User-DN + Passwort binden
        try:
            ldap_server_obj2 = Server(server, get_info=ALL)
            user_conn = Connection(ldap_server_obj2, user=user_dn, password=password, auto_bind=True)
        except Exception as e:
            logger.error(f"[LDAP] Ungueltige Credentials fuer '{username}': {e}")
            return None

        logger.info(f"[LDAP] Login erfolgreich fuer '{username}'")
        user_conn.unbind()

        return user_dn
    except ImportError:
        logger.error("[LDAP] Module 'ldap3' not installed.")
        return None
    except Exception as e:
        logger.error(f"[LDAP] Error during auth for '{username}': {e}")
        return None


# ─── RBAC Middleware / Dependencies ─────────────────────────────


async def get_current_user(
    request: Request,
    session: Session = Depends(get_session),
) -> User:
    """
    Reads the JWT from the cookie, decodes it, loads the user from the DB.
    Used as a dependency in all protected routes.
    """
    token = request.cookies.get("access_token")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=tr("Not authenticated. Please log in."),
        )
    
    payload = decode_access_token(token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=tr("Invalid or expired token."),
        )
    
    user_id: int = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail=tr("Invalid token."))
    
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(status_code=401, detail=tr("User not found."))
    
    set_current_user_id(user.id)
    return user


async def get_optional_user(
    request: Request,
    session: Session = Depends(get_session),
) -> Optional[User]:
    """Like get_current_user, but None instead of 401 (endpoints with guest access, see slide_invite_service)."""
    token = request.cookies.get("access_token")
    payload = decode_access_token(token) if token else None
    user = session.get(User, payload.get("sub")) if payload and payload.get("sub") else None
    if user:
        set_current_user_id(user.id)
    return user


def can_create_courses(user: User) -> bool:
    """May create/duplicate courses: global role ADMIN or STAFF."""
    return user.role in (GlobalUserRole.ADMIN, GlobalUserRole.STAFF)


def require_global_admin(*, allow_staff: bool = False):
    """
    Dependency factory: checks whether the user is a global ADMIN
    (with allow_staff=True also STAFF, e.g. for creating courses).
    
    Usage:
        @router.get("/admin/stuff")
        async def admin_stuff(user: User = Depends(require_global_admin())):
    """
    async def role_check(
        request: Request,
        session: Session = Depends(get_session),
    ) -> User:
        # Manueler Auth-Check (get_current_user braucht Request)
        token = request.cookies.get("access_token")
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=tr("Not authenticated."),
            )
        
        payload = decode_access_token(token)
        if not payload:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=tr("Invalid or expired token."),
            )
        
        user_id: int = payload.get("sub")
        user = session.get(User, user_id)
        if not user:
            raise HTTPException(status_code=401, detail=tr("User not found."))
        
        if not (user.role == GlobalUserRole.ADMIN or (allow_staff and can_create_courses(user))):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=tr("Access denied. Administrators only.") if not allow_staff
                else tr("Access denied. Lecturers (staff) and administrators only."),
            )
        
        set_current_user_id(user.id)
        return user
    return role_check


_COURSE_ID_CACHE = {}


def require_course_access(*allowed_roles: CourseRole):
    """
    Dependency factory: checks course membership + role in the course.
    
    The course_id is extracted automatically from the URL path (e.g. /courses/{course_id}/...).
    No manual parameter needed!
    
    Global admin always has access to all courses.
    
    Usage:
        @router.get("/courses/{course_id}/tasks")
        async def list_tasks(
            course_id: int,
            session: Session = Depends(get_session),
            user: User = Depends(require_course_access(CourseRole.PROF, CourseRole.TUTOR)),
        ):
    """
    async def course_check(
        request: Request,
        user: User = Depends(get_current_user),
        session: Session = Depends(get_session),
    ) -> tuple[User, int]:
        # Extract course_id from path parameters
        course_id = request.path_params.get("course_id")
        if course_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=tr("No course_id found in the path."),
            )
        course_id = int(course_id)

        # The course must exist: stale pages must not write into deleted
        # courses (otherwise orphaned rows arise that move into a new course
        # on ID reuse).
        if session.get(Course, course_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=tr("Course not found (probably deleted). Please reload the page."),
            )

        # Global admin has access everywhere
        if user.role == GlobalUserRole.ADMIN:
            return user, course_id
        
        # Check whether the user is a member of the course
        statement = (
            select(UserCourse)
            .where(UserCourse.user_id == user.id)
            .where(UserCourse.course_id == course_id)
        )
        membership = session.exec(statement).first()
        
        if not membership:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=tr("You are not a member of this course."),
            )
        
        if membership.role_in_course not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=tr("Access denied. Your role in the course: {role}", role=membership.role_in_course.value),
            )
        
        return user, course_id
    return course_check

def global_role_label(user: User) -> str:
    """Display of the global role (header/dashboard): Admin, Staff or User."""
    return {GlobalUserRole.ADMIN: "Admin", GlobalUserRole.STAFF: "Staff"}.get(user.role, "User")
