-- What we believe about each app right now. The rules live in health.py.
ALTER TABLE destinations
    ADD COLUMN down_since      timestamptz,  -- null means up
    ADD COLUMN failing_since   timestamptz,
    ADD COLUMN failures        integer NOT NULL DEFAULT 0,
    ADD COLUMN failing_events  bigint[] NOT NULL DEFAULT '{}',
    ADD COLUMN next_check_at   timestamptz,
    ADD COLUMN hold_until      timestamptz,  -- the app asked us to wait
    ADD COLUMN slots_now       integer;      -- fewer than max_in_flight while easing back in

-- `tries` is the budget. Checks on an app that is down do not use it up, so the number of
-- requests actually made is counted separately.
ALTER TABLE deliveries
    ADD COLUMN attempts_made    integer NOT NULL DEFAULT 0,
    ADD COLUMN last_attempt_at  timestamptz;
UPDATE deliveries SET attempts_made = tries;

ALTER TABLE attempts
    ADD COLUMN trigger text NOT NULL DEFAULT 'auto' CHECK (trigger IN ('auto', 'check', 'manual'));
