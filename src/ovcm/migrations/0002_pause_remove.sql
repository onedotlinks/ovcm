-- Worker-side pause (reported in heartbeats; the scheduler skips paused workers).
ALTER TABLE nodes ADD COLUMN paused INTEGER NOT NULL DEFAULT 0;
-- When a node was removed from the master (status = 'removed'); its history is kept.
ALTER TABLE nodes ADD COLUMN removed_at REAL;
-- Release push: the version the owner wants this worker on, and what the worker reports back.
ALTER TABLE nodes ADD COLUMN target_version TEXT;
ALTER TABLE nodes ADD COLUMN update_status TEXT;
ALTER TABLE nodes ADD COLUMN auto_update INTEGER;
