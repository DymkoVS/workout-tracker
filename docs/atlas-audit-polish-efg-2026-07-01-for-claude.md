---
source_project: atlas (coach)
updated: 2026-07-01
audience: Claude Code (исполнитель) + Codex (ревьюер) + Владимир (решения)
references:
  - coach/docs/audit-atlas-recheck-2026-07-01.md   # повторный аудит (источник находок)
  - coach/docs/audit-atlas-2026-07-01.md            # первый аудит
  - coach/docs/ai-collab/README.md                   # протокол Claude↔Codex
slice: EFG — объединённая полировка (quick wins + импорт + hardening)
---

# Инструкция для Claude Code: слайс EFG — полировочный пакет из повторного аудита

## Контекст

Повторный аудит (`coach/docs/audit-atlas-recheck-2026-07-01.md`) подтвердил, что
все P0 и security-H закрыты чисто, регрессий нет. Этот слайс собирает **остаточные
точечные фиксы без продуктовых развилок** — те самые «быстрые победы», которые
«можно делать без отдельного согласования» по протоколу.

Объединены три группы:
- **E** — quick wins логики/безопасности/UI-мелочей.
- **F** — hardening импорта WT (R1/R3 и др.).
- **G** — a11y/hardening (errorPage, time.Tick, invite, COACH_DEMO, timing, cap пароля).

**Не входят** (другие слайсы, не трогать): N+1 P3.1/P3.2, рефактор миграций P3.4,
CSP, UX-флагман «запись в зале» (PWA/запись-без-перезагрузки), дизайн-система.

**Миграций нет** (014 не нужен). Все правки — в Go, шаблонах, CSS, конфиге.

## Способ работы

Слайс большой, но механический. Рекомендую **3 коммита по подсекциям**:
`fix(audit-efg-e)`, `fix(audit-efg-f)`, `fix(audit-efg-g)` (или названия по темам).
Каждый коммит — после зелёных `go test ./...` + `go vet ./...`. Один план, один
`02-claude-result.md` в конце (или по коммиту — на усмотрение, протокол допускает).

---

# Слайс E — quick wins (логика / UI / аналитика)

### E1. Раскрытие ошибок БД пользователю (P1.4)
`internal/handler/meso.go:113`, `internal/handler/meso_builder.go:207` —
`http.Error(w, "create meso: "+err.Error(), 500)`. SQLite-ошибка уходит наружу.
**Фикс:** заменить на `errorPage(w, 500, "Не получилось", "Мезоцикл не создан.")`
(как в `errors.go`). Ошибку залогировать `logErr`.

### E2. TrimSpace имени клиента
`internal/handler/pages.go:134` (`CreateClient`), `internal/handler/edit.go:34`
(`UpdateClient`) — `clamp(r.FormValue("name"), 120)` без трима. `"   "` проходит.
**Фикс:** `strings.TrimSpace(clamp(...))` (образец — `AddSessionComment` уже так
делает: `strings.TrimSpace(clamp(...))`). Привести к единому паттерну.

### E3. Register: URL-escape кода инвайта
`internal/handler/register.go:26` — `redirBack := "/register?code=" + code`.
**Фикс:** `url.QueryEscape(code)`.

### E4. logErr в пагинации истории (регрессия «тишины»)
`internal/handler/history.go:68` и `:90` — `rows, _ := h.repo.SessionHistoryForClient(...)`.
При ошибке БД — пустая страница без записи в лог.
**Фикс:** проверять `err`, логировать через `logErr` (как везде в мутациях).

### E5. ResetTrainerPassword — silent failure (свежий баг N3)
`internal/handler/trainers.go:33` — `if id != me.ID && len(np) >= 6 { ... }`.
При `np < 6` или несуществующем `id` репо молча UPDATE 0 строк → редирект с `pw=ok`.
Админ думает, что сменил, а по факту — нет.
**Фикс:** различать «короткий» / «не найден» / «ok» — разные query-флагы
(`?pw=short`, `?pw=notfound`, `?pw=ok`), текст в шаблоне. Плюс см. F4 (cap 72).

