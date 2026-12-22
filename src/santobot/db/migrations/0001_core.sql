-- Core: agents, their provider sessions, and the audit event table.

CREATE TABLE agents (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    workspace       TEXT NOT NULL,
    model           TEXT,
    permission_mode TEXT NOT NULL DEFAULT 'ask'
        CHECK (permission_mode IN ('ask', 'accept_edits', 'smart', 'full', 'full_sandbox')),
    queue_paused    INTEGER NOT NULL DEFAULT 0 CHECK (queue_paused IN (0, 1)),
    created_at      TEXT NOT NULL
);

CREATE TABLE sessions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id            TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    provider            TEXT NOT NULL DEFAULT 'acp',
    provider_session_id TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'closed')),
    created_at          TEXT NOT NULL,
    last_used_at        TEXT NOT NULL
);
CREATE INDEX sessions_agent ON sessions(agent_id, status, id);

-- Audit trail. No foreign keys on purpose: history must outlive the things it describes.
CREATE TABLE events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    agent_id   TEXT,
    session_id TEXT,
    task_id    INTEGER,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX events_agent ON events(agent_id, id);
CREATE INDEX events_kind ON events(kind, id);
