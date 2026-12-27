-- 0002: Advice records — agent proposals and operator decisions (P8, 8.4).
-- One advice row per Job (UNIQUE job_id); the first stored decision
-- is final, retries with identical data replay without changes.

CREATE TABLE advice (
    id               TEXT PRIMARY KEY,
    job_id           TEXT NOT NULL REFERENCES jobs (id),
    action           TEXT NOT NULL CHECK (action IN (
                         'use_result', 'verify_language', 'check_provider',
                         'check_contract', 'manual_review')),
    reason           TEXT NOT NULL,
    evidence         TEXT NOT NULL,
    confidence       REAL NOT NULL,
    created_at       TEXT NOT NULL,
    decision         TEXT CHECK (decision IN ('accepted', 'rejected')),
    decision_comment TEXT,
    decided_at       TEXT,
    UNIQUE (job_id)
);
