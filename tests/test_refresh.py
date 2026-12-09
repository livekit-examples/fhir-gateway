from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx

from aiofhir.smart.tokens import TokenSet
from fhir_gateway.storage import TokenStore
from tests.http_app import fhir_base, open_app, service_headers
from tests.support import PATIENT, USER, condition_bundle, token_set


class _FlakyStore:
    def __init__(self, inner: TokenStore, failures: int) -> None:
        self._inner = inner
        self.failures = failures

    def storage_key(self, user_id: str) -> str:
        return self._inner.storage_key(user_id)

    async def load(self, user_id: str) -> TokenSet | None:
        return await self._inner.load(user_id)

    async def load_with_ehr(self, user_id: str) -> tuple[TokenSet, str | None] | None:
        return await self._inner.load_with_ehr(user_id)

    async def save(self, user_id: str, tokens: TokenSet, ehr: str | None = None) -> None:
        if self.failures:
            self.failures -= 1
            raise OSError("disk full")
        await self._inner.save(user_id, tokens, ehr)

    async def delete(self, user_id: str) -> None:
        await self._inner.delete(user_id)


async def test_refresh_under_the_lock_calls_the_token_endpoint_once() -> None:
    calls = {"refresh": 0}
    auths: list[str] = []

    async def token(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "grant_type=refresh_token" not in body:
            return httpx.Response(400, json={"error": "invalid_grant"})
        calls["refresh"] += 1
        await asyncio.sleep(0.05)
        if calls["refresh"] > 1 or "refresh_token=refresh-1" not in body:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(
            200,
            json={
                "access_token": "access-2",
                "refresh_token": "refresh-2",
                "expires_in": 3600,
                "token_type": "bearer",
                "patient": PATIENT,
            },
        )

    def fhir(request: httpx.Request) -> httpx.Response:
        auths.append(request.headers["authorization"])
        return httpx.Response(200, json=condition_bundle())

    async with open_app() as (client, app, mock):
        from tests.support import TOKEN_URL

        mock.post(TOKEN_URL).mock(side_effect=token)
        mock.get(url__startswith=f"{fhir_base()}/Condition").mock(side_effect=fhir)
        expiring = token_set(
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
        )
        await app.state.ctx.backend.tokens.save(USER, expiring)
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        grant = minted.json()["grant"]
        headers = {"authorization": f"Bearer {grant}"}
        first, second = await asyncio.gather(
            client.get("/v1/conditions", headers=headers),
            client.get("/v1/conditions", headers=headers),
        )
        stored = await app.state.ctx.backend.tokens.load(USER)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert calls["refresh"] == 1
    assert auths == ["Bearer access-2", "Bearer access-2"]
    assert stored is not None
    assert stored.refresh_token == "refresh-2"
    assert "access-2" not in first.text
    assert "refresh-2" not in first.text


async def test_a_failed_save_is_retried_once() -> None:
    async with open_app() as (client, app, mock):
        from tests.support import TOKEN_URL

        mock.post(TOKEN_URL).respond(
            200,
            json={
                "access_token": "access-2",
                "refresh_token": "refresh-2",
                "expires_in": 3600,
                "patient": PATIENT,
            },
        )
        mock.get(url__startswith=f"{fhir_base()}/Condition").respond(200, json=condition_bundle())
        await app.state.ctx.backend.tokens.save(
            USER,
            token_set(
                access_token="access-1",
                refresh_token="refresh-1",
                expires_at=datetime.now(UTC) + timedelta(seconds=30),
            ),
        )
        app.state.ctx.backend.tokens = _FlakyStore(app.state.ctx.backend.tokens, failures=1)
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        response = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {minted.json()['grant']}"},
        )
        stored = await app.state.ctx.backend.tokens.load(USER)
    assert response.status_code == 200, response.text
    assert stored is not None
    assert stored.refresh_token == "refresh-2"


async def test_a_save_that_keeps_failing_is_a_store_failure() -> None:
    async with open_app() as (client, app, mock):
        from tests.support import TOKEN_URL

        mock.post(TOKEN_URL).respond(
            200,
            json={
                "access_token": "access-2",
                "refresh_token": "refresh-2",
                "expires_in": 3600,
                "patient": PATIENT,
            },
        )
        await app.state.ctx.backend.tokens.save(
            USER,
            token_set(
                access_token="access-1",
                refresh_token="refresh-1",
                expires_at=datetime.now(UTC) + timedelta(seconds=30),
            ),
        )
        app.state.ctx.backend.tokens = _FlakyStore(app.state.ctx.backend.tokens, failures=2)
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        response = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {minted.json()['grant']}"},
        )
    assert response.status_code == 503
    assert response.json()["error"] == "store_unavailable"
    assert "reconnect_needed" not in response.text
