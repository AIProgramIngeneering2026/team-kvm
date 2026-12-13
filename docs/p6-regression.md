# P6 — регрессионная проверка контракта LibreTranslate

## 1. Описание проблемы

Внешний сервис LibreTranslate может вернуть HTTP 200 и корректный Content-Type, но при этом нарушить контракт содержимого ответа.

Например, значение confidence может выходить за допустимый диапазон от 0 до 100.

Без проверки содержимого такой ответ может привести к ошибочному переходу задания в состояние done.

## 2. Регрессионный сценарий

```gherkin
Scenario: Reject invalid confidence in a successful HTTP response
  Given the fake LibreTranslate service returns HTTP 200
  And the Content-Type header is "application/json"
  And the response body is:
    """
    [{"language": "fr", "confidence": 150}]
    """
  When DocFlow processes a "detect_language" job
  Then the job status should be "failed"
  And the error code should be "EXTERNAL_CONTRACT_ERROR"
  And no successful result should be available
```

## 3. Автоматизированный тест

Файл: `tests/test_detect_language_integration.py`.

Тест: `test_detect_language_rejects_invalid_confidence`.

Команда запуска:

```bash
python -m pytest tests/test_detect_language_integration.py::test_detect_language_rejects_invalid_confidence -v
```

## 4. RED — до исправления

Для воспроизведения дефекта необходимо временно отключить проверку содержимого ответа в LanguageDetectionAdapter, сохранив преобразование ответа во внутренний формат.

- Состояние кода: ожидает проверки.
- Результат запуска: ожидает проверки.
- Фактическая причина падения теста: ожидает проверки.

## 5. GREEN — после исправления

Восстановить вызов parse_detect_payload в LanguageDetectionAdapter и повторно выполнить ту же команду запуска теста.

- Состояние кода: ожидает проверки.
- Результат запуска: ожидает проверки.

## 6. Объяснение исправления

Функция parse_detect_payload проверяет структуру ответа, типы данных, корректность значения language и принадлежность confidence диапазону от 0 до 100.

При нарушении контракта возникает LanguageIntegrationError с кодом EXTERNAL_CONTRACT_ERROR.

DetectLanguageTool преобразует исключение в неуспешный ToolResult. Dispatcher переводит задание в состояние failed, а JobRunner сохраняет его состояние.

API возвращает информацию об ошибке вместо успешного результата.

Нарушение контракта содержимого не приводит к повторному HTTP-запросу.

## 7. Статус проверки

Регрессионный тест подготовлен. Фактические результаты RED и GREEN будут зафиксированы после интеграции HTTP-клиента LibreTranslate, реализованного в задачах 6.4 и 6.5.