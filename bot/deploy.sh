#!/bin/bash
# Деплой fact-first workout-bot на EU VPS.

set -euo pipefail

SERVER="root@89.127.216.143"
REMOTE="/opt/workout-bot"
LOCAL_DIR="/Users/vladimir/Developer/workout-tracker/bot"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "→ Резервная копия и загрузка во временные файлы..."
ssh "$SERVER" "set -e; mkdir -p '$REMOTE/logs'; if [ -f '$REMOTE/fact_bot.py' ]; then cp '$REMOTE/fact_bot.py' '$REMOTE/fact_bot.py.bak-$STAMP'; fi; if [ -f '$REMOTE/workout_parser.py' ]; then cp '$REMOTE/workout_parser.py' '$REMOTE/workout_parser.py.bak-$STAMP'; fi; if [ -f '$REMOTE/backfill_fact_details.py' ]; then cp '$REMOTE/backfill_fact_details.py' '$REMOTE/backfill_fact_details.py.bak-$STAMP'; fi; if [ -f '$REMOTE/packages.py' ]; then cp '$REMOTE/packages.py' '$REMOTE/packages.py.bak-$STAMP'; fi; if [ -f '$REMOTE/requirements.txt' ]; then cp '$REMOTE/requirements.txt' '$REMOTE/requirements.txt.bak-$STAMP'; fi; if [ -f /etc/systemd/system/workout-bot.service ]; then cp /etc/systemd/system/workout-bot.service /etc/systemd/system/workout-bot.service.bak-$STAMP; fi"
cat "$LOCAL_DIR/fact_bot.py" | ssh "$SERVER" "cat > '$REMOTE/fact_bot.py.new'"
cat "$LOCAL_DIR/workout_parser.py" | ssh "$SERVER" "cat > '$REMOTE/workout_parser.py.new'"
cat "$LOCAL_DIR/backfill_fact_details.py" | ssh "$SERVER" "cat > '$REMOTE/backfill_fact_details.py.new'"
cat "$LOCAL_DIR/packages.py" | ssh "$SERVER" "cat > '$REMOTE/packages.py.new'"
cat "$LOCAL_DIR/requirements.txt" | ssh "$SERVER" "cat > '$REMOTE/requirements.txt.new'"
cat "$LOCAL_DIR/workout-bot.service" | ssh "$SERVER" "cat > /etc/systemd/system/workout-bot.service.new"

echo "→ Проверка Python и установка зависимостей..."
ssh "$SERVER" "set -e; '$REMOTE/venv/bin/python3' -m py_compile '$REMOTE/fact_bot.py.new' '$REMOTE/workout_parser.py.new' '$REMOTE/backfill_fact_details.py.new' '$REMOTE/packages.py.new'; mv '$REMOTE/fact_bot.py.new' '$REMOTE/fact_bot.py'; mv '$REMOTE/workout_parser.py.new' '$REMOTE/workout_parser.py'; mv '$REMOTE/backfill_fact_details.py.new' '$REMOTE/backfill_fact_details.py'; mv '$REMOTE/packages.py.new' '$REMOTE/packages.py'; mv '$REMOTE/requirements.txt.new' '$REMOTE/requirements.txt'; mv /etc/systemd/system/workout-bot.service.new /etc/systemd/system/workout-bot.service; '$REMOTE/venv/bin/pip' install -q -r '$REMOTE/requirements.txt'"

echo "→ Перезапуск..."
ssh "$SERVER" "set -e; systemctl daemon-reload; systemctl enable workout-bot; systemctl restart workout-bot; systemctl is-active workout-bot"

echo "✅ workout-bot и Apple Health → Atlas сверка развёрнуты"
