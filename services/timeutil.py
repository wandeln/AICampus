"""
Central time helpers: UTC serialization + campus zone for deadlines.

Convention:
- The DB stores naive UTC timestamps (the container runs with TZ=UTC).
- ISO-8601 with a zone marker (…Z) is always sent to the client so that
  the browser converts to the user's local time (new Date(iso) in
  the page scripts or [data-ts] elements, see base.html).
- Deadlines are semantically different: they are entered locally
  (PROF browser / MCP agent) and are often stored without a zone marker.
  Naive deadline strings are interpreted in the campus zone (config.CAMPUS_TIMEZONE);
  when saving, they are converted to a UTC instant (…Z).
"""

from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import config
from services.i18n import tr


def utc_iso(dt: Optional[datetime]) -> Optional[str]:
    """datetime → ISO-8601 in UTC with Z.

    naive = UTC (our DB format), aware = converted to UTC.
    None → None.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def find_zone(name: str) -> ZoneInfo:
    """IANA name → zone; ValueError if unknown."""
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # e.g. a path or a directory
        raise ValueError(f"unknown time zone: {name}") from None


def parse_deadline(value: Optional[str]) -> Optional[datetime]:
    """Deadline string → aware UTC datetime.

    Without a zone marker the campus zone applies (this is how deadlines were
    historically entered: local wall clock). Empty value → None.
    Raises ValueError for unparsable strings.
    """
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(config.CAMPUS_TIMEZONE))
    return dt.astimezone(timezone.utc)


def deadline_iso(value: Optional[str]) -> Optional[str]:
    """Normalize a deadline string (ISO-UTC with Z) for output.

    Unparsable/empty values → None or unchanged (defensive).
    """
    if not value:
        return None
    try:
        return utc_iso(parse_deadline(value))
    except (ValueError, KeyError):
        return value


def deadline_expired(value: Optional[str]) -> bool:
    """True if the deadline exists and has already passed (UTC).

    Unparsable values → False (defensive).
    """
    if not value:
        return False
    try:
        dl = parse_deadline(value)
    except (ValueError, KeyError):
        return False
    return datetime.now(timezone.utc) > dl


def deadline_from_local(value: str, tz_name: Optional[str] = None) -> str:
    """Local wall-clock value → ISO-UTC with Z.

    tz_name: IANA zone of the creator (web UI supplies the browser zone);
    if missing = campus zone (MCP path). Raises ValueError (invalid date)
    or KeyError (unknown zone).
    """
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz_name or config.CAMPUS_TIMEZONE))
    return utc_iso(dt.astimezone(timezone.utc))


def campus_date(dt: Optional[datetime], fmt: Optional[str] = None) -> str:
    """Date formatted in the campus zone (naive = UTC); default format per UI language."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(config.CAMPUS_TIMEZONE)).strftime(fmt or tr("%m/%d/%y"))
