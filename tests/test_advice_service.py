from dataclasses import replace
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import create_autospec

from core.advice import Advice, AdviceAction, DecisionChoice, Evidence, OperatorDecision, Proposal
from core.job import JobStatus
from services.advice_contracts import AdviceAgentPort, AdviceOutcome, AdviceRepositoryPort
from services.advice_service import AdviceService
from services.contracts import JobServicePort, JobSnapshot, ServiceError


class AdviceServiceTests(TestCase):
    def setUp(self):
        self.jobs = create_autospec(JobServicePort, instance=True)
        self.repo = create_autospec(AdviceRepositoryPort, instance=True)
        self.agent = create_autospec(AdviceAgentPort, instance=True)
        self.service = AdviceService(jobs=self.jobs, repository=self.repo, agent=self.agent)
        self.key = dict(client_id="owner", job_id="job")
        self.now = datetime.now(timezone.utc)
        self.job = JobSnapshot(
            "job", "detect_language", JobStatus.DONE, "demo.txt", self.now, self.now,
            result={"language": "fr", "confidence": 90.0},
        )
        self.jobs.get_job.return_value = self.job
        self.proposal = Proposal(
            AdviceAction.USE_RESULT, "Use detected language", (Evidence("language", "fr"),), 1
        )
        self.advice = Advice("a", "job", self.proposal, self.now)
        self.repo.get_by_job.return_value = None
        self.repo.get_by_id.return_value = self.advice
        self.repo.create_or_get.return_value = AdviceOutcome(self.advice, False)
        self.agent.propose.return_value = self.proposal

    def error(self, code, method, **kwargs):
        with self.assertRaises(ServiceError) as caught:
            method(**kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_analysis_uses_owned_job(self):
        outcome = self.service.analyze(**self.key)
        self.jobs.get_job.assert_called_once_with(**self.key)
        self.agent.propose.assert_called_once_with(job=self.job)
        self.repo.create_or_get.assert_called_once_with(**self.key, proposal=self.proposal)
        self.assertEqual(outcome.advice.status, "pending")
        self.assertFalse(outcome.replayed)
        self.repo.save_decision.assert_not_called()

    def test_failed_job_can_be_analyzed(self):
        job = replace(self.job, status=JobStatus.FAILED, result=None,
                      error={"code": "EXTERNAL_TIMEOUT"})
        self.jobs.get_job.return_value = job
        proposal = Proposal(AdviceAction.CHECK_PROVIDER, "Check availability",
                            (Evidence("error_code", "EXTERNAL_TIMEOUT"),), 0.9)
        self.agent.propose.return_value = proposal
        self.repo.create_or_get.return_value = AdviceOutcome(
            replace(self.advice, proposal=proposal), False
        )
        self.assertEqual(self.service.analyze(**self.key).advice.proposal, proposal)
        self.agent.propose.assert_called_once_with(job=job)
        self.jobs.create_job.assert_not_called()

    def test_missing_or_foreign_job(self):
        self.jobs.get_job.side_effect = ServiceError("JOB_NOT_FOUND", "Missing")
        for method in (self.service.analyze, self.service.get_advice):
            self.error("JOB_NOT_FOUND", method, **self.key)
        self.repo.get_by_job.assert_not_called()
        self.agent.propose.assert_not_called()

    def test_state_and_operation_checked_before_agent(self):
        for status in (JobStatus.CREATED, JobStatus.RUNNING):
            self.jobs.get_job.return_value = replace(self.job, status=status, result=None)
            self.error("JOB_NOT_FINISHED", self.service.analyze, **self.key)
        self.jobs.get_job.return_value = replace(self.job, operation="extract_text")
        self.error("ADVICE_UNSUPPORTED_OPERATION", self.service.analyze, **self.key)
        self.agent.propose.assert_not_called()

    def test_read_and_replay_do_not_call_agent(self):
        self.error("ADVICE_NOT_FOUND", self.service.get_advice, **self.key)
        self.repo.get_by_job.return_value = self.advice
        self.assertEqual(self.service.get_advice(**self.key), self.advice)
        self.assertEqual(self.service.analyze(**self.key), AdviceOutcome(self.advice, True))
        self.agent.propose.assert_not_called()
        self.repo.create_or_get.assert_not_called()

    def test_returns_atomic_insert_winner(self):
        winner = AdviceOutcome(replace(self.advice, advice_id="winner"), True)
        self.repo.create_or_get.return_value = winner
        self.assertEqual(self.service.analyze(**self.key), winner)

    def test_failure_does_not_save_and_retry_works(self):
        self.agent.propose.side_effect = [
            ServiceError("ADVICE_TIMEOUT", "Timeout"),
            ServiceError("ADVICE_INVALID_RESPONSE", "Invalid"),
            self.proposal,
        ]
        for code in ("ADVICE_TIMEOUT", "ADVICE_INVALID_RESPONSE"):
            self.error(code, self.service.analyze, **self.key)
            self.repo.create_or_get.assert_not_called()
        self.assertEqual(self.service.analyze(**self.key).advice, self.advice)

    def decide(self, choice=DecisionChoice.ACCEPTED, comment=" ok "):
        return self.service.decide(client_id="owner", advice_id="a",
                                   decision=choice, comment=comment)

    def test_decision_checks_ownership_and_preserves_server_time(self):
        saved = replace(self.advice, decision=OperatorDecision(
            DecisionChoice.ACCEPTED, "ok", self.now
        ))
        self.repo.save_decision.return_value = saved
        self.assertEqual(self.decide(), saved)
        self.repo.get_by_id.assert_called_once_with(client_id="owner", advice_id="a")
        self.jobs.get_job.assert_called_once_with(**self.key)
        self.repo.save_decision.assert_called_once_with(
            client_id="owner", advice_id="a", decision=DecisionChoice.ACCEPTED, comment="ok"
        )
        self.agent.propose.assert_not_called()
        self.jobs.create_job.assert_not_called()

    def test_missing_advice_or_inaccessible_job_blocks_decision(self):
        self.repo.get_by_id.return_value = None
        self.error("ADVICE_NOT_FOUND", self.decide)
        self.repo.get_by_id.return_value = self.advice
        self.jobs.get_job.side_effect = ServiceError("JOB_NOT_FOUND", "Missing")
        self.error("JOB_NOT_FOUND", self.decide)
        self.repo.save_decision.assert_not_called()

    def test_invalid_decision(self):
        self.error("VALIDATION_ERROR", self.decide, choice="yes")
        self.error("VALIDATION_ERROR", self.decide, comment="  ")
        self.repo.save_decision.assert_not_called()

    def test_conflict_propagates(self):
        self.repo.save_decision.side_effect = ServiceError("ADVICE_DECISION_CONFLICT", "Conflict")
        self.error("ADVICE_DECISION_CONFLICT", self.decide, choice=DecisionChoice.REJECTED)
