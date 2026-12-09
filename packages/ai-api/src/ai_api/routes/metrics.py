"""Prometheus scrape endpoint (``GET /metrics``), only mounted when enabled."""

from fastapi import APIRouter, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ..deps import limiter

router = APIRouter()


@router.get("/metrics", include_in_schema=False)
@limiter.exempt
async def metrics(request: Request) -> Response:  # noqa: ARG001 (slowapi passes it)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
