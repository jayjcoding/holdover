-- Who and what each event is about, read from its body when it arrives. All optional.
ALTER TABLE events
    ADD COLUMN customer_email  text,  -- lower case
    ADD COLUMN customer_name   text,
    ADD COLUMN order_ref       text,
    ADD COLUMN amount_minor    bigint,
    ADD COLUMN currency        text;
CREATE INDEX events_by_customer ON events (workspace_id, customer_email, id DESC)
    WHERE customer_email IS NOT NULL;

-- Removing an app keeps its row, because the history of what it received refers to it.
ALTER TABLE destinations
    ADD COLUMN paused_at   timestamptz,
    ADD COLUMN removed_at  timestamptz;

-- Each source starts with a secret we made up. Real events are refused until it is replaced.
ALTER TABLE sources
    ADD COLUMN secret_is_ours   boolean NOT NULL DEFAULT true,
    ADD COLUMN refused          integer NOT NULL DEFAULT 0,  -- since the secret last changed
    ADD COLUMN last_refused_at  timestamptz;

-- One press of "Send again", for one event or hundreds.
CREATE TABLE recoveries (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id     bigint NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    once             uuid NOT NULL,  -- made with the form, so a double click counts once
    started          integer NOT NULL DEFAULT 0,
    already_waiting  integer NOT NULL DEFAULT 0,
    stopped_at       timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, once)
);

ALTER TABLE deliveries
    DROP CONSTRAINT deliveries_state_check,
    ADD CONSTRAINT deliveries_state_check
        CHECK (state IN ('pending', 'sending', 'delivered', 'gave_up', 'cancelled')),
    ADD COLUMN first_delivered_at  timestamptz,  -- survives being sent a second time
    ADD COLUMN asked_at            timestamptz,  -- a person asked for the next try
    ADD COLUMN recovery_id         bigint REFERENCES recoveries ON DELETE SET NULL;
UPDATE deliveries SET first_delivered_at = finished_at WHERE state = 'delivered';
CREATE INDEX deliveries_by_recovery ON deliveries (recovery_id) WHERE recovery_id IS NOT NULL;
CREATE INDEX deliveries_given_up ON deliveries (destination_id) WHERE state = 'gave_up';

ALTER TABLE sample_apps
    DROP CONSTRAINT sample_apps_mode_check,
    ADD CONSTRAINT sample_apps_mode_check
        CHECK (mode IN ('works', 'fails', 'slow', 'refuses', 'nap')),
    ADD COLUMN works_again_at timestamptz;  -- the end of a nap
