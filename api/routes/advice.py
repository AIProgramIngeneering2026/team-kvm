"""Operator advice for completed language detection jobs."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from api.dependencies import get_client_id
from api.schemas import ErrorResponse
from core.advice import Advice, DecisionChoice, OperatorDecision, Proposal
from services.advice_contracts import AdviceServicePort
from services.contracts import ServiceError

router = APIRouter(
    tags=["Advice"],
    responses={
        400: {"model": ErrorResponse, "description": "VALIDATION_ERROR"},
        401: {"model": ErrorResponse, "description": "UNAUTHORIZED"},
        404: {"model": ErrorResponse, "description": "JOB_NOT_FOUND or ADVICE_NOT_FOUND"},
        503: {"model": ErrorResponse, "description": "ADVICE_UNAVAILABLE"},
    },
)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: DecisionChoice
    comment: StrictStr = Field(min_length=1, pattern=r"\S")


class AdviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    advice_id: UUID
    job_id: UUID
    status: Literal["pending", "accepted", "rejected"]
    created_at: datetime
    proposal: Proposal
    decision: OperatorDecision | None


def get_advice_service(request: Request) -> AdviceServicePort:
    service = getattr(request.app.state, "advice_service", None)
    if service is None:
        raise ServiceError("ADVICE_UNAVAILABLE", "Advice service is unavailable.")
    return service


@router.post(
    "/jobs/{job_id}/advice", response_model=AdviceResponse, status_code=201,
    responses={
        200: {"model": AdviceResponse, "description": "Existing advice"},
        409: {"model": ErrorResponse, "description": "JOB_NOT_FINISHED or ADVICE_UNSUPPORTED_OPERATION"},
        502: {"model": ErrorResponse, "description": "ADVICE_INVALID_RESPONSE"},
        504: {"model": ErrorResponse, "description": "ADVICE_TIMEOUT"},
    },
)
def analyze_job(
    job_id: UUID,
    response: Response,
    client_id: str = Depends(get_client_id),
    service: AdviceServicePort = Depends(get_advice_service),
) -> Advice:
    outcome = service.analyze(client_id=client_id, job_id=str(job_id))
    if outcome.replayed:
        response.status_code = 200
    return outcome.advice


@router.get("/jobs/{job_id}/advice", response_model=AdviceResponse)
def read_advice(
    job_id: UUID,
    client_id: str = Depends(get_client_id),
    service: AdviceServicePort = Depends(get_advice_service),
) -> Advice:
    return service.get_advice(client_id=client_id, job_id=str(job_id))


@router.post(
    "/advice/{advice_id}/decision", response_model=AdviceResponse,
    responses={409: {"model": ErrorResponse, "description": "ADVICE_DECISION_CONFLICT"}},
)
def decide_advice(
    advice_id: UUID,
    body: DecisionRequest,
    client_id: str = Depends(get_client_id),
    service: AdviceServicePort = Depends(get_advice_service),
) -> Advice:
    return service.decide(
        client_id=client_id, advice_id=str(advice_id),
        decision=body.decision, comment=body.comment.strip(),
    )
