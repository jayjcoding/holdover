CREATE TABLE workspaces (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    token_hash  text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Where events come from: Stripe, Shopify, GitHub, or anything else.
CREATE TABLE sources (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id  bigint NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    kind          text NOT NULL CHECK (kind IN ('stripe', 'shopify', 'github', 'generic')),
    name          text NOT NULL,
    url_key       text NOT NULL UNIQUE,
    secret        bytea,  -- encrypted; null means events arrive unsigned
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- The apps events are sent on to.
CREATE TABLE destinations (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id   bigint NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    name           text NOT NULL,
    url            text NOT NULL,
    timeout_s      integer NOT NULL DEFAULT 10 CHECK (timeout_s BETWEEN 1 AND 30),
    max_in_flight  integer NOT NULL DEFAULT 5 CHECK (max_in_flight BETWEEN 1 AND 50),
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE routes (
    source_id       bigint NOT NULL REFERENCES sources ON DELETE CASCADE,
    destination_id  bigint NOT NULL REFERENCES destinations ON DELETE CASCADE,
    PRIMARY KEY (source_id, destination_id)
);

CREATE TABLE events (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id    bigint NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    source_id       bigint NOT NULL REFERENCES sources ON DELETE CASCADE,
    sender_id       text,  -- the sender's own ID; null when it does not give one
    type            text,
    headers         jsonb NOT NULL,  -- [[name, value], ...] in arrival order
    body            bytea NOT NULL,  -- exactly the bytes that arrived
    times_received  integer NOT NULL DEFAULT 1,
    received_at     timestamptz NOT NULL DEFAULT now(),
    -- Nulls never collide, so events without an ID are never treated as duplicates.
    UNIQUE (source_id, sender_id)
);
CREATE INDEX events_newest ON events (workspace_id, id DESC);

-- One event on its way to one app. This table is also the queue.
CREATE TABLE deliveries (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id         bigint NOT NULL REFERENCES events ON DELETE CASCADE,
    destination_id   bigint NOT NULL REFERENCES destinations ON DELETE CASCADE,
    state            text NOT NULL DEFAULT 'pending'
                     CHECK (state IN ('pending', 'sending', 'delivered', 'gave_up')),
    tries            integer NOT NULL DEFAULT 0,
    next_attempt_at  timestamptz NOT NULL DEFAULT now(),
    lease_token      uuid,
    lease_until      timestamptz,
    finished_at      timestamptz,
    UNIQUE (event_id, destination_id)
);
CREATE INDEX deliveries_due ON deliveries (destination_id, next_attempt_at, id)
    WHERE state = 'pending';
CREATE INDEX deliveries_sending ON deliveries (destination_id, lease_until)
    WHERE state = 'sending';

CREATE TABLE attempts (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    delivery_id       bigint NOT NULL REFERENCES deliveries ON DELETE CASCADE,
    number            integer NOT NULL,
    lease_token       uuid NOT NULL,
    url               text NOT NULL,
    started_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    outcome           text,  -- null while in flight; see delivery.Outcome
    status            integer,
    response_headers  jsonb,
    response_body     bytea,
    detail            text
);
CREATE INDEX attempts_by_delivery ON attempts (delivery_id, id);

CREATE TABLE heartbeats (
    name     text PRIMARY KEY,
    seen_at  timestamptz NOT NULL
);

-- The sandbox: apps we host so that anyone can try this without a server.
CREATE TABLE sample_apps (
    destination_id  bigint PRIMARY KEY REFERENCES destinations ON DELETE CASCADE,
    url_key         text NOT NULL UNIQUE,
    mode            text NOT NULL DEFAULT 'works' CHECK (mode IN ('works', 'fails', 'slow'))
);

-- What a sample app says it received, so our claims can be checked from the other side.
CREATE TABLE sample_receipts (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    destination_id  bigint NOT NULL REFERENCES sample_apps ON DELETE CASCADE,
    event_id        text,
    answered        integer NOT NULL,
    received_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sample_receipts_by_app ON sample_receipts (destination_id, id DESC);
