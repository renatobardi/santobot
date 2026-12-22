-- Routines also fire on events: a local webhook, another routine's end, a channel message.
-- SQLite cannot change a CHECK, so both tables are rebuilt. For the event kinds schedule_expr
-- names the source (routine id, channel id or nothing) and event_filter narrows it.

CREATE TABLE routines_new (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id      TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    prompt        TEXT NOT NULL,
    schedule_kind TEXT NOT NULL
        CHECK (schedule_kind IN ('cron', 'interval', 'once', 'webhook', 'after', 'channel')),
    schedule_expr TEXT NOT NULL,
    runner        TEXT NOT NULL DEFAULT 'queue' CHECK (runner IN ('queue', 'print')),
    read_only     INTEGER NOT NULL DEFAULT 1 CHECK (read_only IN (0, 1)),
    timeout_s     INTEGER NOT NULL DEFAULT 600 CHECK (timeout_s > 0),
    enabled       INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    next_run_at   TEXT,
    last_run_at   TEXT,
    created_at    TEXT NOT NULL,
    event_filter  TEXT NOT NULL DEFAULT '',
    token_hash    TEXT  -- SHA-256 of a webhook's token; the token itself is never stored
);
INSERT INTO routines_new(id, agent_id, name, prompt, schedule_kind, schedule_expr, runner,
    read_only, timeout_s, enabled, next_run_at, last_run_at, created_at)
SELECT id, agent_id, name, prompt, schedule_kind, schedule_expr, runner,
    read_only, timeout_s, enabled, next_run_at, last_run_at, created_at
FROM routines;

-- Dropping the old parent would cascade over the runs, so they step aside first.
CREATE TABLE routine_runs_old AS SELECT * FROM routine_runs;
DROP TABLE routine_runs;

-- Keep the id counter: the id of a deleted routine (part of a webhook address) never returns.
DELETE FROM sqlite_sequence
WHERE name = 'routines_new' AND EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'routines');
UPDATE sqlite_sequence SET name = 'routines_new' WHERE name = 'routines';
DROP TABLE routines;
ALTER TABLE routines_new RENAME TO routines;
CREATE INDEX routines_due ON routines(enabled, next_run_at);

CREATE TABLE routine_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    routine_id  INTEGER NOT NULL REFERENCES routines(id) ON DELETE CASCADE,
    status      TEXT NOT NULL
        CHECK (status IN ('running', 'done', 'failed', 'timeout', 'missed', 'queued')),
    task_id     INTEGER,
    output      TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    chain       INTEGER NOT NULL DEFAULT 0,  -- how many "after" firings in a row led here
    origin      TEXT  -- JSON: which other agent's post started the chain, for the wake limits
);
INSERT INTO routine_runs(id, routine_id, status, task_id, output, started_at, finished_at)
SELECT id, routine_id, status, task_id, output, started_at, finished_at FROM routine_runs_old;
DROP TABLE routine_runs_old;
CREATE INDEX routine_runs_routine ON routine_runs(routine_id, id);
