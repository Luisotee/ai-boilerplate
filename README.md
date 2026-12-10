# AI WhatsApp Agent

A production-ready AI agent system that brings conversational AI to WhatsApp with persistent memory, RAG-powered knowledge bases, and multi-language speech processing.

## Tech Stack

| Layer | Technologies |
|-------|-------------|
| **Client** | Node.js, TypeScript, Fastify, Baileys (WhatsApp Web), Zod |
| **API** | Python 3.11+, FastAPI, Pydantic AI, SQLAlchemy 2.0 |
| **AI/ML** | Google Gemini (LLM, Embeddings, TTS), optional DeepSeek (primary LLM with Gemini fallback), Groq Whisper or self-hosted Whisper (STT), LlamaParse (PDF parsing) |
| **Database** | PostgreSQL 16 + pgvector (vector similarity search) |
| **Infrastructure** | Docker Compose, Redis Streams, Background Workers |

## Features

### Conversational AI with Memory
- Persistent conversation history stored in PostgreSQL
- Context-aware responses using configurable message windows
- Separate tracking for private chats and group conversations
- Semantic search through past conversations using vector embeddings

### RAG Knowledge Base
- PDF document upload, processed by the background worker from a Redis Stream queue with retries (LlamaParse cloud API; optional local Docling fallback)
- Duplicate uploads (same SHA-256 content) rejected with 409
- Semantic chunking with token-aware splitting (512 tokens/chunk)
- Vector similarity search using pgvector (3072-dim embeddings)
- Auto-generated citations with document name, page number, and section

### Speech Processing
- **Speech-to-Text:** Groq Whisper v3 large with auto language detection
- **Text-to-Speech:** Gemini TTS with language-specific voices
- **5 Languages:** English, Spanish, Portuguese, French, German
- Per-user language preferences

### Real-time Streaming
- Server-Sent Events (SSE) for token-by-token streaming
- Async job queue with polling for background processing
- Redis Streams for per-user message queuing

### Telegram
- Runs next to WhatsApp (`docker compose --profile telegram up -d`), sharing memory via `/link` or `/linkphone`
- Webhook delivery by default; `TELEGRAM_MODE=polling` needs no public URL (handy for local development or hosts behind NAT)

### Web and desktop apps
- OpenAI-compatible `/v1/chat/completions` (with streaming) and `/v1/models`, so Open WebUI, LibreChat or Chatbox can talk to the bot through the same pipeline, memory and tools
- Per-user keys (`python -m ai_api.scripts.api_keys`), linkable to a WhatsApp/Telegram chat with `/link`; replies keep their Markdown
- Terminal chat for testing without WhatsApp: `python -m ai_api.scripts.chat`. Setup: [packages/ai-api/docs/openai-api.md](packages/ai-api/docs/openai-api.md)

### WhatsApp Integration
- Group chat support with sender attribution and @mention handling
- Optional shared-group tools (`SHARED_GROUP_TOOLS_ENABLED`, off by default): in a private chat, read or search a group you share with the bot, or have it post a message there on your behalf (always attributed, confirmed first; Baileys + Telegram)
- Message reactions (status indicators)
- Media handling: images, audio, video, documents
- Location sharing and contact cards (vCard)
- Voice messages with TTS responses

### Bug Reports
- Users can ask the bot to report a problem; the bot also files one on its own when the user complains or it notices it got something wrong
- Model failures, crashed chat jobs and PDFs that fail to process are recorded automatically, deduplicated (one open report with an occurrence count)
- Each report keeps the chat's last messages; `/clean` removes them along with the report's write-up and traceback. Operators triage reports through `/admin/bug-reports`

### Command System
| Command | Description |
|---------|-------------|
| `/settings` | Show current TTS/STT preferences |
| `/tts on\|off` | Enable/disable voice responses |
| `/tts lang [code]` | Set TTS language (en, es, pt, fr, de) |
| `/stt lang [code\|auto]` | Set transcription language |
| `/clean` | Delete conversation messages |
| `/clean data` | Delete messages + conversation documents |
| `/clean all` | Full reset (messages, documents, memories, preferences; bug reports keep only their metadata) |
| `/memories` | Show saved core memories |
| `/memories clear` | Delete all core memories |
| `/memories undo` | Undo the last change to core memories (one level) |
| `/link` | Get a code to link this account to your other platform (WhatsApp ↔ Telegram) |
| `/link [code]` | Enter a code from the other platform to finish linking |
| `/linkphone` | Telegram only: link by sharing your phone number (must match your WhatsApp number) |
| `/broadcast` | Show whether operator announcements are on |
| `/broadcast off\|on` | Stop / resume operator announcements (in groups: admins only) |
| `/broadcast off\|on <number>` | Stop / resume only one scheduled message (its number is in its footer) |
| `/unlink` | Unlink your accounts |
| `/help` | Show available commands |

