-- Consecutive runs of a scheduled task that failed inside the agent (status
-- FAILED, error AGENT_FAILED). A separate counter from consecutive_failures:
-- it disables a task only when scheduled_task_max_agent_failures says so.
--
-- Apply BEFORE deploying the code that maps the column. Safe to re-run.

ALTER TABLE scheduled_tasks
    ADD COLUMN IF NOT EXISTS consecutive_agent_failures INTEGER NOT NULL DEFAULT 0;
