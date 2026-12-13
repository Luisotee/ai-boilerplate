"""Request-body size limit, enforced before FastAPI parses the body.

The JSON and multipart parsers buffer the whole body in memory, so a client that
simply streams a huge request can exhaust the shared API's memory before any
route-level size check runs. This middleware rejects such a request up front:
by ``Content-Length`` when the client sent one, and by counting the body as it
streams when it did not (chunked uploads).
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _BodyTooLarge(Exception):
    """The streamed body passed the limit (raised out of ``receive``)."""


class BodyLimitMiddleware:
    """Reject requests whose body exceeds a byte limit with a 413.

    ``overrides`` is a sequence of ``(path_prefix, bytes)``: a matching route is
    allowed the larger of the default and its own limit, so bulk knowledge-base
    uploads can be bigger than a chat request without opening every route.
    """

    def __init__(
        self,
        app: ASGIApp,
        default_bytes: int,
        overrides: tuple[tuple[str, int], ...] = (),
    ) -> None:
        self.app = app
        self.default_bytes = default_bytes
        self.overrides = overrides

    def _limit_for(self, path: str) -> int:
        limit = self.default_bytes
        for prefix, value in self.overrides:
            if path == prefix or path.startswith(prefix + "/"):
                limit = max(limit, value)
        return limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit_for(scope.get("path", ""))

        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                declared = None
            if declared is not None and declared > limit:
                await self._reject(scope, receive, send)
                return

        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge
            return message

        try:
            await self.app(scope, counting_receive, send)
        except _BodyTooLarge:
            await self._reject(scope, receive, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"detail": "Request body too large"}, status_code=413)
        await response(scope, receive, send)
