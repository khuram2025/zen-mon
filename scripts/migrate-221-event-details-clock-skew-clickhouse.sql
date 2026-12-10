-- Migration 221: the agent's clock offset on every Windows event detail
-- (NemesIIS response plan, Phase 0, defect D7).
--
-- Event times are the monitored server's own clock and are never corrected
-- (they are forensic evidence). clock_skew_s records how far that clock was
-- from the appliance's (agent minus appliance, seconds) when the batch carrying
-- the event arrived, so the Events tab can mark times from a wrong clock
-- instead of presenting them as reliable. 0 for rows stored before this column
-- existed and for batches without a measurement. Replay-safe.

ALTER TABLE zenplus.host_event_details
    ADD COLUMN IF NOT EXISTS clock_skew_s Int32 DEFAULT 0;
