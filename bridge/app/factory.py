"""Application factory.

``create_app`` takes an explicit :class:`Settings` (and optionally a driver) so
tests can build isolated instances that share nothing but a SQLite file. The
module-level ``app`` in :mod:`bridge.app.main` is the deployment entry point.

The interactive API docs are disabled on purpose: the only intentional HTTP
surface is the frozen ``/v1`` contract, and ``/docs``/``/openapi.json`` would be
an unauthenticated map of it.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from .api import router
from .auth import BodySizeLimitMiddleware, install_v1_guard
from .config import Settings
from .drivers import Driver, create_driver
from .errors import install_exception_handlers
from .registry import SqliteRegistry
from .service import BridgeService

DESCRIPTION = (
    "企微本人身份通道 · 客户端桥（sidecar）契约 v1。"
    "接口见 docs/wecom-p0-taskboard.md 第 1 节；实现说明见 bridge/README.md。"
)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        await app.state.service.startup()
        yield
    finally:
        await app.state.service.close()


def create_app(
    settings: Settings | None = None, *, driver: Driver | None = None
) -> FastAPI:
    """Build the ASGI app for ``settings`` (defaults to the environment)."""
    resolved = settings if settings is not None else Settings.from_env()
    concrete_driver = driver if driver is not None else create_driver(resolved)
    registry = SqliteRegistry(resolved.db_path)
    service = BridgeService(
        settings=resolved, driver=concrete_driver, registry=registry
    )

    app = FastAPI(
        title="wecom-bridge",
        version=resolved.version,
        description=DESCRIPTION,
        lifespan=_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = resolved
    app.state.driver = concrete_driver
    app.state.registry = registry
    app.state.service = service
    install_exception_handlers(app)
    # Ordering matters: ``add_middleware`` prepends, so the body-size guard is
    # added first and therefore ends up *inside* the auth guard. Auth still
    # answers 401 before any body byte is read; the body guard only counts bytes
    # when the router actually consumes them (chunked requests included, R6).
    app.add_middleware(BodySizeLimitMiddleware, settings=resolved)
    install_v1_guard(app, resolved)
    app.include_router(router)
    return app


__all__ = ["create_app"]
