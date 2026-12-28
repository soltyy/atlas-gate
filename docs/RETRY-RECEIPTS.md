# Повторы и квитанции Gate/Router

Gate #60; клиентская реализация — Harness #328/#329, UI #305.
Базовый контракт действует с Gate 0.4.7 и требует Router с durable_commands/durable_events.
Наличие обновлённого сервера не включает повторы в ещё не обновлённом клиенте.

## Идентичность и результат

Изменяющий запрос получает стабильный клиентский `Idempotency-Key` ДО отправки.
Для сессионной команды Gate вычисляет commandId = SHA256(device_id + ':' + key).
Fingerprint включает HTTP method, локальный путь закреплённой сессии и JSON body.
Тот же ключ/параметры воспроизводят исход; другой payload/session — 409
idempotency_conflict. Время повторов не меняет key, turnId, callId, владельца,
узел или модель. Новый логический запрос получает новый key.

Полученный ACK команды и завершение SDK-хода — разные факты. Например, 202
prompt подтверждает принятие хода, а конечный результат читается в events/receipt
хода. 200 tool_result подтверждает доставку результата, а не успех всего задания.

## Матрица

Все сессионные пути ниже под `/harness/agent/sessions/{publicGateSessionId}`.
SDK resume alias не является HTTP ID. Полномочия device/org, node/route и
data-class проверяются и при повторе, и при чтении квитанции. Чтение/отмена своей
операции не требует повторного разрешения отозванной SDK-функции/модели, но не
обходит отзыв устройства, узла, организации или запрет класса данных.

| Операция | Идентичность | Подтверждение / повтор |
|---|---|---|
| GET sdk-tools, files, documents/page, context, turns/events | Session + параметры GET | Повторяемое чтение, новый receipt не создаётся; context — актуальное состояние, events дедуплицируются по seq |
| POST /harness/agent/sessions | Явный Idempotency-Key; отдельный namespace create:hash | Повтор того же POST даёт cached create/rejected либо сверяет Router journal. Отказ с X-Atlas-Create-Outcome:rejected и X-Atlas-Create-Key подтверждён. Unknown не разрешает создать другую сессию |
| POST /prompt?mode=async | Явный key; legacy default prompt:GateSid:turnId | 202 ACK + events результата; receipt или повтор исходного POST |
| POST /files, /documents | Явный key + оригинальный body | Каталог/ACK и receipt; повтор не заменяет проверку hash/размера/владения файла |
| POST /tool_result | Явный key; legacy default tool-result:GateSid:callId | ACK доставки + receipt; инструмент в клиенте второй раз не исполняется |
| POST /compact | Явный key; Prefer:respond-async рекомендуется | 202 commandId → GET receipt. Legacy POST ждёт итог. Обрыв HTTP/connector не отменяет inference |
| POST /tools, /steer, /interrupt, /tasks/{id}/stop; DELETE files/documents/session | Явный key | ACK/terminal response + receipt. На другой логический Stop нужен новый key; старый ACK не отменяет новый ход |
| POST /turns/{turnId}/stop | Сохранённый ключ Stop, тело `{}`, исходные публичный SID и turnId | При `turnScopedStop.supported=true` Gate и Router привязывают доставку к конкретному ходу и запуску Router. |

Без явного ключа прочие legacy изменения получают случайный ID Gate: совместимость
одного вызова сохранена, но потерянный ACK не позволяет клиенту восстановить key
догадкой. Для безопасных повторов новый клиент обязан назначать ключ сам.

## Чтение квитанции без повторной отправки

С Gate 0.4.60 обычный GET хода или `/sdk-tools` включает поле
`turnScopedStop: {"version":1,"supported":true|false}`. Gate проверяет объявленные
возможности привязанного Router для конкретного boot. Клиент сохраняет ключ
Stop вместе с владельцем и целевым ходом до отправки. После обрыва он читает
команду по ключу на прежней публичной сессии. Если старый Stop вообще не дошёл
до Gate, авторизованный GET по ключу выдаёт 404 с `X-Atlas-Command-Lookup: absent`.
Этот признак относится только к данным устройству, SID и моменту чтения.
Клиент может доставить `POST /turns/{turnId}/stop` с исходным ключом и пустым
JSON-объектом. У зарегистрированного legacy `/interrupt` другой fingerprint:
409 `idempotency_conflict` требует наблюдать первоначальную команду. Та же защита
срабатывает, если legacy-запрос приходит после регистрации адресного Stop.

