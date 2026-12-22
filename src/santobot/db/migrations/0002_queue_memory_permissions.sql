-- Phase 2: persistent FIFO queue, per-agent memory (FTS5) and the permission model.

-- FIFO order is the autoincrement id. One row per turn requested of an agent.
CREATE TABLE tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id     TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    prompt       TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'user',
    status       TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    stop_reason  TEXT,
    result       TEXT,
    error        TEXT,
    work_item_id INTEGER,
    created_at   TEXT NOT NULL,
    started_at   TEXT,
    finished_at  TEXT
);
CREATE INDEX tasks_agent_status ON tasks(agent_id, status, id);
-- "One active turn per agent" enforced by the database, not just by the worker.
CREATE UNIQUE INDEX tasks_one_running_per_agent ON tasks(agent_id) WHERE status = 'running';

CREATE TABLE memories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    content    TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX memories_agent ON memories(agent_id, id);

CREATE VIRTUAL TABLE memories_fts USING fts5(
    content, tags, content='memories', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
END;
CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags)
    VALUES ('delete', old.id, old.content, old.tags);
END;
CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags)
    VALUES ('delete', old.id, old.content, old.tags);
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
END;

-- Named pre-approval bundles switched on for an agent (workspace_read, shell_read, ...).
CREATE TABLE agent_categories (
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    PRIMARY KEY (agent_id, category)
);

-- Explicit per-agent rules, e.g. Exec(pytest), Read(/data/**), Browser(domain:example.com).
CREATE TABLE agent_rules (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    effect   TEXT NOT NULL CHECK (effect IN ('allow', 'ask', 'deny')),
    rule     TEXT NOT NULL,
    UNIQUE (agent_id, effect, rule)
);

-- Organisation policy as last probed. Always wins over agent rules.
CREATE TABLE org_policy (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    effect TEXT NOT NULL CHECK (effect IN ('allow', 'ask', 'deny')),
    rule   TEXT NOT NULL,
    source TEXT NOT NULL,
    UNIQUE (effect, rule, source)
);

CREATE TABLE approvals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id     TEXT NOT NULL,
    task_id      INTEGER,
    origin       TEXT NOT NULL CHECK (origin IN ('acp', 'tool')),
    rule         TEXT NOT NULL,
    title        TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT '{}',
    reason       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
    decided_by   TEXT,
    created_at   TEXT NOT NULL,
    decided_at   TEXT
);
CREATE INDEX approvals_status ON approvals(status, id);
