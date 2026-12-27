import os
from dataclasses import replace
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import create_autospec, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from api.main import create_app
from core.advice import Advice, AdviceAction, DecisionChoice, Evidence, OperatorDecision, Proposal
from services.advice_contracts import AdviceOutcome, AdviceServicePort
from services.contracts import ServiceError


class AdviceApiTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"API_CLIENT_KEYS_JSON": '{"demo-key":"owner"}'})
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(enable_services=False)
        self.service = create_autospec(AdviceServicePort, instance=True)
        self.app.state.advice_service = self.service
        self.client = TestClient(self.app, headers={"X-API-Key": "demo-key"})
        self.addCleanup(self.client.close)
        self.now = datetime.now(timezone.utc)
        self.job, self.aid = str(uuid4()), str(uuid4())
        self.path = f"/api/v1/jobs/{self.job}/advice"
        self.decision = f"/api/v1/advice/{self.aid}/decision"
        proposal = Proposal(AdviceAction.USE_RESULT, "Use language",
                            (Evidence("language", "fr"),), 1.0)
        self.record = Advice(self.aid, self.job, proposal, self.now)

    def test_analysis_and_replay(self):
        self.service.analyze.side_effect = [
            AdviceOutcome(self.record, False), AdviceOutcome(self.record, True)
        ]
        first = self.client.post(self.path)
        self.assertEqual(first.status_code, 201, first.text)
        self.service.analyze.assert_called_once_with(client_id="owner", job_id=self.job)
        self.assertEqual(first.json()["status"], "pending")
        self.assertIsNone(first.json()["decision"])
        self.assertEqual(first.json()["proposal"]["evidence"][0]["value"], "fr")
        replay = self.client.post(self.path)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(first.json(), replay.json())

    def test_read_only(self):
        self.service.get_advice.return_value = self.record
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["advice_id"], self.aid)
        self.service.get_advice.assert_called_once_with(client_id="owner", job_id=self.job)
        self.service.analyze.assert_not_called()

    def test_decision(self):
        saved = OperatorDecision(DecisionChoice.REJECTED, "manual", self.now)
        self.service.decide.return_value = replace(self.record, decision=saved)
        response = self.client.post(self.decision, json={
            "decision": "rejected", "comment": " manual "
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "rejected")
        self.assertEqual(response.json()["decision"]["comment"], "manual")
        self.assertIn("decided_at", response.json()["decision"])
        self.service.decide.assert_called_once_with(
            client_id="owner", advice_id=self.aid,
            decision=DecisionChoice.REJECTED, comment="manual",
        )

    def test_invalid_input(self):
        valid = {"decision": "accepted", "comment": "ok"}
        for change in ({"comment": "  "}, {"comment": 1}, {"decision": "auto"},
                       {"client_id": "other"}, {"decided_at": "now"}, {"status": "done"}):
            with self.subTest(change=change):
                response = self.client.post(self.decision, json=valid | change)
                self.assertEqual(response.status_code, 400)
        self.service.decide.assert_not_called()
        self.assertEqual(self.client.get("/api/v1/jobs/bad/advice").status_code, 400)

    def test_authentication(self):
        self.client.headers.clear()
        for path, method in ((self.path, "GET"), (self.path, "POST"), (self.decision, "POST")):
            self.assertEqual(self.client.request(method, path).status_code, 401)
        self.assertFalse(self.service.mock_calls)

    def test_service_errors(self):
        for code, status in (
            ("JOB_NOT_FOUND", 404), ("ADVICE_NOT_FOUND", 404),
            ("JOB_NOT_FINISHED", 409), ("ADVICE_UNSUPPORTED_OPERATION", 409),
            ("ADVICE_INVALID_RESPONSE", 502), ("ADVICE_TIMEOUT", 504),
        ):
            self.service.analyze.side_effect = ServiceError(code, "Error")
            response = self.client.post(self.path)
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()["error"]["code"], code)
        self.service.decide.side_effect = ServiceError("ADVICE_DECISION_CONFLICT", "Conflict")
        response = self.client.post(self.decision, json={"decision": "accepted", "comment": "ok"})
        self.assertEqual(response.status_code, 409)

    def test_unconfigured_service(self):
        del self.app.state.advice_service
        self.assertEqual(self.client.get(self.path).status_code, 503)