### E6. a11y: for/id на оставшихся шаблонах (острова из A2b)
Добавить связку `<label for>` ↔ `<input id>` (и `aria-label` где нет видимого label):
- `web/templates/exercises.html:13,15,18,23` + форма правки `:42-55` — все input/select без label.
- `web/templates/client_settings.html:28-29` (login, password), `:43` (select to).
- `web/templates/trainers.html:29` (select to), `:46-47` (new password).
- `web/templates/me_session.html:73-81` (bulk-форма) и `:130-137` («+подход» под каждым упражнением) — только placeholder, без label. **Та же форма записи подхода**, что и основная `.Cur`, но a11y потерян. Уникальные id (суффикс slot-ID, как в `session.html` — образец `a2b_forid_test.go`).

### E7. glutes landmark вырожденный
`internal/coaching/coaching.go:48` — `{4, 8, 16, 16}`: `MAVHigh == MRV == 16`,
зона «у потолка» математически недостижима.
**Развилка (мини, есть рекомендация):**
- **A (рекомендуется):** поднять MRV до 20 → `{4, 8, 16, 20}`. «Over» начинается с 21.
- B: опустить MAVHigh до 14 → `{4, 8, 14, 16}`.
Выбрать **A** (меньше меняет «over»-порог для остальных мышц). Тест `coaching_test.go`
на зоны glutes (low/optimal/high/over).

### E8. Volume «все мышцы мало» при 0 подходов (расхождение экранов)
`internal/handler/pages.go:304` (экран `/clients/{id}/volume`) — НЕ фильтрует `sets > 0`,
все мышцы с 0 подходов попадают как «мало для роста». Карточка клиента (`pages.go:209`)
фильтрует корректно (`if sets, ok := vol[m]; ok && sets > 0`).
**Фикс:** привести экран `/volume` к тому же фильтру.

### E9. Тренерский LogSet пишет вес 0 вместо NULL (асимметрия)
`internal/handler/session.go:93-119` (`parseSetForm` возвращает `weight float64`, не
указатель) + `session.go:391` (`LogSet` INSERT'ит `0`). Клиентский путь (`me.go:174-181`,
`repo/manual.go:166-187`) пишет NULL через `sql.NullFloat64`. Из-за этого тренерский
«без веса» = `0` попадает в `SUM(weight*reps)` и `MAX(weight)` аналитики.
**Фикс:** привести `parseSetForm`/`LogSet` к модели клиентского пути (`*float64` /
`sql.NullFloat64`, NULL при пустом вводе). **Образец** — `parseClientSetForm`.
**Инвариант:** меняет семантику только для **новых** тренерских записей; старые `0`
в БД не трогать (one-off чистка исторических `0` — опционально, отдельным SQL,
НЕ миграция schema_migrations — отметить в результате, не делать без go Владимира).

---

# Слайс F — hardening импорта WT (`cmd/import-wt`)

Импорт уже выполнен на проде, поэтому это — защита на случай повторного прогона /
будущих источников. Все правки в `cmd/import-wt/`.

### F1. Пустой source_workout_id → дубли при повторном --apply (R1, Medium)
`apply.go:217` — SELECT/INSERT по `source_workout_id`, но пустой ID не попадает под
partial-unique-index `WHERE source_workout_id <> ''` → повторный прогон создаёт копию.
**Фикс:** в `validateMapping` (или `loadWorkouts`) — fail-fast, если хоть одна
тренировка в выгрузке имеет пустой/отсутствующий `id`. Ошибка в preflight, до записи.
Альтернатива (дополнительно): `INSERT ... ON CONFLICT(source_system, source_workout_id)
DO NOTHING` + проверка `RowsAffected`. Рекомендую **fail-fast** (чище).

### F2. target_weight = топовый, не последний (R3)
`apply.go:294` (`lastPositiveWeight`) берёт **последний** положительный вес. Дроп-сеты
(100→80→60) дадут целевой 60, что исказит прогрессию при будущих клонах.
**Фикс:** переименовать/переписать в `topPositiveWeight` — **максимальный** вес в слоте
(так же, как `LastPerf.TopWeight`/`ActualTopWeights` считают топ). Тест на дроп-сет.

### F3. target_reps 0-0 при всех nil/0 reps (R2)
`apply.go:273` (`repRange`): если ВСЕ подходы `reps=nil/0` → `(0,0)` → слот с
бессмысленным «0-0 повторений».
**Развилка (мини):**
- **A (рекомендуется):** в `repRange` при `lo==0 && hi==0` вернуть дефолт `(8, 12)` + warning в dry-run-отчёте.
- B: только warning, оставить `(0,0)`.
Выбрать **A**. Тест.

