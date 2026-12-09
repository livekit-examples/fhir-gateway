"""Build the ASGI app against respx. No sockets."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import respx
from respx import MockRouter

from aiofhir.smart.client import SmartClient
from fhir_gateway.app import create_app
from fhir_gateway.config import Settings
from fhir_gateway.storage import Backend, backend_from_settings
from tests.support import (
    DISCOVERY_URL,
    FHIR_BASE,
    PATIENT,
    SMART,
    TOKEN_URL,
    bundle,
    settings,
    token_body,
)


@asynccontextmanager
async def open_app(
    *,
    config: Settings | None = None,
    backend: Backend | None = None,
    smart: SmartClient | None = None,
    token: Mapping[str, object] | None = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Any, MockRouter]]:
    built = config or settings()
    app = create_app(
        built,
        backend=backend if backend is not None else backend_from_settings(built),
        smart=smart
        or SmartClient(
            built.ehrs[0].fhir_base_url,
            built.ehrs[0].client_id,
            built.smart_redirect_uri,
            scope=built.ehrs[0].scope,
            client_secret=built.ehrs[0].client_secret,
            profile=None,
        ),
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get(DISCOVERY_URL).respond(200, json=SMART)
        if token is not None:
            mock.post(TOKEN_URL).respond(200, json=dict(token))
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield client, app, mock


def service_headers(config: Settings | None = None) -> dict[str, str]:
    return {"x-service-key": (config or settings()).service_api_key}


def state_from_redirect(response: httpx.Response) -> str:
    location = response.headers["location"]
    return parse_qs(urlparse(location).query)["state"][0]


async def sign_in(
    client: httpx.AsyncClient,
    config: Settings | None = None,
    *,
    user_id: str = "alice",
) -> httpx.Response:
    started = await client.get(
        "/auth/start",
        params={"user_id": user_id},
        headers=service_headers(config),
    )
    assert started.status_code == 302, started.text
    return await client.get(
        "/auth/callback",
        params={"code": "auth-code-1", "state": state_from_redirect(started)},
    )


async def signed_in_grant(
    client: httpx.AsyncClient,
    config: Settings | None = None,
    *,
    user_id: str = "alice",
) -> str:
    """Sign in through the browser flow, then mint a grant the way an app backend does."""
    signed_in = await sign_in(client, config, user_id=user_id)
    assert signed_in.status_code in (200, 303), signed_in.text
    minted = await client.post(
        "/grants", headers=service_headers(config), json={"user_id": user_id}
    )
    assert minted.status_code == 200, minted.text
    return str(minted.json()["grant"])


async def fetch_with_grant(
    path: str,
    respond: Callable[[httpx.Request], httpx.Response],
    *,
    method: str = "GET",
    **request: Any,
) -> httpx.Response:
    """Sign in, answer every FHIR GET with `respond`, and call `path` with the grant."""
    async with open_app(token=token_body()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=FHIR_BASE).mock(side_effect=respond)
        return await client.request(
            method, path, headers={"authorization": f"Bearer {grant}"}, **request
        )


class FhirStub:
    """Answer FHIR reads and searches from fixed resources, and record each path."""

    def __init__(
        self,
        resources: dict[str, dict[str, Any] | int],
        teams: list[dict[str, Any]] | None = None,
        roles: list[dict[str, Any]] | None = None,
    ) -> None:
        self.resources = resources
        self.teams = teams or []
        self.roles = roles or []
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/fhir/").removeprefix("/")
        self.paths.append(path)
        if path == "CareTeam":
            assert request.url.params["patient"] == PATIENT
            return httpx.Response(200, json=bundle(self.teams))
        if path == "PractitionerRole":
            return httpx.Response(200, json=bundle(self.roles))
        found = self.resources.get(path)
        if isinstance(found, int):
            return httpx.Response(found, json={"resourceType": "OperationOutcome"})
        if found is None:
            return httpx.Response(404, json={"resourceType": "OperationOutcome"})
        return httpx.Response(200, json=found)


def default_token() -> dict[str, object]:
    return token_body()


def fhir_base() -> str:
    return FHIR_BASE
