# P6 — регрессионная проверка контракта LibreTranslate

## 1. Описание проблемы

Внешний сервис LibreTranslate может вернуть HTTP 200 и корректный Content-Type, но при этом нарушить контракт содержимого ответа.

Например, значение confidence может выходить за допустимый диапазон от 0 до 100.

Без проверки содержимого такой ответ приводит к ошибочному переходу задания в состояние done.

## 2. Регрессионный сценарий

```gherkin
Scenario: Reject invalid confidence in a successful HTTP response
  Given the fake LibreTranslate service returns HTTP 200
  And the Content-Type header is "application/json"
  And the response body is:
    """
    [{"language": "fr", "confidence": 150}]
    """
  When processes a "detect_language" job
  Then the job status should be "failed"
  And the error code should be "EXTERNAL_CONTRACT_ERROR"
  And no successful result should be available
```

## 3. Автоматизированный тест

Файл: `tests/test_detect_language_integration.py`.

Тест: `test_detect_language_rejects_invalid_confidence`.

Команда запуска для обоих состояний:

```bash
python -m pytest tests/test_detect_language_integration.py::test_detect_language_rejects_invalid_confidence -v
```

## 4. Окружение и состояние кода

- Дата проверки: 13.12.2026.
- Операционная система: Windows.
- Python: 3.12.0.
- pytest: 9.2.0.
- Рабочая ветка: `test/p6-full-integration`.
- Коммит интеграционных исправлений: `0ab8740`.
- HTTP-клиент получен посредством локального слияния PR #55.

Оба запуска выполнены в одной локальной интеграционной ветке. Для воспроизведения дефекта временно изменялся только файл `integrations/language_adapter.py`.

## 5. RED — без проверки содержимого

Вызов parse_detect_payload временно заменён прямым извлечением полей ответа:

```python
payload = self._client.detect_raw(text)
return {
    "language": payload[0]["language"],
    "confidence": payload[0]["confidence"],
}
```

Фактический результат запуска:

```text
tests/test_detect_language_integration.py::test_detect_language_rejects_invalid_confidence FAILED

AssertionError
assert 'done' == 'failed'

1 failed, 1 warning in 1.09s
```

Тест завершился ошибкой на проверке:

```python
assert job["status"] == "failed", job
```

Ожидаемое состояние задания — failed.

Фактическое состояние задания — done.

Таким образом, отсутствие проверки содержимого приводит к ошибочному успешному завершению задания с недопустимым значением confidence.

Временное изменение не включалось в коммит.

## 6. GREEN — после восстановления проверки

Восстановлен вызов функции parse_detect_payload:

```python
payload = self._client.detect_raw(text)
return parse_detect_payload(payload)
```

Повторно выполнена та же команда запуска теста.

Фактический результат:

```text
tests/test_detect_language_integration.py::test_detect_language_rejects_invalid_confidence PASSED

1 passed, 1 warning in 1.08s
```

Тест подтвердил:

- переход задания в состояние failed;
- код ошибки EXTERNAL_CONTRACT_ERROR;
- HTTP 409 при запросе результата;
- отсутствие успешного результата;
- отсутствие повторных запросов к внешнему сервису.

## 7. Объяснение исправления

Функция parse_detect_payload проверяет структуру ответа, типы данных, корректность значения language и принадлежность confidence диапазону от 0 до 100.

При нарушении контракта возникает LanguageIntegrationError с кодом EXTERNAL_CONTRACT_ERROR.

DetectLanguageTool преобразует исключение в неуспешный ToolResult. Dispatcher переводит задание в состояние failed, а JobRunner сохраняет его состояние.

API возвращает информацию об ошибке вместо успешного результата.

Нарушение контракта содержимого не приводит к повторному HTTP-запросу.

## 8. Результаты тестирования

В рамках реализации операции `detect_language` выполнены модульные и сквозные интеграционные проверки.

Команда запуска интеграционных тестов:

```bash
python -m pytest tests/test_detect_language_integration.py -v
```

Результат: `6 passed`.

Проверены следующие сценарии:

- Успешное определение языка документа.
- Отклонение ответа с некорректным значением confidence.
- T6 — превышение таймаута попыток.
- T7 — превышение общего дедлайна.
- T8 — повторный запрос после HTTP 503.
- T9 — обработка HTTP 400 без повторного запроса.

Покрытие реализованных модулей:

| Модуль | Покрытие |
|---|---:|
| core/tools/detect_language.py | 100% |
| integrations/language_adapter.py | 100% |
| integrations/language_payload.py | 100% |
| services/bootstrap.py | 100% |

Сквозные проверки выполнены совместно с реализацией HTTP-транспорта из PR #55 в локальной интеграционной ветке.

## 9. Заключение

Операция `detect_language` реализована и интегрирована в существующий жизненный цикл Job.

Регрессионный дефект воспроизведён и подтверждён автоматизированным тестом. После восстановления проверки содержимого ответа регрессионный тест успешно пройден.

Все шесть сквозных тестов операции `detect_language` успешно пройдены.

Работы в рамках задач 6.1 и 6.3 завершены.