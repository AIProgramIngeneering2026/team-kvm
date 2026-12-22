"""Orchestrate advice without executing the suggested action."""

from core.advice import Advice, DecisionChoice
from core.job import JobStatus
from services.advice_contracts import AdviceAgentPort, AdviceOutcome, AdviceRepositoryPort
from services.contracts import JobServicePort, ServiceError


class AdviceService:
    def __init__(
        self, *, jobs: JobServicePort, repository: AdviceRepositoryPort,
        agent: AdviceAgentPort,
    ) -> None:
        self._jobs = jobs
        self._repository = repository
        self._agent = agent

    def analyze(self, *, client_id: str, job_id: str) -> AdviceOutcome:
        job = self._jobs.get_job(client_id=client_id, job_id=job_id)
        if job.operation != "detect_language":
            raise ServiceError("ADVICE_UNSUPPORTED_OPERATION", "Unsupported operation.")
        if job.status not in (JobStatus.DONE, JobStatus.FAILED):
            raise ServiceError("JOB_NOT_FINISHED", "Job has not finished.")

        current = self._repository.get_by_job(client_id=client_id, job_id=job_id)
        if current is not None:
            return AdviceOutcome(current, replayed=True)

        proposal = self._agent.propose(job=job)
        # Another request may have won while the agent was running.
        return self._repository.create_or_get(
            client_id=client_id, job_id=job_id, proposal=proposal
        )

    def get_advice(self, *, client_id: str, job_id: str) -> Advice:
        self._jobs.get_job(client_id=client_id, job_id=job_id)
        advice = self._repository.get_by_job(client_id=client_id, job_id=job_id)
        if advice is None:
            raise ServiceError("ADVICE_NOT_FOUND", "Advice was not found.")
        return advice

    def decide(
        self, *, client_id: str, advice_id: str, decision: DecisionChoice, comment: str
    ) -> Advice:
        advice = self._repository.get_by_id(client_id=client_id, advice_id=advice_id)
        if advice is None:
            raise ServiceError("ADVICE_NOT_FOUND", "Advice was not found.")
        self._jobs.get_job(client_id=client_id, job_id=advice.job_id)
        if not isinstance(decision, DecisionChoice):
            raise ServiceError("VALIDATION_ERROR", "Invalid decision.")
        if not isinstance(comment, str) or not comment.strip():
            raise ServiceError("VALIDATION_ERROR", "A comment is required.")
        return self._repository.save_decision(
            client_id=client_id, advice_id=advice_id,
            decision=decision, comment=comment.strip(),
        )
