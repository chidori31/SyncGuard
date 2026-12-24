# SyncGuard

**Контроль бизнес-результата интеграций.** HTTP 200 ещё не означает, что закрытая сделка стала заказом в учётной системе.

Рабочий локальный MVP **v0.3**: контроль связи **Bitrix24 ↔ 1С**, HTTP-коннекторы REST/OData, детерминированный Python rule engine, PostgreSQL, FastAPI и React dashboard. В поставку входят HTTP-симуляторы API с синтетическими данными. Groq/Qwen используется отдельным инструментом разработки.

## Запуск

Нужен Docker Desktop с Linux containers и Docker Compose v2. Из этой папки:

```sh
docker compose up --build
```

Или в фоне:

```sh
docker compose up -d --build --wait
```

- Dashboard: http://localhost:3000
- Backend Swagger: http://localhost:8000/docs
- Health: http://localhost:8000/health
- PostgreSQL: `127.0.0.1:55432`, database/user `syncguard`.
- HTTP-симуляторы: http://localhost:8100/docs

Откройте dashboard, выберите сценарий и нажмите **«Запустить демо-проверку»**. По умолчанию интерфейс проверяет HTTP-симуляторы. Для запуска через API:

```sh
curl -X POST http://localhost:8000/api/demo/run -H 'Content-Type: application/json' -d '{"scenario":"baseline","transport":"http"}'
```

PowerShell:

```powershell
Invoke-RestMethod -Method Post http://localhost:8000/api/demo/run -ContentType 'application/json' -Body '{"scenario":"baseline","transport":"http"}'
```

Каждый запуск проверяет три сделки и сохраняет наблюдения. Начальное время WON фиксируется при первом запуске. Повторная проверка добавляет evidence, но не создаёт дубли инцидентов.

| Сделка | Bitrix24 | 1С | Результат | Под риском |
|---|---|---|---|---:|
| #5821 | WON, 184 000 ₽ | Заказ отсутствует | CRITICAL / missing_target | 184 000 ₽ |
| #5822 | WON, 50 000 ₽ | Заказ 50 000 ₽, через 2 минуты | healthy_match | 0 ₽ |
| #5823 | WON, 100 000 ₽ | Заказ 90 000 ₽ | WARNING / wrong_amount | 10 000 ₽ |

Интеграция получает **BROKEN**, активных инцидентов **2**, суммарный риск **194 000 ₽**. Страница #5821 показывает отдельный риск **184 000 ₽**, пустой результат поиска заказа, срок правила и исходную сделку. «Взять в работу» переводит инцидент в ACKNOWLEDGED и сохраняет риск. Сценарий «Восстановление» закрывает инциденты после успешного сопоставления; вручную закрыть инцидент нельзя.

| Сценарий | Статус при самостоятельной проверке | Смысл |
|---|---|---|
| baseline | BROKEN | Отсутствующий заказ и разница суммы |
| healthy | HEALTHY | Восстановление всех трёх сделок |
| duplicate | BROKEN | Два разных заказа с одной ссылкой на сделку |
| wrong_amount | DELAYED | WARNING: разница 10 000 ₽ |
| delay | DELAYED | Заказ создан через 6 минут; текущий риск 0 |
| pending | DELAYED | С момента WON прошло 2 минуты; новый инцидент не создаётся |
| outage | UNKNOWN | 1С отвечает 503; прежние инциденты и риск сохраняются |

Повтор baseline после healthy открывает прежние записи инцидентов. Pending сохраняет уже открытый инцидент, поэтому итоговый статус может оставаться BROKEN. Панель стенда показывает результат по каждой сделке, число прочитанных страниц, HTTP-запросов, повторов и последние 10 запусков.

## Архитектура

```text
React / TypeScript / Vite
          ↓ same-origin /api через nginx
FastAPI → сервис транзакций → PostgreSQL
              ↓
HTTP / Memory connectors → NormalizedEntity → pure Rule Engine
                                      ↓
                      CheckRun + Observation + Incident + Evidence

tools/ai_helper.py → Groq (только development)
```

