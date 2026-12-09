"""
Aufbewahrungsfristen (Löschkonzept, s. docs/datenschutz/): täglicher Job.

- Seitenaufrufe / MCP-Events: analytics.RETENTION_DAYS (24 Monate)
- Papierkorb: endgültige Löschung nach TRASH_RETENTION_DAYS (90 Tage) über
  scripts/purge_trash.py — NUR wenn das nächtliche Backup erfolgreich war
  (Marker von deploy/aicampus-backup.sh, < 26 h alt).
  TRASH_AUTO_PURGE (.env): "off" | "dry-run" (Default, nur protokollieren) | "on".
- Ad-hoc-DB-Kopien (vor Migrationen angelegt): Löschung nach DB_COPY_RETENTION_DAYS
  (30 Tage; danach noch ~5 Wochen im restic-Backup). Nur explizit benannte
  Muster; die Live-DB und die Backup-Staging-Kopie sind hart ausgeschlossen.
  Gleicher Schalter (TRASH_AUTO_PURGE) und gleiche Backup-Bedingung wie der Papierkorb.
Protokoll: data/retention.log
"""

import logging
import re
import subprocess
import sys
import time
from datetime import datetime

from config import BASE_DIR, TRASH_AUTO_PURGE, TRASH_RETENTION_DAYS
from services import analytics

logger = logging.getLogger(__name__)

DATA = BASE_DIR / "data"
BACKUP_MARKER = DATA / ".backup_staging" / "last-success"
PURGE_LOG = DATA / "retention.log"
MAX_BACKUP_AGE_S = 26 * 3600
DB_COPY_RETENTION_DAYS = 30

# Ad-hoc-Kopien (Pfad relativ zu data/) — NUR diese Muster werden je gelöscht
_DB_COPY = re.compile(
    r"^(backup_before_[\w-]+|backups/[\w.-]+|aicampus\.pre-[\w-]+|\.backup_staging/aicampus-before-[\w-]+)"
    r"\.db(-wal|-shm)?$"
)
# Niemals anfassen (Live-DB + konsistente Kopie für restic)
_PROTECTED = {"aicampus.db", "aicampus.db-wal", "aicampus.db-shm",
              ".backup_staging/aicampus-consistent.db"}


def _backup_fresh() -> bool:
    return BACKUP_MARKER.is_file() and time.time() - BACKUP_MARKER.stat().st_mtime < MAX_BACKUP_AGE_S


def old_db_copies() -> list:
    """Ad-hoc-DB-Kopien älter als DB_COPY_RETENTION_DAYS (nur erlaubte Muster)."""
    cutoff = time.time() - DB_COPY_RETENTION_DAYS * 86400
    out = []
    for f in [*DATA.glob("*.db*"), *DATA.glob("backups/*.db*"), *DATA.glob(".backup_staging/*.db*")]:
        rel = f.relative_to(DATA).as_posix()
        if rel in _PROTECTED or not _DB_COPY.match(rel) or not f.is_file():
            continue
        if f.stat().st_mtime < cutoff:
            out.append(f)
    return sorted(out)


def _purge_db_copies(mode: str, log) -> None:
    files = old_db_copies()
    log.write(f"-- DB-Kopien älter als {DB_COPY_RETENTION_DAYS} Tage: {len(files)}\n")
    for f in files:
        log.write(f"  {'[DRY-RUN] ' if mode == 'dry-run' else ''}{f.relative_to(DATA)}\n")
        if mode == "on":
            f.unlink()


def purge_trash() -> None:
    mode = TRASH_AUTO_PURGE
    if mode not in ("dry-run", "on"):
        return
    with PURGE_LOG.open("a") as log:
        log.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M} Papierkorb + DB-Kopien ({mode}, > {TRASH_RETENTION_DAYS} Tage) ===\n")
        if not _backup_fresh():
            log.write("Übersprungen: kein erfolgreiches Backup in den letzten 26 h.\n")
            logger.warning("Papierkorb-Purge übersprungen: Backup nicht aktuell")
            return
        cmd = [sys.executable, str(BASE_DIR / "scripts" / "purge_trash.py"),
               "--older-than", str(TRASH_RETENTION_DAYS), "--yes"]
        if mode == "dry-run":
            cmd.append("--dry-run")
        r = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=3600)
        log.write(r.stdout + r.stderr)
        _purge_db_copies(mode, log)
        if r.returncode:
            logger.warning("Papierkorb-Purge mit Fehlern beendet (s. %s)", PURGE_LOG)


def retention_loop(interval: float = 24 * 3600) -> None:
    """Thread (Start in main.lifespan): erster Lauf nach 1 h, dann täglich."""
    time.sleep(3600)
    while True:
        for job in (analytics.prune_old, purge_trash):
            try:
                job()
            except Exception as e:  # noqa: BLE001
                logger.warning("Retention-Job %s fehlgeschlagen: %s", job.__name__, e)
        time.sleep(interval)
