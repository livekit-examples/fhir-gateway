"""HTTP API. Record routes take a grant; SMART tokens stay in the store.

`create_app` wires the parts together: sign-in and grant routes (routes_auth), chart
routes under /v1 (routes_chart), and the MCP server at /mcp (mcp_http).
"""

from __future__ import annotations

import logging
import time
from collections.abc import MutableMapping
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from aiofhir.smart.client import SmartClient
from fhir_gateway import api_docs as docs
from fhir_gateway.chart import ChartDeps
from fhir_gateway.config import Settings
from fhir_gateway.ehrs import Ehrs
from fhir_gateway.http_common import ApiError, AppContext, context, error_response
from fhir_gateway.logging_setup import configure_logging
from fhir_gateway.mcp_http import build_mcp, streamable_app
from fhir_gateway.routes_auth import router as auth_router
from fhir_gateway.routes_chart import chart_router
from fhir_gateway.scopes import DEFAULT_SCOPE
from fhir_gateway.storage import Backend, backend_from_settings

logger = logging.getLogger(__name__)
request_log = logging.getLogger("fhir_gateway.requests")


def create_app(
    settings: Settings,
    *,
    backend: Backend | None = None,
    smart: SmartClient | None = None,
) -> FastAPI:
    configure_logging(settings.log_level)
    store = backend if backend is not None else backend_from_settings(settings)
    ehrs = Ehrs(settings, smart=smart)
    ctx = AppContext(
        settings=settings,
        backend=store,
        ehrs=ehrs,
        chart=ChartDeps(ehrs=ehrs, backend=store, max_pages=settings.max_pages),
    )

    mcp_asgi = streamable_app(build_mcp(ctx.chart, settings))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        db = app.state.ctx.backend.db
        await db.open()
        for ehr in settings.ehrs:
            logger.info(
                "ehr %s%s: fhir=%s profile=%s client_id=%s scope=%r",
                ehr.id,
                " (default)" if ehr.id == settings.default_ehr else "",
                ehr.fhir_base_url,
                ehr.profile,
                ehr.client_id,
                ehr.scope or DEFAULT_SCOPE,
            )
            if not ehr.enabled:
                logger.warning("ehr %s is disabled: %s", ehr.id, ehr.disabled_reason)
        logger.info(
            "ready: ehrs=%d store=%s return_url=%s log_level=%s",
            len(settings.ehrs),
            "redis" if settings.redis_url else "memory",
            "set" if settings.app_return_url else "unset",
            settings.log_level,
        )
        async with mcp_asgi.lifespan(mcp_asgi):
            try:
                yield
            finally:
                await db.close()

    app = FastAPI(
        title="FHIR gateway",
        version="0.1.0",
        description=docs.DESCRIPTION,
        openapi_tags=docs.TAGS,
        lifespan=lifespan,
        # /mcp is a mount. A slash redirect would turn a tool POST into a GET.
        redirect_slashes=False,
    )
    app.state.ctx = ctx

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
        content = {"error": exc.code}
        if exc.message:
            content["message"] = exc.message
        return JSONResponse(content, status_code=exc.status)

    app.add_middleware(_RequestLog)
    app.router.routes.insert(0, _McpRoute(mcp_asgi))
    app.add_api_route(
        "/health",
        health,
        methods=["GET"],
        tags=["Health"],
        summary="Health check",
        description="Returns ok when the token store answers. Used as the container healthcheck.",
        responses={
            200: {"model": docs.HealthResponse, "description": "Ready."},
            503: {
                "model": docs.ErrorResponse,
                "description": "`unavailable`: the token store failed.",
            },
        },
    )
    app.include_router(auth_router)
    app.include_router(chart_router(fhirpath_enabled=settings.fhirpath_enabled))
    return app


async def health(request: Request) -> JSONResponse:
    try:
        await context(request).backend.db.ping()
    except Exception:
        logger.warning("readiness check failed")
        return error_response(503, "unavailable")
    return JSONResponse({"status": "ok"})


class _RequestLog:
    """One line per request: method, path, status, time. Never the query string, which can
    carry an authorization code or a sign-in ticket. Failures (4xx, 5xx) log at INFO, so a
    rejected agent call shows up by default; successes log at DEBUG."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not request_log.isEnabledFor(logging.INFO):
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 500

        async def capture(message: MutableMapping[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            level = logging.INFO if status >= 400 else logging.DEBUG
            request_log.log(
                level, "%s %s %s %.0fms", scope["method"], scope["path"], status, elapsed
            )


class _McpRoute(BaseRoute):
    """Serve streamable HTTP at /mcp and /mcp/ without a redirect."""

    def __init__(self, app: object) -> None:
        self.app = app

    def matches(self, scope: MutableMapping[str, Any]) -> tuple[Match, dict[str, Any]]:
        path = scope.get("path")
        if scope.get("type") == "http" and path in {"/mcp", "/mcp/"}:
            return Match.FULL, {"endpoint": self.app, "path_params": {}}
        return Match.NONE, {}

    async def handle(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        child = dict(scope)
        child["path"] = "/"
        child["raw_path"] = b"/"
        root = scope.get("root_path")
        child["root_path"] = f"{root}/mcp" if isinstance(root, str) else "/mcp"
        await self.app(child, receive, send)  # type: ignore[operator]
