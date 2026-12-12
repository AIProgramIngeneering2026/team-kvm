
from pathlib import Path

import yaml

from api.main import app


OPENAPI_FILE = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "api"
    / "openapi.yaml"
)

HTTP_METHODS = {
    "get", "post", "put", "patch", "delete"
}


def test_routes_match_p2_contract():
    """Все операции из P2 должны существовать в FastAPI."""

    with OPENAPI_FILE.open(encoding="utf-8") as file:
        expected = yaml.safe_load(file)

    actual = app.openapi()

    for path, operations in expected["paths"].items():
        full_path = f"/api/v1{path}"

        assert full_path in actual["paths"], (
            f"Отсутствует маршрут: {full_path}"
        )

        for method, definition in operations.items():
            if method not in HTTP_METHODS:
                continue

            actual_operations = actual["paths"][full_path]

            assert method in actual_operations, (
                f"Отсутствует {method.upper()} {full_path}"
            )

            expected_id = definition["operationId"]
            actual_id = actual_operations[method]["operationId"]

            assert actual_id == expected_id, (
                f"{method.upper()} {full_path}: "
                f"ожидалось {expected_id}, "
                f"получено {actual_id}"
            )


def test_api_key_is_documented():
    """OpenAPI должен описывать авторизацию X-API-Key."""

    schema = app.openapi()

    security = schema["components"]["securitySchemes"]["ApiKeyAuth"]

    assert security["type"] == "apiKey"
    assert security["in"] == "header"
    assert security["name"] == "X-API-Key"


def test_create_job_uses_multipart():
    """Создание Job должно принимать файл через multipart/form-data."""

    schema = app.openapi()

    operation = schema["paths"]["/api/v1/jobs"]["post"]

    content = operation["requestBody"]["content"]

    assert "multipart/form-data" in content


def test_response_statuses_match_p2_contract():
    """Проверяет, что API документирует статусы из контракта P2."""

    with OPENAPI_FILE.open(encoding="utf-8") as file:
        expected = yaml.safe_load(file)

    actual = app.openapi()

    for path, operations in expected["paths"].items():
        full_path = f"/api/v1{path}"

        for method, definition in operations.items():
            if method not in HTTP_METHODS:
                continue

            expected_statuses = set(
                definition["responses"].keys()
            )

            actual_statuses = set(
                actual["paths"][full_path][method]["responses"].keys()
            )

            missing_statuses = expected_statuses - actual_statuses

            assert not missing_statuses, (
                f"{method.upper()} {full_path}: "
                f"в OpenAPI FastAPI отсутствуют статусы "
                f"{sorted(missing_statuses)}"
            )


def test_no_unexpected_response_statuses():
    """API не должен документировать ответы вне контракта P2."""

    with OPENAPI_FILE.open(encoding="utf-8") as file:
        expected = yaml.safe_load(file)

    actual = app.openapi()

    for path, operations in expected["paths"].items():
        full_path = f"/api/v1{path}"

        for method, definition in operations.items():
            if method not in HTTP_METHODS:
                continue

            expected_statuses = set(
                definition["responses"].keys()
            )

            actual_statuses = set(
                actual["paths"][full_path][method]["responses"].keys()
            )

            unexpected = actual_statuses - expected_statuses

            assert not unexpected, (
                f"{method.upper()} {full_path}: "
                f"лишние HTTP-статусы {sorted(unexpected)}"
            )



def test_idempotency_key_constraints_and_replay_header_documented():
    """Проверяем ограничения P2 и заголовок повтора на HTTP 200."""
    schema = app.openapi()
    post = schema["paths"]["/api/v1/jobs"]["post"]
    parameters = post["parameters"]
    key = next(param for param in parameters if param["name"] == "Idempotency-Key")
    assert key["in"] == "header"
    assert key["required"] is False
    string_schema = next(
        item for item in key["schema"].get("anyOf", [key["schema"]])
        if item.get("type") == "string"
    )
    assert string_schema["minLength"] == 1
    assert string_schema["maxLength"] == 255
    assert string_schema["pattern"] == r"^[\x21-\x7E]+$"
    replay = post["responses"]["200"]["headers"]["Idempotency-Replayed"]
    assert replay["schema"]["const"] is True


def test_invalid_uuid_response_documented_for_both_get_routes():
    """Ошибка 400 должна быть согласована в P2 и в Swagger."""
    with OPENAPI_FILE.open(encoding="utf-8") as source:
        p2 = yaml.safe_load(source)
    runtime = app.openapi()
    for path in ("/jobs/{job_id}", "/jobs/{job_id}/result"):
        assert "400" in p2["paths"][path]["get"]["responses"]
        assert "400" in runtime["paths"]["/api/v1" + path]["get"]["responses"]


def test_processing_error_schema_matches_p2_fields_and_codes():
    """Публичная ошибка Job имеет фиксированный состав и коды P2."""
    with OPENAPI_FILE.open(encoding="utf-8") as source:
        p2 = yaml.safe_load(source)
    runtime = app.openapi()
    expected = p2["components"]["schemas"]["ProcessingError"]
    actual = runtime["components"]["schemas"]["ProcessingErrorResponse"]
    assert set(actual["required"]) == set(expected["required"])
    p2_codes = expected["properties"]["code"]["enum"]
    runtime_codes = actual["properties"]["code"]["enum"]

    p6_codes = [
        "EXTERNAL_CONTRACT_ERROR",
        "EXTERNAL_TIMEOUT",
        "EXTERNAL_UNAVAILABLE",
    ]

    assert runtime_codes == p2_codes + p6_codes
    assert actual["additionalProperties"] is False


def test_job_and_result_required_fields_match_p2():
    """Сверяем обязательные поля публичных ответов с контрактом."""
    with OPENAPI_FILE.open(encoding="utf-8") as source:
        p2 = yaml.safe_load(source)
    runtime = app.openapi()
    mapping = {
        "Job": "JobResponse",
        "JobHistory": "JobHistoryResponse",
        "JobResult": "JobResultResponse",
        "ResultPending": "ResultPendingResponse",
        "ExtractTextData": "ExtractTextDataResponse",
        "TextStatisticsData": "TextStatisticsDataResponse",
    }
    for p2_name, api_name in mapping.items():
        expected = p2["components"]["schemas"][p2_name]
        actual = runtime["components"]["schemas"][api_name]
        assert set(expected["required"]) == set(actual["required"]), p2_name
        assert set(expected["properties"]) == set(actual["properties"]), p2_name
