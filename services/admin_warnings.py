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
from services.retention import BACKUP_MARKER, MAX_BACKUP_AGE_S, PURGE_LOG

logger = logging.getLogger(__name__)

DATA = BASE_DIR / "data"


def _age(seconds: float) -> str:
    hours = seconds / 3600
    return f"{hours:.0f} Stunden" if hours < 48 else f"{hours / 24:.0f} Tagen"


def _backup() -> list:
    if not os.getenv("BACKUP_REPO"):
        return [("warning", "Kein Backup eingerichtet",
                 "BACKUP_REPO fehlt in der .env — es läuft kein automatisches Backup (docs/installation.md §6).")]
    if not BACKUP_MARKER.is_file():
        return [("critical", "Noch kein erfolgreiches Backup vermerkt",
                 "Der Erfolgs-Marker fehlt — Backup-Log prüfen (deploy/aicampus-backup.sh).")]
    age = time.time() - BACKUP_MARKER.stat().st_mtime
    if age < MAX_BACKUP_AGE_S:
        return []
    return [("critical" if age > 2 * MAX_BACKUP_AGE_S else "warning",
             f"Letztes erfolgreiches Backup vor {_age(age)}",
             "Das nächtliche Backup ist nicht vollständig durchgelaufen (Snapshot, Prüfung oder "
             "Aufräumen) — Backup-Log prüfen. Die Papierkorb-Bereinigung pausiert so lange.")]


def _disk() -> list:
    usage = shutil.disk_usage(DATA)
    free_gb, free_pct = usage.free / 1e9, 100 * usage.free / usage.total
    if free_gb >= 20 and free_pct >= 10:
        return []
    return [("critical" if free_gb < 5 or free_pct < 3 else "warning",
             f"Wenig freier Speicherplatz: {free_gb:.0f} GB ({free_pct:.0f} %)",
             "Betrifft data/ (Datenbank, Medien, Einreichungen, Workspaces).")]


def _trash_purge() -> list:
    if not PURGE_LOG.is_file():
        return []
    with PURGE_LOG.open("rb") as f:
        f.seek(max(0, PURGE_LOG.stat().st_size - 20000))
        last_run = f.read().decode("utf-8", "replace").rsplit("\n=== ", 1)[-1]
    if "FEHLER" not in last_run and "Traceback" not in last_run:
        return []
    return [("warning", "Papierkorb-Bereinigung meldet Fehler",
             "Der letzte Lauf konnte nicht alles löschen — Details in data/retention.log.")]


def _config() -> list:
    out = []
    if DEBUG and PUBLIC_DOMAIN:
        out.append(("critical", "DEBUG ist im Produktivbetrieb aktiv",
                    "Session-Cookies werden ohne Secure/HttpOnly gesetzt und die API-Doku ist öffentlich — DEBUG=false setzen."))
    if SECRET_KEY == "dev-secret-change-me-in-production":
        out.append(("critical", "SECRET_KEY ist der Standardwert",
                    "Logins lassen sich damit fälschen — SECRET_KEY in der .env setzen."))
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
            found.append(("warning", f"Prüfung {check.__name__.lstrip('_')} fehlgeschlagen", str(e)))
    found.sort(key=lambda w: w[0] != "critical")
    return [{"level": level, "title": title, "detail": detail} for level, title, detail in found]
