-- Migration 006 used least(slots_now, 10), but least() skips nulls, so apps with no temporary limit
-- were given one of 10, often above their own. A temporary limit is only ever below the app's
-- limit, so anything else means there is none.
UPDATE destinations SET slots_now = NULL WHERE slots_now >= max_in_flight;
