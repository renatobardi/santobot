-- Phase 3: scheduled routines. They only fire while the app is open.

CREATE TABLE routines (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id      TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    prompt        TEXT NOT NULL,
    schedule_kind TEXT NOT NULL CHECK (schedule_kind IN ('cron', 'interval', 'once')),
    schedule_expr TEXT NOT NULL,
    runner        TEXT NOT NULL DEFAULT 'queue' CHECK (runner IN ('queue', 'print')),
    read_only     INTEGER NOT NULL DEFAULT 1 CHECK (read_only IN (0, 1)),
    timeout_s     INTEGER NOT NULL DEFAULT 600 CHECK (timeout_s > 0),
    enabled       INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    next_run_at   TEXT,
    last_run_at   TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX routines_due ON routines(enabled, next_run_at);

CREATE TABLE routine_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    routine_id  INTEGER NOT NULL REFERENCES routines(id) ON DELETE CASCADE,
    status      TEXT NOT NULL
        CHECK (status IN ('running', 'done', 'failed', 'timeout', 'missed', 'queued')),
    task_id     INTEGER,
    output      TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX routine_runs_routine ON routine_runs(routine_id, id);
