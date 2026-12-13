# Must run before agent/core.py is imported (via .routes below) so Pydantic AI
# instrumentation is in place before the module-level Agent is constructed.
from .instrument import setup_instrumentation  # isort: skip

setup_instrumentation("ai-api")

from .monitoring import init_sentry  # isort: skip

init_sentry("api")

# Load the bot plugin before anything imports the agent, so its routers,
# commands, settings and prompt sections are in place when the app is built.
# No-op when BOT is empty (the core runs standalone).
from .plugins import active, load_plugin  # isort: skip

load_plugin()

import asyncio
import hmac
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from .agent.core import warn_on_removed_tools
from .agent.prompt import load_resolved_prompt
from .auth_budget import failed_auth_blocked, record_failed_auth
from .body_limit import BodyLimitMiddleware
from .config import settings
from .database import SessionLocal, custom_legacy_prompt_rows, init_db
from .deps import limiter
from .logger import logger
from .metrics import MetricsMiddleware
from .process_heartbeat import run_heartbeat
from .queue.connection import close_arq_redis, get_arq_redis
from .routes import (
    access_router,
    admin_router,
    broadcasts_router,
    bug_reports_router,
    chat_router,
    contact_router,
    health_router,
    knowledge_base_router,
    message_events_router,
    metrics_router,
    openai_router,
    preferences_router,
    scheduled_sends_router,
    scheduled_tasks_router,
    speech_router,
)
from .routes.openai_compat import OpenAIError, openai_error_response
from .scripts.cleanup_expired_documents import cleanup_expired_documents
from .whitelist import parse_whitelist


async def _cleanup_loop():
    """Periodically delete expired conversation-scoped documents."""
    interval = settings.cleanup_interval_minutes * 60
    while True:
        try:
            await asyncio.to_thread(cleanup_expired_documents)
        except Exception:
            logger.error("Expired document cleanup failed", exc_info=True)
        await asyncio.sleep(interval)


def _warn_on_stale_prompt() -> None:
    """Warn about stale prompt overrides, one naming removed tools, and a legacy row."""
    try:
        with SessionLocal() as db:
            warn_on_removed_tools(load_resolved_prompt(db).text)  # also logs stale ones
            for row in custom_legacy_prompt_rows(db):
                logger.warning(
                    f"⚠️ The legacy bot_prompt table holds a custom prompt ({len(row.content)} "
                    f"chars, saved {row.updated_at:%Y-%m-%d}) that is no longer applied: the "
                    "base prompt is the code sections plus bot_prompt_overrides. Move what is "
                    "still wanted to a section in FleetView (PUT /admin/prompt/sections/operator)."
                )
    except Exception as e:  # a startup check, never a reason not to start
        logger.warning(f"Could not check the stored system prompt: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database and Redis on startup"""
    logger.info("Starting AI API service...")

    # Initialize PostgreSQL
    init_db()
    _warn_on_stale_prompt()

    # Initialize Redis connection pool
    try:
        await get_arq_redis()  # Initialize connection pool
        logger.info("✅ Redis connection pool initialized")
    except Exception as e:
        logger.error(f"❌ Failed to initialize Redis: {e}")
        raise

    # Start periodic expired-document cleanup
    cleanup_task = asyncio.create_task(_cleanup_loop())

    # Plugin startup hooks (registry may be empty).
    for hook in active().startup_hooks():
        await hook()
    # What this process loaded, for GET /admin/processes (never raises).
    heartbeat_task = asyncio.create_task(run_heartbeat(await get_arq_redis(), "api"))

    # Startup-only banner: shows the env value at boot. /admin can override it
    # at runtime — chat.py reads the effective value via runtime_config.
    wl_env = parse_whitelist(settings.whitelist_phones)
    if wl_env.size:
        logger.info(
            "User whitelist (startup env): %d entries (%d phone, %d id) — overridable via /admin",
            wl_env.size,
            len(wl_env.phones),
            len(wl_env.ids),
        )
    else:
        logger.info("User whitelist DISABLED (env) — overridable via /admin")

    logger.info("=" * 60)
    logger.info("AI API is ready!")
    logger.info("=" * 60)
    if settings.api_docs_enabled:
        logger.info("📚 API Documentation:")
        logger.info("   Swagger UI: http://localhost:8000/docs")
        logger.info("   ReDoc:      http://localhost:8000/redoc")
        logger.info("   OpenAPI:    http://localhost:8000/openapi.json")
    logger.info("=" * 60)
    logger.info("🏥 Health Check: http://localhost:8000/health")
    logger.info("=" * 60)

    yield

    # Cleanup on shutdown
    logger.info("Shutting down AI API service...")
    for task in (cleanup_task, heartbeat_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await close_arq_redis()
    logger.info("✅ Redis connection pool closed")

    # Plugin shutdown hooks, after core cleanup.
    for hook in active().shutdown_hooks():
        try:
            await hook()
        except Exception:
            logger.exception("plugin shutdown hook failed")


app = FastAPI(
    title="AI WhatsApp Agent API",
    version="1.0.0",
    description="""
    ## AI WhatsApp Agent API

    A FastAPI service that powers an AI chatbot with conversation memory.

    ### Features
    - 🤖 **AI-powered responses** using Google Gemini via Pydantic AI
    - 💬 **Conversation memory** stored in PostgreSQL
    - 📡 **Streaming support** via Server-Sent Events (SSE)
    - 🔄 **Cross-platform** - works with WhatsApp, Telegram, and more

    ### Endpoints
    - `/health` - Health check endpoint
    - `/chat` - Non-streaming chat endpoint
    - `/chat/stream` - Streaming chat endpoint (SSE)

    ### Auto-Generated Documentation
    - **Swagger UI**: Available at `/docs`
    - **ReDoc**: Available at `/redoc`
    - **OpenAPI Schema**: Available at `/openapi.json`
    """,
    lifespan=lifespan,
    swagger_ui_parameters={"persistAuthorization": True},
    # Unauthenticated, and they list every admin route: opt-in (API_DOCS_ENABLED).
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)


def custom_openapi():
    """Add API key security scheme to generated OpenAPI spec."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=[
            {"name": "Health", "description": "Health check endpoints"},
            {"name": "Contact", "description": "Public bot contact handles"},
            {
                "name": "Knowledge Base",
                "description": "PDF upload, processing, and semantic search",
            },
            {"name": "Chat", "description": "Synchronous and async chat with the AI agent"},
            {"name": "Speech-to-Text", "description": "Audio transcription via Whisper"},
            {"name": "Text-to-Speech", "description": "Speech synthesis via Gemini TTS"},
            {"name": "Preferences", "description": "Per-user conversation preferences"},
            {
                "name": "Admin",
                "description": "Management dashboard: prompt, settings, conversation viewer",
            },
        ],
    )
    schema.setdefault("components", {})["securitySchemes"] = {
        "ApiKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "API key for authentication",
        }
    }
    schema["security"] = [{"ApiKeyAuth": []}]
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]

# --- Security Middleware ---

_AUTH_EXEMPT_PREFIXES = ["/health"] + (
    ["/docs", "/redoc", "/openapi.json"] if settings.api_docs_enabled else []
)
for _plugin_router, _exempt in active().routers():
    _AUTH_EXEMPT_PREFIXES.extend(_exempt)


def _is_auth_exempt(path: str) -> bool:
    """Exact prefix match: "/health" and "/health/…", never "/healthcheck-anything"."""
    return any(path == p or path.startswith(p + "/") for p in _AUTH_EXEMPT_PREFIXES) or path in (
        "/contact",
        "/contact/",
    )


#: Routers that authenticate themselves: the OpenAI-compatible API takes
#: per-user keys (routes/openai_compat.py, a router-wide `require_app_key`
#: dependency), never AI_API_KEY. Starlette matches routes on the raw path, so
#: "/v1/../admin/…" is a 404, never an /admin route.
_SELF_AUTH_PREFIXES = ("/v1/",)


class APIKeyMiddleware(BaseHTTPMiddleware):
    """Validate X-API-Key header on all requests except health/docs."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith(_SELF_AUTH_PREFIXES):
            return await call_next(request)
        if _is_auth_exempt(path):
            return await call_next(request)

        api_key = request.headers.get("x-api-key")
        # Prometheus scrapers send a Bearer token; accept either on /metrics.
        if path == "/metrics" and settings.metrics_enabled:
            authorization = request.headers.get("authorization", "")
            if authorization.lower().startswith("bearer "):
                api_key = api_key or authorization[7:].strip()
        # Compare bytes: compare_digest raises TypeError on a non-ASCII str, which
        # would turn a junk header into a 500 instead of a 401.
        client_ip = request.client.host if request.client else "unknown"
        # A valid key is never throttled: the budget exists to bound *guessing*,
        # and a shared egress IP must not lock out the legitimate caller that
        # shares it (the dashboard or another service) for the rest of the minute.
        key_ok = bool(api_key) and hmac.compare_digest(
            api_key.encode("utf-8"), settings.ai_api_key.encode("utf-8")
        )
        if not key_ok:
            if failed_auth_blocked(client_ip):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many failed authentication attempts"},
                )
            record_failed_auth(client_ip)
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing API key"},
            )
        return await call_next(request)


