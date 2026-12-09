-- Account-wide log of Baileys messages sent outside the broadcast lane
-- (scheduled tasks and sends), so the daily cap counts every send on the
-- number. Broadcast sends already live in broadcast_recipients; the consumer
-- prunes rows older than 48 h.
--
-- Apply BEFORE deploying the code that writes the table. Safe to re-run; a
-- no-op on a chatbot that never sends on Baileys.

CREATE TABLE IF NOT EXISTS baileys_send_log (
    id BIGSERIAL PRIMARY KEY,
    sent_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    source VARCHAR(32) NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_baileys_send_log_sent_at
    ON baileys_send_log (sent_at);
