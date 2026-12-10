# Commands

The full command list. The root `CLAUDE.md` / `AGENTS.md` keeps the everyday subset.

```bash
# First-time setup
./setup.sh                              # Interactive: generates .env, installs Node + Python deps
./setup.sh --check                      # Report clashes with other bots on this host (read-only)
./setup.sh --fix                        # Move clashing ports in the existing .env (backup first)
./setup.sh --update                     # Add settings new in .env.example to the existing .env (backup first)

# Infrastructure (Docker Compose profiles)
docker compose up -d                                    # Core: postgres, redis, api, worker, whatsapp
docker compose --profile dev up -d                      # + Adminer (DB GUI, opt-in)
docker compose --profile cloud up -d                    # + WhatsApp Cloud API client (opt-in)
docker compose --profile telegram up -d                 # + Telegram client (opt-in)
docker compose --profile dev --profile cloud up -d      # Everything

# Development (from root)
pnpm dev:server                         # Start AI API (port 8000)
pnpm dev:whatsapp                       # Start Baileys WhatsApp client (port 3001)
pnpm dev:cloud                          # Start Cloud API WhatsApp client (port 3002)
pnpm dev:telegram                       # Start Telegram client (port 3003)
pnpm dev:queue                          # Start the stream worker (chat + PDF + broadcast consumers; required for replies, PDF processing AND broadcasts)
pnpm install:all                        # Install Node + Python dependencies

# Terminal chat and API keys (docs: packages/ai-api/docs/openai-api.md)
docker compose exec api python -m ai_api.scripts.chat --name luis          # chat as cli:luis through the real pipeline
cd packages/ai-api && uv run python -m ai_api.scripts.chat                  # same, local dev (needs dev:server + dev:queue)
docker compose exec api python -m ai_api.scripts.api_keys create --name "Ana web"   # issue a /v1 key (printed once)
docker compose exec api python -m ai_api.scripts.api_keys list              # list keys (never the keys themselves)
docker compose exec api python -m ai_api.scripts.api_keys revoke sk-AbCdEfG # revoke by prefix or id

# Linting & Formatting
pnpm lint                               # Check TypeScript (ESLint) + Python (Ruff)
pnpm lint:fix                           # Auto-fix lint issues
pnpm format                             # Format TypeScript (Prettier) + Python (Ruff)
pnpm format:check                       # Verify formatting without changes (CI)
pnpm check:rules                        # Verify AGENTS.md rule size budget (<= 24 KB)

# Testing (from root)
pnpm test                               # Run all tests (TS + Python)
pnpm test:ts                            # Run TypeScript tests only (both clients)
pnpm test:python                        # Run Python tests only (uv run pytest)

# Per-package
cd packages/whatsapp-client && pnpm test        # Baileys client tests
cd packages/whatsapp-cloud && pnpm test         # Cloud client tests
cd packages/telegram-client && pnpm test        # Telegram client tests
cd packages/ai-api && uv run pytest             # AI API tests
cd packages/ai-api && uv run pytest tests/unit  # AI API unit tests only
cd packages/<pkg> && pnpm build                 # tsc type-check/build (the Docker build fails on type errors)

# Single test
cd packages/whatsapp-client && pnpm exec vitest run tests/unit/whitelist.test.ts   # one file
cd packages/whatsapp-client && pnpm exec vitest run -t "name substring"            # by test name
cd packages/ai-api && uv run pytest tests/mocked/test_model_chain_fallback.py -k "cooldown"
```

API docs, only with `API_DOCS_ENABLED=true` in `.env` (off by default: they need no key): http://localhost:8000/docs (AI API), http://localhost:3001/docs (Baileys client), http://localhost:3002/docs (Cloud API client), http://localhost:3003/docs (Telegram client). DB GUI: http://localhost:8080 (Adminer).

## CI (GitHub Actions)

`.github/workflows/ci.yml` runs on every pull request and on pushes to `main`. It only lints, checks formatting and compiles; it never runs the pytest/vitest suites.

- **TypeScript**: `pnpm install --frozen-lockfile`, ESLint, Prettier `--check`, then `pnpm -r build` (tsc) in the three TS packages.
- **Python** (`packages/ai-api`): `uv sync --frozen --no-install-project` (no `docling` extra), then `ruff check` and `ruff format --check`.
- **Security**: `gitleaks git` over the commits of the change (downloads the arch-specific release binary, no licence needed), `pnpm audit --audit-level high --prod` and `pip-audit` over `uv export`. Both audits are `continue-on-error` because `main` already carries high advisories (`sharp` via Baileys, `@fastify/static` via `@fastify/swagger-ui`, plus the Python set); fix them in their own PR.

`.github/workflows/codeql.yml` runs CodeQL for `javascript-typescript` and `python`, and skips itself on private repositories (code scanning is not free there).

`.github/dependabot.yml` opens weekly version updates for npm (the pnpm workspace root), uv (`packages/ai-api`), GitHub Actions, and Docker (the four package `Dockerfile`s). Minor and patch bumps are grouped per ecosystem to keep the PR count low; majors stay as individual PRs. A 7-day `cooldown` holds off brand-new releases (version updates only; security updates are unaffected). Actions are pinned to full commit SHAs with a version comment so Dependabot can bump them in place.

Repo security settings that are expected to be on: Dependabot alerts and security updates, secret scanning with push protection, and private vulnerability reporting (see `SECURITY.md`).

**`CI_RUNS_ON`**: every job takes its runner from the repository variable `CI_RUNS_ON`, defaulting to `ubuntu-latest`. Set it to a JSON value such as `["self-hosted","linux","arm64"]` to run on your own runner instead. The value must be valid JSON; leave it unset on the public repo. Steps avoid `sudo` and `apt`, and gitleaks picks its binary by `runner.arch`.