## Architecture

```
┌─────────────────┐     HTTP/SSE      ┌─────────────────┐
│   WhatsApp      │◄────────────────►│    AI API       │
│   Client        │                   │   (FastAPI)     │
│   (Fastify)     │                   │                 │
└────────┬────────┘                   └────────┬────────┘
         │                                     │
         │ WebSocket                           │ Async
         │                                     │
┌────────▼────────┐                   ┌────────▼────────┐
│   WhatsApp      │                   │   PostgreSQL    │
│   (Baileys)     │                   │   + pgvector    │
└─────────────────┘                   └────────┬────────┘
                                               │
                              ┌────────────────┼────────────────┐
                              │                │                │
                      ┌───────▼──────┐ ┌───────▼──────┐ ┌───────▼──────┐
                      │   Gemini     │ │    Groq      │ │    Redis     │
                      │ LLM/Embed/TTS│ │   Whisper    │ │   Streams    │
                      └──────────────┘ └──────────────┘ └──────────────┘
```

**Key Patterns:**
- Pydantic AI agent with a tool system (search, history, memory, settings, reactions, location, contacts, web, bug reports, and more)
- Dependency injection for testable, modular code
- Graceful degradation when optional APIs unavailable
- Background job processing with Redis Streams consumer groups

## Project Structure

```
packages/
├── whatsapp-client/     # TypeScript — Baileys (WhatsApp Web) client, Fastify on port 3001
├── whatsapp-cloud/      # TypeScript — Meta WhatsApp Cloud API client, Fastify on port 3002
├── telegram-client/     # TypeScript — Telegram (grammY) client, Fastify on port 3003
│   (each: src/handlers/, routes/, services/, schemas/, utils/; tests/unit|integration)
└── ai-api/              # Python — FastAPI on port 8000
    └── src/ai_api/
        ├── main.py          # FastAPI app
        ├── agent/           # Pydantic AI agent (core.py), model chain, tools/
        ├── routes/          # chat, knowledge base, speech, preferences, admin, broadcasts, bug reports
        ├── services/        # broadcasts, bug reports, /link + phone auto-link, shared groups
        ├── streams/         # Redis Stream consumers: chat, PDF processing, broadcasts
        ├── rag/             # conversation + knowledge-base retrieval
        ├── queue/           # Redis connection, job metadata, response chunks
        ├── whatsapp/        # HTTP client for the chat clients
        ├── scripts/         # stream worker entrypoint
        ├── commands.py      # slash commands
        ├── database.py      # SQLAlchemy models (+ kb_models.py)
        └── runtime_config.py  # settings overridable via /admin
scripts/
└── instance_check.py    # port / name / volume checks behind setup.sh
```

## Quick Start

