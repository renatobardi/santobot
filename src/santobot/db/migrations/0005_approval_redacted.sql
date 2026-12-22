-- True when the stored request hides something the human must be shown before approving.
ALTER TABLE approvals ADD COLUMN redacted INTEGER NOT NULL DEFAULT 0 CHECK (redacted IN (0, 1));
