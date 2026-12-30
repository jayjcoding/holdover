-- Made-up events come from senders of their own, which only ever feed the sample apps. A sample
-- signed with a real secret, on a real route, would look genuine to a real app.
ALTER TABLE sources ADD COLUMN is_sample boolean NOT NULL DEFAULT false;
CREATE UNIQUE INDEX sources_one_sample_of_each ON sources (workspace_id, kind) WHERE is_sample;

-- Where no real secret has been saved yet, every event so far was made up. Move those over.
-- Other workspaces get their sample senders the next time somebody uses Try it.
INSERT INTO sources (workspace_id, kind, name, url_key, secret, is_sample)
SELECT workspace_id, kind, 'Sample ' || name, replace(gen_random_uuid()::text, '-', ''), secret, true
FROM sources WHERE secret_is_ours AND kind <> 'generic';

INSERT INTO routes (source_id, destination_id)
SELECT s.id, d.id FROM sources s
JOIN destinations d ON d.workspace_id = s.workspace_id AND d.removed_at IS NULL
JOIN sample_apps m ON m.destination_id = d.id
WHERE s.is_sample;

UPDATE events e SET source_id = sample.id
FROM sources real JOIN sources sample
    ON sample.workspace_id = real.workspace_id AND sample.kind = real.kind AND sample.is_sample
WHERE e.source_id = real.id AND NOT real.is_sample AND real.secret_is_ours;

UPDATE deliveries v
SET state = 'cancelled', finished_at = now(), lease_token = NULL, lease_until = NULL
FROM events e JOIN sources s ON s.id = e.source_id
WHERE e.id = v.event_id AND s.is_sample AND v.state IN ('pending', 'sending', 'gave_up')
  AND NOT EXISTS (SELECT FROM sample_apps m WHERE m.destination_id = v.destination_id);

-- Fifty for one app was more than the whole worker has.
UPDATE destinations
SET max_in_flight = least(max_in_flight, 10), slots_now = least(slots_now, 10);
