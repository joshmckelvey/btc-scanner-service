"""Cohost unchanged legacy and supplied V9 applications on the existing service.

V9 enrollment is a separate site setting. This mount is off by default and
requires explicit server credentials and an absolute persistent DATA_DIR.
Neither application source is rewritten by this wrapper.
"""
from contextlib import AsyncExitStack, asynccontextmanager
import os

from starlette.applications import Starlette
from starlette.routing import Mount
from scanner.api import app as legacy_app


def create_app():
    enabled = os.environ.get("BTC_V9_SERVICE_ENABLED", "").strip().lower() == "true"
    checker_app = None
    if enabled:
        required = ("ANTHROPIC_API_KEY", "WEBHOOK_SECRET", "CALLBACK_SECRET")
        if any(not os.environ.get(name, "").strip() for name in required):
            raise RuntimeError("V9 service credentials are not configured")
        if not os.path.isabs(os.environ.get("DATA_DIR", "")):
            raise RuntimeError("V9 requires an absolute persistent DATA_DIR")
        from checker_v9.main import app as checker_app

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(legacy_app.router.lifespan_context(legacy_app))
            if checker_app is not None:
                await stack.enter_async_context(checker_app.router.lifespan_context(checker_app))
            yield

    routes = []
    if checker_app is not None:
        routes.append(Mount("/v9", app=checker_app))
    routes.append(Mount("/", app=legacy_app))
    return Starlette(routes=routes, lifespan=lifespan)


app = create_app()
