-- Disk pool: files split into encrypted chunks, each replicated on several holders
-- (the master's own pool folder and opted-in workers).
CREATE TABLE pool_files (
    id              TEXT PRIMARY KEY,
    path            TEXT NOT NULL,
    size            INTEGER NOT NULL DEFAULT 0,
    sha256          TEXT,                         -- of the plaintext, set when the upload completes
    chunks          INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL,                -- writing | ready | deleting
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE UNIQUE INDEX pool_files_ready_path ON pool_files(path) WHERE status = 'ready';
CREATE INDEX pool_files_status ON pool_files(status);

CREATE TABLE pool_chunks (
    id              TEXT PRIMARY KEY,             -- SHA-256 of the encrypted blob
    file_id         TEXT NOT NULL REFERENCES pool_files(id),
    idx             INTEGER NOT NULL,
    size            INTEGER NOT NULL,             -- encrypted bytes
    plain_size      INTEGER NOT NULL,
    created_at      REAL NOT NULL
);
CREATE INDEX pool_chunks_file ON pool_chunks(file_id, idx);

CREATE TABLE pool_replicas (
    chunk_id        TEXT NOT NULL,
    holder          TEXT NOT NULL,                -- 'master' or a node id
    state           TEXT NOT NULL,                -- pending | stored | deleting
    updated_at      REAL NOT NULL,
    PRIMARY KEY (chunk_id, holder)
);
CREATE INDEX pool_replicas_holder ON pool_replicas(holder, state);

-- Space each holder gives the pool; changed from the dashboard or `ovcm pool quota`.
CREATE TABLE pool_holders (
    holder          TEXT PRIMARY KEY,
    quota_mib       INTEGER NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    updated_at      REAL NOT NULL
);

-- What each worker last reported about its pool folder (enabled, used bytes, free disk).
ALTER TABLE nodes ADD COLUMN pool TEXT;
