# Каталог и настройки харнеса

Базовый контракт [#9](https://github.com/soltyy/atlas-gate/issues/9) описан в `/openapi.json`:
схемы `Discovery`, `HarnessSettings`, `ClientProfile`.

## Открытая ручка

`GET /harness/discovery` — JSON, без токена. Возвращает `schema_version=1`,
service/version, относительные пути enrollment/settings/profile/LLM/agent/context,
способ авторизации устройства, алгоритм подписи профиля и общие ограничения:
agent_sessions_per_device, anthropic_version, agent_context_source=session-sdk.

`models[]` — объединение всех настроенных моделей неархивных организаций:
model, display_name, kind, protocol, context_window, max_output, enabled,
limits_source и стабильный catalog_id. Включены gateway и подписные
router-agent модели, в том числе настроенные, но выключенные. Одинаковые
варианты объединяются; разные окна, протоколы или виды маршрутов сохраняются
отдельно. `enabled=true` означает включение хотя бы в одной организации,
а не право конкретного устройства или готовность аккаунта. Нет org/route/node
IDs, upstream адресов, ключей, промптов, MCP и политик организации.

Пустое/неизвестное настроенное окно либо max_output отдаётся как null.
Каталог не делает prompt и не расходует подписку. Он не включает произвольные
неодобренные модели из SDK-провайдера вне конфигурации Gate. Ошибки загрузки
конфигурации администратор видит через существующий reload/admin API.

## Полные применимые настройки

`GET /harness/settings` с `Authorization: Bearer <device_token>` возвращает:

- schema_version, service_version, endpoints и общие limits;
- profile — полный JSON подписанного профиля своей организации;
- profile_jws — тот же JWS, что отдаёт прежний `/harness/profile`;
- profile_signing_key — публичный JWK для проверки, без приватного ключа.

В profile находятся profile_version, issued_at, ttl_seconds, версии приложения,
канал обновлений, org, routes, models, pricing, agents с prompts/settings,
mcp, policy, builtin_tools, overrides, feature_flags, quota и audit.
Устройство получает свою организацию независимо от query-параметров.
Неверный/истёкший/отозванный токен — 401, архивная организация — 403.
Неподписанный профиль — 503. Отсутствующие gateway ключи и каталог Router
обрабатываются тем же источником, что в прежнем профиле; discovery шире,
чем доступный устройству набор моделей.

JSON profile читается из persisted JWS, а не параллельного mutable словаря:
reload не разрывает JSON, подпись и версию. Старый JWS endpoint совместим.
Параметры транспорта endpoints/limits вне profile защищаются HTTPS; JWS
подписывает именно profile. Текущий расход квоты получается отдельным
GET quota, текущий размер подписного контекста — GET agent_context с session_id.

## Как харнес применяет данные

1. По настроенному адресу Gate прочитать discovery и поддерживаемую schema_version.
   Все endpoints разрешать относительно этого адреса, сохраняя тот же origin.
2. Пройти enrollment, закрепить полученный profile_signing_key и device_token.
3. Прочитать settings. Проверить JWS закреплённым enrollment ключом, сравнить
   декодированный payload с profile. Ключ из settings не заменяет закреплённый
   ключ автоматически. Проверить ttl/issued_at и минимальную версию приложения.
4. Атомарно применить profile своей организации: модели/маршруты, выбранного
   агента, MCP и инструментальные политики, квоты и ограничения overrides.
   Для выбора использовать profile.models и profile.routes, а не публичный union.
5. При старте и обновлении перечитывать settings с If-None-Match. 304 сохраняет
   прежний снимок. 401 требует refresh/enrollment, 403 прекращает использование
   корпоративного профиля. Неизвестная schema_version не применяется молча.
6. Создать agent session с выбранной моделью и агентным system_prompt; все
   продолжения идут через выданный публичный SID. Индикатор контекста подписки
   читать из session-sdk: configured context_window не заменяет runtime лимит.

## Версия, кэш и источники

Обе ручки возвращают ETag по каноническому JSON. Списки If-None-Match, слабое
W/ сравнение и * поддерживаются; ответ 304 без тела. Discovery: public, no-cache;
settings: private, no-cache и Vary: Authorization, X-API-Key. ETag сохраняется
при неизменном представлении. Перезапуск может изменить сведения об узле и
статус окна даже при прежней конфигурации. ETag settings отличается от ETag legacy JWS,
поскольку различаются представления. Изменения контракта требуют schema_version;
profile_version описывает содержимое организации.

HTTP семантика основана на [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.2),
разделение общего и private кэша — на
[RFC 9111](https://www.rfc-editor.org/rfc/rfc9111.html#section-3.5).
Путь выбран `/harness/discovery`: собственная спецификация не выдаётся за
зарегистрированный стандарт `/.well-known/`; его регистрация описана в
[RFC 8615](https://www.rfc-editor.org/rfc/rfc8615.html#section-3.1).

HTTP проверки проходят публичный discovery → enrollment → settings/JWS →
reload/cache, отказы доступа, разные организации и Gate restart. Сетевой
тест харнеса читает settings, выбирает разрешённую модель и default агент,
создаёт session через настоящий Gate/Router HTTP, выполняет prompt и читает
context. Это проводка тестового харнеса; автоматическое подключение нового
endpoint в установленной EDT этим Gate PR не заявляется.


## Единый контракт модели (#13)

`profile.models[]`, discovery и `admin/orgs/{id}.model_contracts` используют
один опубликованный снимок. Числа вложений входят в подписанный профиль;
`attachment_routes` сохранён как совместимое представление тех же полей.
Gate может обновить [окно модели](CONTEXT-WINDOWS.md) без admin reload.
В кандидате 0.4.71 чтение settings или прежнего profile проверяет свежесть
окна до ответа 304. Публичный discovery не заменяет обновление профиля.

Ключ модели в организации — `route_id/model`. Вкладки «Модели» и «Агенты»
показывают окно/ответ и шесть ограничений: файлов за ход, байт на файл,
суммарных байт, символов текста, страниц PDF, пикселей страницы. Там же видны
возможности и источник. Нулевые/отсутствующие значения отображаются как
«неизвестно». Для router-agent источником окна служит SDK. Черновик
организации не меняет подтверждённую ёмкость SDK. Числа не
копируются в настройки или версии агента.

`limits_source=configured` описывает лимит конфигурации Gate; `attachments.source`
указывает происхождение возможностей Router. Текущие использование и эффективное
окно сессии остаются данными SDK. Неизвестный подписочный max_output не заполняется
лимитом API того же семейства моделей.


Решение по ответу: подписочные маршруты публикуют `output_policy=sdk-default`,
`output_budget=null`: SDK управляет генерацией без искусственного потолка Gate.
API маршруты — `output_policy=harness-budget`, бюджет 4096 при неизвестном max_output
либо настроенное число с защитным потолком 393216 и ограничением окном. Это бюджет
запроса харнеса, а не объявление неизвестного аппаратного предела модели. Оба поля
подписаны и отображаются на всех поверхностях. Подтверждённый max_output остаётся
отдельным nullable показателем. Решение сохраняет агентные рассуждения/инструменты.


Источники решения (проверены 06.10.2026):
[публичный Python API Codex SDK](https://github.com/openai/codex/blob/main/sdk/python/docs/api-reference.md)
и [переменные Claude Code](https://code.claude.com/docs/en/env-vars).
Claude документирует модельные defaults/caps max output и влияние увеличения
выхода на доступное окно до компактизации; фиксированный thinking budget связан
с max output. Поэтому общий произвольный потолок поверх обоих подписочных SDK
не считается достоверным пределом и не вводится этим изменением.
