# Практика 7 — состояние сервиса (7.3)

## Правила

| Проверка | Адрес | Что означает | Зависит от БД |
|---|---|---|---|
| Liveness | `GET /health/live` | Процесс работает и отвечает по HTTP. Всегда `200 {"status":"alive"}` | Нет |
| Readiness | `GET /health/ready` | Сервис может принимать работу: БД с Job отвечает на `SELECT 1`. `200 {"status":"ready","checks":{"database":"ok"}}` или `503 {"status":"not_ready","checks":{"database":"unavailable"}}` | Да |

- Liveness не обращается к БД: кратковременная недоступность БД не должна приводить к перезапуску исправного процесса.
- Readiness на каждый вызов открывает **новое** короткое соединение (таймаут 2 с) и закрывает его. Соединение, открытое до перезапуска БД, остаётся «мёртвым», поэтому по нему готовность не восстановилась бы без перезапуска приложения.
- Какая БД проверяется, определяет окружение так же, как в `api/main.py`: `DATABASE_URL` — PostgreSQL, иначе файл `JOB_DB_PATH` — SQLite.
- Ответы содержат только фиксированные слова: адрес БД, пароль и текст исключения не раскрываются. В журнал попадает только тип исключения (`readiness check failed: OperationalError`).
- Проверки не требуют `X-API-Key` и не входят в `openapi.yaml` (служебные адреса).

## Автоматические тесты

    python -m pytest tests/test_health.py -v

Тесты используют подмену соединения и настоящий SQLite; настоящий PostgreSQL для них не нужен.

## Ручная проверка с PostgreSQL (из чистого клона)

    cp .env.example .env
    docker compose up -d --build

1. БД доступна:

        curl -si http://localhost:8000/health/ready     # 200 ready
        curl -si http://localhost:8000/health/live      # 200 alive

2. Остановить БД; приложение при этом не трогаем:

        docker compose stop db
        curl -si http://localhost:8000/health/ready     # 503 not_ready
        curl -si http://localhost:8000/health/live      # 200 alive
        docker compose ps api                           # контейнер api не перезапускался

3. Запустить БД снова:

        docker compose start db
        sleep 5
        curl -si http://localhost:8000/health/ready     # 200 ready, без `docker compose restart api`

Результаты прогона вносятся в отчёт `p7.md` (раздел «Проверки состояния»).