При 200 POST и GET команды возвращают одинаковую квитанцию со свойствами
`version`, `nodeId`, `bootId`, `sessionId` (публичный SID), `turnId`,
`requestId` (значение `X-Atlas-Command-Id`), `ok`, `settled`, `closedCalls`,
`terminalSeq` и `terminalState`. Итог хода читается из его собственного журнала.
При 409 `turn_stop_not_current`, `turn_stop_in_progress`,
`turn_stop_native_owner_unconfirmed` или `turn_stop_requires_reconciliation`
клиент сохраняет ответ команды и сверяет исходный ход. Последний код допускает
частично выполненное прерывание. При отсутствии
доказательства о закрытии конкретного callback клиент сохраняет прежний checkpoint.
Возобновить доставку зарегистрированного адресного Stop после потери первого POST
можно только по подтверждённому отсутствию команды на прежнем экземпляре Router.
После смены boot Gate читает квитанцию, закреплённую за первоначальным владельцем.

```
GET .../{sid}/commands/{commandId}
GET .../{sid}/commands?requestId=<исходный Idempotency-Key>
```

Эти endpoints читают сессионные операции, включая prompt, files, tool_result,
control и compact. Session-create использует отдельный механизм повторного POST
с тем же ключом; эти сессионные endpoints его не заменяют.

Подтверждённый результат возвращает исходный HTTP status/body (как compact в
прежнем протоколе) и заголовки:

```
X-Atlas-Command-State: complete
X-Atlas-Command-Id: <opaque commandId>
```

Значение status может быть и 4xx/5xx: подтверждённый отказ воспроизводится,
не превращается в новый запрос. Ответ Gate нормализует Router errors существующим
образом. Для pending:

```json
{"commandId":"...","sessionId":"...","state":"pending","receiptState":"started"}
```

HTTP 202, Retry-After:1. `pending` означает наблюдение операции Gate, не доказательство
того, что модель уже работает. receiptState может быть unconfirmed/unavailable/missing.
При unknown/expired/malformed Router receipt: 503 command_outcome_unknown с command_id
и receiptState. Ни этот статус, ни 404 отсутствующей операции/сессии не доказывают
«действия не выполнялись». Доступ только по commandId/hash без owner session невозможен.
Чтение квитанции не восстанавливает SDK и не запускает inference.

### Подтверждённый отказ prompt до отправки (#98)

Изменение требует установки соответствующего выпуска Gate; локальные HTTP-тесты
не заменяют установленную сквозную приёмку Harness → Gate → Router.

`POST .../{sid}/commands/reconcile` с `version:1`, исходными `requestId`,
`turnId` и `bodySha256` может закрыть уже сохранённый complete503 только при
наличии внутреннего Gate-свидетельства preflight отказа. Оно записывается в
`router_operations` одной транзакцией с исходным HTTP-ответом. Свидетельство
привязано к device/org, session/turn, исходному body hash и node/boot/route/model.
Поле ошибки `deliveryState:not_sent`, её текст или статус 503 сами по себе
доказательством не являются.

Сверка создаёт стабильную `proofType:admission_fence`, `outcome:not_sent`,
`sealed:true`, `requiresNewIntent:true` и возвращает прежний version1 ответ
409 `command_not_sent` с `X-Atlas-Command-Outcome:not_sent` и
`X-Atlas-Recovery-Version:1`. Исходная complete503-квитанция и её GET остаются
неизменными. Поздний исходный POST получает ту же 503-квитанцию без новой отправки.
Продолжение возможно отдельным intent с новым key и turn после сохранения proof;
identity, доверие узла, boot, drain и текущая политика проверяются обычным путём.

Старые complete503-записи без внутреннего provenance, включая исходный инцидент
`b5aa5b68fafe8247f27458dd9a39a0c134eeb499381850271c55def8fd008044`,
автоматически не повышаются до negative proof. Имеющихся HTTP-полей недостаточно:
похожий ответ мог быть получен от Router после отправки. Такие записи,
unknown/потерянный ACK, arbitrary5xx и turn под другим ключом остаются
observation-only (202). Нужна отдельная проверенная процедура восстановления;
удалять операцию, сбрасывать её в prepared или угадывать not_sent нельзя.

### Импорт отдельного проверенного operator witness

Для исторической операции доступен только внутренний метод
`Operations.import_prompt_rejection(command_id, witness)`; HTTP repair API нет.
Это привилегированное действие оператора после независимой проверки журналов.
Отсутствие команды в Router DB или похожий текст ошибки не заменяют positive
evidence остановленного процесса на исходном endpoint.

