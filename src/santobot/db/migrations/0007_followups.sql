-- Follow-ups: one-shot routines an agent schedules for itself, and the switch that stops them.

-- NULL: the person created the routine. Otherwise the agent did, and this is the JSON of what its
-- turn carried: who asked (wake depth, root and sender) and how many follow-ups led to it.
ALTER TABLE routines ADD COLUMN origin TEXT;
ALTER TABLE agents ADD COLUMN proactive INTEGER NOT NULL DEFAULT 1 CHECK (proactive IN (0, 1));
