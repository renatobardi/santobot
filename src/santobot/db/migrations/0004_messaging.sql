-- Phase 4: agent-to-agent messages, shared channels and owned work items.

CREATE TABLE messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    from_agent  TEXT NOT NULL,
    to_agent    TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    body        TEXT NOT NULL,
    depth       INTEGER NOT NULL DEFAULT 0,
    task_id     INTEGER,
    reply_to    INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    created_at  TEXT NOT NULL,
    CHECK (from_agent <> to_agent)
);
CREATE INDEX messages_to ON messages(to_agent, id);

CREATE TABLE channels (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE channel_members (
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    agent_id   TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    PRIMARY KEY (channel_id, agent_id)
);

CREATE TABLE channel_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX channel_messages_channel ON channel_messages(channel_id, id);

-- A unit of work in a channel. Exactly one owner at any time (NOT NULL, single column);
-- ownership only moves through an explicit row in `delegations`.
CREATE TABLE work_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id     INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    title          TEXT NOT NULL,
    body           TEXT NOT NULL DEFAULT '',
    owner_agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE RESTRICT,
    status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    closed_at      TEXT
);
CREATE INDEX work_items_channel ON work_items(channel_id, status, id);

CREATE TABLE delegations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id INTEGER NOT NULL REFERENCES work_items(id) ON DELETE CASCADE,
    from_agent   TEXT NOT NULL,
    to_agent     TEXT NOT NULL,
    delegated_by TEXT NOT NULL,
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE INDEX delegations_item ON delegations(work_item_id, id);
