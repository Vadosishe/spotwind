#!/usr/bin/env bash
# Daily SQLite online backup (cron at 04:00 MSK):
#   0 4 * * * /opt/spotwind/scripts/backup_db.sh >> /var/log/spotwind-backup.log 2>&1
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/spotwind}"
DB_PATH="${DB_PATH:-$APP_DIR/wind_data.sqlite3}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/spotwind}"
BACKUP_KEEP="${BACKUP_KEEP:-14}"
DATE_TAG="$(date +%F)"
BACKUP_FILE="$BACKUP_DIR/wind-$DATE_TAG.sqlite3"

mkdir -p "$BACKUP_DIR"

if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$DB_PATH" ".backup '$BACKUP_FILE'"
    # Remove backups older than BACKUP_KEEP copies
    ls -1t "$BACKUP_DIR"/wind-*.sqlite3 2>/dev/null | tail -n +"$((BACKUP_KEEP + 1))" | xargs -r rm -f
else
    PYTHON_BIN="${PYTHON_BIN:-$APP_DIR/venv/bin/python}"
    if [ ! -x "$PYTHON_BIN" ]; then
        PYTHON_BIN="python3"
    fi
    BACKUP_DIR="$BACKUP_DIR" BACKUP_KEEP="$BACKUP_KEEP" DB_PATH="$DB_PATH" "$PYTHON_BIN" "$APP_DIR/scripts/backup_db.py"
fi

# Legacy JSON backup if still present on disk
if [ -f "$APP_DIR/subscribed_chats.json" ]; then
    cp -f "$APP_DIR/subscribed_chats.json" "$BACKUP_DIR/subscribed_chats-$DATE_TAG.json"
    ls -1t "$BACKUP_DIR"/subscribed_chats-*.json 2>/dev/null | tail -n +"$((BACKUP_KEEP + 1))" | xargs -r rm -f
fi
