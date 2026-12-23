-- Which browser notices the person turned off; no row means every one is on.
CREATE TABLE notices_off (
    kind TEXT PRIMARY KEY CHECK (kind IN ('approvals', 'requests', 'routines'))
);
