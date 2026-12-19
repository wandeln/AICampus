"""Username rules and lookup (case-insensitively unique).

New usernames: 2–30 characters, starting with a letter, allowed are letters,
digits, '.', '_' and '-' ('.'/'-' not at the end, no '..'). Existing
accounts (also with spaces/@) remain unchanged; LDAP names are
taken over as delivered.

Case: there are legacy duplicates (e.g. 'max1' and 'Max1'), therefore
`find_user_by_username` first searches exactly and only then case-insensitively.
"""

import re
from typing import Optional

from sqlalchemy import func
from sqlmodel import Session, select

from database.models import User
from services.i18n import N_, tr

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,28}[A-Za-z0-9_]$")
# Username recognized as a Markdown reference (@username / @profile:username) —
# parity with markdown-renderer.js ('.'/'-' not at the end)
MENTION_RE = re.compile(r"[A-Za-z0-9_.-]*[A-Za-z0-9_]")
USERNAME_RULE = N_(
    "Username: 2–30 characters, starting with a letter; allowed are letters, "
    "digits, '.', '_' and '-' ('.' and '-' not at the end, no '..')."
)


# Markdown commands without a colon (@endbox, @startcolumn-2 …): usernames that
# BEGIN with them are blocked — the command regexes have no word boundary.
# New Markdown commands always get a colon (@kind:…).
RESERVED_PREFIXES = ("startbox", "endbox", "startcolumn", "nextcolumn", "endcolumn")


def username_error(username: str) -> Optional[str]:
    """Error message if the username does not meet the rules for NEW accounts."""
    if not USERNAME_RE.match(username) or ".." in username:
        return tr(USERNAME_RULE)
    if username.lower().startswith(RESERVED_PREFIXES):
        return tr("Usernames starting with {prefixes} are reserved.", prefixes=", ".join(RESERVED_PREFIXES))
    return None


def find_user_by_username(session: Session, username: str) -> Optional[User]:
    """Exact match, otherwise case-insensitive (with several: smallest ID)."""
    user = session.exec(select(User).where(User.username == username)).first()
    if user:
        return user
    return session.exec(
        select(User)
        .where(func.lower(User.username) == username.lower())
        .order_by(User.id)  # type: ignore[arg-type]
    ).first()


def username_taken(session: Session, username: str) -> bool:
    """Uniqueness for new creation: case-insensitive."""
    return session.exec(
        select(User.id).where(func.lower(User.username) == username.lower())
    ).first() is not None


def sanitize_username(base: str) -> str:
    """Free text (e.g. OIDC claim) → rule-compliant username stem (without uniqueness)."""
    base = base.split("@")[0]
    base = re.sub(r"[^A-Za-z0-9._-]", "", base)
    base = re.sub(r"\.{2,}", ".", base)
    base = re.sub(r"^[^A-Za-z]+", "", base)[:26].rstrip(".-")
    if len(base) < 2 or base.lower().startswith(RESERVED_PREFIXES):
        return "user"
    return base