### F4. Magic string "workout-tracker" → константа
`apply.go:217,228,307,309,312,316`, `main.go:307` — 7 мест.
**Фикс:** `const sourceSystemWT = "workout-tracker"` в одном месте.

### F5. Cap пароля 72 байта (N2, пересекается с E5/G)
`bcrypt.GenerateFromPassword` режет 72 байта и возвращает ошибку при превышении.
Места: `register.go:32`, `account.go:34`, `trainers.go:33`.
**Фикс:** добавить `len(password) <= 72` в валидацию (наряду с `>= 6`).
В `trainers.go` это заодно закрывает E5 (silent ok при ошибке bcrypt).

### F6. Дата без валидации формата (R4, low)
`apply.go:228` — `w.Date` идёт в INSERT без проверки.
**Фикс:** в preflight проверять формат `YYYY-MM-DD` (`time.Parse("2006-01-02", ...)`).
Минимальный, но закрывает будущие сюрпризы с лексикографическим сравнением.

---

# Слайс G — a11y / hardening

### G1. errorPage без экранирования
`internal/handler/errors.go:13-23` — `title` и `msg` вставлены в HTML как есть.
Сейчас все вызовы статичны → XSS нет, но функция хрупка.
**Фикс:** `html.EscapeString` для `title` и `msg` (или `template.HTMLEscapeString`).

### G2. time.Tick deprecated
`internal/ratelimit/ratelimit.go:55` — `for range time.Tick(10 * time.Minute)`.
`go vet` предупреждает.
**Фикс:** `t := time.NewTicker(10 * time.Minute); defer t.Stop(); for range t.C`.
В тестах может блокировать — `Stop()` решает.

### G3. Invite-код 6 байт → 16 байт
`internal/repo/invites.go:22` — `make([]byte, 6)` → 12 hex (48 бит).
**Фикс:** `make([]byte, 16)` → 32 hex. Существующие инвайты в БД (12-символьные)
остаются валидными до TTL (7 дней); новые — длиннее. Тест на длину.

### G4. COACH_DEMO=1 footgun
`cmd/coach/main.go:40-45` + `internal/seed/seed.go:71`. Guard есть, но при запуске
с `COACH_DEMO=1` против пустой прод-БД создастся `coach/coach123`, и пароль
печатается в stdout (`main.go:44`).
**Фикс:** при `COACH_DEMO=1` — падать с ошибкой, если `COACH_ADDR` не loopback
(`127.0.0.1` / `localhost`); убрать печать пароля в stdout (или писать «demo-режим:
вход см. в seed.go»).

### G5. COACH_ADDR дефолт → loopback
`internal/config/config.go:9` — `env("COACH_ADDR", ":8090")` биндит все интерфейсы.
**Развилка (мини):**
- **A (рекомендуется):** дефолт `127.0.0.1:8090`. Прод НЕ затронут — `docker-compose.yml`
  явно ставит `COACH_ADDR: ":8090"`. Меняется только «сырой `go run` вне docker» —
  становится безопаснее (не торчит наружу без Caddy).
- B: оставить `:8090` (меньше сюрпризов при локальной отладке по сети).
Выбрать **A** (прод через env защищён; для локалки loopback — правильный дефолт).
**Проверить**, что `docker-compose.yml` действительно задаёт `COACH_ADDR` (задаёт — ОК).

### G6. Timing-enumeration на /login (M1)
`internal/repo/auth.go:258-268` (`checkPassword`): логина нет → мгновенный return;
есть → bcrypt ~100мс. Разница выдаёт наличие аккаунта.
**Фикс:** при `sql.ErrNoRows` вызвать `bcrypt.CompareHashAndPassword([]byte("dummy-hash"), []byte(password))`
чтобы выровнять timing. (Можно держать предвычисленный dummy-hash константой.)

### G7. (опционально) directory listing /static/
`cmd/coach/main.go:65-66` — `http.FileServer` листает директории. Контент публичный.
**Фикс (low):** кастомный handler, возвращающий 404 на директории. Можно пропустить.

---

## Развилки — сводка (все мини, технические, с рекомендацией)

