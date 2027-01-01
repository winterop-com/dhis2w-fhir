"""The largest request body this server reads, refused with a 413 before the bytes are held in memory."""

from __future__ import annotations

from fastapi import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: The largest body a request may carry. A form with a photograph in it fits; a whole register does not.
REQUEST_BODY_BYTES = 20 * 1024 * 1024


class BodyLimitMiddleware:
    """Stop reading a request body once it passes the limit, whether or not the request declared its size."""

    def __init__(self, app: ASGIApp, limit: int = REQUEST_BODY_BYTES) -> None:
        """Wrap one application."""
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Count the body as the application reads it."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        read = 0

        async def counted() -> Message:
            """Hand over one message, or refuse the request the one that passes the limit belongs to."""
            nonlocal read
            message = await receive()
            read += len(message.get("body", b""))
            if read > self.limit:
                raise HTTPException(413, f"this server reads a request body of up to {self.limit // (1024 * 1024)} MB")
            return message

        await self.app(scope, counted, send)
