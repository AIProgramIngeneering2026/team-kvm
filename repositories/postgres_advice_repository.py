"""PostgreSQL implementation of the AdviceRepositoryPort contract (P8, 8.4).

Mirrors repositories/sqlite_advice_repository.py on a server database.
See services/advice_contracts.py for the interface and
docs/p8-contract.md for the agreed behaviour.

Properties:
- One advice per Job: enforced by ``UNIQUE (job_id)`` in the schema
  (migrations_pg/0002_advice.sql). Races are resolved with
  ``INSERT ... ON CONFLICT (job_id) DO NOTHING``: the loser replays
  the winner with its original ID, time, content and decision.
- Ownership: every method joins through ``jobs`` and filters by
  ``client_id``; foreign records are indistinguishable from missing.
- Decisions are final: ``save_decision`` applies only while
  ``decision IS NULL``. An identical retry returns the stored record
  unchanged; a different choice or comment raises ``ServiceError``
  with ADVICE_DECISION_CONFLICT.
- Server time (UTC) and the UUID are assigned inside the repository.

The schema is created by migrations (repositories/migrations_pg.py),
never at runtime.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone

import psycopg

from core.advice import (
    Advice,
    AdviceAction,
    DecisionChoice,
    Evidence,
    OperatorDecision,
    Proposal,
)
from services.advice_contracts import AdviceOutcome
from services.contracts import ServiceError


class PostgresAdviceRepository:
    """Stores advice records and operator decisions in PostgreSQL."""

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._lock = threading.RLock()
        self._conn = psycopg.connect(self._dsn, autocommit=False)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "PostgresAdviceRepository":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # AdviceRepositoryPort
    # ------------------------------------------------------------------

    def get_by_job(self, *, client_id: str, job_id: str) -> Advice | None:
        with self._lock:
            return self._select_by_job(client_id, job_id)

    def get_by_id(self, *, client_id: str, advice_id: str) -> Advice | None:
        with self._lock:
            return self._select_by_id(client_id, advice_id)

    def create_or_get(
        self, *, client_id: str, job_id: str, proposal: Proposal
    ) -> AdviceOutcome:
        advice_id = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc)
        with self._lock:
            try:
                # Insert only when the Job belongs to this client;
                # ON CONFLICT turns a lost race into an empty insert.
                cursor = self._conn.execute(
                    "INSERT INTO advice"
                    " (id, job_id, action, reason, evidence, confidence, created_at)"
                    " SELECT %s, j.id, %s, %s, %s, %s, %s FROM jobs j"
                    " WHERE j.id = %s AND j.client_id = %s"
                    " ON CONFLICT (job_id) DO NOTHING",
                    (
                        advice_id,
                        proposal.action.value,
                        proposal.reason,
                        _dump_evidence(proposal.evidence),
                        proposal.confidence,
                        created_at.isoformat(),
                        job_id,
                        client_id,
                    ),
                )
                if cursor.rowcount == 1:
                    self._conn.commit()
                    advice = Advice(
                        advice_id=advice_id,
                        job_id=job_id,
                        proposal=proposal,
                        created_at=created_at,
                    )
                    return AdviceOutcome(advice=advice, replayed=False)
                # Lost a race or no Job owned by this client.
                winner = self._select_by_job(client_id, job_id)
                self._conn.commit()
                if winner is not None:
                    return AdviceOutcome(advice=winner, replayed=True)
                raise ServiceError("JOB_NOT_FOUND", "Job was not found.")
            except Exception:
                self._conn.rollback()
                raise

    def save_decision(
        self, *, client_id: str, advice_id: str, decision: DecisionChoice, comment: str
    ) -> Advice:
        comment = comment.strip()
        decided_at = datetime.now(timezone.utc)
        with self._lock:
            try:
                # First writer wins: the update applies only while no
                # decision is stored and the Job belongs to the client.
                cursor = self._conn.execute(
                    "UPDATE advice SET decision = %s, decision_comment = %s,"
                    " decided_at = %s"
                    " WHERE id = %s AND decision IS NULL"
                    " AND job_id IN (SELECT id FROM jobs WHERE client_id = %s)",
                    (decision.value, comment, decided_at.isoformat(),
                     advice_id, client_id),
                )
                if cursor.rowcount == 1:
                    self._conn.commit()
                    saved = self.get_by_id(client_id=client_id, advice_id=advice_id)
                    if saved is None:  # pragma: no cover - we just wrote it
                        raise ServiceError("ADVICE_NOT_FOUND", "Advice was not found.")
                    return saved
                existing = self._select_by_id(client_id, advice_id)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            if existing is None or existing.decision is None:
                # Missing, foreign or not yet decided concurrently:
                # indistinguishable per the ownership rule.
                raise ServiceError("ADVICE_NOT_FOUND", "Advice was not found.")
            if (existing.decision.decision == decision
                    and existing.decision.comment == comment):
                # Identical retry after a lost response: return the
                # original record without touching its timestamp.
                return existing
            raise ServiceError(
                "ADVICE_DECISION_CONFLICT",
                "A different decision is already stored.",
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _select_by_job(self, client_id: str, job_id: str) -> Advice | None:
        row = self._conn.execute(
            "SELECT a.* FROM advice a JOIN jobs j ON j.id = a.job_id"
            " WHERE a.job_id = %s AND j.client_id = %s",
            (job_id, client_id),
        ).fetchone()
        return self._row_to_advice(row) if row is not None else None

    def _select_by_id(self, client_id: str, advice_id: str) -> Advice | None:
        row = self._conn.execute(
            "SELECT a.* FROM advice a JOIN jobs j ON j.id = a.job_id"
            " WHERE a.id = %s AND j.client_id = %s",
            (advice_id, client_id),
        ).fetchone()
        return self._row_to_advice(row) if row is not None else None

    def _row_to_advice(self, row: tuple) -> Advice:
        # Column order matches the CREATE TABLE in migrations_pg/0002_advice.sql.
        (advice_id, job_id, action, reason, evidence, confidence, created_at,
         decision, decision_comment, decided_at) = row
        proposal = Proposal(
            action=AdviceAction(action),
            reason=reason,
            evidence=tuple(
                Evidence(item["field"], item["value"])
                for item in json.loads(evidence)
            ),
            confidence=confidence,
        )
        operator_decision = None
        if decision is not None:
            operator_decision = OperatorDecision(
                decision=DecisionChoice(decision),
                comment=decision_comment,
                decided_at=datetime.fromisoformat(decided_at),
            )
        return Advice(
            advice_id=advice_id,
            job_id=job_id,
            proposal=proposal,
            created_at=datetime.fromisoformat(created_at),
            decision=operator_decision,
        )


def _dump_evidence(evidence: tuple[Evidence, ...]) -> str:
    return json.dumps(
        [{"field": item.field, "value": item.value} for item in evidence],
        ensure_ascii=False,
    )