| Где | A (рекомендуется) | B |
|---|---|---|
| E7 glutes | поднять MRV до 20 `{4,8,16,20}` | опустить MAVHigh до 14 `{4,8,14,16}` |
| F3 target_reps 0-0 | дефолт `(8,12)` + warning | только warning |
| G5 COACH_ADDR | дефолт `127.0.0.1:8090` | оставить `:8090` |

Все три — технические, без продуктового смысла; по протоколу «можно без согласования».
Если Codex/Владимир предпочтут B — правка тривиальна. Зафиксировать выбор в `04-decisions.md`.

## Инварианты

- **Миграций нет** (014 не нужен). Если что-то потребует схему — остановиться и спросить.
- **Тренерский LogSet (E9):** меняет семантику только для новых записей; исторические `0`
  не трогать. One-off чистка — только с go Владимира, не в этом слайсе.
- **Импорт (F1–F6):** импорт уже выполнен на проде. Эти правки — для будущих прогонов;
  повторный прогон на проде НЕ запускать в рамках этого слайса.
- **COACH_ADDR (G5):** прод защищён (docker-compose.yml задаёт env); менять только дефолт.
- **Invite (G3):** существующие коды валидны до TTL; новые — длиннее, обратной
  совместимости не ломать (не валидировать длину как ровно 32).
- **Не менять продуктовое поведение** радикально: правки — багфиксы/харденинг, не фичи.
- **CSRF:** не трогать. **Статусные гейты / voided / идемпотентность:** не трогать.
- **Слои:** `repo` не тянет `coaching`; `coaching` остаётся чистой библиотекой.

## Тесты (обязательно)

- `coaching_test.go` — glutes зоны (E7).
- `cmd/import-wt/*_test.go` — пустой `source_workout_id` → fail-fast (F1); дроп-сет →
  top weight (F2); reps 0-0 → дефолт (F3); длина invite (G3).
- `repo/invites_test.go` (или auth) — длина нового кода 32 hex (G3).
- `internal/handler/a2b_forid_test.go` — расширить на exercises/client_settings/trainers
  и вторые формы me_session (E6): dup-id и association checks.
- `auth_test.go` / `register_secure_test.go` — cap пароля 72 (F5), URL-escape (E3).
- Регрессия: тренерский LogSet NULL не сломал рендер/аналитику (E9).

## Критерий готовности

- `go test ./...` — pass.
- `go vet ./...` — pass (особенно после G2 `time.NewTicker`).
- `go build ./...` — pass.
- Визуально в демо (`COACH_DEMO=1 go run ./cmd/coach`): for/id на exercises/settings/
  trainers; errorPage рендерится без техдеталей.
- 3 коммита по подсекциям (или один `fix(audit-efg): …` — на усмотрение).
- `coach/docs/ai-collab/02-claude-result.md` обновлён (`needs-codex-review`).

## Порядок работы по протоколу

1. Прочитать `coach/docs/ai-collab/00-current-task.md` (миграций/маршрутов нет → не конфликтует).
2. Прочитать `coach/docs/audit-atlas-recheck-2026-07-01.md` (полный контекст находок).
3. Написать/обновить `coach/docs/ai-collab/01-claude-plan.md` под EFG.
4. Развилок, требующих решения Владимира, нет (E7/F3/G5 — технические, выбрано A).
5. Реализовать подсекциями (E → F → G), после каждой — тесты/vet, коммит.
6. Заполнить `coach/docs/ai-collab/02-claude-result.md` (коммиты, что сделано/не сделано).
7. Владимир → Codex: «проверь по `02-claude-result.md`».

## Риски / что попросить Codex проверить

- **E9 (LogSet NULL):** точно ли приведено к клиентской модели; не попали ли старые `0`
  под чистку (не должны); аналитика не сломалась.
- **F1 (пустой ID):** fail-fast реально срабатывает в preflight до任何 записи; не
  пропускает пустые ID молча.
- **F2 (top weight):** дроп-сет даёт топовый, не последний; не сломал существующий тест
  идемпотентности импорта.
- **G3 (invite 16 байт):** старые 12-символьные коды в БД по-прежнему валидируются.
- **G5 (COACH_ADDR):** прод через docker-compose env НЕ затронут (проверить, что env
  действительно задаётся); демо-режим по-прежнему запускается локально.
- **G6 (fake bcrypt):** timing на `/login` выровнен, но задержка не ломает rate-limit.
- **Регрессия рендер-тестов и `csrf_forms_test.go`** после E6 (правки шаблонов).
