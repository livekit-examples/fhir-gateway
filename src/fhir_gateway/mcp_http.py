"""Streamable HTTP MCP server (FastMCP) mounted at /mcp.

Each request carries the agent's grant as a bearer token. GrantVerifier checks
it on every call, and the tools run as that grant's user. The patient id comes
from the stored token, not from the tool arguments.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.http import StarletteWithLifespan
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from fhir_gateway.audit import audit
from fhir_gateway.chart import (
    READS,
    ChartDeps,
    ChartPage,
    active_conditions,
    active_medications,
    allergies,
    care_plans,
    care_team,
    diagnostic_reports,
    encounters,
    failure_code,
    fhirpath,
    immunizations,
    past_appointments,
    patient,
    practitioner,
    procedures,
    recent_labs,
    report_document,
    upcoming_appointments,
)
from fhir_gateway.config import Settings
from fhir_gateway.errors import ArgError, GrantError
from fhir_gateway.fhirpath import FhirPathError
from fhir_gateway.grants import verify_grant

mcp_log = logging.getLogger("fhir_gateway.mcp")


class McpRequestLog(Middleware):
    """At INFO, one line per MCP request: method, tool name, outcome, and time.

    A failed tool logs the error code its ToolError starts with, such as
    reconnect_needed. Arguments and results are never logged.
    """

    async def on_request(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        started = time.perf_counter()
        name = getattr(context.message, "name", None) if context.method == "tools/call" else None
        label = f"{context.method} {name}" if name else str(context.method)
        outcome = "error"
        try:
            result = await call_next(context)
            outcome = "ok"
            return result
        except ToolError as exc:
            message = str(exc)
            outcome = message.split(":", 1)[0] if ":" in message else "invalid_arguments"
            raise
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            mcp_log.info("MCP %s -> %s %.0fms", label, outcome, elapsed)


class GrantVerifier(TokenVerifier):
    """Accept a gateway grant as the MCP bearer token. The grant's user is the client id."""

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self._settings = settings

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            grant = verify_grant(token, self._settings)
        except GrantError:
            return None
        return AccessToken(
            token=token,
            client_id=grant.user_id,
            scopes=[],
            expires_at=int(grant.expires_at.timestamp()),
        )


