# Изображения в результатах инструментов — Gate #30

Зависимости: Router #53, Harness #192. Реализация протокола в PR не означает выпуск или live SDK приёмку.

Клиент запрашивает `SessionCreate.toolResultImages: true` (strict bool, default false). Gate передаёт флаг Router без изменения. Router подтверждает его в `SessionCreated.toolResultImages`; старый промежуточный Gate, который отбросил поле, получает false. Глобальная `attachments.toolResultImages` в подписанном профиле — возможность узла, а не подтверждение конкретной сессии.

`GET /harness/agent/sessions/{sid}/attachments` сохраняет прежнюю оболочку `{"attachments": ...}`, но получает negotiated capabilities из Router `GET /v1/sessions/{id}/attachments` (`{"capabilities": ...}`). Старый Router без такого endpoint сохраняет остальные известные возможности, а `toolResultImages` возвращается false.

`POST .../tool_result` допускает необязательный `attachments` с существующими полями `kind`, `filename`, `mediaType`, `data`, `sizeBytes`; только image, MIME png/jpeg/gif/webp, base64 bytes. Перед передачей Gate проверяет владельца/организацию/маршрут/закреплённый узел, bound flag и прежние объявленные Router лимиты. Отсутствующий или false flag возвращает `unsupported_media`; некорректные изображения — `attachment_invalid`; превышение лимитов — `attachment_limit`. Gate не доверяет `sizeBytes` вместо длины декодированных байтов.

Для запроса без изображений negotiation не требуется: прежние текст, isError, idempotency и raw forwarding сохранены. Policy/permission режимы не расширяются.

Проверка: реальные временные Gate и Router HTTP servers, stub сценарий backend receiver; no provider inference. Signed model discovery, bound acknowledgement, exact typed image values, image-only/base64/MIME/count refusal before forwarding, старый middle schema с отброшенным create flag, unchanged text path. Это transport доказательство, не проверка Claude SDK.

```sh
ATLAS_TEST_ROUTER_ROOT=/path/to/router uv run --with /path/to/router pytest tests/test_tool_result_images.py tests/test_attachment_contract.py -q --tb=short
```

## Harness #656. Внешний результат с изображением

Для обычной доставки достаточно прежнего `POST /tool_result`. На Gate изменены условия допуска. При неоднородном каталоге Router сообщает `attachments.toolResultImageModels`, а Gate показывает поддержку только в пересечении всех доступных узлов для выбранной модели. При отсутствии списка работает прежний общий флаг. Неверный список не даёт разрешения. Для реальной сессии обязательны и положительный исходный CREATE, и возможности её текущей привязки. Обычная и защищённая доставка после обрыва проверяют эти условия. Непосредственно перед передачей выполняется локальная повторная проверка устройства, доступа, моделей основной и дочерних ролей и идентичности привязки. Для текста дополнительных запросов нет.

Пример ниже сокращён до значимых полей. Используйте идентификаторы из ответов своей новой диагностической сессии. Параметр модели должен соответствовать подписанному профилю. Первый запрос включает объявление внешнего инструмента.

```http
POST /harness/agent/sessions
Content-Type: application/json

{"model":"gpt-6.1-sol","toolResultImages":true,"tools":[{"name":"read_probe","description":"Synthetic image","parameters":{"type":"object","properties":{}}}]}

HTTP/1.1 200 OK

{"id":"s","toolResultImages":true}

GET /harness/agent/sessions/s/attachments

HTTP/1.1 200 OK

{"attachments":{"image":true,"toolResultImages":true}}
```

Вызов инструмента должен поступить из исходного хода. Пример события основного агента и ответа с корректным белым PNG, 1×1, 69 байт. В испытаниях используется непредсказуемая метка в пикселях.

```json
{"type":"tool_call","id":"t","callId":"c","name":"read_probe","input":{}}
```

```http
POST /harness/agent/sessions/s/tool_result
Idempotency-Key: tool-result:s:c
Content-Type: application/json

{"callId":"c","content":"observation","isError":false,"attachments":[{"kind":"image","filename":"probe.png","mediaType":"image/png","sizeBytes":69,"data":"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"}]}

HTTP/1.1 200 OK

{"ok":true,"callId":"c","status":"accepted"}
```

`accepted` подтверждает приём результата ожидавшим вызовом. Для доказательства включения в запрос провайдера на стенде перехватывается **вход локального программируемого провайдера**. Внешней квитанции включения в IMG нет. Подтверждение ответа в исходном ходе читается из его событий, включая `subagent_done` выбранной задачи и заключительный `result`. В Claude адрес дочернего вызова приходит внутри `agent`, у Codex в `taskId`. Храните привязку к поколению из событий делегирования. В обычном POST адресат определяется по исходному callId. Заменять его или посылать дополнительную реплику нельзя.

| Наблюдение | Действие |
|---|---|
| 422 `unsupported_media` | Отказать явно. Не заменять кадр текстом |
| 503 `attachment_capabilities_unavailable` | Возможности временно не подтверждены. Проверить доставку исходной операции |
| 403 `policy_denied`, 409 `router_identity_mismatch` | Прекратить передачу, разрешение или адрес изменились |
| 409 `idempotency_conflict` | Этот ключ уже связан с другим телом |
| 409 со статусом `turn_not_waiting` | Не доставлять поздний результат закрытому вызову |

### Обрыв и проверка той же доставки

Сначала доступна обычная квитанция `GET /harness/agent/sessions/s/commands?requestId=tool-result%3As%3Ac`. Если её недостаточно, для согласованного расширения проверки первоначального допуска используется

```http
GET /harness/agent/sessions/s/turns/t/tool-result-recovery?callId=c&bodySha256=<sha256>&initialAdmission=1
```

Проверяются sessionId, turnId, callId, requestId и bodySha256. SHA-256 берётся от всего тела в UTF-8 по [правилам Gate](SESSION-RESILIENCE-WIRE.md), включая метаданные вложения. Для примера на Python это `json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()` до хеширования. Дайджест PNG — другое значение.

* Потерян ACK. При `{"operationRegistered":true,"outcome":"accepted","retryAllowed":false}` нового POST нет.
* Запрос потерян до Gate. При `{"operationRegistered":false,"outcome":"unknown","retryAllowed":true}` и действительном `admissionProof` допускается только сохранённое исходное тело, тот же ключ и заголовки `X-Atlas-Tool-Result-Turn: t`, `X-Atlas-Tool-Result-Admission: <admissionProof>`. При уже зарегистрированной операции следовать [штатному протоколу](SESSION-RESILIENCE-WIRE.md).
* Иной неизвестный исход, смена boot без подтверждения, потеря байтов либо Stop не дают права на новое действие, захват или отправку другого кадра. После рестарта основным доказательством может остаться только сохранённый ACK.

У обычного IMG нет гарантии краткоживущего хранения. В частности, очередь connector сохраняет тело в SQLite. Предложение OBS из документа Router `docs/SKY-OBS-LIVE-656.md` пока не реализовано и не объявлено.
