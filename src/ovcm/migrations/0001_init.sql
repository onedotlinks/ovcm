CREATE TABLE nodes (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    token_hash      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active',   -- active | revoked
    drained         INTEGER NOT NULL DEFAULT 0,
    is_master_host  INTEGER NOT NULL DEFAULT 0,
    allow_compute   INTEGER NOT NULL DEFAULT 0,       -- owner opt-in for a master-host node
    os              TEXT,
    architecture    TEXT,
    agent_version   TEXT,
    api_version     INTEGER,
    facts           TEXT NOT NULL DEFAULT '{}',
    handlers        TEXT NOT NULL DEFAULT '[]',
    cpu_slots       INTEGER NOT NULL DEFAULT 1,
    memory_mib      INTEGER NOT NULL DEFAULT 1024,
    scratch_mib     INTEGER NOT NULL DEFAULT 1024,
    telemetry       TEXT,
    last_heartbeat  REAL,
    last_ip         TEXT,
    enrolled_at     REAL NOT NULL,
    revoked_at      REAL
);

CREATE TABLE invites (
    id              TEXT PRIMARY KEY,
    token_hash      TEXT NOT NULL UNIQUE,
    created_at      REAL NOT NULL,
    expires_at      REAL NOT NULL,
    used_at         REAL,
    used_by_node    TEXT
);

CREATE TABLE jobs (
    id                  TEXT PRIMARY KEY,
    parent_id           TEXT REFERENCES jobs(id),
    item_index          INTEGER,
    handler             TEXT NOT NULL,
    manifest            TEXT NOT NULL,
    status              TEXT NOT NULL,        -- queued | leased | running | succeeded | failed | cancelled | lost
    priority            INTEGER NOT NULL DEFAULT 0,
    attempts            INTEGER NOT NULL DEFAULT 0,
    max_attempts        INTEGER NOT NULL,
    idempotent          INTEGER NOT NULL,
    current_attempt_id  TEXT,
    cancel_requested    INTEGER NOT NULL DEFAULT 0,
    result              TEXT,
    error               TEXT,
    scheduler_note      TEXT,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    finished_at         REAL
);
CREATE INDEX jobs_status ON jobs(status, priority DESC, created_at);
CREATE INDEX jobs_parent ON jobs(parent_id, item_index);

CREATE TABLE attempts (
    id              TEXT PRIMARY KEY,
    job_id          TEXT NOT NULL REFERENCES jobs(id),
    number          INTEGER NOT NULL,
    node_id         TEXT NOT NULL REFERENCES nodes(id),
    lease_token     TEXT NOT NULL,
    status          TEXT NOT NULL,            -- leased | running | succeeded | failed | cancelled | lost | rejected
    cpu_slots       INTEGER NOT NULL,
    memory_mib      INTEGER NOT NULL,
    scratch_mib     INTEGER NOT NULL,
    lease_expires   REAL NOT NULL,
    rationale       TEXT,
    result          TEXT,
    error           TEXT,
    metrics         TEXT,
    created_at      REAL NOT NULL,
    started_at      REAL,
    finished_at     REAL
);
CREATE INDEX attempts_node ON attempts(node_id, status);
CREATE INDEX attempts_job ON attempts(job_id, number);

CREATE TABLE artifacts (
    attempt_id      TEXT NOT NULL REFERENCES attempts(id),
    job_id          TEXT NOT NULL,
    path            TEXT NOT NULL,
    sha256          TEXT NOT NULL,
    size            INTEGER NOT NULL,
    stored_at       REAL NOT NULL,
    PRIMARY KEY (attempt_id, path)
);

-- Measured seconds per work unit, per node and handler, for completion-time prediction.
CREATE TABLE perf (
    node_id         TEXT NOT NULL,
    handler         TEXT NOT NULL,
    sec_per_unit    REAL NOT NULL,
    samples         INTEGER NOT NULL,
    updated_at      REAL NOT NULL,
    PRIMARY KEY (node_id, handler)
);

CREATE TABLE audit (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL NOT NULL,
    actor           TEXT NOT NULL,
    event           TEXT NOT NULL,
    subject         TEXT,
    detail          TEXT
);
CREATE INDEX audit_ts ON audit(ts);