def build_mcp(deps: ChartDeps, settings: Settings) -> FastMCP:
    server = FastMCP(
        "fhir-gateway",
        instructions=(
            "Read the signed-in patient's chart. A failed call whose text "
            "starts with reconnect_needed means the user must sign in to the "
            "health record again."
        ),
        auth=GrantVerifier(settings),
    )
    server.add_middleware(McpRequestLog())

    def tool(name: str) -> Callable[[Callable[..., Any]], Any]:
        """Register a tool with its description from READS."""
        return server.tool(name=name, description=READS[name].description)

    @tool("get_patient")
    async def get_patient() -> dict[str, object]:
        return await _run(settings, "get_patient", lambda user: patient(deps, user))

    @tool("get_care_team")
    async def get_care_team() -> dict[str, object]:
        return await _run(settings, "get_care_team", lambda user: care_team(deps, user))

    @tool("get_practitioner")
    async def get_practitioner(practitioner_id: str) -> dict[str, object]:
        return await _run(
            settings,
            "get_practitioner",
            lambda user: practitioner(deps, user, practitioner_id),
        )

    @tool("get_active_medications")
    async def get_active_medications() -> dict[str, object]:
        return await _run(
            settings, "get_active_medications", lambda user: active_medications(deps, user)
        )

    @tool("get_upcoming_appointments")
    async def get_upcoming_appointments(
        days: int | None = None, limit: int | None = None
    ) -> dict[str, object]:
        return await _run(
            settings,
            "get_upcoming_appointments",
            lambda user: upcoming_appointments(deps, user, days=days, limit=limit),
        )

    @tool("get_past_appointments")
    async def get_past_appointments(
        days: int | None = None, limit: int | None = None
    ) -> dict[str, object]:
        return await _run(
            settings,
            "get_past_appointments",
            lambda user: past_appointments(deps, user, days=days, limit=limit),
        )

    @tool("get_encounters")
    async def get_encounters(
        days: int | None = None, limit: int | None = None
    ) -> dict[str, object]:
        return await _run(
            settings,
            "get_encounters",
            lambda user: encounters(deps, user, days=days, limit=limit),
        )

    @tool("get_allergies")
    async def get_allergies() -> dict[str, object]:
        return await _run(settings, "get_allergies", lambda user: allergies(deps, user))

    @tool("get_active_conditions")
    async def get_active_conditions() -> dict[str, object]:
        return await _run(
            settings, "get_active_conditions", lambda user: active_conditions(deps, user)
        )

    @tool("get_labs")
    async def get_labs(limit: int | None = None, days: int | None = None) -> dict[str, object]:
        return await _run(
            settings,
            "get_labs",
            lambda user: recent_labs(deps, user, limit=limit, days=days),
        )

    @tool("get_care_plans")
    async def get_care_plans() -> dict[str, object]:
        return await _run(settings, "get_care_plans", lambda user: care_plans(deps, user))

    @tool("get_diagnostic_reports")
    async def get_diagnostic_reports(
        limit: int | None = None, days: int | None = None
    ) -> dict[str, object]:
        return await _run(
            settings,
            "get_diagnostic_reports",
            lambda user: diagnostic_reports(deps, user, limit=limit, days=days),
        )

    @tool("get_report_document")
    async def get_report_document(report_id: str, index: int | None = None) -> dict[str, object]:
        return await _run(
            settings,
            "get_report_document",
            lambda user: report_document(deps, user, report_id, index),
        )

    if settings.fhirpath_enabled:

        @tool("evaluate_fhirpath")
        async def evaluate_fhirpath(
            resource_type: str,
            expression: str,
            search_params: dict[str, str] | None = None,
            max_results: int | None = None,
        ) -> dict[str, object]:
            return await _run(
                settings,
                "evaluate_fhirpath",
                lambda user: fhirpath(
                    deps,
                    user,
                    resource_type,
                    expression,
                    search_params=search_params,
                    max_results=max_results,
                    timeout=settings.fhirpath_timeout_seconds,
                ),
            )

    @tool("get_immunizations")
    async def get_immunizations(limit: int | None = None) -> dict[str, object]:
        return await _run(
            settings, "get_immunizations", lambda user: immunizations(deps, user, limit=limit)
        )

    @tool("get_procedures")
    async def get_procedures(
        limit: int | None = None, days: int | None = None
    ) -> dict[str, object]:
        return await _run(
            settings,
            "get_procedures",
            lambda user: procedures(deps, user, limit=limit, days=days),
        )

    return server


def streamable_app(server: FastMCP) -> StarletteWithLifespan:
    """Stateless JSON streamable HTTP. Mounted at /mcp, so this route is /."""
    return server.http_app(path="/", json_response=True, stateless_http=True)


async def _run(
    settings: Settings, tool: str, read: Callable[[str], Awaitable[ChartPage]]
) -> dict[str, object]:
    """Run one chart read as the grant's user, and audit it like a REST read."""
    token = get_access_token()
    if token is None:
        raise ToolError("invalid_grant")
    user_id = token.client_id
    resource = READS[tool].resource

    def record(outcome: str, count: int | None = None) -> None:
        audit(
            "read",
            secret=settings.store_hmac_secret,
            user_id=user_id,
            outcome=outcome,
            resource=resource,
            count=count,
            via="mcp",
        )

    try:
        page = await read(user_id)
    except ArgError as exc:
        text = f"{exc.code}: {exc}" if exc.explain else str(exc)
        raise ToolError(text, log_level=logging.DEBUG) from exc
    except FhirPathError as exc:
        record(exc.code)
        raise ToolError(f"{exc.code}: {exc}", log_level=logging.DEBUG) from None
    except Exception as exc:
        code = failure_code(exc)
        if code is None:
            raise
        record(code)
        if code == "reconnect_needed":
            # Normal: the user signs in again. FastMCP logs a ToolError at its log_level.
            raise ToolError(
                "reconnect_needed: the health record must be signed in again",
                log_level=logging.DEBUG,
            ) from None
        if code == "not_permitted":
            raise ToolError(
                "not_permitted: the EHR refused this read; the app may not be allowed it",
                log_level=logging.WARNING,
            ) from None
        if code == "ehr_unavailable":
            raise ToolError(
                "ehr_unavailable: this health record is unavailable right now; try again later",
                log_level=logging.WARNING,
            ) from None
        raise ToolError(f"{code}: the chart could not be read", log_level=logging.WARNING) from None
    record("ok", len(page.items))
    return page.model_dump()
