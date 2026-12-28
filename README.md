# Atlas Gate

Gate **0.4.70** включает [восстановление соединения до отправки HTTP](docs/DEPLOYMENT.md#прямой-канал-gate-и-router).
В кандидате **0.4.71** [сверка по событиям](docs/EVENT-RECOVERY-202.md)
заменяет периодический обход журнала. Версию запущенной службы показывает
`GET /harness/health` в поле `version`.

Самостоятельный централизованный Gate для Atlas Harness/EDT и нескольких Router.
Claude/Codex SDK, подписочные входы и SDK история находятся на Router. На одной
машине Gate и Router работают на разных портах; удалённые Router доступны через
HTTPS или исходящий NAT connector. Продолжение беседы сохраняет своего владельца.

Python >=3.12, uv: `uv sync --locked`, подготовить защищённый `.env` по
`.env.example`, затем `uv run atlas-gate`. Админка `/harness/admin/` требует
ATLAS_TOKEN, включая loopback. Runtime данные Gate по умолчанию в `gate/`,
в production использовать абсолютные пути и ограниченные ACL.

Router требует NODE_ID, NODE_DB, непустой токен, TRUST_LOCAL=false и выключенный
встроенный Gate. Одобренные узлы в nodes.json определяют org/route/account права.
Account groups разделяют подписочные аккаунты; общий аккаунт нескольких Router
получает одну группу. Новая сессия выбирает готовый узел с доступной ёмкостью;
resume/tools/interrupt/compact/events идут на сохранённый node.

- [Создание и закрытие сессии](docs/SESSION-CONTRACT.md)
- [HTTP и сверка сохранённого результата инструмента](docs/SESSION-RESILIENCE-WIRE.md)
- [Окна моделей и обновление профиля](docs/CONTEXT-WINDOWS.md)
- [История разделения Gate и Router](docs/IMPLEMENTATION.md)
- [Единый контракт восстановления Harness — Gate — Router (RFC)](docs/SESSION-RESILIENCE-CONTRACT.md)
- [Поставленные возможности и границы клиентов](docs/SESSION-RESILIENCE-STATUS.md)
- [Открытый каталог и настройки харнеса](docs/HARNESS-DISCOVERY.md)
- [Повторы, квитанции и неизвестный исход](docs/RETRY-RECEIPTS.md)
- [Поставка Gate 0.4.7 и Router 0.8.4 на VDS](docs/RETRY60-DEPLOYMENT.md)
- [Рекон и первичные источники](docs/RECON-STAGES.md)
- [Установка, cohost, mTLS и NAT](docs/DEPLOYMENT.md)
- [Прямой mTLS к Router, резерв через FI и раздельные соединения](deploy/direct-mtls/README.md)
- [Оба продукта на новом сервере](docs/PARALLEL-DEPLOYMENT.md)
- [Миграция и rollback](docs/MIGRATION.md)
- [Один активный Gate / восстановление](docs/HA-ADR.md)
- [Приёмка и ограничения выпуска](docs/ACCEPTANCE.md)
- [Концепция](docs/GATE-ROUTER-CONCEPT.md)
- [Вложения: возможности маршрутов, закрепление и инструменты страниц](docs/ATTACHMENTS.md)

Разработка: `uv run pytest`, `uv build`; в ui — `npm ci`, `npm test`,
`npm run build` (включает typecheck). Для HTTP интеграции задать ATLAS_TEST_ROUTER_ROOT
на отдельный Router checkout и запустить suite его тестовым Python venv.
Без переменной сетевые тесты пропускаются. Production Gate не зависит от Router
Python-пакета или SDK. Реальный Codex тест opt-in ATLAS_LIVE_CODEX=1 использует
существующий ChatGPT вход и подписку; обычные тесты работают с временными БД/stub.

Исправление восстановления квоты: [выпуск 0.2.1](docs/RELEASE-0.2.1.md).

Поиск SDK и оригиналы файлов по умолчанию: [контракт](docs/SDK-WEB-FILES.md), [выпуск 0.2.0](docs/RELEASE-0.2.0.md).

Учёт токенов и кеша в админке: [docs/TOKEN-USAGE.md](docs/TOKEN-USAGE.md).
