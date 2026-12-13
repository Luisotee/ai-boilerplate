# Plugin hook API (`ai_api/plugins.py`)

Core stays standalone: with `BOT` unset, no plugin loads and every hook list is
empty, so the boilerplate runs as before. A plugin is a package
`bot_<name>` at `bots/<name>/src/bot_<name>/`, installed by
`bots/<name>/pyproject.toml`. Its `plugin.py` exports `def setup(reg: Registry) -> None`.

**`load_plugin()`** is idempotent and cached. It:
1. reads `settings.bot` (`""` = no plugin);
2. imports `bot_<BOT>.plugin` (dev fallback: prepend `<repo>/bots/<BOT>/src` to `sys.path`);
3. calls `setup(Registry())`;
4. calls `agent.core.register_trailing_hooks()`, so `inject_core_memory` stays the last instructions hook;
5. logs `plugin <name> loaded` with counts.

An unknown `BOT` raises. It is called in `main.py` (after `setup_instrumentation`), at the start of `run_stream_worker.main()`, in `database.init_db()` before `create_all`, and in `agent/response.py` (a guard).

**Mutable registries** are updated in place, so `from x import NAME` keeps working:
- `runtime_config.REGISTRY` + `REGISTRY_BY_KEY`;
- `prompt.PROMPT_SECTIONS` + `SECTIONS_BY_KEY`, with `DEFAULT_SYSTEM_PROMPT` → `default_system_prompt()` (callers `routes/admin.py:108`, `agent/core.py:22`);
- `SCHEDULED_RUN_TOOLS`, `SCHEDULED_SEND_RUN_TOOLS`;
- `tool_trace.RESULT_TOOLS` / `READ_TOOLS` / `WRITE_RESULT_TOOLS`;
- `effective_prompt._HOOK_HELPERS`.

**Sync or async is checked at registration.** Hooks core awaits (startup/shutdown, commands, chat interceptors, tool filters, reply post-processors, reply-delivery hooks, worker tasks and startups, system-send `prepare`/`tick`) must be `async def` (a `functools.partial` of one or a `functools.wraps` decorator over one is fine; a lambda or hand-rolled sync wrapper returning a coroutine is not, unless marked with `inspect.markcoroutinefunction`). Hooks core calls directly (redactors, edit guards, broadcast filters, generated-text checks, scheduled-send text checks, weekly-recap summaries, `on_user_merge`/`on_user_clean`) must be plain `def`; a deps extender may be either, since core awaits an awaitable result. A mismatch raises `TypeError` in `setup()`, so `check_boot` fails instead of the hook failing on every call.

### Group 1: Models

- `reg.models(module)`: importing the module registers its tables on core `Base`.
- **Relationships to `User`** are declared plugin-side with `backref`, never by editing core, e.g. `user = relationship("User", backref=backref("fire_alert_subscriptions", cascade="all, delete-orphan"))` or `backref=backref("platform_account", uselist=False, cascade="all, delete-orphan")`.
- **Shared-entity state** goes in 1:1 extension tables (`user_id` PK, FK `users.id ON DELETE CASCADE`).
- **Migrations** live in `bots/<name>/docs/migrations/*.sql`, idempotent, and are applied after core's.

### Group 2: Settings

- `reg.settings(specs, source: BaseSettings)` appends to `REGISTRY`. `runtime_config.get(key)` falls back to `getattr(source, key)` for these keys. A duplicate key raises.
- `reg.defaults(**values)` sets a core setting unless env set it to a value other than the core default, then re-runs the core validators. So a value that equals the core default does not mask the plugin's default: `setup.sh --update` copies `.env.example` verbatim (`BOT_TIMEZONE=`, `BROADCAST_TIMEZONE=UTC`, `OPENAI_API_MODEL_ID=ai-agent`) and those still take the plugin's `America/Sao_Paulo` / `castanha` values. A deliberate non-default env value (e.g. `BOT_TIMEZONE=America/Rio_Branco`) wins. Trade-off: on a plugin bot, an operator cannot select exactly the core default through `.env` (e.g. `BROADCAST_TIMEZONE=UTC`), because that value is read as "not set" and the plugin value applies. Use a runtime override (`PATCH /admin/settings`) for a hot key (`bot_timezone`, `broadcast_timezone`), the plugin's own setting, or remove the plugin default.
- `reg.texts(locale, {key: text})` overrides locale keys; the locale catalog (`ai_api/locale.py`) reads them in `t()`.

