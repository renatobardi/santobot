-- Whether the person chose that the agent's browser runs with no window; visible otherwise.
ALTER TABLE agents ADD COLUMN browser_hidden INTEGER NOT NULL DEFAULT 0;
