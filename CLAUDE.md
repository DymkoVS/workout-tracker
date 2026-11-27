# CLAUDE.md — Workout Tracker

Go web app for tracking workouts. Multi-user, trainer–client roles, mobile-first, Russian UI.

> **Legacy:** новые тренировки после 30.06.2026 записываются в АТЛАС
> (`~/Developer/coach`, `/opt/atlas/data/coach.db`). Рабочими в этом репозитории
> остаются только адаптеры: `bot/fact_bot.py`, `scripts/server_export.py`,
> `scripts/export_obsidian.py`. `bot/bot.py` — rollback-копия старого AI→PostgreSQL
> потока и не должна запускаться.

Рабочий `fact_bot.py` также сверяет силовые Apple Health с выполненными сессиями
АТЛАСА: read-only `/opt/apple-health/data/health.db` → защищённый
`POST /api/import/health-workout`. Сверка не создаёт тренировку, игнорирует
`running`, автоматически связывает только единственную done-сессию на дату и
через два часа один раз напоминает о пропущенной/неоднозначной записи.

Перед fact-импортом `bot/workout_parser.py` консервативно разбирает явные
`вес × повторы` без внешнего AI. Пользователь видит превью и выбирает детали или
«только факт»; полный исходный текст сохраняется всегда. Парсер не должен
додумывать неоднозначные старые строки или заменять существующие слоты плана.
Для исторических fact-only записей использовать `bot/backfill_fact_details.py`:
без аргументов это read-only предпросмотр, запись допускается только через
явные `--apply-session ID` и только при нуле предупреждений парсера.

Учёт оплаченных пакетов тренировок с тренером (`bot/packages.py`): отдельная SQLite
`/opt/workout-bot/packages.db` (платёжные данные только на сервере, АТЛАС не
трогаем). После сохранения тренировки бот спрашивает «с тренером / самостоятельно»;
«с тренером» списывает тренировку из открытого пакета (идемпотентно по id сессии).
Предпоследняя — предупреждение, последняя — текст оплаты (сумма прошлого пакета,
СБП по номеру тренера; реквизиты — `TRAINER_*` в `.env`, дефолты в коде).
Управление кнопками (постоянное меню «📦 Пакет» / «💳 Оплатил», на последней тренировке — кнопка «Оплатил»); команды `/package`, `/paid СУММА [КОЛ-ВО]` — запасные (дата пакета = сейчас,
МСК); первый пакет по квитанции — `python3 packages.py add ...`. Деплой
`bash bot/deploy.sh` копирует и `packages.py`; `packages.db` деплой не трогает.

## Stack

Go 1.22 · chi router · PostgreSQL 16 (pgx/pgxpool) · Go `html/template` · HTMX · PWA

## Common Commands

```bash
make db        # start Postgres in Docker (required before make dev)
make dev       # run server locally (go run ./cmd/server)
make run       # full stack via docker compose (app + db)
make build     # compile to ./bin/server
make seed      # create initial admin user (go run ./cmd/seed)
make test      # go test ./...
make tidy      # go mod tidy
```

Local server binds to `:8080`. Requires `DATABASE_URL` env var (or defaults to `postgres://workout:workout_secret@localhost:5432/workout_tracker?sslmode=disable`). Copy `.env.example` to `.env` and source it.

## Architecture

### Entry point

`cmd/server/main.go` wires all dependencies manually: config → DB pool → repositories → handlers → middleware → chi router. No DI framework.

### Layer structure

| Layer | Package | Role |
|---|---|---|
| Config | `internal/config` | Reads env vars with defaults |
| DB | `internal/db` | Opens `pgxpool.Pool`; no ORM |
| Models | `internal/model` | Plain Go structs — no DB tags |
| Repositories | `internal/repository` | Raw SQL via pgx; one file per domain |
| Handlers | `internal/handler` | HTTP handlers; call repos directly |
| Middleware | `internal/middleware` | `RequireAuth` and `RequireAdmin` chi middleware |
| Session | `internal/session` | Cookie + Postgres `sessions` table, 7-day TTL |
| Templates | `web/templates` | Go `html/template`; always parsed fresh per request |

### Auth & roles

- Two roles: `trainer` and `client` (checked via `user.Role`).
- Admin flag (`user.IsAdmin`) is independent of role; grants access to `/admin/*` routes.
- Session ID is stored in an `HttpOnly` cookie. On each request `RequireAuth` resolves session → user from DB.

### Templates

`renderTemplate` in `internal/handler/render.go` always loads `base.html` + the target page + all four workout partials (`exercise_block`, `exercise_row`, `set_row`, `active_set_row`). Custom template funcs are all defined in `tmplFuncs` in the same file (e.g. `formatTonnage`, `workoutDuration`, `wellbeingEmoji`, `dict`, `iterate`).

HTMX partials use `renderPartial`, which parses only the target partial file and executes the named template matching `filepath.Base(name)`.

### Migrations

SQL files in `migrations/` are numbered sequentially (`001_init.sql` … `009_*.sql`) and embedded into the binary (`migrations/embed.go`). On startup `db.Migrate` (`internal/db/migrate.go`) applies any not-yet-recorded files in order, each in its own transaction, tracking them in a `schema_migrations` table (guarded by a `pg_advisory_lock` so concurrent instances don't race).

**Baseline:** on the first run against a DB that already has the schema (the `users` table exists — e.g. prod, built earlier via the Docker `initdb` mount), all currently-bundled migrations are *recorded as applied without being executed*. So adding the runner to an existing DB is safe.

**Adding a migration:** drop a new `NNN_name.sql` into `migrations/` and deploy — it auto-applies. ⚠️ Do **not** add a brand-new migration in the same deploy that first introduces the runner (it would be baselined, not run). Docker Compose still mounts `migrations/` into `/docker-entrypoint-initdb.d` for fresh containers; the runner makes them idempotent on existing ones.

### Tests

`make test` runs `go test ./...`. Integration tests in `internal/repository/` exercise the real DB: `TestMain` (`main_test.go`) drops/recreates a `workout_tracker_test` database (override via `TEST_DATABASE_URL`) and runs the migrator to build the schema. If no Postgres is reachable the integration tests **skip** (not fail), so `go test ./...` stays green without a DB. Requires `make db` running locally.

### Deployment

Push to `master` → GitHub Actions (`.github/workflows/deploy.yml`) → SSH into server → `git pull && docker compose up --build -d`.

Операционный Telegram-адаптер деплоится отдельно командой `bash bot/deploy.sh`;
он работает как systemd `workout-bot` из `/opt/workout-bot/fact_bot.py` и
загружает `/opt/workout-bot/workout_parser.py` и общий
`/opt/workout-bot/exercise_catalog.py`; эта же команда устанавливает
`/opt/workout-bot/backfill_fact_details.py`. Скрипт берёт файлы из своего
каталога и сверяет SHA-256 после загрузки.

## Key Domain Concepts

- **Workout** — belongs to a user, optionally supervised by a trainer; contains ordered `WorkoutExercise` entries each with `Set` rows (weight, reps, RPE, rest).
- **Template** (`WorkoutTemplate`) — trainer-owned workout blueprint with typed exercises; can be applied to create a new workout for a client.
- **Active session** — a workout can be started (`started_at`) and finished (`ended_at`); the `/workouts/{id}/active` screen lets clients tick off sets in real time.
- **Trainer–client relationship** — many-to-many via `trainer_clients` table; trainers see only their assigned clients.
