# Common workflows

Step lists behind the Common Workflows section of the root `CLAUDE.md` / `AGENTS.md`. The `/agent-tool` and `/api-route` skills follow them.

## Adding a new agent tool (ai-api) (use `/agent-tool` skill)
1. Add the tool function in `agent/tools/` with the `@agent.tool` decorator (see existing tools for patterns)
2. Signature: `async def tool_name(ctx: RunContext[AgentDeps], ...params) -> str`; deps come from `ctx.deps` (db, embedding_service, whatsapp_client, etc.)
3. Import the module in `agent/tools/__init__.py`, or the decorator never registers the tool
4. Describe it in its docstring (no `Returns:` section); add a rule to the `tools` section (`PROMPT_SECTIONS` in `agent/prompt.py`) only when it competes with another tool, then regenerate the prompt snapshot (`UPDATE_PROMPT_SURFACE=1 uv run pytest tests/mocked/test_prompt_surface.py`)
5. Add mocked tests in `tests/mocked/` (mock external deps, test tool behavior)
6. Exception handlers that touch the DB must call `safe_rollback(ctx.deps.db)` (`agent/tools/_db.py`): all tools share one DB session per agent run, so a failed flush/commit leaves it dirty and later tool calls hit `PendingRollbackError`. `safe_rollback` swallows (and logs) a failing rollback, so it can never replace the tool's reply with a crash
7. Error return values must be generic English, never raw `str(e)`, because SQLAlchemy/httpx exceptions can leak DB hostnames, table names, SQL or internal URLs to the LLM and then the user. Details go to `logger.error(..., exc_info=True)`. Pinned by `tests/mocked/test_tool_error_hygiene.py`

## Adding a new API endpoint (ai-api) (use `/api-route` skill)
1. Add the route in the appropriate `routes/*.py` file (or a new router module), using `APIRouter` with tags; import `limiter` from `deps.py` for rate-limited endpoints
2. Add Pydantic schemas in `schemas.py`. Exception: schemas of an API that isn't the dashboard's (e.g. the OpenAI-compatible `/v1` in `routes/openai_compat.py`) live in their route module, because `schemas.py` is FleetView's contract file and every change to it needs a contract check
3. Register a new router in `main.py` via `app.include_router()`
4. Add integration tests in `tests/integration/` using `httpx.AsyncClient` with `ASGITransport`

The Baileys handler, Cloud handler and Baileys multipart-route workflows are in the matching package's `CLAUDE.md`.

## Monthly dependency refresh (`.github/workflows/dependency-refresh.yml`)
1. Runs on the 1st of each month (06:00 UTC) and on `workflow_dispatch` (Actions tab → "Monthly dependency refresh" → Run workflow)
2. Refreshes within caret ranges only: `uv lock --upgrade` (ai-api) + `pnpm update -r -w` (workspace root, including the root devDependencies), then `pnpm install --no-frozen-lockfile`
3. Runs the CI checks in-job (ESLint, Prettier check, `pnpm -r build`, Ruff check + format check); the PR only opens when everything passes
4. Pushes to the single `chore/dependency-refresh` branch (force-with-lease) and opens one PR against `main`; if the branch's PR is already open it is updated, and if nothing changed no PR is opened
5. Majors never ride along: caret ranges pin TypeScript 5.x, vitest 5.x, `sentry-sdk<4`, `google-genai` within pydantic-ai's `>=2.34,<3`, CI pins Python 3.11 and the Dockerfiles pin `node:22-alpine`. A major (Python/Node/TS) is always a deliberate manual PR
6. Weekly Dependabot PRs stay as-is (`dependabot.yml`, minor/patch groups + cooldown); the monthly job is the consolidation point, not a replacement
