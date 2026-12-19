#!/usr/bin/env bash
# AICampus daily backup via restic (run via cron, see docs/installation.md §6)
#
# Backs up: data/ (without the live SQLite DB) + .env
# The DB is first copied online-consistently to data/.backup_staging/
# (WAL mode → never back up the live files directly).
#
# Configuration in .env: BACKUP_REPO, BACKUP_PASSWORD
set -euo pipefail

# cron has a minimal PATH — make tools reliably available
export PATH="/home/wandel/anaconda3/bin:/home/wandel/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RESTIC_BIN="/home/wandel/bin/restic"
LOCK_FILE="/home/wandel/backups/aicampus/backup.lock"
CONSISTENT_DB="$PROJECT_DIR/data/.backup_staging/aicampus-consistent.db"

cd "$PROJECT_DIR"

# Prevent parallel runs (e.g. manual + cron)
exec 200>"$LOCK_FILE"
flock -n 200 || { echo "Backup läuft bereits — Abbruch."; exit 0; }

# Parse config keys from .env (no source — robust against special characters)
BACKUP_REPO="$(grep -E '^BACKUP_REPO=' .env | tail -1 | cut -d= -f2-)"
BACKUP_PASSWORD="$(grep -E '^BACKUP_PASSWORD=' .env | tail -1 | cut -d= -f2-)"
[ -n "$BACKUP_REPO" ] && [ -n "$BACKUP_PASSWORD" ] || { echo "FEHLER: BACKUP_REPO / BACKUP_PASSWORD fehlen in .env"; exit 1; }

export RESTIC_REPOSITORY="$BACKUP_REPO"
export RESTIC_PASSWORD="$BACKUP_PASSWORD"

echo "=== $(date -Is) AICampus-Backup Start ==="

# 1. Online-consistent DB copy (without stopping the app)
mkdir -p "$PROJECT_DIR/data/.backup_staging"
sqlite3 "$PROJECT_DIR/data/aicampus.db" ".backup '$CONSISTENT_DB'"

# Remove orphaned restic locks of aborted runs (stale locks only; real
# parallel runs are prevented by the flock above) — otherwise check/forget fail permanently.
"$RESTIC_BIN" unlock

# 2. Backup (live DB files stay out, the consistent copy is in)
"$RESTIC_BIN" backup data .env \
  --exclude aicampus.db \
  --exclude aicampus.db-wal \
  --exclude aicampus.db-shm \
  --tag aicampus

# 3. Plausibility check (reads 5 % of the repo data)
"$RESTIC_BIN" check --read-data-subset=5%

# 4. Retention: 14 daily + 4 weekly (~35 days)
"$RESTIC_BIN" forget --tag aicampus --keep-daily 14 --keep-weekly 4 --prune

# 5. Success marker: the app's trash purge only runs after a successful backup
touch "$PROJECT_DIR/data/.backup_staging/last-success"

echo "=== $(date -Is) AICampus-Backup fertig ==="
