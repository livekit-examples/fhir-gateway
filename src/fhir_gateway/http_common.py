"""What app.py and both routers share: the app context, auth dependencies, error and audit
helpers. A module of its own so the routers need not import app.py, which imports them."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import Depends, Request, Security
from fastapi.responses import JSONResponse

from fhir_gateway import api_docs as docs
from fhir_gateway.audit import audit
from fhir_gateway.chart import ChartDeps
from fhir_gateway.config import Settings
from fhir_gateway.ehrs import Ehrs
from fhir_gateway.errors import GrantError
from fhir_gateway.grants import Grant, grant_from_header, issue_signin_ticket
from fhir_gateway.storage import Backend


@dataclass
class AppContext:
    settings: Settings
    backend: Backend
    ehrs: Ehrs
    chart: ChartDeps


def context(request: Request) -> AppContext:
    ctx = request.app.state.ctx
    if not isinstance(ctx, AppContext):
        raise RuntimeError("app context is missing")
    return ctx


def service_key_ok(request: Request, settings: Settings) -> bool:
    header = request.headers.get("x-service-key")
    if header is None:
        return False
    return hmac.compare_digest(header.encode(), settings.service_api_key.encode())


class ApiError(Exception):
    """Raised by a dependency to answer with `status` and `{"error": code}`, plus
    `"message"` when one is given."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


async def require_grant(request: Request, _scheme: object = Security(docs.GRANT)) -> Grant:
    """The agent's grant from `Authorization: Bearer`, else 401 `invalid_grant`."""
    try:
        return grant_from_header(request.headers.get("authorization"), context(request).settings)
    except GrantError:
        raise ApiError(401, "invalid_grant") from None


async def require_service(request: Request, _scheme: object = Security(docs.SERVICE_KEY)) -> None:
    """The app backend's `X-Service-Key`, else 401 `unauthorized`."""
    if not service_key_ok(request, context(request).settings):
        raise ApiError(401, "unauthorized")


GrantDep = Annotated[Grant, Depends(require_grant)]


async def json_object(request: Request) -> dict[str, Any]:
    """The body's JSON object, whatever the Content-Type, else 400 `invalid_body`."""
    try:
        body = await request.json()
    except ValueError:
        raise ApiError(400, "invalid_body") from None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_body")
    return body


# Status for a failure code, where it isn't 400.
FAILURE_STATUS = {
    "store_unavailable": 503,
    "ehr_unavailable": 503,
    "upstream_failed": 502,
    "not_permitted": 403,
}


def error_response(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def audit_event(
    ctx: AppContext,
    event: str,
    user_id: str,
    outcome: str,
    *,
    resource: str = "",
    count: int | None = None,
    provider: str | None = None,
) -> None:
    audit(
        event,
        secret=ctx.settings.store_hmac_secret,
        user_id=user_id,
        outcome=outcome,
        resource=resource,
        count=count,
        provider=provider,
    )


def reconnect_response(
    ctx: AppContext,
    user_id: str,
    event: str,
    *,
    resource: str = "",
) -> JSONResponse:
    """401 `reconnect_needed`, with an `authorize_url` that signs this user in again."""
    audit_event(ctx, event, user_id, "reconnect_needed", resource=resource)
    return JSONResponse(
        {"error": "reconnect_needed", "authorize_url": _signin_url(ctx.settings, user_id)},
        status_code=401,
    )


def _signin_url(settings: Settings, user_id: str) -> str:
    ticket = issue_signin_ticket(settings, user_id)
    path = "/auth/start?" + urlencode({"user_id": user_id, "ticket": ticket})
    if settings.public_base_url:
        return settings.public_base_url + path
    return path
