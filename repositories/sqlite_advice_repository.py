"""SQLite implementation of the AdviceRepositoryPort contract (P8, 8.4).

See services/advice_contracts.py for the interface and
docs/p8-contract.md for the agreed behaviour.

Properties:
- One advice per Job: enforced by ``UNIQUE (job_id)`` in the schema
  (migrations/0002_advice.sql). ``create_or_get`` inserts atomically;
  the loser of a race replays the winner with its original ID, time,
  content and decision (``replayed=True``).
- Ownership: every method joins through ``jobs`` and filters by
  ``client_id``; foreign records are indistinguishable from missing.
- Decisions are final: ``save_decision`` applies only while
  ``decision IS NULL``. An identical retry returns the stored record
  unchanged (including its original timestamp); a different choice or
  comment raises ``ServiceError`` with ADVICE_DECISION_CONFLICT.
- Server time (UTC) and the UUID are assigned inside the repository
  at insert/decision time.

The schema is created by migrations (repositories/migrations.py),
never at runtime.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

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


class SQLiteAdviceRepository:
    """Stores advice records and operator decisions in a SQLite database."""

    def __init__(self, db_path: str | Path):
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        # isolation_level=None -> explicit BEGIN IMMEDIATE / COMMIT control.
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "SQLiteAdviceRepository":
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
                self._conn.execute("BEGIN IMMEDIATE")
                # Insert only when the Job belongs to this client;
                # UNIQUE(job_id) turns a lost race into IntegrityError.
                cursor = self._conn.execute(
                    "INSERT INTO advice"
                    " (id, job_id, action, reason, evidence, confidence, created_at)"
                    " SELECT ?, j.id, ?, ?, ?, ?, ? FROM jobs j"
                    " WHERE j.id = ? AND j.client_id = ?",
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
                self._conn.commit()
            except sqlite3.IntegrityError:
                # UNIQUE(job_id): another request won the race.
                self._conn.rollback()
                winner = self.get_by_job(client_id=client_id, job_id=job_id)
                if winner is None:  # pragma: no cover - constraint guarantees it
                    raise
                return AdviceOutcome(advice=winner, replayed=True)
            except Exception:
                self._conn.rollback()
                raise
            if cursor.rowcount == 0:
                # No Job owned by this client — or the winner committed
                # between our check and the insert.
                winner = self.get_by_job(client_id=client_id, job_id=job_id)
                if winner is not None:
                    return AdviceOutcome(advice=winner, replayed=True)
                raise ServiceError("JOB_NOT_FOUND", "Job was not found.")
            advice = Advice(
                advice_id=advice_id,
                job_id=job_id,
                proposal=proposal,
                created_at=created_at,
            )
            return AdviceOutcome(advice=advice, replayed=False)

    def save_decision(
        self, *, client_id: str, advice_id: str, decision: DecisionChoice, comment: str
    ) -> Advice:
        comment = comment.strip()
        decided_at = datetime.now(timezone.utc)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                # First writer wins: the update applies only while no
                # decision is stored and the Job belongs to the client.
                cursor = self._conn.execute(
                    "UPDATE advice SET decision = ?, decision_comment = ?, decided_at = ?"
                    " WHERE id = ? AND decision IS NULL"
                    " AND job_id IN (SELECT id FROM jobs WHERE client_id = ?)",
                    (decision.value, comment, decided_at.isoformat(),
                     advice_id, client_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            if cursor.rowcount == 1:
                saved = self.get_by_id(client_id=client_id, advice_id=advice_id)
                if saved is None:  # pragma: no cover - we just wrote it
                    raise ServiceError("ADVICE_NOT_FOUND", "Advice was not found.")
                return saved
            existing = self.get_by_id(client_id=client_id, advice_id=advice_id)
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
            " WHERE a.job_id = ? AND j.client_id = ?",
            (job_id, client_id),
        ).fetchone()
        return self._row_to_advice(row) if row is not None else None

    def _select_by_id(self, client_id: str, advice_id: str) -> Advice | None:
        row = self._conn.execute(
            "SELECT a.* FROM advice a JOIN jobs j ON j.id = a.job_id"
            " WHERE a.id = ? AND j.client_id = ?",
            (advice_id, client_id),
        ).fetchone()
        return self._row_to_advice(row) if row is not None else None

    def _row_to_advice(self, row: sqlite3.Row) -> Advice:
        proposal = Proposal(
            action=AdviceAction(row["action"]),
            reason=row["reason"],
            evidence=tuple(
                Evidence(item["field"], item["value"])
                for item in json.loads(row["evidence"])
            ),
            confidence=row["confidence"],
        )
        decision = None
        if row["decision"] is not None:
            decision = OperatorDecision(
                decision=DecisionChoice(row["decision"]),
                comment=row["decision_comment"],
                decided_at=datetime.fromisoformat(row["decided_at"]),
            )
        return Advice(
            advice_id=row["id"],
            job_id=row["job_id"],
            proposal=proposal,
            created_at=datetime.fromisoformat(row["created_at"]),
            decision=decision,
        )


def _dump_evidence(evidence: tuple[Evidence, ...]) -> str:
    return json.dumps(
        [{"field": item.field, "value": item.value} for item in evidence],
        ensure_ascii=False,
    )
