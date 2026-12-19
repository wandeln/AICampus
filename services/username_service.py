"""Username-Regeln und -Suche (case-insensitiv eindeutig).

Neue Usernamen: 2–30 Zeichen, beginnt mit Buchstabe, erlaubt sind Buchstaben,
Ziffern, '.', '_' und '-' ('.'/'-' nicht am Ende, kein '..'). Bestehende
Accounts (auch mit Leerzeichen/@) bleiben unverändert; LDAP-Namen werden
übernommen wie geliefert.

Groß-/Kleinschreibung: Es gibt Alt-Duplikate (z. B. 'max1' und 'Max1'), daher
sucht `find_user_by_username` erst exakt und erst dann case-insensitiv.
"""

import re
from typing import Optional

from sqlalchemy import func
from sqlmodel import Session, select

from database.models import User
from services.i18n import N_, tr

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,28}[A-Za-z0-9_]$")
# Username, der als Markdown-Verweis (@username / @profile:username) erkannt wird —
# Parität zu markdown-renderer.js ('.'/'-' nicht am Ende)
MENTION_RE = re.compile(r"[A-Za-z0-9_.-]*[A-Za-z0-9_]")
USERNAME_RULE = N_(
    "Username: 2–30 characters, starting with a letter; allowed are letters, "
    "digits, '.', '_' and '-' ('.' and '-' not at the end, no '..')."
)


# Markdown-Befehle ohne Doppelpunkt (@endbox, @startcolumn-2 …): Usernamen, die
# damit BEGINNEN, sind gesperrt — die Befehls-Regexe haben keine Wortgrenze.
# Neue Markdown-Befehle bekommen immer einen Doppelpunkt (@kind:…).
RESERVED_PREFIXES = ("startbox", "endbox", "startcolumn", "nextcolumn", "endcolumn")


def username_error(username: str) -> Optional[str]:
    """Fehlermeldung, falls der Username nicht den Regeln für NEUE Accounts entspricht."""
    if not USERNAME_RE.match(username) or ".." in username:
        return tr(USERNAME_RULE)
    if username.lower().startswith(RESERVED_PREFIXES):
        return tr("Usernames starting with {prefixes} are reserved.", prefixes=", ".join(RESERVED_PREFIXES))
    return None


def find_user_by_username(session: Session, username: str) -> Optional[User]:
    """Exakter Treffer, sonst case-insensitiv (bei mehreren: kleinste ID)."""
    user = session.exec(select(User).where(User.username == username)).first()
    if user:
        return user
    return session.exec(
        select(User)
        .where(func.lower(User.username) == username.lower())
        .order_by(User.id)  # type: ignore[arg-type]
    ).first()


def username_taken(session: Session, username: str) -> bool:
    """Eindeutigkeit für Neuanlage: case-insensitiv."""
    return session.exec(
        select(User.id).where(func.lower(User.username) == username.lower())
    ).first() is not None


def sanitize_username(base: str) -> str:
    """Freitext (z. B. OIDC-Claim) → regelkonformer Username-Stamm (ohne Eindeutigkeit)."""
    base = base.split("@")[0]
    base = re.sub(r"[^A-Za-z0-9._-]", "", base)
    base = re.sub(r"\.{2,}", ".", base)
    base = re.sub(r"^[^A-Za-z]+", "", base)[:26].rstrip(".-")
    if len(base) < 2 or base.lower().startswith(RESERVED_PREFIXES):
        return "user"
    return base