Оператор сохраняет неизменный audit JSON в своём root-каталоге, root:0600;
проверяет владельца/режим, читает точные bytes и добавляет к `witness` поля
`auditRef` (абсолютный путь) и `auditSha256` (SHA256 этих bytes). Сам audit JSON
не должен содержать свой будущий hash. Метод доверяет выполненной оператором
проверке файла, не открывает его и не обращается в сеть.

Witness имеет `version:1`, `source:operator_process_down`,
`dispatchStarted:false`, `reason:identity_unconfirmed` либо `node_unavailable`;
содержит точные `commandId/deviceId/org/sessionId/turnId/bodySha256/nodeId/bootId/
method/path/route/model`, исходные `created`, `httpStatus:503`, `responseSha256`
(SHA256 исходного сохранённого UTF-8 response), а также `stoppedAt`,
`rejectedAt`, `startedAt` как UTC Unix seconds. Полный положительный интервал
обязателен: `stoppedAt <= created <= rejectedAt < startedAt`. `rejectedAt`
подтверждается исходным Gate HTTP log, не подставляется равным `created` из-за
отсутствия другого времени. В audit остаются источники этих фактов.

Под `BEGIN IMMEDIATE` метод сверяет все исходные поля, текущие owner/org и
local/node/route/model binding. Закрытая binding и последующий boot допустимы:
proof сохраняет boot исходной операции. Меняется только nullable
`admission_rejection`; исходные state/status/response, квота, история и binding
сохраняются. Повтор того же witness идемпотентен; замена или несовпадение — 409.
После импорта клиент владельца использует обычный version1 reconcile; сам
импорт не создаёт fence, сессию или SDK-ход.

## Что восстанавливает Gate

