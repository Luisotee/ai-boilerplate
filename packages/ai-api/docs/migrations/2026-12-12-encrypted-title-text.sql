-- Encrypted columns are stored as an envelope (``enc:v1:<kid>:<fernet-token>``),
-- which is longer than the plaintext it wraps. ``bug_reports.title`` and
-- ``group_topics.subject`` were VARCHAR(200), so a title near the plaintext cap
-- overflowed on write once MESSAGE_ENCRYPTION_KEYS was set. Text has no length
-- limit; the 200-character plaintext cap stays in the application
-- (services/bug_reports.py TITLE_MAX, rag/group_topics.py).
--
-- Apply BEFORE deploying the code that widens the models. Safe to re-run
-- (ALTER TYPE to the same type is a no-op).

ALTER TABLE bug_reports ALTER COLUMN title TYPE text;
ALTER TABLE group_topics ALTER COLUMN subject TYPE text;