### Group 3: Routes and lifecycle

- `reg.router(router, *, auth_exempt=())`: exempt paths join `_is_auth_exempt` (exact match, or `p + "/"` prefix). The route then authenticates itself.
- `reg.middleware(cls, **opts)`: inserted before CORS.
- `reg.on_startup(fn)`, `reg.on_shutdown(fn)`: awaited in the lifespan.

### Group 4: Slash commands

Core `commands.py` becomes an async registry, and core's own commands register through it.

```python
@dataclass
class CommandCall:
    db: Session; redis: Redis; user_id: str; whatsapp_jid: str; args: str
    conversation_type: str; is_group_admin: bool | None
    sender_jid: str | None; sender_name: str | None

@dataclass
class CommandResult:            # replaces the bare reply string
    text: str
    contained_credentials: bool = False

reg.command(name, handler: Callable[[CommandCall], Awaitable[CommandResult]], *,
            admin_only=False, help_key=None)
reg.alias(alias, target)        # "/avisos" -> "/broadcast"; "/memories desfazer" -> "/memories undo"
```

- **Names** may have two words. Dispatch picks the longest registered prefix, then passes the rest as `args`.
- **`admin_only`** keeps the fail-closed rule: in a group, `is_group_admin is not True` is refused.
- **Help** lists registered commands by `help_key` (after the core entries).
- **`parse_and_execute`** becomes async. Its callers are `routes/chat.py` and `routes/openai_compat.py:239`.

### Group 5: Chat interceptors, redactors, job ext

```python
@dataclass
class ChatTurn:
    request: ChatRequest; db: Session; redis: Redis
    surface: Literal["chat", "chat_sync", "v1"]
    message: str                  # mutable
    command: str | None
    user: User | None             # set from "after_save"
    user_message_id: str | None
    job_ext: dict[str, str]       # forwarded to the worker
    contained_credentials: bool = False

reg.chat_interceptor(fn: Callable[[ChatTurn], Awaitable[CommandResponse | None]], *,
                     stage: Literal["before_commands", "after_save"])
reg.redactor(fn: Callable[[str], str])
reg.edit_guard(fn: Callable[[str], bool])  # True = refuse this edit
```

