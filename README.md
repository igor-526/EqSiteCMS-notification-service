# Notification Service

Сервис уведомлений для EqSiteCMS. Обрабатывает события через NATS и формирует команды на доставку уведомлений.

Сервис использует опциональный Sentry и production Prometheus listener
`:9000/metrics` во внутренней Docker network. Общая матрица переменных,
sanitization, проверка и rollback описаны в
[`docs/operations/observability.md`](../../docs/operations/observability.md).

## Архитектура

### Слои

1. **Models** (`models/`) — SQLAlchemy таблицы
2. **Repositories** (`repositories/`) — CRUD операции с БД
3. **Services** (`core/services/`) — бизнес-логика и оркестрация
4. **Handlers** (`core/services/handlers/`) — обработка событий

### Сидирование данных

Сервис использует модуль сидирования (аналогично backend) для инициализации начальных данных:
- Каналы доставки (email, vk, sms)
- События (callback_request)

Сидирование происходит автоматически при старте приложения через `init_registry()`.

## Быстрый старт

### Установка зависимостей

```bash
uv sync
```

### Настройка окружения

Скопируйте `.env.example` в `.env` и заполните переменные:

```bash
cp .env.example .env
```

### Запуск

```bash
uv run uvicorn main:app --reload
```

### Миграции

```bash
# Применить миграции
uv run alembic upgrade head

# Создать новую миграцию
uv run alembic revision --autogenerate -m "description"
```

### Тесты

```bash
# Запустить все тесты
make test

# Запустить с линтингом
make lint

# Форматирование
make format
```

## Переменные окружения

| Переменная | Описание | Значение по умолчанию |
|------------|----------|----------------------|
| `ENVIRONMENT` | Окружение | `development` |
| `DEBUG` | Режим отладки | `true` |
| `APP_TITLE` | Название приложения | `Notification Service` |
| `POSTGRES_USER` | Пользователь PostgreSQL | `app` |
| `POSTGRES_PASSWORD` | Пароль PostgreSQL | `app` |
| `POSTGRES_HOST` | Хост PostgreSQL | `localhost` |
| `POSTGRES_PORT` | Порт PostgreSQL | `5432` |
| `POSTGRES_DB` | Имя базы данных | `app` |
| `NATS_SERVERS` | Серверы NATS | `nats://localhost:4222` |
| `MAIN_BACKEND_URL` | URL main backend | `http://localhost:8000` |
| `MAIN_BACKEND_SERVICE_KEY` | Service key для main backend | - |

## API

### Health Check

```
GET /health
```

Ответ:
```json
{
  "status": "ok"
}
```

## Модели данных

### notification_channels

Каналы доставки уведомлений (email, vk, sms).

### notification_events

События, которые обрабатывает сервис.

### user_notification_settings

Настройки уведомлений пользователей.

## NATS JetStream

| Stream | Subject | Durable | Назначение | Роль |
|---|---|---|---|---|
| `SITE_EVENTS` | `events.site.callback.requested` | `notification-service-callback-requested` | Заявка на обратный звонок | входящий |
| `NOTIFICATION_COMMANDS` | `commands.notification.email.send` | — | Команда на отправку email | исходящий |
| `NOTIFICATION_COMMANDS` | `commands.notification.vk.send` | — | Команда на отправку VK-сообщения | исходящий |

Notification Service владеет stream `NOTIFICATION_COMMANDS` и создаёт собственный durable
на чужом stream `SITE_EVENTS`.

### Идентичность команд

Дедупликация JetStream действует на уровне stream, а не subject, поэтому `Nats-Msg-Id`
уникален в пределах `NOTIFICATION_COMMANDS` и различается между каналами одной заявки:

```text
Nats-Msg-Id = uuid5(NAMESPACE_NOTIFICATION_COMMAND, "<callback_request_id>:<channel_code>")
NAMESPACE_NOTIFICATION_COMMAND = uuid5(NAMESPACE_DNS, "notification-commands.eqcms")
```

`Nats-Msg-Id` не равен `callback_request_id`: равенство приводило бы к тому, что вторая
команда одной заявки отбрасывается брокером как дубликат. Значение детерминировано, поэтому
redelivery события не порождает повторную пользовательскую отправку. `PubAck.duplicate`
проверяется и логируется на уровне `warning`.

