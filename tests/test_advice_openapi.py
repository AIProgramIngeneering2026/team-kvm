from unittest import TestCase

from api.main import create_app


class AdviceOpenApiTests(TestCase):
    def test_routes_and_responses(self):
        schema = create_app(enable_services=False).openapi()
        jobs = "/api/v1/jobs/{job_id}/advice"
        decision = "/api/v1/advice/{advice_id}/decision"
        for path, method, codes in (
            (jobs, "post", {200, 201, 409, 502, 504}),
            (jobs, "get", {200}),
            (decision, "post", {200, 409}),
        ):
            with self.subTest(path=path, method=method):
                operation = schema["paths"][path][method]
                self.assertIn({"ApiKeyAuth": []}, operation["security"])
                responses = operation["responses"]
                self.assertNotIn("422", responses)
                for code in codes | {400, 401, 404, 503}:
                    body = responses[str(code)]["content"]["application/json"]
                    model = "AdviceResponse" if code < 300 else "ErrorResponse"
                    self.assertEqual(body["schema"]["$ref"], f"#/components/schemas/{model}")
        self.assertNotIn("requestBody", schema["paths"][jobs]["post"])
        self.assertTrue(schema["paths"][decision]["post"]["requestBody"]["required"])
        request = schema["components"]["schemas"]["DecisionRequest"]
        self.assertEqual(set(request["required"]), {"decision", "comment"})
        self.assertFalse(request["additionalProperties"])