app.add_middleware(APIKeyMiddleware)
if settings.metrics_enabled:
    app.add_middleware(MetricsMiddleware)

# CORS — added after APIKeyMiddleware so it runs first (Starlette LIFO order)
# This ensures preflight OPTIONS requests are handled before auth rejects them
_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate limiting (slowapi with Redis backend)
app.state.limiter = limiter
app.add_exception_handler(
    RateLimitExceeded,
    lambda req, exc: JSONResponse(
        status_code=429,
        content={"detail": f"Rate limit exceeded: {exc.detail}"},
    ),
)
app.add_middleware(SlowAPIMiddleware)
for _mw_cls, _mw_opts in active().middlewares():
    app.add_middleware(_mw_cls, **_mw_opts)
app.add_exception_handler(OpenAIError, lambda req, exc: openai_error_response(exc))

# Added last so it runs first (Starlette LIFO): the body must be rejected before
# auth, rate limiting or any parser reads it.
app.add_middleware(
    BodyLimitMiddleware,
    default_bytes=settings.request_body_limit_mb * 1024 * 1024,
    # Bulk knowledge-base uploads are legitimately much larger than a chat.
    overrides=(("/knowledge-base", settings.kb_max_batch_size_mb * 1024 * 1024),),
)

# --- Register Routers ---

app.include_router(health_router)
app.include_router(contact_router)
app.include_router(knowledge_base_router)
app.include_router(chat_router)
app.include_router(message_events_router)
app.include_router(access_router)
app.include_router(speech_router)
app.include_router(preferences_router)
app.include_router(admin_router)
app.include_router(broadcasts_router)
app.include_router(bug_reports_router)
app.include_router(scheduled_sends_router)
app.include_router(scheduled_tasks_router)
app.include_router(openai_router)
if settings.metrics_enabled:
    app.include_router(metrics_router)

# Plugin routers, after the core ones (the plugin may shadow nothing; a new
# prefix is safe). Their auth-exempt prefixes were added above.
for _plugin_router, _exempt in active().routers():
    app.include_router(_plugin_router)