- Модульный монолит: API, orchestration, connectors и бизнес-правила разделены.
- Деньги — Decimal / NUMERIC(18,2); API отдаёт денежные значения строками.
- Даты — timezone-aware; дедлайн считается от изменения статуса WON.
- До дедлайна отсутствие заказа — pending, после — missing_target.
- Проверяются duplicate_target, wrong_amount (включая валюту), synchronization_delay, healthy_match.
- Ошибка коннектора или некорректное время — UNKNOWN, без ложного инцидента об отсутствии и без закрытия прежних проблем.
- Транзакционная advisory lock сериализует demo runs. Уникальный fingerprint защищает от дублирования на уровне БД.
- Повторное нарушение открывает существующий инцидент с новой записью timeline. Evidence прошлых проверок сохраняется.
- Есть 11 таблиц: Organization, User, Connector, Integration, BusinessRule, ExternalEntity, Observation, Incident, IncidentEvidence, Alert и CheckRun. User — заготовка домена, а не реализованная авторизация; Alert — локальная запись без отправки уведомлений.

Подробнее: [ARCHITECTURE.md](ARCHITECTURE.md), [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md), [VERIFICATION.md](VERIFICATION.md).

## API

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/health` | Готовность PostgreSQL; 503 при недоступности |
| GET | `/api/dashboard` | Сводные показатели |
| GET | `/api/integrations` | Интеграции |
| GET | `/api/integrations/{id}` | Одна интеграция |
| GET | `/api/incidents` | Фильтр status, limit 1–200, offset |
| GET | `/api/incidents/{id}` | Инцидент, правило, последние 50 evidence и timeline |
| PATCH | `/api/incidents/{id}` | `{"status":"ACKNOWLEDGED"}` |
| GET | `/api/rules` | Действующие demo rules |
| POST | `/api/demo/run` | Создание демо и повторная проверка |
| GET | `/api/demo/scenarios` | Каталог сценариев |
| GET | `/api/integrations/{id}/checks` | История запусков и наблюдения; limit 1–50 |

POST принимает `scenario` и `transport` (`http`/`memory`). Запрос без тела сохраняет совместимость с v0.1 и использует baseline в памяти. URL внешних систем и credentials через demo API не принимаются.

## Тесты

Python 3.12+ и доступная PostgreSQL из Compose:

```sh
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
docker compose up -d postgres
```

PowerShell:

```powershell
$env:TEST_DATABASE_URL = 'postgresql+psycopg://syncguard:syncguard_local_demo@127.0.0.1:55432/syncguard?connect_timeout=5'
python -m pytest -q
python -m ruff check .
```

Linux/macOS:

```sh
TEST_DATABASE_URL='postgresql+psycopg://syncguard:syncguard_local_demo@127.0.0.1:55432/syncguard?connect_timeout=5' python -m pytest -q
```

Без TEST_DATABASE_URL database tests будут **пропущены**. Полная проверка требует этой переменной. Тесты создают и удаляют только собственные случайные схемы `test_syncguard_*` и `test_migration_*`; demo-таблицы не очищаются. Миграции проверяются upgrade → проверка соответствия моделям → downgrade → повторный upgrade.

Запуск отдельного стенда RabbitMQ и проверки повторной доставки описаны в
[ADR о сигналах очереди](docs/ADR-001-rabbitmq-intake-wakeups.md).

### Доступ к API по организациям

Локальный Compose по умолчанию запускает `AUTH_MODE=demo`. В этом режиме
браузерный интерфейс работает с анонимным доступом к данным демонстрационной
организации. Для API с данными нескольких организаций задайте
`AUTH_MODE=bearer` и передайте `API_CREDENTIALS` через окружение backend.
Формат значения — JSON-массив объектов с полями `token`, `user_id` и `role`.
Используйте случайный токен из 32–256 символов алфавита `A–Z a–z 0–9 _ -`.
Укажите UUID существующей строки `users`; организация берётся из этой строки.
Пустой массив запрещает доступ к API. Для отзыва токена удалите его из
конфигурации и перезапустите backend.

Передавайте токен в заголовке `Authorization: Bearer …` по HTTPS.
`viewer` читает данные своей организации. `operator` также принимает события и
подтверждает инциденты. Проверки действуют на новом и старом маршрутах приёма.
`/api/demo/*` доступен в деморежиме, а `/health` и `/ready` остаются служебными
проверками. Режим bearer предназначен для API-клиентов. Текущий интерфейс не
запрашивает токен, а лабораторная сверка событий обслуживает демонстрационную
интеграцию.

Сквозная проверка запущенного Compose через настоящие HTTP-соединения:

```sh
python tools/verify_stack.py
```

Она выполняет 11 запусков сценариев, изменяет состояние только локального demo и возвращает его к baseline. В GitHub Actions подготовлены проверки pytest/PostgreSQL/frontend и Compose HTTP acceptance; после их успеха собирается исходный ZIP с контрольной суммой. Фактические результаты локального прогона — в [VERIFICATION.md](VERIFICATION.md).

Покрываются нормализация, все outcomes, точные границы времени, Decimal, валюты, дедупликация, параллельный первый запуск, rollback, recovery/reopen, UNKNOWN, REST, tenant foreign keys и ограничения БД, sanitizer и ошибки Groq.

Frontend (Node 22.18+):

```sh
cd frontend
npm ci
npm test
npm run build
```

## Локальная разработка

```sh
docker compose up -d postgres
python -m alembic -c backend/alembic.ini upgrade head
python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload
# В другом терминале:
python -m uvicorn app.simulator:app --app-dir backend --host 127.0.0.1 --port 8100
# Ещё в одном терминале:
cd frontend
npm ci
npm run dev
```

Vite проксирует `/api` на порт 8000. Не запускайте локальный backend одновременно с Docker backend на одном порту. Схемой управляет Alembic; приложение не вызывает create_all при старте.

`backend/constraints.txt` фиксирует проверенные версии Python-пакетов и применяется при установке runtime/dev requirements. Зависимости, специфичные для другой ОС, могут разрешаться отдельно. Frontend использует package-lock.json.

## Настройки и делегирование Qwen

`.env.example` содержит параметры локального демо. При необходимости скопируйте его в `.env`; `.env` исключён из Git. Compose использует отдельные POSTGRES_* переменные, локальный backend — DATABASE_URL. Если меняете пароль существующего PostgreSQL volume, изменение переменной само по себе не меняет пароль уже созданной роли.

Ключ Groq **не нужен для запуска SyncGuard** и не передаётся в контейнер backend. Введите ключ только в environment текущего терминала. Например, PowerShell 7:

```powershell
$env:GROQ_API_KEY = Read-Host 'Groq API key' -MaskInput
python tools/ai_helper.py implement "Write a standalone SHA-256 utility with tests" --max-tokens 16384
python tools/ai_helper.py architect "Review a synthetic deterministic integration architecture"
python tools/ai_helper.py review "Review this synthetic design decision"
python tools/ai_helper.py debug "Analyze this synthetic failure"
python tools/ai_helper.py tests "Suggest deadline boundary tests"
python tools/ai_helper.py security "Review localhost demo security assumptions"
```

Модель: `qwen/qwen3.8-27b`; можно переопределить `GROQ_MODEL`. Режимы architect/debug/security используют high, review/tests — medium, implement — low. Можно задать `--effort medium --max-tokens 16384`: при проверке крупных файлов high расходовал весь лимит на reasoning без текста ответа. По умолчанию бюджет 12 288 токенов, timeout 120 секунд на запрос, до двух повторов SDK. Код выхода 2 — конфигурация/ввод, 1 — ошибка провайдера, пустой или усечённый ответ, 0 — ответ. Ошибки не выводят тело ответа или credentials.

CLI принимает только явно переданный текст (либо stdin через `-`), не собирает файлы и не читает `.env`. Санитайзер скрывает распознаваемые ключи, токены, пароли, JWT, Authorization, credential URLs и private keys, но не может распознать произвольную конфиденциальную бизнес-информацию. Используйте только синтетический контекст; не передавайте реальные клиентские данные, дампы и закрытые логи.

Правила независимого review — в AGENTS.md, реальные ответы и решения — в [docs/reviews/DECISIONS.md](docs/reviews/DECISIONS.md). В v0.3 Qwen также написал три модуля сборки релиза и тесты; принятые части и исправленные ошибки перечислены в [docs/delegation/README.md](docs/delegation/README.md).

## Границы MVP

Это локальное демонстрационное приложение с одним seed tenant: без авторизации и планировщика. HTTP-адаптеры реализованы, но проверены на контрактных симуляторах; доступа к реальным установкам 1С и Bitrix24 не предоставлено. Для конкретной 1С требуется согласовать публикацию OData, поля, реальные даты создания, часовой пояс и идентификаторы связей. Подробности — [docs/INTEGRATION_CONTRACTS.md](docs/INTEGRATION_CONTRACTS.md).

Проверки запускаются кнопкой/API и не создают заказы во внешних системах. API отдаёт риск отдельно по валютам (`risk_by_currency`), карточки демо показывают RUB; конвертации валют нет. Список UI показывает последние 100 инцидентов. Историческое опоздание остаётся нарушением SLA даже после появления заказа, риск такого инцидента равен нулю. Retention наблюдений и timeline пока не добавлен. Отсутствие сделки в новом снимке не доказывает восстановление: прежний инцидент сохраняется до однозначного результата.

Compose привязывает порты к loopback. Для SaaS/общедоступного сервера отдельно потребуются authentication, tenant access control, TLS, rate limits, хранение секретов и правила retention. Не публикуйте этот demo как готовый production SaaS.

Остановка без удаления данных:

```sh
docker compose down
```

Данные остаются в volume `syncguard_postgres_data`.

## GitHub

Проект подготовлен как самостоятельный Git-репозиторий с веткой `main`, CI, .gitignore, шаблоном PR и документацией. Перед отправкой проверьте `git status`, `git diff --cached` и `python tools/check_secrets.py`. `.env`, зависимости, кэши и ключ Groq в репозиторий не входят.

Для будущего push в выбранный вами пустой репозиторий:

```sh
git remote add origin <URL-вашего-репозитория>
git push -u origin main
```

Рабочая папка проекта уже содержит Git-историю. ZIP содержит только исходники: после его распаковки сначала выполните `git init -b main`, `git add .` и `git commit -m "Initial SyncGuard project"`. Отдельный файл SyncGuard.git.bundle сохраняет готовую историю; восстановить её можно командой `git clone -b main SyncGuard.git.bundle SyncGuard`.

Файл RELEASE-MANIFEST.json относится к конкретной сборке и исключён из Git. После инициализации репозитория из ZIP он не попадёт в новый коммит и не помешает следующей сборке релиза.

GitHub Actions начнёт выполняться после push; успешный удалённый CI до публикации не заявляется.


### Сборка исходного релиза

Нужны Git и Python 3.12+, пакеты приложения не требуются. Сначала сохраните изменения коммитом, затем из корня проекта:

```sh
python tools/check_secrets.py --ref HEAD
python tools/build_release.py --output ../SyncGuard-source.zip
```

Сборщик берёт только содержимое выбранного коммита (`--ref`, по умолчанию HEAD). Незакоммиченные изменения и untracked-файлы не попадают в ZIP. Выходной путь должен быть вне репозитория, его каталог должен существовать; существующие ZIP и `.sha256` не перезаписываются. Архив содержит папку SyncGuard и RELEASE-MANIFEST.json с commit SHA и SHA-256 каждого исходного файла. Рядом записывается SHA-256 самого ZIP. Повторная сборка одного коммита тем же Python/zlib даёт одинаковые байты.

Сканер по умолчанию проверяет Git index, а с `--ref` — дерево коммита. Он проверяет распознаваемые Groq/GitHub/PEM-паттерны и запрещает environment-файлы (кроме `.env.example`), ссылки и неразрешённые конфликты. Это ограниченный контроль выбранного снимка, не аудит всей Git-истории и не универсальное обнаружение секретов. В архиве запрещены небезопасные и конфликтующие пути; лимит файла 10 MiB, всех файлов 50 MiB.

GitHub Actions после обеих успешных проверок сохраняет ZIP и checksum как artifact на 14 дней. Это артефакт CI; публичный GitHub Release автоматически не создаётся.

## Event intake laboratory

Use an isolated PostgreSQL instance and run the Alembic migrations before starting
FastAPI. Use the existing demo to seed an integration, then POST to
`/api/integrations/{id}/events`:

```json
{"event_key":"demo-1","entity_id":"invoice-1","occurred_at":"2026-01-01T10:00:00+03:00","amount":"17.00","currency":"RUB","version":1}
```

The first POST returns 201. Repeating the same payload returns 200 with the same
event ID. Reusing the key with a different value returns 409. This demo treats each
integration as one organization/source pair. The key is scoped to the integration.

From `backend/`, run `python -m app.intake_worker` to commit one local processing
receipt. Repeating the command after the queue is empty reports no pending event.
The receipt demonstrates recovery of a database effect. This worker does not yet
invoke the reconciliation engine or send external commands. The endpoint follows
the existing demo API access model and is intended for the local lab.

The PostgreSQL integration test uses `TEST_DATABASE_URL` and creates a temporary
schema. It exercises concurrent replay, payload conflict, rollback after a handler
write, and retry after the delay.

### Decision: PostgreSQL delivery queue

Use a transactional delivery row beside the accepted event and claim work with
`FOR UPDATE SKIP LOCKED`. This keeps persistence and local processing in one
database without adding broker operations. Kafka partitions and RabbitMQ queues
become relevant when transport throughput, fan-out or retention requirements justify
a separate system. The current delivery order is by availability, then event ID.
Chronological business ordering across retries is outside this decision.

### Decision: scoped idempotency key

Use the integration and event key as a database uniqueness boundary. Canonicalize
the timestamp to UTC and money to two decimal places. A matching replay points to
the original record. A conflicting replay is rejected at the API boundary.

After correcting the handler, an operator can requeue exactly one exhausted
delivery from the local CLI:

```powershell
python -m app.intake_worker --replay-dead <event-id>
python -m app.intake_worker
```

Replay preserves the original event, resets only the delivery attempt budget,
and refuses missing, already queued or processed events. This is a local
operator command and maintains the existing database-only receipt semantics.

For the local HTTP simulator and seeded demo integration, use deal ID
`5821` in the intake request and run
`python -m app.intake_worker --reconcile-demo baseline`.
Select the scenario only at the operator CLI. The event triggers a fresh
read of both simulator snapshots; amounts in the intake event do not override
connector evidence. Incomplete lookups and pending outcomes consume the
existing retry budget. A definitive observation carries the intake event ID.
The observation, incident and receipt commit together. The bounded HTTP reads run while the worker still owns the delivery row.
The reconciliation advisory lock is acquired only after both snapshots are captured.

A pending outcome with a known synchronization deadline is rescheduled to that
deadline without consuming the failure retry budget. Late notifications use
current authoritative connector snapshots. After an abrupt worker exit before
commit, PostgreSQL rolls back the claim, observation, incident and receipt; the
next worker can safely claim the original event.

The PostgreSQL parallel tests use four separate transactions with an
overlapping first claim. Each accepted event appears once in the receipt
table. A second test observes `pg_blocking_pids` while a reconciliation
worker holds the demo advisory lock. Separate delivery rows can be claimed concurrently. Queued demo reconciliation
reads HTTP snapshots before taking the advisory lock. Under the lock it checks
that the demo anchor and last-check timestamp still agree with its starting
view. A superseded snapshot is deferred without consuming a retry. The legacy
manual demo endpoint keeps its original locking behavior.

### Reproducing the parallel HTTP reconciliation benchmark

Start only the disposable PostgreSQL service, set `TEST_DATABASE_URL` to its
connection string, and create a detached worktree at the pre-change revision
`fa7a126`. Use the same Python environment for both revisions:

```powershell
git worktree add --detach ../syncguard-lock-baseline fa7a126
python tools/benchmark_parallel_reconciliation.py --backend ../syncguard-lock-baseline/backend --workers 4 --events 12 --delay-ms 100
python tools/benchmark_parallel_reconciliation.py --backend backend --workers 4 --events 12 --delay-ms 100
```

The harness uses one disposable PostgreSQL schema per run and a loopback HTTP
simulator. It adds the same delay to each HTTP request, warms up with one
event, then enqueues a fixed burst of unique events across three demo deals.
Worker start and final committed delivery determine elapsed queue time.
Throughput is completed events divided by that elapsed time. The stale share
is reported per handler attempt and per unique event. Repeats and HTTP
requests are included, and the harness checks for exactly one receipt per
event before dropping its own schema.

The queued demo worker now collects one snapshot for up to 16 ready events of
the demo integration. A separate nonblocking capture lock prevents competing
collectors for that integration. Events that arrive during collection are
excluded from the batch. The reconciliation lock and freshness precondition
still protect application; a newer manual reconciliation defers the batch
without spending retry attempts. HTTP failure is shared by the batch and each
delivery retains its own retry budget and receipt. The collector does not
cache snapshots across transactions.

### Диагностика API

`GET /health` проверяет доступность БД. `GET /ready` дополнительно проверяет
доступность схемы интеграций, очереди и журнала сверок. Ответы содержат
сгенерированный сервером `X-Request-ID`. По нему можно найти запись
`http_request` со статусом и временем обработки. Тело запроса, строка
подключения и подробности ошибки БД в этот журнал не попадают.

### Журнал приёма demo-событий

Для связки из демоданных доступны `POST` и `GET`
`/api/v1/integrations/{integration_id}/events`. POST принимает прежний
формат события. GET поддерживает `state` (pending, processed, dead),
`order` (asc, desc), `limit` до 100 и `cursor` из `next_cursor`.
Порядок определяется идентификатором события. Ответ списка содержит только
ключ и состояние доставки, число попыток и дату доступности.
Это локальный API демонстрационной интеграции. Производственная идентификация
организации и полномочия пользователя остаются отдельной задачей.

## Журнал событий

Откройте #/events в панели. Записи выбираются по интеграции и состоянию с курсором по UUID, по 10 на странице. Порядок не хронологический. Поле «Доступно с» отражает время доступности для обработки. Раскройте запись для просмотра идентификатора и попыток. Для исчерпанной доставки оператор может подтвердить возврат. POST /api/v1/integrations/{integration_id}/events/{event_id}/replay сохраняет исходный ID, обнуляет попытки и повторно отмечает уведомление для брокера в той же транзакции. Повтор уже поставленного в очередь события возвращает 409. В режиме demo права оператора предоставляются автоматически, используйте его только изолированно.

## Авторизация панели

При AUTH_MODE=bearer откройте панель и введите ключ из API_CREDENTIALS. GET /api/session возвращает роль, признак demo и название организации. Ключ хранится только во время работы вкладки, после перезагрузки вход повторяется. Выход сбрасывает ключ и перезагружает страницу. Для доступа вне локального стенда необходим HTTPS.

Пользователь viewer может переключаться между интеграциями своей организации и просматривать инциденты. Оператор вправе подтвердить инцидент и повторно поставить исчерпанную доставку в очередь. Сервер проверяет эти права независимо от интерфейса. Запрещённое действие возвращает 403, запись другой организации недоступна с ответом 404. В режиме demo ключ не требуется.

### HTTP lab

Run tools/verify_intake_http.py with TEST_DATABASE_URL pointing at the disposable lab PostgreSQL and SYNCGUARD_NETWORK_FAULT set to refused, disconnect or timeout. Each invocation uses a fresh schema and loopback endpoint. It checks pending without an open incident, retry to OPEN and subsequent RESOLVED. Leave the fault unset for the simulator outage.

### Worker crash matrix

Use a disposable TEST_DATABASE_URL and run python -m pytest -v backend/tests/test_intake_reconciliation.py -k worker_death. A child process flushes a receipt and incident in PostgreSQL. Four cases cover self-exit and external termination either before commit or after commit. External termination waits for a barrier and checks visibility plus the transaction advisory lock from another session. Before commit the retry must create exactly one receipt and incident. After commit no further batch may be claimed. HTTP uses the in-process simulator in this test.

### Retry scheduling

Retryable processing failures use deterministic jitter keyed by event and attempt. The first retry is eligible after 1.5–2 seconds and the second after 3–4 seconds. The third failure enters the dead-letter state. Deadline deferrals use a separate path. Eligibility is measured from the batch timestamp. Actual dispatch depends on processing time and polling.

### Closed queue recovery benchmark

Run python tools/benchmark_parallel_reconciliation.py --backend backend --workers 4 --events 48 --delay-ms 100 with TEST_DATABASE_URL set to a disposable PostgreSQL database. Repeat with --recover. The simulator delays each HTTP request and the outage phase processes each batch once using a fixed claim cutoff. The baseline uses no outage. Drain time starts after the outage and excludes its duration. Retries can already be eligible at that point. The experiment measures one integration and does not isolate the effect of jitter.

### Intake circuit breaker

Apply Alembic revision 768ffb403a11 before running the batch workers. A failed connector snapshot pauses further captures for that integration for 1, 2, 4, 8, 16, 32 and then 60 seconds. The PostgreSQL transaction lock admits one recovery probe. Successful capture clears the cooldown. Deferred deliveries keep their retry budget. This applies to batch intake for the demo integration. Manual reconciliation and the single-event helper are outside this policy.

The --recover benchmark counts circuit_deferred during the failure phase and recovery_circuit_deferrals after restoring the simulator. The second count may include previously failed events that become eligible while the gate is still closed. The outage phase ends once every delivery has failed or been deferred, so compare HTTP request counts separately from drain time.

### Streaming recovery test

Run the parallel benchmark against a disposable test PostgreSQL database with
`python tools/benchmark_parallel_reconciliation.py --backend backend --workers 4 --events 120 --delay-ms 100 --stream`.
The simulator receives HTTP requests while events keep arriving. Inspect automatic completion separately from manual replay. Shared snapshot failures no longer consume individual attempts, including for the delivery initiating a probe. A permanent outage can therefore leave pending deliveries indefinitely. Monitor oldest pending age and connector failures in addition to the dead letter count.

### Pending queue age

Upgrade to Alembic 89ee713a0042 before deploying the API and workers. GET /api/v1/integrations/{integration_id}/events/health uses the event list permissions. It counts all pending deliveries including cooldowns. oldest_known_seconds measures time since first acceptance, independent of replay or rescheduling. It is null without known timestamps. unknown_age counts older pending rows with no reliable timestamp.

To sample every five seconds, set TEST_DATABASE_URL and run the streaming benchmark above with --events 360 --outage-seconds 65 --timeout 210. Each standalone lab uses separate advisory keys because schemas share a PostgreSQL lock namespace.

### Connection budget and overload

DB_POOL_SIZE (5) and DB_MAX_OVERFLOW (10) bound each engine to 15 connections by default. Multiply the sum by the number of processes with a pool, then reserve server capacity for migrations, administration and unrelated services. DB_POOL_TIMEOUT (3 seconds) bounds checkout waiting only. Connect and SQL execution timeouts are separate. Pool exhaustion on API calls returns HTTP 503 with Retry-After: 1. Reuse the same event key on a retry. The readiness check requires the intake circuit and original acceptance timestamp columns.

With TEST_DATABASE_URL set to a disposable PostgreSQL instance, run `python tools/benchmark_pool.py`. Twelve callers share a warmed pool with no overflow, a 250 ms checkout limit and a simulated 100 ms transaction. The tool repeats each size three times and verifies another query after the burst. This measures client-side contention. Production sizing requires actual transaction durations and concurrency.

Queue age is read directly from PostgreSQL so a recently drained backlog is immediately visible. Caching that value in Redis would add a second freshness policy. Measure aggregate query latency at the intended polling rate before introducing a cache or partitioning the event table.

### Lock contention control

With TEST_DATABASE_URL set, run `python -m pytest -q backend/tests/test_intake_deadlock.py`. Two transactions reserve different deliveries and synchronize at a barrier. The blocking control locks rows in reverse order. PostgreSQL cancels one transaction with SQLSTATE 40P01 and rolls back its update. The queue version calls claim_ready under the same initial locks. FOR UPDATE SKIP LOCKED allows each transaction to keep its own delivery and both commit. This does not exclude other lock cycles in application code.

The synthetic claim benchmark uses a temporary single table with 1% pending rows. Previous local median execution times before and after the partial index were 0.651/0.047 ms at 10k, 4.215/0.040 ms at 100k and 53.028/0.049 ms at 1M. The lab query does not include the integration join or queue health aggregation. These results support keeping the partial index. They do not establish a need for a second queue store or partition maintenance. Revisit partitioning for retention deletes or measured table maintenance pressure.

### HTTP intake limits

Upgrade to Alembic 07ab3e13097e. Set INTAKE_PER_SECOND for a rolling one-second window and INTAKE_MAX_PENDING for queue capacity. Each limit applies per integration across both API routes and all API processes connected to the same PostgreSQL database. Use the same values on every process. Zero disables that limit. The defaults preserve existing deployment behavior. Choose limits from available recovery throughput and the acceptable queue delay.

With either limit enabled, the API serializes new admissions for each integration using a PostgreSQL transaction advisory lock and READ COMMITTED snapshots. A matching duplicate returns 200 even at capacity. A reused key with changed content returns 409. A new event exceeding a limit gets 429 and Retry-After of one second without an inbox entry or wakeup. Retry with jitter and the original key. Manual replays and direct internal imports bypass admission limits, so the capacity controls new HTTP admissions only. Existing pending deliveries count against capacity even during connector cooldown. This limits accepted work, not the number of inbound HTTP requests.

### Async event API

All four /api/v1 integration event routes use SQLAlchemy AsyncSession over asyncpg. Each request shares one session for identity, organization access and business operations. The async engine is created and disposed in the FastAPI lifespan. AsyncSession.run_sync adapts shared ORM operations to async database I/O. Keep blocking network calls and filesystem work out of those callbacks. Legacy /api routes, migrations, the relay and reconciliation workers still use psycopg. This keeps the existing worker transaction boundaries and supports the default Windows Uvicorn event loop.

Install backend/requirements.txt before starting the API. DB_ASYNC_POOL_SIZE defaults to 3 with no overflow. Budget up to 18 database connections per API process at default settings (5 + 10 synchronous and 3 asynchronous). Each separate synchronous worker has its own pool. Allow for both paths when configuring PostgreSQL. /ready checks the schema with the synchronous pool. Verify the asynchronous path separately with GET /api/v1/integrations/{id}/events/health using an authorized identity.

Local k6 sample with SYNCGUARD_LOAD_VUS=12 and tools/verify_intake_http.py on the disposable schema. All 200 creates returned 201, HTTP duration p95 92.4 ms. Worker drain after intake took 12.24 s with 200 processed. This was a single run without an A/B comparison.

[Архитектура, проверка и демонстрация](docs/ENGINEERING.md)