Проверка схемы: `npx --yes @asyncapi/cli validate docs/asyncapi.yaml`.

### Callback-service → notify → существующий consumer

Callback-service сохраняет заявку/outbox и сообщает backend через защищённый
`POST /api/service/callback_requests/notify`. Backend отвечает `202` после PubAck,
включая duplicate; это **не** подтверждение доставки уведомления. HTTP `event_id`
попадает только в `Nats-Msg-Id`, а прежний payload содержит `occurred_at`,
`equestrian_id`, `callback_request_id`, `phone`, optional/null `name` и `comment`.
Новых event code, v2 subject/schema/durable нет; metadata `callback` с обязательным
`phone` остаётся прежней. Очереди не очищаются и принудительно не replay-ятся.

Только notification-service выбирает получателей: tenant ADMIN/SUPERUSER ∩ enabled
settings отдельно для email/VK; email — только подтверждённые адреса. Тексты
содержат контакты, но не внутренние UUID. После принятия хотя бы одной команды
email/VK (также duplicate) вызывается прежний backend service PATCH
`/api/service/callback_requests/{id}/notifications-delivered` с
`{"notifications_delivered":true}` и существующим `X-Service-Key`.
Backend relay передаёт обновление callback-service и сохраняет **полный** response
DTO заявки; клиент уведомлений не читает/не логирует тело ответа. Это не SMTP/VK
receipt. Без получателей или при сбое всех публикаций флаг не подтверждается;
частичный сбой сохраняет подтверждение успешного канала и существующий NAK/retry.

`tests/fixtures/callback_notify.json` — synthetic contract fixture, экспортированный
production HTTP notify router и NATS serializer backend (контролируемый PubAck,
без lifespan/БД/брокера). Обновление из корня монорепозитория:

```bash
(cd services/backend && PYTHONPATH=src uv run python \
  ../notification-service/tests/support/export_callback_notify.py \
  ../notification-service/tests/fixtures/callback_notify.json)
```

`tests/unit/test_callback_privacy.py` и
`tests/unit/messaging/test_callback_notify_compatibility.py` проверяют diagnostics,
сохранение wire/metadata, тексты, routing, PubAck/partial failure и delivery client.
Ошибки callback validation/consumer/publisher и main-backend HTTP не должны
печатать input, response body, service keys или transport exception chains.

Существующий `python -m smoke_harness` — только bounded synthetic failure test
со scripted publishers, disabled by default; guards `local`, точные UUID/fixture
и `example.test` сохраняются. Harness не проверяет новый intake/outbox/HTTP notify
или реальный NATS и не заменяет live acceptance. Не использовать его для обхода
локальных guards, внешних email/VK отправок, очистки или replay очередей.

Paired real HTTP/NATS проверка остаётся INF/QG prerequisite: отдельные notify
credentials и CIDR, backend с `--no-proxy-headers`, корректный ingress/privacy,
существующие SITE_EVENTS/durable без изменений. Обычный notification→backend
service key не заменяется notify/peer ключами. Unit PASS не включает intake и не
доказывает production размещение/защиту ingress или отправку внешним провайдерам.

### Startup: callback durable без silent repair

Перед pull subscription startup читает существующий
`SITE_EVENTS/notification-service-callback-requested` через `consumer_info`.
Совместимый durable переиспользуется без `add_consumer`/update/delete. Проверяются
имя, единственный callback subject, `deliver_policy=all`, explicit ACK, configured
ACK wait/max deliver (канонически 30s/5), pull delivery, отсутствие backoff,
headers-only и иных replay semantics. Server-default limits/description сохраняются.
Несовместимость немедленно завершает setup с `NatsConsumerConfigurationError`;
в diagnostics только имена несовместимых полей, не значения config или сообщения.
Никакого автоматического исправления, purge или принудительного replay нет.

Только `NotFoundError` разрешает штатное создание отсутствующего durable с прежним
контрактом. Отсутствующий чужой stream не создаётся: применяется прежний bounded
startup retry; прочие lookup/config ошибки не ретраятся и не разрешают provisioning.
Оператор должен явно согласовать исправление несовместимой topology перед новым
запуском; startup не является migration tool. Regression:
`tests/unit/messaging/test_callback_durable_topology.py`; real mismatch/restore gate
проводится на существующем NATS отдельно от автономных unit tests.