**Interceptor stages:**
- `before_commands` runs after the whitelist and the dedup claim, before `/link` and the commands, on `/chat/enqueue`, sync `/chat` and `/v1/chat/completions` (`openai_compat.py`, before its command path; SECURITY, Neon #8). Returning a response short-circuits.
- `after_save` runs after the user message is saved and before the enqueue. Returning a response skips the enqueue.

**`contained_credentials`** (from the turn or a `CommandResult`) is copied into `EnqueueResponse` / `CommandResponse`.

**Redactors** run on the text before every save: enqueue, `/chat/save`, sync `/chat`, `/v1`, and `services/message_events.edit_message`. `edit_guard` runs on the stored row's content before an edit is applied.

**Job ext** (Neon #6) carries plugin fields to the worker:
- `routes/chat.py` writes each `turn.job_ext` item as stream field `x_<key>`.
- `streams/consumer.py` `_job_kwargs` collects every `x_*` field into `job_ext: dict[str, str]`, passed to `process_chat_job_direct(job_ext=…)`.
- The burst planner (`_RUN_KEYS` comparison) also requires equal `x_*` sets, so entries with different ext never merge.
- The scheduled runner passes `job_ext={}`.

### Group 6: Agent

- `reg.tools(module)`: the module uses `@agent.tool` from `ai_api.agent.core`.
- `reg.scheduled_run_tools(*names)`, `reg.scheduled_send_run_tools(*names)`.
- `reg.tool_filter(fn(ctx, tool_defs) -> tool_defs)`: chained in the agent's `PrepareTools` capability (pydantic-ai 2.x; was `prepare_tools`).
- `reg.trace_tools(result=(), read=(), write_result=())`.
- `reg.prompt_section(PromptSection, *, after=None)`: replaces by key (body and title), otherwise inserts after `after` (default: before `operator`). `reg.drop_prompt_section(key)`.
- Instruction hooks use `@instruction_hook(title)` in a plugin module. `reg.hook_helpers(module)`.
- `AgentDeps.ext: dict[str, Any]`. `reg.deps_extender(fn(job_ext: Mapping[str,str], deps) -> None)` runs in `process_chat_job_direct`, sync `/chat`, `scheduled_runner` and `scheduled_sends/agent_run.generate_text` (`job_ext` there holds `scheduled_send_run_id` and `region`).

### Group 7: Reply post-processors

They run in `streams/processor.py` after the notices and before `render_reply` and save. Sync `/chat` runs them the same way.

```python
@dataclass
class ReplyDraft:
    text: str
    media: list[JobMediaItem]     # job-metadata entries; may filter/reorder/clear
    tool_calls: list | None       # None = don't save the trace
    deps: AgentDeps               # deps.tool_returns, deps.user_text
    job_ext: Mapping[str, str]
    history_text: str             # " ".join of the history passed to the run, snapshotted before it

reg.reply_postprocessor(fn: Callable[[ReplyDraft], Awaitable[ReplyDraft]])
```

`media` holds `JobMediaItem` dicts (`{"index", "caption", "mimetype", "url"}`, defined in `ai_api.reply_media`), the same entries core stores in job metadata for the clients to fetch. It is not a list of `ReplyImage` objects. Core applies the returned `media` and `tool_calls` and re-derives the saved history lines from the final list, so history matches what was sent. Each post-processor is wrapped in its own `try/except`: a plugin that raises is logged with `exc_info` and skipped, and the reply continues with the previous draft. Plugins call `ai_api.services.bug_reports.record_auto_report` themselves through `asyncio.to_thread`.

**Generated-text checks** let a plugin compare the finished text with what the run's tools actually returned (a model can state a figure or fact no tool produced).

```python
@dataclass
class TextCheck:
    text: str
    surface: Literal["reply", "scheduled_send"]
    tool_returns: list[tuple[str, str]]   # (tool name, real returned text)
    deps: AgentDeps | None                # deps.ext is the plugin's own slot

reg.generated_text_check(fn: Callable[[TextCheck], list[str]])
```

Core runs every check on:

- **a chat reply**, after its reply post-processors, in `streams/processor.py` and the sync `/chat` route (`surface="reply"`). A problem is logged at warning level; core never drops or rewrites a reply that is already written. Register a reply post-processor for that.
- **scheduled-send generation** (`scheduled_sends/agent_run.py`, `surface="scheduled_send"`), where reply post-processors do not run. Its problems join `agent_run.problems`, exactly like `scheduled_send_text_check`, so they drive the rewrite loop (`t("sched_agent.rewrite")`); a text that still has a problem after both attempts is rejected and the send reports `guardrails`.

A check that raises is logged and skipped; it never fails the reply or the send. `deps.tool_returns` holds the whole run's returns (both attempts on the scheduled-send path), captured before the saved trace filters write results.

### Group 8: Worker, broadcasts, scheduled sends, data lifecycle

**Worker tasks:**
- `reg.worker_task(name, factory: Callable[[Redis], Awaitable[None]], *, enabled=lambda: True, critical=True)`. A critical task joins the `FIRST_COMPLETED` set. A non-critical one runs under `supervise(factory, backoff=(30, 900), healthy_after=300)` and reports crashes to Sentry.
- `reg.worker_startup(fn(redis))`.

**Broadcasts:**
- `reg.broadcast_filter(fn(user, route) -> bool)`: ANDed into the whitelist check at plan and send time.
- `reg.broadcast_observer(obs)`. Protocol:
  - `owns(db, broadcast_id) -> bool`: when True, after the user-deleted check, core bypasses `broadcast_opt_out`, `ScheduledSendOptOut`, `whitelist_filter`, the Cloud window and `unknown_client`, and uses only the observer's two answers below.
  - `still_wanted(db, broadcast_id, recipient) -> str | None` (a skip `error_code`).
  - `send_deadline(db, broadcast_id) -> datetime | None`.
  - `record_outcome(db, broadcast_id, user, address, status, error_code, history_text)`: `broadcast_id` is a `uuid.UUID`, `status` is `str | None`, and `history_text` is the sent text or `None`; runs in the same commit as `_record`.
  - `on_cancel(db, broadcast_id)`: called from `routes/broadcasts.py _transition`.

**Scheduled sends:**
- `reg.region_provider(p)`. Protocol:
  - `known(db) -> list[str]`
  - `canonical(names) -> list[str]` (raises `ValueError` → 422)
  - `group_region(db, jid) -> str | None`
  - `async assign(db, snap, targets, http_client) -> None`: sets `Target.region`. Called after `_plan` in `runner.prepare_run`; raising fails the run.
  - `can_reach(send, user, region) -> bool`: used by `opt_out`.
  - `placeholder: str` (e.g. `"{regiao}"`).
  - `missing_region_hint: str | None`: used by the scheduled-task notice.
- `reg.system_send(key, *, prepare: async fn(run_id, token: datetime, http_client), tick: async fn(), timeout: float)`. `runner.prepare_run` calls `prepare` for a send whose `system_key == key`, after the cancelled check. The scheduled-send scheduler tick calls `tick()` after `fire_due`.
- `reg.scheduled_send_text_check(fn(text) -> list[str])`: its problems join `agent_run.problems`, which drives the rewrite loop (`t("sched_agent.rewrite")`). Text-only; use `reg.generated_text_check` when the check needs the run's tool returns or `deps`.
- `reg.on_reply_delivered(fn(event) -> Awaitable[None])`: told which reply was actually delivered, once per job. `event` is:

  ```python
  @dataclass
  class DeliveredReply:
      job_id: str
      whatsapp_jid: str
      text: str                              # as delivered (WhatsApp markup)
      via: Literal["poll", "push"]           # poll = client took it; push = worker sent it
      metadata: Mapping[str, Any]            # job metadata: user_id, conversation_type, media, …
  ```

  Exactly one delivery happens per job: the poll that creates the Redis claim `job:claim:{job_id}` (`GET /chat/job/{id}`, `via="poll"`) or the worker's late push (`streams/delivery.py`, `via="push"`). A repeat poll of the same job does not fire it again; a merged burst does not deliver the absorbed job. A bot uses it to bind state it showed in the reply (e.g. a pending preview) to the reply that delivered it. The hook runs after delivery; a raise is logged and never duplicates or loses the reply.
- `reg.weekly_recap_summary(fn(db) -> WeeklyRecapSummary | None)`: replaces core's disabled card in `routes/scheduled_sends._weekly_recap`.

**Data lifecycle:**
- `reg.on_user_merge(fn(db, kept, discarded))`: inside `/link`, `try_autolink` and `_merge_web_user`, before the orphan is deleted.
- `reg.on_user_clean(fn(db, user, level))`: inside the `/clean` levels and `clean_user_data`.

### Boot/import check (`scripts/check_boot.py`, core)

It runs with a dummy env (`AI_API_KEY`, DB/Redis URLs that are never contacted), for `BOT=""` and for every `bots/*/`. It imports `ai_api.main.app` and `ai_api.scripts.run_stream_worker`, then runs `plugins.self_check()`, which checks that:
- every tool name in the registries exists on `agent`;
- every alias resolves;
- settings keys are unique and typed;
- models are on `Base.metadata`;
- `inject_core_memory` is the last instructions hook;
- every `x_*` job field a plugin reads is set by one of its interceptors (declared via `job_ext_keys=` on `chat_interceptor`).

Command: `uv run --locked --project bots/<name>` (or `packages/ai-api` for core). `--locked` fails a stale bot lock, and the error message prints the fix. `pnpm check:boot` runs it; the cost is a few seconds per bot.

It also fails when a bot's `uv.lock` pins a core-locked package at a different version than `packages/ai-api/uv.lock` (or omits it), so a bot never silently resolves a second copy of a core dependency. Seed a new bot's lock from core's: `cp packages/ai-api/uv.lock bots/<name>/` then `uv lock --project bots/<name>`.

**Upstream sync in terrakrya/bots**, in one commit:
1. Once per clone, enable the `ours` merge driver: `git config merge.ours.driver true`. `.gitattributes` lists `.github/dependabot.yml merge=ours`, and that driver must be configured before the merge.
2. `git merge upstream/main`
3. `cp packages/ai-api/uv.lock bots/<name>/ && uv lock --project bots/<name>` for each bot
4. `pnpm check:boot`

`terrakrya/bots` keeps its own `.github/dependabot.yml` (inert, so Dependabot never opens core-dependency PRs there). The `.gitattributes` line `.github/dependabot.yml merge=ours` keeps that file through the merge, so `git merge upstream/main` never overwrites it with core's.

`docs/plugins.md` states this.

### `scripts/check_bots_only.py` (core; active only when `bots/` exists)

- **Pre-commit mode** (default, from `.husky/pre-commit`): it reads staged files with `git diff --cached --name-only`. During a merge (`.git/MERGE_HEAD` exists) it compares the staged tree with a clean merge: any path outside `bots/` whose staged blob differs from `git merge-tree --write-tree HEAD MERGE_HEAD`'s result fails. Otherwise any staged path outside `bots/` fails. This mode needs no remote.
- **Branch mode** (`--branch`, `pnpm check:bots`): `base = git merge-base HEAD <upstream>/main` (`--upstream`, default `upstream`), then it fails if `git diff --name-only base HEAD -- . ':(exclude)bots/'` is non-empty. A missing remote prints "add it: `git remote add upstream https://github.com/Luisotee/ai-boilerplate`" and exits 2.

Husky line: `[ -d bots ] && python3 scripts/check_bots_only.py`.

Root `CLAUDE.md` / `AGENTS.md` get one line: "If `bots/` exists, also read `bots/AGENTS.md`."

### Docker

- **Compose**: `api` and `worker` get `build: {context: ., dockerfile: packages/ai-api/Dockerfile, args: {BOT: ${BOT:-}, INSTALL_DOCLING: …}}`.
- **Allowlist** `packages/ai-api/Dockerfile.dockerignore`: `packages/ai-api/{pyproject.toml,uv.lock,README.md,src}`, `bots/*/{pyproject.toml,uv.lock,README.md,LICENSE*,src}`. The bot's `README.md`/`LICENSE*` are there because `uv sync`'s uv_build reads the files named by the bot pyproject's `readme`/`license`; without them the image build fails.
- **Builder**:
  1. copy `packages/ai-api` → `/app/packages/ai-api`;
  2. when `BOT` is set, copy `bots/$BOT` through `RUN --mount=type=bind` (a context without `bots/` still builds);
  3. `UV_PROJECT_ENVIRONMENT=/app/.venv uv sync --frozen --no-dev [--extra docling]`, with `--project packages/ai-api` or `--project bots/$BOT`.
- **Runtime**: copies `/app/.venv`, `/app/packages/ai-api/src` and `/app/bots`. The installed packages resolve without `PYTHONPATH`; CMD and healthcheck are unchanged.
- **Bot `pyproject.toml`**: `[tool.uv.sources] ai-api = { path = "../../packages/ai-api", editable = true }`, extra `docling = ["ai-api[docling]"]`. `packages/ai-api/pyproject.toml` / `uv.lock` are never edited in terrakrya/bots.

### Setup

`setup.sh --update` appends missing keys from `bots/$BOT/env.example`. `instance_check.py` generates the keys listed in `bots/$BOT/generated-keys.txt` (`NAME fernet|hex`).
