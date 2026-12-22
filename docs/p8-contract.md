# Практика 8. Контракт рекомендаций для detect_language

Модели определены в `core/advice.py`, интерфейсы — в `services/advice_contracts.py`.
Одна Job соответствует одной попытке. Анализ доступен только для завершённой операции
`detect_language`. Чтение Job или рекомендации никогда не вызывает Tool.

## 8.2. API и сервис (Миша)

Все пути используют действующий X-API-Key. Клиент определяется через get_client_id.
До вызова агента AdviceService получает Job через get_job(client_id=..., job_id=...),
проверяет операцию и статус done/failed, затем ищет существующий совет.
При записи решения сервис получает предложение по advice_id с проверкой client_id
и сверяет принадлежность связанной Job. Чужие записи неотличимы от отсутствующих.

| Запрос | Результат |
|---|---|
| POST /api/v1/jobs/{job_id}/advice без тела | 201 при создании, 200 при повторе или проигранной гонке |
| GET /api/v1/jobs/{job_id}/advice | 200 с текущей записью либо 404 |
| POST /api/v1/advice/{advice_id}/decision | 200 при записи и идентичном повторе |

Все три операции возвращают объект Advice со статусом pending, accepted или rejected.
Пример результата анализа (тестовые UUID и время):

```json
{
  "advice_id": "60a8b980-878e-4e16-bc5e-2ad0b6a71d66",
  "job_id": "67523f17-917f-423a-b9b6-cafd722f9d15",
  "status": "pending",
  "created_at": "2026-12-22T12:00:00Z",
  "proposal": {
    "action": "check_provider",
    "reason": "Проверьте доступность сервиса определения языка.",
    "evidence": [{"field": "error_code", "value": "EXTERNAL_TIMEOUT"}],
    "confidence": 0.9
  },
  "decision": null
}
```

Запрос оператора:

```http
POST /api/v1/advice/60a8b980-878e-4e16-bc5e-2ad0b6a71d66/decision HTTP/1.1
X-API-Key: <тестовый ключ>
Content-Type: application/json

{"decision":"accepted","comment":"Сверю доступность с дежурным."}
```

Ответ 200 содержит тот же объект. Изменяются только два поля:

```json
{
  "status": "accepted",
  "decision": {
    "decision": "accepted",
    "comment": "Сверю доступность с дежурным.",
    "decided_at": "2026-12-22T12:05:00Z"
  }
}
```

Допустимы только decision (accepted/rejected) и comment (строка, непустая после strip).
Время назначает сервер в UTC. Решение не выполняет действие, не меняет Job и не вызывает LibreTranslate.

## 8.3. Адаптер и mock (Вася)

AdviceAgentPort.propose получает JobSnapshot внутри доверенного кода приложения.
Сам mock получает только ToolInput с пустыми строками job_id, document_ref, filename,
media_type и отдельным словарём options. Контекст не содержит заголовков, текста,
пути, имени документа, ключей, сообщений исключений и полных объектов Job.

Два примера options для разных Job:

```json
{"operation":"detect_language","status":"failed","error_code":"EXTERNAL_TIMEOUT"}
```

```json
{"operation":"detect_language","status":"done","language":"fr","language_confidence":90.0}
```

Для done значения берутся из result.language и result.confidence (0–100).
Для failed используется error.code. Mock с именем advise_job реализует Tool.execute
и возвращает ToolResult.success(data). Для первого примера data совпадает с объектом
proposal выше. Допустимые действия:

| Действие | Смысл |
|---|---|
| use_result | Использовать определённый язык |
| verify_language | Проверить язык вручную |
| check_provider | Проверить доступность внешнего сервиса |
| check_contract | Проверить формат ответа провайдера |
| manual_review | Разобрать результат вручную |

До создания Proposal адаптер строго проверяет исходный ответ. Нужны ровно четыре поля
action, reason, evidence, confidence. Неизвестные ключи, в том числе decision и status,
отклоняются без предварительного удаления. Reason — непустая после strip строка.
Confidence — конечное число от 0 до 1 включительно, без bool и преобразования строк.
Evidence — непустой массив объектов строго с field и value. Каждый факт сверяется
по имени поля, типу и значению с исходным контекстом, отдельным от копии для Tool.
После проверки evidence преобразуется в tuple[Evidence, ...], action — в AdviceAction.
Даже при confidence=1 решение остаётся за оператором.

Адаптер ограничивает ожидание одной секундой. Таймаут и ошибка проверки приводят
к ServiceError до сохранения. Запоздалый результат отбрасывается. Повторный анализ разрешён.

## 8.4–8.5. Хранение (Костя)

Реализовать AdviceRepositoryPort для SQLite и PostgreSQL. Все методы фильтруют по
владельцу через Job. Оба get возвращают None при отсутствии доступа или записи.
create_or_get атомарно создаёт UUID и время UTC при вставке. Ограничение UNIQUE(job_id)
оставляет одно предложение. При конфликте вернуть сохранённую запись с replayed=True,
включая исходные ID, время, содержание и решение. Первый запрос получает replayed=False.

save_decision атомарно сохраняет первый выбор, обрезанный по краям комментарий и время UTC.
Уникальность по advice_id. Совпадающий повтор возвращает прежнюю запись без обновления
времени. Другой выбор или комментарий вызывает ServiceError с кодом ADVICE_DECISION_CONFLICT.
Запись без существующего доступного предложения запрещена. При чтении восстановить
объекты перечислений, tuple фактов и datetime с часовым поясом.

## Общие ошибки и журнал

Используется ServiceError и действующий формат API с error.code, error.message, error.details.

| HTTP | Код |
|---|---|
| 400 | VALIDATION_ERROR |
| 401 | UNAUTHORIZED |
| 404 | JOB_NOT_FOUND или ADVICE_NOT_FOUND |
| 409 | JOB_NOT_FINISHED, ADVICE_UNSUPPORTED_OPERATION или ADVICE_DECISION_CONFLICT |
| 502 | ADVICE_INVALID_RESPONSE |
| 504 | ADVICE_TIMEOUT |

Для 8.6 связать события advice.created и advice.decided через job_id и advice_id,
сохранив разные correlation_id. Для advice.validation_failed записывать безопасный
код причины (например, evidence_mismatch) без содержимого ответа, комментария и секретов.
При отказе до вставки advice_id отсутствует. При сборке приложения подключить реальные
адаптер и репозиторий. Тестовые реализации применяются только в тестах.
