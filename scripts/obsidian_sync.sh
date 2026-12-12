#!/bin/bash
# Fetch Atlas workouts.json from server, merge new workouts into Obsidian journal.
# Called by launchd every hour (com.vladimir.workout-obsidian-sync).

SERVER="sync-eu"
SSH_CONFIG="/Users/vladimir/Developer/servers/patches/mac-sync-lt-eu/ssh_config"
REMOTE_JSON="/opt/workout-obsidian/workouts.json"
SCRIPT="$HOME/Developer/workout-tracker/scripts/export_obsidian.py"
PYTHON="/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
LOG="$HOME/Developer/workout-tracker/logs/obsidian_sync.log"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

log "─── Синхронизация ───"

LOCAL_JSON=$(mktemp "${TMPDIR:-/tmp}/workout-obsidian.XXXXXX") || exit "$?"
trap 'rm -f "$LOCAL_JSON"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Передаём импортёру только файл из этой успешной попытки.
rsync -az --timeout=30 -e "/usr/bin/ssh -F $SSH_CONFIG" \
    "$SERVER:$REMOTE_JSON" "$LOCAL_JSON" >> "$LOG" 2>&1
STATUS=$?
if [ "$STATUS" -ne 0 ]; then
    log "❌ rsync JSON завершился с ошибкой (код $STATUS)"
    exit "$STATUS"
fi
if [ ! -s "$LOCAL_JSON" ]; then
    log "❌ пустой файл JSON, импорт пропущен"
    exit 1
fi

"$PYTHON" "$SCRIPT" --from-json "$LOCAL_JSON" >> "$LOG" 2>&1
STATUS=$?
if [ "$STATUS" -eq 0 ]; then
    log "✅ Готово"
else
    log "❌ ошибка импорта (код $STATUS)"
fi
exit "$STATUS"
