-- 0001: Initial schema for the document-processing service.
-- Applied by repositories/migrations.py; never created at application start.

CREATE TABLE jobs (
    id           TEXT PRIMARY KEY,
    client_id    TEXT NOT NULL,
    operation    TEXT NOT NULL,
    filename     TEXT NOT NULL,
    media_type   TEXT NOT NULL,
    document_ref TEXT NOT NULL,
    options      TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL CHECK (status IN ('created', 'running', 'done', 'failed')),
    result       TEXT,
    error        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE INDEX idx_jobs_client_created ON jobs (client_id, created_at DESC, id DESC);
CREATE INDEX idx_jobs_unfinished ON jobs (status) WHERE status IN ('created', 'running');

CREATE TABLE idempotency_keys (
    client_id    TEXT NOT NULL,
    key          TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    job_id       TEXT NOT NULL REFERENCES jobs (id),
    created_at   TEXT NOT NULL,
    PRIMARY KEY (client_id, key)
);

CREATE TABLE job_status_history (
    job_id     TEXT NOT NULL REFERENCES jobs (id),
    seq        INTEGER NOT NULL,
    status     TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
