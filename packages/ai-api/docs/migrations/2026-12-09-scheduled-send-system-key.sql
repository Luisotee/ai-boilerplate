-- Marks a scheduled send as a plugin's own transactional send (a weekly recap):
-- hidden from /admin/scheduled-sends and never armed by fire_due. Unique: one
-- row per system send. Castanha's database already has both.
--
-- Apply BEFORE deploying the code that maps the column. Safe to re-run.

ALTER TABLE scheduled_sends
    ADD COLUMN IF NOT EXISTS system_key VARCHAR(32);

CREATE UNIQUE INDEX IF NOT EXISTS ix_scheduled_sends_system_key
    ON scheduled_sends (system_key);
