"""One ASGI lifespan owns the database, recovery worker and MCP session manager."""
from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import _get_bearer_token
from .finalization import worker
from .mcp_server import mcp
from .persistence import init_db
from .server import app


class _BearerAuthMiddleware:
    def __init__(self, asgi_app: ASGIApp) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            auth = Request(scope, receive).headers.get("Authorization", "")
            if not auth.startswith("Bearer ") or not secrets.compare_digest(auth[7:], _get_bearer_token()):
                await Response("Unauthorized", status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_db()
    async with mcp.session_manager.run():
        task = asyncio.create_task(worker(), name="call-finalizer")
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


app.mount("/mcp", _BearerAuthMiddleware(mcp.streamable_http_app()))
app.router.lifespan_context = lifespan
