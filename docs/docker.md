# Docker images and process runtime

Detail behind the Docker and logging rules in the root `CLAUDE.md` / `AGENTS.md`. Read it before changing a `Dockerfile`, a `*.dockerignore` file or the volumes in `docker-compose.yml`.

## Non-root images

- The three TS clients are multi-stage builds: `tsc` → `dist/` in a builder stage, production-only deps in the runtime stage, `USER node` (uid 1000), started with `node --import ./dist/instrument.js dist/main.js` so Sentry's ESM hooks register before `main.js`'s imports are linked (`main.js` still imports `./instrument.js`; it resolves to the same module and is not evaluated twice). **Type errors fail the image build**, so never add `|| true` to the build step.
- The ai-api image runs as `appuser` (uid/gid 1000). Code and venv are root-owned/read-only, and the writable paths are `/app`, `/app/knowledge_base` and `/home/appuser/.cache` (`HF_HOME`, `EASYOCR_MODULE_PATH`, `TIKTOKEN_CACHE_DIR` for Docling/tiktoken models; the worker mounts the `model-cache` volume there).
- The ai-api Dockerfile always installs `ffmpeg` (used by pydub for TTS/STT). `poppler-utils` too (the chat-PDF stand-in runs `pdftotext`); `tesseract-ocr` and `libmagic1` only when `INSTALL_DOCLING=true` (build arg), so the default LlamaParse-only image stays lean. Docker Compose forwards `${INSTALL_DOCLING}` from the shell environment as a build arg.

## Logging and shutdown (TS)

pino-pretty is used only when `NODE_ENV !== 'production'` (the Dockerfiles set `production`, so containers emit plain JSON). All three clients handle SIGTERM/SIGINT with `app.close()` in try/catch, flush Sentry and exit 0 (the Baileys client gives `app.close()` a 4s head start so in-flight sends finish, then ends its socket, fails queued sends and waits up to 3s for a pending `creds.json` write, which is atomic, then gives `app.close()` at most 8s more; its service has `stop_grace_period: 20s`); startup failures and `unhandledRejection` still go through `shutdownWithError` (Sentry flush, exit 1).

## Observability

- **Sentry** is opt-in per service (`SENTRY_DSN_NODE` on the three Node clients, `SENTRY_DSN_PYTHON` on the AI API and its worker). The AI API scrubs every error event before sending (`monitoring._scrub_event`): request bodies are dropped and sensitive headers (authorization, cookies, API keys) masked. On spans, which no hook can scrub in sentry-sdk 3, `data_collection` masks the same headers, keeps cookies and query strings off, and it turns off stack-frame variables, user info, HTTP bodies and LLM inputs/outputs (sentry-sdk 3 defaults them on).
- **Metrics**: setting `METRICS_ENABLED=true` serves Prometheus metrics at `/metrics` on the three clients and the AI API. The endpoint requires `X-API-Key` or a Bearer token, and its labels are route templates (never raw paths). The `monitoring` compose profile runs Grafana Alloy, which scrapes all four and remote-writes to Grafana Cloud.

## Build-context ignore files

The TS clients build from the repo root, so a `packages/<pkg>/.dockerignore` would be ignored. Each uses an allowlist `packages/<pkg>/Dockerfile.dockerignore` (BuildKit uses it *instead of* the root `.dockerignore`), which is why their contexts are a few hundred KB. The ai-api context is `packages/ai-api`, so its own `.dockerignore` applies. Keep the `.logfire/` exclusions in all of them.

## Upgrading an existing deployment to the non-root images

Named volumes created by the old root images keep root ownership, so the new processes can't write them (Baileys can't save its session; uploads fail). Once, after building the new images:
```bash
docker compose build
docker compose stop whatsapp api worker
docker compose run --rm --no-deps --user root --entrypoint chown whatsapp -R node:node /app/packages/whatsapp-client/auth_info_baileys
docker compose run --rm --no-deps --user root --entrypoint chown api -R appuser:appuser /app/knowledge_base
docker compose up -d
```
New volumes need nothing: Docker copies the image directory's ownership on first mount

## Container hardening and Redis memory

- Every service in `docker-compose.yml` has `security_opt: [no-new-privileges:true]` and a process limit (`deploy.resources.limits.pids`; set generously, not measured: raise one if a container logs `fork: retry` or `Resource temporarily unavailable`). The three Node clients and Redis also run with `read_only: true` and `tmpfs: /tmp`: they write only to their volumes (Baileys session, Redis `/data`). `api`, `worker`, `postgres` and `whisper` do not, because they write to `/app`, model caches or run directories.
- Redis runs `--maxmemory 200mb --maxmemory-policy noeviction` inside its 256M container limit (the rest covers AOF rewrite and client buffers). `noeviction`, not an LRU policy: Streams (jobs, PDFs, scheduled sends), dedup markers, the broadcast lease, rate-limit counters and `/link` codes must never be evicted silently. A full Redis refuses writes loudly (enqueues fail) until TTLs and stream trims drain it; if a deployment's dataset really exceeds 200 MB, raise the container limit and `--maxmemory` together.
- The AI API image is `python:3.11-slim-trixie` (Debian 13): `ffmpeg` 7 and `poppler-utils` 25 parse users' audio and PDFs, so rebuild with `docker compose build --pull api` to take Debian security updates.
