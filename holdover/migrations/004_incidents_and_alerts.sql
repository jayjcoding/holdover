-- One stretch of an app not accepting events, however many events were caught in it.
CREATE TABLE incidents (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    destination_id  bigint NOT NULL REFERENCES destinations ON DELETE CASCADE,
    began_at        timestamptz NOT NULL,  -- the first failure
    noticed_at      timestamptz NOT NULL DEFAULT now(),  -- when we stopped sending
    back_at         timestamptz,
    outcome         text,  -- what the app last did before we stopped, in delivery.Outcome's words
    status          integer,
    reopened        integer NOT NULL DEFAULT 0,  -- times it came back and soon failed again
    watch_from      timestamptz NOT NULL,  -- alerts count from here
    told_at         timestamptz,
    told_back_at    timestamptz
);
CREATE UNIQUE INDEX incidents_one_open ON incidents (destination_id) WHERE back_at IS NULL;
CREATE INDEX incidents_by_app ON incidents (destination_id, id DESC);

ALTER TABLE deliveries ADD COLUMN incident_id bigint REFERENCES incidents ON DELETE SET NULL;
CREATE INDEX deliveries_by_incident ON deliveries (incident_id) WHERE incident_id IS NOT NULL;
CREATE INDEX events_by_time ON events (workspace_id, received_at);

-- Apps that are down as this is applied.
INSERT INTO incidents (destination_id, began_at, watch_from)
SELECT id, down_since, now() FROM destinations WHERE down_since IS NOT NULL AND removed_at IS NULL;
UPDATE deliveries v SET incident_id = i.id FROM incidents i
WHERE v.destination_id = i.destination_id AND v.state IN ('pending', 'sending');

-- Where alerts go: a browser that said yes, or a Slack, Discord or other webhook.
CREATE TABLE channels (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id  bigint NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    kind          text NOT NULL CHECK (kind IN ('push', 'webhook')),
    name          text NOT NULL,
    address       bytea NOT NULL,  -- encrypted JSON; anyone holding it could post to her Slack
    address_hash  text NOT NULL,
    problem       text,  -- why the last try failed; null when it worked
    stopped_at    timestamptz,  -- the other side says this address is gone for good
    last_ok_at    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, address_hash)
);

CREATE TABLE alerts (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id  bigint NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    topic         text NOT NULL,  -- a newer alert on the same topic replaces the older on screen
    title         text NOT NULL,
    words         text NOT NULL,
    link          text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX alerts_newest ON alerts (workspace_id, id DESC);

CREATE TABLE alert_sends (
    alert_id     bigint NOT NULL REFERENCES alerts ON DELETE CASCADE,
    channel_id   bigint NOT NULL REFERENCES channels ON DELETE CASCADE,
    tries        integer NOT NULL DEFAULT 0,
    next_try_at  timestamptz NOT NULL DEFAULT now(),
    sent_at      timestamptz,
    PRIMARY KEY (alert_id, channel_id)
);
CREATE INDEX alert_sends_due ON alert_sends (next_try_at) WHERE sent_at IS NULL;

ALTER TABLE destinations ADD COLUMN told_gave_up_at timestamptz;
ALTER TABLE sources ADD COLUMN told_refused_at timestamptz;
-- Old news when this is applied. Only what happens from now on should set off an alert.
UPDATE destinations SET told_gave_up_at = now();
UPDATE sources SET told_refused_at = now() WHERE refused > 0;
