"""Warnungen für die Admin-Konsole: billige, rein lesende Betriebs-Checks.

`collect()` läuft bei jedem Aufruf von /admin (nur stat/Datei-Tail, keine
DB, kein Netz). Neue Prüfung = neue Funktion in `_CHECKS`, die eine Liste
von `(level, title, detail)` liefert (level: "critical" | "warning").
"""

import logging
import os
import shutil
import time

from config import BASE_DIR, DEBUG, PUBLIC_DOMAIN, SECRET_KEY
from services.i18n import tr
from services.retention import BACKUP_MARKER, MAX_BACKUP_AGE_S, PURGE_LOG

logger = logging.getLogger(__name__)

DATA = BASE_DIR / "data"


def _last_backup(seconds: float) -> str:
    hours = seconds / 3600
    if hours < 48:
        return tr("Last successful backup {n} hours ago", n=f"{hours:.0f}")
    return tr("Last successful backup {n} days ago", n=f"{hours / 24:.0f}")


def _backup() -> list:
    if not os.getenv("BACKUP_REPO"):
        return [("warning", tr("No backup configured"),
                 tr("BACKUP_REPO is missing in .env — no automatic backup is running (docs/installation.md §6)."))]
    if not BACKUP_MARKER.is_file():
        return [("critical", tr("No successful backup recorded yet"),
                 tr("The success marker is missing — check the backup log (deploy/aicampus-backup.sh)."))]
    age = time.time() - BACKUP_MARKER.stat().st_mtime
    if age < MAX_BACKUP_AGE_S:
        return []
    return [("critical" if age > 2 * MAX_BACKUP_AGE_S else "warning",
             _last_backup(age),
             tr("The nightly backup did not complete (snapshot, check or cleanup) — "
                "check the backup log. Trash cleanup is paused until then."))]


def _disk() -> list:
    usage = shutil.disk_usage(DATA)
    free_gb, free_pct = usage.free / 1e9, 100 * usage.free / usage.total
    if free_gb >= 20 and free_pct >= 10:
        return []
    return [("critical" if free_gb < 5 or free_pct < 3 else "warning",
             tr("Low free disk space: {gb} GB ({pct} %)", gb=f"{free_gb:.0f}", pct=f"{free_pct:.0f}"),
             tr("Affects data/ (database, media, submissions, workspaces)."))]


def _trash_purge() -> list:
    if not PURGE_LOG.is_file():
        return []
    with PURGE_LOG.open("rb") as f:
        f.seek(max(0, PURGE_LOG.stat().st_size - 20000))
        last_run = f.read().decode("utf-8", "replace").rsplit("\n=== ", 1)[-1]
    if "FEHLER" not in last_run and "Traceback" not in last_run:
        return []
    return [("warning", tr("Trash cleanup reports errors"),
             tr("The last run could not delete everything — details in data/retention.log."))]


def _config() -> list:
    out = []
    if DEBUG and PUBLIC_DOMAIN:
        out.append(("critical", tr("DEBUG is active in production"),
                    tr("Session cookies are set without Secure/HttpOnly and the API docs are public — set DEBUG=false.")))
    if SECRET_KEY == "dev-secret-change-me-in-production":
        out.append(("critical", tr("SECRET_KEY is the default value"),
                    tr("Logins can be forged with it — set SECRET_KEY in .env.")))
    return out


_CHECKS = (_backup, _disk, _trash_purge, _config)


def collect() -> list[dict]:
    """Aktuelle Warnungen, kritische zuerst. Leer = alles in Ordnung."""
    found = []
    for check in _CHECKS:
        try:
            found += check()
        except Exception as e:  # noqa: BLE001 — eine kaputte Prüfung darf /admin nicht brechen
            logger.warning("Admin-Warnung %s fehlgeschlagen: %s", check.__name__, e)
            found.append(("warning", tr("Check {name} failed", name=check.__name__.lstrip('_')), str(e)))
    found.sort(key=lambda w: w[0] != "critical")
    return [{"level": level, "title": title, "detail": detail} for level, title, detail in found]
