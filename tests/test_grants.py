from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import jwt

from fhir_gateway.grants import issue_grant, issue_signin_ticket
from tests.http_app import default_token, open_app, service_headers, sign_in
from tests.support import AUDIENCE, USER, settings


async def _grant(client: httpx.AsyncClient) -> str:
    response = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
    assert response.status_code == 200, response.text
    return str(response.json()["grant"])


async def test_expired_and_wrong_audience_grants_are_rejected() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        await sign_in(client)
        expired, _ = issue_grant(settings(), USER, now=datetime.now(UTC) - timedelta(hours=1))
        wrong_audience, _ = issue_grant(settings(grant_audience="other-service"), USER)
        signin = issue_signin_ticket(settings(), USER)
        missing = await client.get("/v1/conditions")
        for token in (expired, wrong_audience, signin):
            rejected = await client.get(
                "/v1/conditions",
                headers={"authorization": f"Bearer {token}"},
            )
            assert rejected.status_code == 401
            assert rejected.json()["error"] == "invalid_grant"
            assert "reconnect_needed" not in rejected.text
            assert "authorize_url" not in rejected.json()
    assert missing.status_code == 401
    assert missing.json()["error"] == "invalid_grant"


async def test_minted_grant_carries_the_user_and_not_the_patient() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        await sign_in(client)
        raw = await _grant(client)
    claims = jwt.decode(raw, "g" * 32, algorithms=["HS256"], audience=AUDIENCE)
    assert claims["sub"] == USER
    assert "patient" not in claims
    assert "access_token" not in claims


async def test_mint_returns_the_granted_scopes() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        await sign_in(client)
        response = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
    assert response.status_code == 200
    assert response.json()["scope"] == ["launch/patient", "patient/*.rs", "offline_access"]


async def test_mint_without_a_service_key_is_rejected() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        response = await client.post("/grants", json={"user_id": USER})
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


async def test_mint_for_an_unknown_user_is_reconnect_needed() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        response = await client.post(
            "/grants",
            headers=service_headers(),
            json={"user_id": "bob"},
        )
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "reconnect_needed"
    assert "user_id=bob" in body["authorize_url"]
    assert "grant" not in body
