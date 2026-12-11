#!/bin/bash
# Деплой fact-first workout-bot на EU VPS.
#
# Файлы берутся из каталога этого скрипта, поэтому запускай его из рабочего
# дерева с актуальной версией (обычно `master`: он совпадает с production).
# После загрузки сверяются SHA-256, чтобы не перезапустить службу со старым
# или чужим файлом.

set -euo pipefail

# При блокировке прямого SSH используй алиас из ~/.ssh/config:
# WORKOUT_BOT_SSH_TARGET=eu-via-ct bash bot/deploy.sh
SERVER="${WORKOUT_BOT_SSH_TARGET:-root@89.127.216.143}"
REMOTE="/opt/workout-bot"
LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
COMMIT="$(git -C "$LOCAL_DIR/.." rev-parse --short HEAD 2>/dev/null || echo unknown)"
FILES=(fact_bot.py workout_parser.py exercise_catalog.py backfill_fact_details.py packages.py RELEASE_NOTE)

echo "→ Локальный коммит: $COMMIT"
if [ -n "$(git -C "$LOCAL_DIR/.." status --porcelain -- bot 2>/dev/null)" ]; then
    echo "⚠️  В bot/ есть незакоммиченные изменения: деплоится рабочее дерево."
fi

echo "→ Резервная копия и загрузка во временные файлы..."
ssh "$SERVER" "set -e; mkdir -p '$REMOTE/logs'; for f in fact_bot.py workout_parser.py exercise_catalog.py backfill_fact_details.py packages.py requirements.txt RELEASE_NOTE; do if [ -f $REMOTE/\$f ]; then cp $REMOTE/\$f $REMOTE/\$f.bak-$STAMP; fi; done; if [ -f /etc/systemd/system/workout-bot.service ]; then cp /etc/systemd/system/workout-bot.service /etc/systemd/system/workout-bot.service.bak-$STAMP; fi"
for f in "${FILES[@]}"; do
    cat "$LOCAL_DIR/$f" | ssh "$SERVER" "cat > '$REMOTE/$f.new'"
done
cat "$LOCAL_DIR/requirements.txt" | ssh "$SERVER" "cat > '$REMOTE/requirements.txt.new'"
cat "$LOCAL_DIR/workout-bot.service" | ssh "$SERVER" "cat > /etc/systemd/system/workout-bot.service.new"

echo "→ Проверка Python и установка зависимостей..."
ssh "$SERVER" "set -e; '$REMOTE/venv/bin/python3' -m py_compile '$REMOTE/fact_bot.py.new' '$REMOTE/workout_parser.py.new' '$REMOTE/exercise_catalog.py.new' '$REMOTE/backfill_fact_details.py.new' '$REMOTE/packages.py.new'; for f in fact_bot.py workout_parser.py exercise_catalog.py backfill_fact_details.py packages.py requirements.txt RELEASE_NOTE; do mv $REMOTE/\$f.new $REMOTE/\$f; done; mv /etc/systemd/system/workout-bot.service.new /etc/systemd/system/workout-bot.service; '$REMOTE/venv/bin/pip' install -q -r '$REMOTE/requirements.txt'"

echo "→ Сверка SHA-256..."
for f in fact_bot.py workout_parser.py exercise_catalog.py RELEASE_NOTE; do
    local_sum="$(shasum -a 256 "$LOCAL_DIR/$f" | awk '{print $1}')"
    remote_sum="$(ssh "$SERVER" "sha256sum '$REMOTE/$f'" | awk '{print $1}')"
    if [ "$local_sum" != "$remote_sum" ]; then
        echo "❌ $f: локальный $local_sum, на сервере $remote_sum"
        exit 1
    fi
done

echo "→ Перезапуск..."
ssh "$SERVER" "set -e; systemctl daemon-reload; systemctl enable workout-bot; systemctl restart workout-bot; systemctl is-active workout-bot"

echo "✅ workout-bot и Apple Health → Atlas сверка развёрнуты (коммит $COMMIT)"
