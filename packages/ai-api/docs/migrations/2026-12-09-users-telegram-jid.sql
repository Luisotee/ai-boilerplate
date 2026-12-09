-- A user's Telegram id, for DBs created before the Telegram client existed
-- (create_all() only creates missing tables, never new columns). Unique: one
-- Telegram chat links to one user row.
--
-- Apply BEFORE deploying the code that maps the column. Safe to re-run.

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS telegram_jid VARCHAR;

CREATE UNIQUE INDEX IF NOT EXISTS ix_users_telegram_jid ON users (telegram_jid);