### Prerequisites
- Node.js 18+ and pnpm
- Python 3.11+ and uv
- Docker and Docker Compose
- API Keys: [Google Gemini](https://aistudio.google.com/apikey), [LlamaCloud](https://cloud.llamaindex.ai) (primary PDF parser), [Groq](https://console.groq.com/keys) (optional STT) — step-by-step for every key in [docs/api-keys.md](docs/api-keys.md)

### Setup

```bash
git clone <repo>
cd ai-boilerplate
./setup.sh             # interactive: generates .env, installs deps
./setup.sh --check     # any time: report clashes with other bots on this host
./setup.sh --fix       # move clashing ports in .env (keeps a backup)
./setup.sh --update    # after pulling: add settings new in .env.example to .env
```

The script checks prerequisites, creates `.env` from the template (auto-generating passwords and inter-service keys), prompts for `GEMINI_API_KEY` and any optional integrations (DeepSeek, Meta Cloud API, Groq), then runs `pnpm install:all`.

### Run with Docker (recommended)

```bash
docker compose up -d                                    # core: postgres, redis, api, worker, whatsapp
docker compose --profile dev up -d                      # + Adminer (DB GUI on :8080)
docker compose --profile cloud up -d                    # + WhatsApp Cloud API (port 3002)
docker compose --profile whisper up -d                  # + self-hosted Whisper (port 8771)
docker compose --profile monitoring up -d               # + Grafana Alloy (metrics to Grafana Cloud)
docker compose --profile dev --profile cloud up -d      # everything
```

Profiles are opt-in: without `--profile`, Adminer, the Cloud API client, the self-hosted Whisper server and Alloy stay stopped. Infrastructure ports (`5432`, `6379`, `8080`, `8771`) bind to `127.0.0.1` only — the chat clients (`3001`, `3002`, `3003`) also default to `127.0.0.1` (only the AI API calls them, over the Docker network; a reverse proxy for the Cloud/Telegram webhooks on the same host still reaches them), and `.env.example` sets `AI_API_BIND=127.0.0.1` for new installs. **Upgrading:** an existing `.env` with an empty `WHATSAPP_API_BIND=`, `WHATSAPP_CLOUD_BIND=` or `TELEGRAM_BIND=` now means loopback; set `0.0.0.0` to publish one on every interface. The AI API keeps publishing on every interface while `AI_API_BIND` is empty. Containers also run with `no-new-privileges` and a process limit, and the three Node clients and Redis with a read-only root filesystem (`docs/docker.md`).

### Several bots on one server

Each checkout needs its own `SERVICE_NAME` (container, network and image names) and its own host ports. `./setup.sh` takes care of both: it refuses a name another compose project already uses and picks ports that are free — counting other projects' stopped stacks and not-yet-started profiles, not just what is listening right now. Run `./setup.sh --check` on an existing deployment to see clashes and `./setup.sh --fix` to move the clashing ports (it keeps a byte-for-byte backup, changes only ports and the local-dev URLs that embed them, and refuses to run while Docker is unreachable). Re-running `./setup.sh` and overwriting `.env` backs the old file up and keeps its values — passwords, keys, whitelist, ports, `SERVICE_NAME`, `COMPOSE_PROJECT_NAME`, `*_BIND` — pressing Enter at a prompt keeps the current value.

Volumes belong to the Compose project, which is named after the checkout's **directory**. Clone each bot into a differently named directory (or set `COMPOSE_PROJECT_NAME` before the first start); never change it afterwards, or the stack starts with empty volumes. A stopped bot that is not in a neighbouring directory can be included in the check with `SIBLING_DIRS=/path/a:/path/b ./setup.sh --check`.

The images run as non-root users (uid 1000). **Upgrading a deployment built from the older root images?** Chown the existing Baileys session and upload volumes once, or the WhatsApp session and uploads can't be written:

```bash
docker compose build
docker compose stop whatsapp api worker
docker compose run --rm --no-deps --user root --entrypoint chown whatsapp -R node:node /app/packages/whatsapp-client/auth_info_baileys
docker compose run --rm --no-deps --user root --entrypoint chown api -R appuser:appuser /app/knowledge_base
docker compose up -d
```

### Self-hosted STT (optional)

Groq Whisper is the default cloud STT. If you prefer to run Whisper locally (privacy, cost, offline), start the `whisper` profile — it launches `ghcr.io/speaches-ai/speaches:latest-cpu`, exposing an OpenAI-compatible `POST /v1/audio/transcriptions` at `http://whisper:8000` inside the Docker network (and `http://127.0.0.1:8771` from the host). Then in `.env` set:

```
STT_PROVIDER=whisper                         # or "auto" to prefer Groq with self-hosted fallback
WHISPER_BASE_URL=http://whisper:8000
WHISPER_MODEL=Systran/faster-distil-whisper-large-v3
```

Starting the profile also launches a one-shot `whisper-init` sidecar that pulls the configured `WHISPER_MODEL` into the speaches container before `up -d` returns — first-time startup blocks ~1–2 minutes while `distil-large-v3` downloads; subsequent starts are instant since the model is cached in the `whisper-cache` volume. `WHISPER_BASE_URL` points at any OpenAI-compatible Whisper server, so you can swap speaches for another image if you prefer (the sidecar is speaches-specific — with a different image you'd need to pre-load models yourself).

### Run locally (no Docker for app services)

```bash
docker compose up -d postgres redis     # just infra in containers
pnpm dev:server                          # Terminal 1: AI API
pnpm dev:whatsapp                        # Terminal 2: WhatsApp client (scan QR)
pnpm dev:queue                           # Terminal 3: stream worker (chat replies, PDF parsing, broadcasts, scheduled tasks)
```

### Verify
1. Send a message to your WhatsApp number
2. The AI agent responds with context-aware replies
3. API docs (off by default, they need no key): set `API_DOCS_ENABLED=true` in `.env`, then http://localhost:8000/docs

### LLM cost tracking (optional)

To see how many input/output tokens each conversation burns and what it costs in dollars, create a free project at [logfire.pydantic.dev](https://logfire.pydantic.dev), generate a write token, and set it in `.env`:

```
LOGFIRE_TOKEN=your-write-token
LOGFIRE_ENVIRONMENT=production
```

Restart the `api` and `worker` services. Every agent run then appears in Logfire with `gen_ai.usage.input_tokens` / `output_tokens` and an `operation.cost` value priced from the [genai-prices](https://github.com/pydantic/genai-prices) dataset — so costs stay correct even when you switch models via `PATCH /admin/settings`. Traces show up under the **`ai-api-worker`** service, since the worker is the process that runs the agent.

The free tier covers 10M records/month and is hard-capped at $0 — it can never bill you; ingestion simply pauses at the limit. With `LOGFIRE_TOKEN` empty, `setup_instrumentation()` returns before touching Logfire at all — nothing is configured, imported at runtime, or sent.

**Message content is deliberately not captured.** Instrumentation runs with `include_content=False`, so token counts, cost, latency, model name, and tool names are recorded but prompts and replies never leave your infrastructure. Logfire answers "what is this costing me", not "what did the bot say" — use the service logs for that.

## API Endpoints

### Public
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/health` | Health check endpoint (PostgreSQL + Redis connectivity) |
| GET | `/contact` | Public bot contact handles on WhatsApp and Telegram (rate-limited, cached ~60s) |

### Chat
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/chat` | Synchronous chat response |
| POST | `/chat/stream` | SSE streaming response |
| POST | `/chat/enqueue` | Async job (returns job_id) |
| GET | `/chat/job/{job_id}` | Poll job status + chunks |

### OpenAI-compatible (per-user `Authorization: Bearer sk-…`, not `X-API-Key`)
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/v1/chat/completions` | Answers the last user message as the bot; `stream: true` for SSE |
| GET | `/v1/models` | The one model (`OPENAI_API_MODEL_ID`) |

### Knowledge Base
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/knowledge-base/upload` | Upload single PDF |
| POST | `/knowledge-base/upload/batch` | Upload multiple PDFs |
| GET | `/knowledge-base/documents` | List documents (paginated) |
| GET | `/knowledge-base/status/{id}` | Processing status |
| DELETE | `/knowledge-base/documents/{id}` | Delete document |

Bulk-load a folder of PDFs with `./upload-kb.sh /path/to/pdfs` (uses `AI_API_KEY` from the environment or `.env`; `AI_API_URL` defaults to `http://localhost:<AI_API_PORT from .env>`, i.e. this checkout's published API port). Re-running it is safe: files already in the knowledge base are rejected as duplicates.

### Broadcasts (admin)
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/admin/broadcasts/platforms` | Which chat clients are reachable |
| POST | `/admin/broadcasts/preview` | Recipient counts per platform, nothing created |
| POST | `/admin/broadcasts` | Create + queue a broadcast (`text`, `audience`, `platforms`, `idempotency_key`) |
| GET | `/admin/broadcasts` | List broadcasts with delivery counts |
| GET | `/admin/broadcasts/{id}` | One broadcast's progress (poll this) |
| GET | `/admin/broadcasts/{id}/recipients` | Per-chat delivery status |
| POST | `/admin/broadcasts/{id}/pause` · `/resume` · `/cancel` | Control a running broadcast |

Broadcasts go to every chat the bot has talked to that hasn't opted out (users send `/broadcast off` or just ask the bot; each message carries an opt-out footer). On Baileys they are deliberately slow (random 20–60s gaps, a 10-minute pause every 15 messages, 150/day, 09:00–21:00) to avoid a WhatsApp ban; tune via `BROADCAST_*`.

### Bug reports (admin)
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/admin/bug-reports` | List reports (`status`, `source`, paging) with counts per status |
| GET | `/admin/bug-reports/{id}` | One report with description, error detail and chat context |
| PATCH | `/admin/bug-reports/{id}` | Set `status` (`open`/`resolved`/`ignored`) and a `resolution_note` |
| DELETE | `/admin/bug-reports/{id}` | Delete a report |

### Scheduled tasks (admin)
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/admin/scheduled-tasks` | List reminders and scheduled agent runs (`status`, `kind`, paging) with counts per status |
| GET | `/admin/scheduled-tasks/{id}` | One task with its latest runs |
| PATCH | `/admin/scheduled-tasks/{id}` | `status`: `active` re-enables a disabled task, `cancelled` stops it |
| DELETE | `/admin/scheduled-tasks/{id}` | Delete a task and its runs |

Users create, list and cancel their own reminders by asking the bot ("remind me tomorrow at 9 to call Ana"); details in [packages/ai-api/docs/scheduled-tasks.md](packages/ai-api/docs/scheduled-tasks.md).

### Speech
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/transcribe` | Speech-to-text (audio file) |
| POST | `/tts` | Text-to-speech (returns audio) |

### Preferences
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/preferences/{jid}` | Get user settings |
| PATCH | `/preferences/{jid}` | Update TTS/STT settings |

## Development

```bash
# From project root
pnpm dev:server      # Start AI API
pnpm dev:whatsapp    # Start WhatsApp client
pnpm dev:queue       # Start background worker
pnpm install:all     # Install all dependencies
pnpm lint            # Check TypeScript + Python
pnpm format          # Format all code
```

### Database Access
- **Adminer GUI:** http://localhost:8080 (postgres / aiagent / changeme)
- **Direct:** `docker compose exec postgres psql -U aiagent -d aiagent` (run in the checkout; it reaches this bot's database whatever `SERVICE_NAME` is)

## Configuration

### Environment Variables

| Variable | Description |
|----------|-------------|
| `GEMINI_API_KEY` | Google Gemini API key (required) |
| `GEMINI_MODEL` | Gemini chat model (default `gemini-3.1-flash-lite`) — the fallback when `DEEPSEEK_API_KEY` is set, otherwise the only model; any Gemini model ID, hot-swappable via `PATCH /admin/settings` |
| `DEEPSEEK_API_KEY` | Optional. When set, DeepSeek (`DEEPSEEK_MODEL`, default `deepseek-flash`) is the primary chat model and Gemini the automatic fallback; chat content is then sent to DeepSeek's servers (China). Unset = Gemini only |
| `LLAMA_CLOUD_API_KEY` | LlamaCloud API key for PDF parsing via LlamaParse (optional; required when `PDF_PARSER=llamaparse` or `auto` without the `[docling]` extra) |
| `GROQ_API_KEY` | Groq API key (optional, for STT) |
| `KB_MAX_CONCURRENT_PROCESSING` | PDFs parsed at once per stream worker (default `2`; keep low with Docling, ~1-2 GB RAM per parse) |
| `KB_MAX_PDF_RETRIES` / `KB_RETRY_BASE_DELAY_SECONDS` | PDF job retries (default `3`) and backoff base (default `30` → 30s, 120s, 480s) |
| `PDF_PARSER` | `auto` (default), `llamaparse`, or `docling` |
| `CHAT_PDF_MAX_MB` | Largest PDF a chat user may send (default `20`; refused by each client and by `/chat/enqueue` with 413) |
| `CHAT_PDF_STANDIN_ENABLED` | Read chat PDFs LlamaParse can't (too big, no credits/key, failure) with local `pdftotext` (default `true`; chat PDFs only, hot) |
| `CHAT_PDF_LLAMAPARSE_MAX_PAGES` / `CHAT_PDF_LLAMAPARSE_MAX_MB` | Chat PDFs over this go straight to the stand-in (default `30` / `20`; hot) |
| `CHAT_PDF_STANDIN_MAX_PAGES` / `CHAT_PDF_STANDIN_MAX_CHARS` | The most the stand-in reads (default `100` / `400000`; hot) |
| `LLAMAPARSE_TIER` | `cost_effective` (default), `fast`, `agentic`, or `agentic_plus` |
| `LLAMA_CREDITS_RESERVE` | Credits KB uploads may not take the LlamaParse balance below (default `0`). The balance is read live from LlamaCloud (shared by every bot on the key; unreadable = check skipped); a KB PDF that does not fit is refused (HTTP 402) or held in the worker, chat PDFs are never checked. Only when LlamaParse is the parser that will run. Hot via `PATCH /admin/settings` |
| `KB_CREDIT_HOLD_MINUTES` | Minutes a held KB PDF waits before the worker checks the credits again (default `30`) |
| `DATABASE_URL` | PostgreSQL connection string |
| `REDIS_URL` | Redis connection string |
| `AI_API_URL` | AI API endpoint for WhatsApp client |
| `WHITELIST_PHONES` | Comma-separated phones / chat ids allowed to use the bot (empty = everyone). Read by the AI API; the chat clients fetch its effective value live (`GET /chat/whitelist`) and drop messages if they can't |
| `SHARED_GROUP_TOOLS_ENABLED` | `false` (default). When `true`, users can, in a private chat, read/search groups they share with the bot and ask it to post into one (Baileys + Telegram). Group transcripts then reach the LLM provider inside private conversations — see CLAUDE.md "Shared-group tools". Hot via `PATCH /admin/settings` |
| `GROUP_TOPICS_ENABLED` / `GROUP_TOPICS_INTERVAL_MINUTES` | `false` (default). When `true`, the stream worker summarises finished group conversations into topics that conversation search uses first in that group (about 3-6 cheap model calls per active group per day; every group message then reaches the chat model). Interval default `60` min. Enabled is hot via `PATCH /admin/settings`; see `packages/ai-api/docs/group-topics.md` |
| `TELEGRAM_MODE` | `webhook` (default — Telegram POSTs to `/webhook`, needs a public HTTPS URL + `TELEGRAM_WEBHOOK_SECRET`) or `polling` (long polling via `@grammyjs/runner`: no public URL or tunnel; one process per bot token). Group chats need privacy mode OFF in @BotFather (`/setprivacy` → Disable; then remove and re-add the bot) |
| `GROUP_GATING` | How a group gets in scope when the whitelist is set: `jid` (default — the group's own id must be listed) or `membership` (Baileys: any group with a whitelisted member; Telegram: any group; the bot saves all messages there but replies only to whitelisted senders). Read by the AI API and the Baileys/Telegram clients |
| `GROUP_MENTION_WINDOW_SECONDS` | After a group message mentions the bot, that sender's next message within this many seconds also counts as addressed ("@bot", then a voice note). Default 60; 0 disables. Baileys and Telegram |
| `POLL_MAX_DURATION_MS` | How long a client waits for a reply (default `120000`). Read by the AI API too: a reply ready later is pushed to the chat, and the client tells the user it is coming |
| `CHAT_BURST_QUIET_MS` / `CHAT_BURST_MAX_WAIT_MS` | Burst merging: once a user's message is pending, the worker waits for this much quiet (default `2000`; `0` = off), at most `8000` ms in total, and answers the sender's pending messages (and their images) in one run with one reply. The Telegram client uses the quiet period for albums |
| `AGENT_REQUEST_LIMIT` | Most model requests one agent run may make (default `10`); a model looping on tools gets the fallback reply instead |
| `CHAT_JOB_MAX_AGE_SECONDS` | A chat job older than this when the worker reaches it (an outage backlog) is not run; the user is asked to resend (default `3600`) |
| `BUG_REPORTS_ENABLED` | `true` (default). The `report_bug` agent tool plus automatic reports of model errors, crashed jobs and failed PDFs. Hot via `PATCH /admin/settings` |
| `BUG_REPORTS_PER_USER_PER_HOUR` | Cap on reports the agent files per chat per hour (default `5`) |
| `BOT_TIMEZONE` | IANA time zone for scheduled tasks ("every day at 9:00"), e.g. `America/Rio_Branco`. Empty = `BROADCAST_TIMEZONE`. Hot via `PATCH /admin/settings` |
| `SCHEDULED_TASKS_*` | Reminders and scheduled agent runs: on/off (`_ENABLED`, default `true`), active tasks per chat (`_MAX_PER_CHAT`, 10), shortest repeat (`_MIN_INTERVAL_MINUTES`, 60), messages per chat per 24h (`_MAX_RUNS_PER_DAY`, 24). Hot via `PATCH /admin/settings` |
| `BROADCAST_*` | Broadcast footer and Baileys anti-ban pacing (delays, batch pause, daily cap, send window, time zone). Hot via `PATCH /admin/settings` |
| `OPENAI_API_MODEL_ID` | Model id `GET /v1/models` lists for the OpenAI-compatible API (default `ai-agent`) |
| `LOGFIRE_TOKEN` | Pydantic Logfire write token for LLM token/cost tracking (optional; empty disables it) |
| `LOGFIRE_ENVIRONMENT` | Environment label shown in the Logfire UI (default `development`) |

See `.env.example` for the full configuration and [docs/api-keys.md](docs/api-keys.md) for obtaining each external key.

## License

[MIT](LICENSE)