В 0.4.70 на [прямом канале](DEPLOYMENT.md#прямой-канал-gate-и-router) Gate
может заменить оборванное соединение только до отправки заголовков HTTP.
После начала отправки потеря ответа требует сверки.

В кандидате 0.4.71 [фоновая сверка](EVENT-RECOVERY-202.md) читает журнал
при запуске и по сигналам об изменении операции или доступности узла.
На одном узле проверки одного вида выполняются по очереди. Для временного
отказа предусмотрена ограниченная серия проверок исходной записи. Исчерпание
попыток оставляет её открытой до новых сведений. Клиент по-прежнему может
читать квитанцию. Само чтение не перезапускает серию проверок. Если новая
разрешённая передача потеряла свой ответ, Gate снова сверяет исходный ключ.

Новых обязательных полей для старых клиентов нет. Без сохранённого ключа
и тела Gate не может восстановить локальный вывод инструмента за клиента.
После потери ACK `tool_result` сначала читать команду по ключу, затем при
необходимости [сверять исходный вызов](SESSION-RESILIENCE-WIRE.md).
Даже HTTP 200 от `tool-result-recovery` может означать `unknown`.
При `retryAllowed=false` сохранить результат без досылки. Отмена ожидания
не разрешает повторить инструмент или отправить остановленную реплику.

## Доставка и потеря ответа

1. После локального client→Gate ConnectTimeout клиент может повторить безопасный
   GET или тот же запрос с прежним ключом. Одного server error code gateway_down
   недостаточно, чтобы назвать запрос неотправленным. Клиентская классификация
   и backoff/pending — Harness #328/#329.
2. Gate сохраняет prepared до отправки. При неоднозначной доставке хранит unknown.
   Повтор сначала читает Router `/v1/commands/{id}` на том же узле. Валидный complete
   (state/status/response и requestId, если поле присутствует) фиксируется в Gate; started/unknown/expired,
   чужой requestId и повреждённые ответы никогда не разрешают исполнение.
3. Для команд, допускающих повтор после сверки, повтор отправки возможен только после Router 404 И
   нового probe, подтвердившего исходный bootId, прежнюю binding и durable_commands.
   Router сохраняет tombstone expired, поэтому истечение receipt не становится 404.
   Один Gate/SQLite и per-operation lock сериализуют доставку. Смена boot или legacy
   операция без boot запрещают повтор даже при 404. Это условный безопасный replay,
   а не вывод «любое 404 означает не принято».
4. HTTP 5xx на канале mutation может принадлежать relay/connector после успешного
   исполнения. Gate сверяет журнал Router до terminal фиксации. Истинный terminal
   5xx воспроизводится; неподтверждённый 5xx остаётся unknown, не отнимает квоту как
   доказанный отказ и не запускает failover.
5. Для prompt отказ до отправки из-за неподтверждённой доступности узла
   может сохраниться как `503 node_unavailable` с `deliveryState:not_sent`.
   Повтор прежнего ключа воспроизводит этот отказ. Для нового ввода требуется
   подтверждение по правилам #98 выше. Сам по себе HTTP 503 такого права
   не даёт. Для `tool_result`, `/tools` и файлов действуют отдельные условия
   из [HTTP-карты](SESSION-RESILIENCE-WIRE.md) и раздела ниже.

## Восстановление обычной загрузки файла в Gate 0.4.52

Для `POST /harness/agent/sessions/{id}/files` клиент сохраняет ключ и тело запроса
до первой отправки. После обрыва он проверяет каталог той же сессии. Совпадение ID,
SHA-256 и размера каждого требуемого файла позволяет продолжить подготовку того же
сообщения. Если данных не хватает, клиент сверяет исходную команду и досылает тот же
запрос. Повторный запуск инструмента, создавшего вложение, для этого не требуется.

| Наблюдение клиента | Действие |
|---|---|
| POST вернул `503 command_outcome_unknown` с исходным `error.command_id` | Сохранить сообщение и вложение в ожидании. Читать `GET .../commands?requestId={исходный ключ}` в той же сессии. |
| GET вернул `202 pending` | Продолжать наблюдение. При подтверждённом отсутствии файла и записи команды повторить прежний POST. Gate заново проверяет привязку и журнал Router. |
| Подлинный ответ Gate на эту команду содержит `X-Atlas-Command-State: complete`, исходный `X-Atlas-Command-Id` и `503 node_unavailable` с `error.deliveryState=not_sent` | Завершить автоматическую сверку этой команды, сохранить файл и показать отказ. Такой ранее записанный ответ Gate вернёт и при следующем запросе с тем же ключом. |

Для новых временных отказов **до передачи тела** Gate сохраняет свидетельство
локальной проверки вместе с идентификатором команды, владельцем, сессией, узлом,
boot и хешем тела. Клиент получает `command_outcome_unknown`. Для досылки Gate
проверяет исходный boot, подтверждённое отсутствие команды и поддержку
`durable_commands`. Готовый ответ Router имеет приоритет. Перед передачей Gate
снимает отметку о неотправке, чтобы обрыв после записи файла можно было сверить
по фактическому журналу. Ответ неизвестного посредника или текст старого 503
не создаёт свидетельства. Старые завершённые команды сохраняют исходный ответ.

На прямом пути и через FI отсутствие команды подтверждает ответ журнала с
идентификаторами Router и его boot. Для исходящего Connector Gate связывает
ответ с конкретным завершённым запросом своей очереди к этому узлу. В обоих
случаях Router проверяет ожидаемый boot при приёме повторного POST. Положительная
квитанция должна содержать исходный `requestId` команды Router.

## Хранение и restart

- Gate router_operations и create bindings не имеют автоматического TTL в этой
  реализации: сохраняют ключ/fingerprint/status/body в Gate SQLite. Backup/restore
  этой БД — часть сохранения гарантии; новая/потерянная БД её не восстанавливает.
- Router по ATLAS_NODE_JOURNAL_RETENTION_SEC (по умолчанию 7 дней) очищает response
  завершённых команд, оставляя expired tombstone. GET commands возвращает state:expired;
  повтор POST — 410. Если Gate уже сохранил complete, он воспроизводит свой ответ.
- После Gate restart pending сверяется, SDK не запускается повторно. После Router
  restart журнал complete читается без SDK; started становится unknown. Повторное
  исполнение unknown не разрешается. После client restart сохраняются исходные key
  и pending-состояние; новый ID запрещён как замена утраченного результата.
- Connector node_work: lease 40 с, HTTP delivery deadline 70 с, сборка complete/expired
  записей через сутки. Это параметры доставки, не срока inference. Просроченный
  relay-ответ требует Router receipt; lease retry использует прежний Idempotency-Key.

## Квалификация и границы

`ATLAS_TEST_ROUTER_ROOT=<checkout>` и тесты test_retry_contract,
test_tool_result_recovery, test_create_replay, test_compact_pending,
test_network_gate: настоящие HTTP Gate/Router, временные SQLite и ключи, stub SDK.
Проверяются до/после приёма, relay 502, конфликты, отрицательные/невалидные receipts,
перезапуски приложений с той же БД, owner/data-class/node и реальный Connector.
Это не proof новой доставки установленным UI Harness и не выяснение первопричины
сетевого инцидента. Платные запросы провайдеров для квалификации дедупликации не нужны.
