from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx
import pytest

from aiofhir.errors import TokenError
from tests.http_app import open_app, service_headers
from tests.support import REFRESH, USER, token_set


async def test_invalid_grant_returns_reconnect_needed() -> None:
    async def token(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    async with open_app() as (client, app, mock):
        from tests.support import TOKEN_URL

        mock.post(TOKEN_URL).mock(side_effect=token)
        await app.state.ctx.backend.tokens.save(
            USER,
            token_set(expires_at=datetime.now(UTC)),
        )
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        response = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {minted.json()['grant']}"},
        )
        leftover = await app.state.ctx.backend.tokens.load(USER)
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "reconnect_needed"
    assert f"user_id={USER}" in body["authorize_url"]
    assert "ticket=" in body["authorize_url"]
    assert REFRESH not in response.text
    assert leftover is None


async def test_disconnect_revokes_then_deletes() -> None:
    revoked: list[str] = []

    async def revoke(token: str, token_type_hint: str | None = "refresh_token") -> None:
        del token_type_hint
        revoked.append(token)

    async with open_app() as (client, app, _mock):
        await app.state.ctx.backend.tokens.save(USER, token_set())
        app.state.ctx.ehrs.find(None).smart.revoke = revoke
        gone = await client.post(
            "/auth/disconnect",
            headers=service_headers(),
            json={"user_id": USER},
        )
        assert gone.status_code == 204
        assert revoked == [REFRESH]
        assert await app.state.ctx.backend.tokens.load(USER) is None
        again = await client.post(
            "/grants",
            headers=service_headers(),
            json={"user_id": USER},
        )
    assert again.status_code == 401
    assert again.json()["error"] == "reconnect_needed"


async def test_disconnect_deletes_when_the_server_has_no_revocation_endpoint(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The test SMART configuration lists no revocation_endpoint, so revoke() raises
    # DiscoveryError. That is normal (the SMART sandbox), not a failure.
    caplog.set_level(logging.INFO, logger="fhir_gateway.app")
    async with open_app() as (client, app, _mock):
        await app.state.ctx.backend.tokens.save(USER, token_set())
        gone = await client.post(
            "/auth/disconnect",
            headers=service_headers(),
            json={"user_id": USER},
        )
        assert gone.status_code == 204
        assert await app.state.ctx.backend.tokens.load(USER) is None
    records = [r for r in caplog.records if r.name == "fhir_gateway.app"]
    assert any(
        r.levelno == logging.INFO and "no revocation endpoint" in r.getMessage() for r in records
    )
    assert not any(r.levelno >= logging.WARNING for r in records)


async def test_disconnect_warns_when_revocation_is_refused_and_still_deletes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def refuse(token: str, token_type_hint: str | None = None) -> None:
        del token, token_type_hint
        raise TokenError("Revocation failed (400)")

    caplog.set_level(logging.INFO, logger="fhir_gateway.app")
    async with open_app() as (client, app, _mock):
        await app.state.ctx.backend.tokens.save(USER, token_set())
        app.state.ctx.ehrs.find(None).smart.revoke = refuse
        gone = await client.post(
            "/auth/disconnect",
            headers=service_headers(),
            json={"user_id": USER},
        )
        assert gone.status_code == 204
        assert await app.state.ctx.backend.tokens.load(USER) is None
    warnings = [
        r for r in caplog.records if r.name == "fhir_gateway.app" and r.levelno == logging.WARNING
    ]
    assert any("revocation failed" in r.getMessage() for r in warnings)


async def test_decrypt_failure_is_a_store_error_not_reconnect() -> None:
    async with open_app() as (client, app, _mock):
        store = app.state.ctx.backend.tokens
        await store.save(USER, token_set())
        await app.state.ctx.backend.db.blob_put(store.storage_key(USER), b"garbage")
        response = await client.post(
            "/grants",
            headers=service_headers(),
            json={"user_id": USER},
        )
    assert response.status_code == 503
    assert response.json()["error"] == "store_unavailable"
    assert "reconnect_needed" not in response.text
