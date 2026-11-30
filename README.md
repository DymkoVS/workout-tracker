# Workout Tracker

> **Legacy с 30.06.2026.** История импортирована в АТЛАС. Новые тренировки,
> Telegram fact-first запись, email-отчёт и Obsidian-экспорт используют Atlas
> SQLite (`/opt/atlas/data/coach.db`). Этот PostgreSQL-контур хранится для истории.

Personal workout tracking web app with trainer–client roles. Mobile-first, Russian UI.

## Stack

- **Backend:** Go 1.22, [chi](https://github.com/go-chi/chi) router
- **Database:** PostgreSQL 16 (pgx/pgxpool, no ORM)
- **Frontend:** Go `html/template`, [HTMX](https://htmx.org), PWA
- **Deployment:** Docker Compose, Caddy reverse proxy, GitHub Actions CI/CD

## Features

- **Workout logging** — exercises, sets (weight / reps / RPE), notes, media upload
- **Active session** — real-time set tracking during a workout
- **Trainer–client** — trainers manage clients, assign workouts, view progress
- **Exercise catalog** — shared reference list with muscle groups
- **Exercise progress** — per-client history: max weight, sets, volume per session
- **Workout templates** — trainer-owned blueprints applied to any client
- **Analytics** — tonnage trends, personal records, exercise frequency
- **"Start from last"** — pre-fill a new workout from a previous session
- **Gyms** — track which gym each workout was done at

## Local Development

```bash
# Prerequisites: Docker, Go 1.22+

cp .env.example .env        # configure DATABASE_URL if needed

make db                     # start Postgres in Docker
make dev                    # run server on :8080

make seed                   # create initial admin user
make test                   # run tests
```

## Project Structure

```
cmd/server/         entry point — wires dependencies, router
internal/
  config/           env vars
  db/               pgxpool connection
  model/            plain Go structs
  repository/       raw SQL queries (one file per domain)
  handler/          HTTP handlers
  middleware/       RequireAuth, RequireAdmin
  session/          cookie + Postgres session store
migrations/         numbered SQL files (001–008)
web/
  templates/        html/template pages and partials
  static/           PWA manifest, service worker, icons
scripts/            import tools (Obsidian / iCloud journal → DB)
```

Исключение внутри legacy-репозитория: `bot/fact_bot.py` и экспортные скрипты
остаются операционными адаптерами АТЛАСА. Старый `bot/bot.py` сохранён только для
отката и не запускается systemd-сервисом.

### Рабочий Telegram-адаптер

`bot/fact_bot.py` выполняет две независимые задачи:

1. просит выбрать спортсмена для каждого сообщения, затем показывает дату,
   зал и разбор по справочнику АТЛАСА. По подтверждению сохраняет разобранные
   подходы или только факт. Полный исходный текст передаётся в POST /api/import/fact;
2. каждые 15 минут читает `/opt/apple-health/data/health.db` в read-only режиме
   и передаёт силовые Apple Watch в `POST /api/import/health-workout`.

Сверка включена с `2026-09-01`. Учитываются только
`traditionalStrengthTraining` и `functionalStrengthTraining`; разминка
`running` игнорируется. Если через 120 минут после силовой нет единственной
выполненной тренировки АТЛАСА на эту дату, бот присылает одно напоминание.
Состояние отправленных напоминаний хранится атомарно вне git.

Парсер `bot/workout_parser.py` работает без AI. Он распознаёт ясные подходы
и показывает строки, которые не удалось разобрать; сохранение с подходами при
таких строках требует отдельного подтверждения. Диапазон повторов записывается
нижней границей с пометкой, диапазон веса и условные единицы («кубики»,
«плюхи») остаются без числовой подстановки. «Рубль» в жимах — блин 1 кг,
вес хранится на одну сторону (`2,5 + руб` → 3,5 кг). Названные компоненты
суперсета могут попасть в подходы по отдельности, связь между ними остаётся
в исходном тексте. Знак умножения принимается в вариантах `×`, `x`, `Х`, `*`,
`·`, `•`, `✕`: Telegram-тексты приходят с разными раскладками.

Справочник `bot/exercise_catalog.py` общий для бота и backfill. В него входят
классифицированные упражнения, алиасы и чистые неклассифицированные записи
(`kind=''`, их создаёт импорт АТЛАСА) — иначе упражнение, один раз сохранённое
из Telegram, в следующий раз уже не распознавалось бы. Строки с числами
(«жим … 15-12-10-10») и заголовки суперсетов в справочник не попадают.

Пометка «Ольга» служит подсказкой при выборе спортсмена. Каждый черновик
привязан к исходному сообщению. АТЛАС просит выбрать и подтвердить конкретный
план или дополнение выполненной сессии. После сохранения бот спрашивает
«с тренером?» для обоих спортсменов; пакеты учитываются раздельно, списание
требует совпадения владельца и даты.
[Настройка и проверка двух спортсменов](docs/two-athlete-workout-bot.md).

### Восстановление деталей старых fact-only записей

`bot/backfill_fact_details.py` по умолчанию только читает Atlas SQLite и печатает
предпросмотр без исходных сообщений. Разбор идёт по тому же справочнику, что у
бота, поэтому неизвестное название не создаст новую запись. Запись возможна лишь
для явно перечисленных сессий и блокируется при предупреждениях или строках с
неполным разбором:

```bash
cd /opt/workout-bot
./venv/bin/python3 backfill_fact_details.py
./venv/bin/python3 backfill_fact_details.py \
  --apply-session 261 --apply-session 262
```

Служебный API принимает только источники `telegram` и `telegram-bot`, поэтому
утилита может идемпотентно дополнить старый факт, не создавая новую тренировку.

Параметры окружения сервиса:

- `APPLE_HEALTH_DB` — live SQLite, по умолчанию
  `/opt/apple-health/data/health.db`;
- `HEALTH_RECONCILE_FROM` — первая дата сверки, по умолчанию `2026-09-01`;
- `HEALTH_RECONCILE_INTERVAL_SEC` — период, по умолчанию `900`;
- `HEALTH_REMINDER_DELAY_MIN` — задержка напоминания, по умолчанию `120`;
- `HEALTH_RECONCILE_STATE` — JSON состояния, по умолчанию
  `/opt/workout-bot/health_reconcile_state.json`.

## Roles

| Role | Access |
|---|---|
| `client` | own workouts, active session |
| `trainer` | client management, templates, exercise catalog, client progress |
| `admin` (flag) | user management, trainer–client assignments |

## Deployment

Push to `master` → GitHub Actions → SSH into VPS → `git pull && docker compose up --build -d`.

Migrations are applied manually via psql pipe on first deploy of a new migration file.

Рабочий `workout-bot` разворачивается отдельно: `bash bot/deploy.sh`. Скрипт
делает резервные копии текущего Python-файла, requirements и unit-файла,
проверяет Python до замены и после перезапуска требует статус `active`.
