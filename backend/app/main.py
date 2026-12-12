"""FastAPI application entrypoint."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from prometheus_fastapi_instrumentator import Instrumentator

from app.api import admin as admin_api
from app.api import auth as auth_api
from app.api import conversations as conversations_api
from app.api import datasets as datasets_api
from app.api import health as health_api
from app.api import monitors as monitors_api
from app.api import reports as reports_api
from app.api import runs as runs_api
from app.api import semantic as semantic_api
from app.core.config import get_settings
from app.core.database import dispose_async_engine
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging, get_logger

configure_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.storage_path.mkdir(parents=True, exist_ok=True)
    (settings.storage_path / "datasets").mkdir(parents=True, exist_ok=True)
    (settings.storage_path / "reports").mkdir(parents=True, exist_ok=True)
    logger.info("api_starting", port=settings.api_port, llm_mode=settings.llm_mode)
    yield
    await dispose_async_engine()
    logger.info("api_stopped")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="ChatBI Olist Data Agent API",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def trace_id_middleware(request: Request, call_next) -> Response:
        trace_id = request.headers.get("X-Trace-ID") or uuid.uuid4().hex
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            trace_id=trace_id,
            method=request.method,
            path=request.url.path,
        )
        response: Response = await call_next(request)
        response.headers["X-Trace-ID"] = trace_id
        return response

    register_exception_handlers(app)

    app.include_router(health_api.router)
    app.include_router(auth_api.router)
    app.include_router(conversations_api.router)
    app.include_router(runs_api.router)
    app.include_router(datasets_api.router)
    app.include_router(reports_api.router)
    app.include_router(monitors_api.router)
    app.include_router(semantic_api.router)
    app.include_router(admin_api.router)

    Instrumentator().instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
    return app


app = create_app()
