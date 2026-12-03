-- The tool calls behind an assistant reply (agent/tool_trace.py): tool name,
-- truncated arguments, and the result for a few non-personal tools only.
-- Replayed as tool call/return messages in later history, so the model can tell
-- a stale figure from a fresh one. NULL for user rows, every existing row and
-- replies without tools (they replay as text, as before).
--
-- task_runs.tool_calls carries a scheduled task's trace from the agent phase
-- to the sender, which saves it with the delivered text.
--
-- Apply BEFORE deploying the code that maps the columns. Safe to re-run.

ALTER TABLE conversation_messages
    ADD COLUMN IF NOT EXISTS tool_calls JSONB;

ALTER TABLE task_runs
    ADD COLUMN IF NOT EXISTS tool_calls JSONB;
