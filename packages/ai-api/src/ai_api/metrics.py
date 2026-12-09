"""Prometheus metrics for the AI API, served only when ``METRICS_ENABLED``.

Labels stay low-cardinality: the HTTP metrics use the matched route template
(``/chat/job/{job_id}``), never the raw path with a user's identifiers.
"""

from __future__ import annotations

import time

from prometheus_client import Counter, Histogram
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "HTTP requests handled, by method, route and status code.",
    ("method", "path", "status"),
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency, by method and route.",
    ("method", "path"),
)
MESSAGES_PROCESSED_TOTAL = Counter(
    "messages_processed_total",
    "Chat messages processed by the stream worker, by conversation type.",
    ("conversation_type",),
)


def _route_label(request: Request) -> str:
    """Low-cardinality label for a request: route template, else endpoint name.

    Never the raw path: it carries user identifiers (JIDs, job ids). Starlette
    does not always expose the matched route, so fall back to the endpoint
    function name, then to the first path segment.
    """
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if template:
        return template
    endpoint = request.scope.get("endpoint")
    name = getattr(endpoint, "__name__", None)
    if name:
        return name
    parts = request.url.path.split("/")
    return f"/{parts[1]}" if len(parts) > 1 and parts[1] else "/"


class MetricsMiddleware(BaseHTTPMiddleware):
    """Count and time every HTTP request, labelled with its route template."""

    async def dispatch(self, request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - started
        path = _route_label(request)
        HTTP_REQUESTS_TOTAL.labels(request.method, path, response.status_code).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(request.method, path).observe(elapsed)
        return response
