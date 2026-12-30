-- Requests whose signature did not match. Usually the secret is wrong, not the request, so they
-- are kept aside and let in once the right secret is saved.
CREATE TABLE refused_requests (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id    bigint NOT NULL REFERENCES sources ON DELETE CASCADE,
    headers      jsonb NOT NULL,
    body         bytea NOT NULL,
    received_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX refused_requests_by_source ON refused_requests (source_id, id);

-- Requests we could not take at all. Counted, because nothing may go missing in silence.
CREATE TABLE turned_back (
    source_id  bigint NOT NULL REFERENCES sources ON DELETE CASCADE,
    reason     text NOT NULL CHECK (reason IN ('too_big', 'too_fast', 'full')),
    times      integer NOT NULL,
    last_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, reason)
);

-- What everything stored adds up to. One row, measured each time we clean.
CREATE TABLE storage (
    one    boolean PRIMARY KEY DEFAULT true CHECK (one),
    bytes  bigint NOT NULL
);
INSERT INTO storage (bytes) VALUES (0);

-- Times when we ourselves could not store anything.
CREATE TABLE gaps (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    began_at  timestamptz NOT NULL,
    ended_at  timestamptz NOT NULL
);

ALTER TABLE workspaces
    ADD COLUMN last_seen_at  timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN full_since    timestamptz,  -- no room left, and nothing that is safe to delete
    ADD COLUMN told_full_at  timestamptz;
ALTER TABLE destinations ADD COLUMN limited_until timestamptz;  -- the daily limit was reached

CREATE INDEX attempts_by_time ON attempts (started_at);
CREATE INDEX sample_receipts_by_event ON sample_receipts (event_id);
