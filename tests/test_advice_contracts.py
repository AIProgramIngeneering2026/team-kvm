from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from unittest import TestCase

from core.advice import Advice, AdviceAction, DecisionChoice, Evidence, OperatorDecision, Proposal
from services.advice_contracts import AdviceOutcome


class AdviceContractTests(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.proposal = Proposal(
            AdviceAction.CHECK_PROVIDER, "Check provider availability",
            (Evidence("error_code", "EXTERNAL_TIMEOUT"),), 1.0,
        )
        self.advice = Advice("a", "j", self.proposal, self.now)

    def test_confidence_one_still_requires_operator(self):
        self.assertEqual(self.advice.status, "pending")
        self.assertIsNone(self.advice.decision)

    def test_confidence_zero_allowed(self):
        self.assertEqual(replace(self.proposal, confidence=0).confidence, 0)

    def test_invalid_confidence(self):
        for value in (True, False, -1, 1.01, float("nan"), float("inf"), "1", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.proposal, confidence=value)

    def test_incomplete_or_forbidden_proposal(self):
        for changes in ({"reason": "  "}, {"evidence": ()}, {"action": "retry_job"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.proposal, **changes)

    def test_agent_cannot_supply_operator_fields(self):
        with self.assertRaises(TypeError):
            replace(self.proposal, decision="accepted")

    def test_comment_required(self):
        with self.assertRaises(ValueError):
            OperatorDecision(DecisionChoice.ACCEPTED, "  ", self.now)

    def test_choices_preserve_proposal(self):
        for choice in DecisionChoice:
            decision = OperatorDecision(choice, "  checked  ", self.now)
            saved = replace(self.advice, decision=decision)
            self.assertEqual(saved.status, choice.value)
            self.assertEqual(saved.decision.comment, "checked")
            self.assertIs(saved.proposal, self.proposal)
            self.assertEqual(self.advice.status, "pending")

    def test_replay_preserves_identity(self):
        replay = AdviceOutcome(self.advice, replayed=True)
        self.assertEqual(replay.advice.advice_id, "a")
        with self.assertRaises(FrozenInstanceError):
            replay.advice.job_id = "other"

    def test_invalid_evidence_item(self):
        with self.assertRaises(ValueError):
            replace(self.proposal, evidence=("unknown",))

    def test_unknown_decision(self):
        with self.assertRaises(ValueError):
            OperatorDecision("auto", "ok", self.now)

    def test_decision_requires_timezone(self):
        with self.assertRaises(ValueError):
            OperatorDecision(DecisionChoice.ACCEPTED, "ok", self.now.replace(tzinfo=None))
