import asyncio
import time

from fastapi import APIRouter, Response
from sqlalchemy import text
from starlette.requests import Request

from ..database import engine
from ..deps import limiter
from ..logger import logger
from ..queue.connection import get_arq_redis

router = APIRouter()

#: How long a readiness result is reused. The endpoint is auth-exempt and every
#: call runs a Postgres query and a Redis PING, so an unauthenticated caller
#: could otherwise drain the shared pool; a few seconds of staleness is fine for
#: an orchestrator probe.
READY_CACHE_SECONDS = 5.0

_ready_lock = asyncio.Lock()
# (monotonic expiry, status code, payload)
_ready_cache: tuple[float, int, dict] | None = None


@router.get("/health", tags=["Health"])
@limiter.exempt
async def health_check(request: Request):
    """
    Liveness probe.

    Returns 200 as long as the HTTP server is reachable. Does not probe
    any downstream dependencies — use /health/ready for that.
    """
    return {"status": "healthy"}


def _probe_db_sync() -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


@router.get("/health/ready", tags=["Health"])
@limiter.exempt
async def readiness_check(request: Request, response: Response):
    """
    Readiness probe.

    Probes PostgreSQL and Redis (the result is reused for a few seconds, see
    ``READY_CACHE_SECONDS``). Returns 200 when both respond, 503 when any check
    fails. Intended for uptime monitors (e.g. Uptime Kuma) and orchestrators
    (e.g. Kubernetes readiness probes).
    """
    global _ready_cache
    now = time.monotonic()
    cached = _ready_cache
    if cached is None or now >= cached[0]:
        async with _ready_lock:
            now = time.monotonic()
            cached = _ready_cache
            if cached is None or now >= cached[0]:
                status, payload = await _probe_readiness()
                _ready_cache = (now + READY_CACHE_SECONDS, status, payload)
                cached = _ready_cache
    response.status_code = cached[1]
    return cached[2]


async def _probe_readiness() -> tuple[int, dict]:
    checks: dict[str, str] = {}
    healthy = True

    try:
        await asyncio.to_thread(_probe_db_sync)
        checks["database"] = "ok"
    except Exception as exc:
        logger.warning(f"Readiness check: database probe failed: {exc}")
        checks["database"] = f"fail: {type(exc).__name__}"
        healthy = False

    try:
        redis = await get_arq_redis()
        await redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        logger.warning(f"Readiness check: redis probe failed: {exc}")
        checks["redis"] = f"fail: {type(exc).__name__}"
        healthy = False

    return (200 if healthy else 503), {
        "status": "ready" if healthy else "not_ready",
        "checks": checks,
    }
