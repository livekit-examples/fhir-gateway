"""LockedTokenProvider reuses the access token for the rest of a request."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aiofhir.errors import AuthExpired
from aiofhir.smart.tokens import TokenSet
from fhir_gateway.session import LockedTokenProvider
from fhir_gateway.storage import Locks, TokenStore
from tests.http_app import FhirStub, open_app, service_headers
from tests.support import PATIENT, TOKEN_URL, USER, token_body, token_set


class _CountingLocks:
    def __init__(self, inner: Locks) -> None:
        self._inner = inner
        self.taken = 0

    def lock(self, key: str) -> AbstractAsyncContextManager[None]:
        @asynccontextmanager
        async def held() -> AsyncIterator[None]:
            self.taken += 1
            async with self._inner.lock(key):
                yield

        return held()


class _CountingStore:
    def __init__(self, inner: TokenStore) -> None:
        self._inner = inner
        self.loads = 0

    def storage_key(self, user_id: str) -> str:
        return self._inner.storage_key(user_id)

    async def load(self, user_id: str) -> TokenSet | None:
        self.loads += 1
        return await self._inner.load(user_id)

    async def load_with_ehr(self, user_id: str) -> tuple[TokenSet, str | None] | None:
        self.loads += 1
        return await self._inner.load_with_ehr(user_id)

    async def save(self, user_id: str, tokens: TokenSet, ehr: str | None = None) -> None:
        await self._inner.save(user_id, tokens, ehr)

    async def delete(self, user_id: str) -> None:
        await self._inner.delete(user_id)


@asynccontextmanager
async def _provider(
    stored: TokenSet,
) -> AsyncIterator[tuple[LockedTokenProvider, _CountingLocks, _CountingStore, Any]]:
    async with open_app() as (_client, app, mock):
        ctx = app.state.ctx
        await ctx.backend.tokens.save(USER, stored)
        locks = _CountingLocks(ctx.backend.locks)
        store = _CountingStore(ctx.backend.tokens)
        provider = LockedTokenProvider(ctx.ehrs, store, locks, USER)  # type: ignore[arg-type]
        yield provider, locks, store, mock


def _soon() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=30)


async def test_get_after_open_session_skips_the_lock_and_the_store() -> None:
    async with _provider(token_set(access_token="access-1")) as (provider, locks, store, _mock):
        patient, _ehr = await provider.open_session()
        locks.taken = store.loads = 0
        tokens = [await provider.get() for _ in range(5)]
    assert patient == PATIENT
    assert tokens == ["access-1"] * 5
    assert locks.taken == 0
    assert store.loads == 0


async def test_get_refreshes_under_the_lock_when_the_remembered_token_is_due() -> None:
    # The token endpoint issues a token that is already within the 60 s margin, so the
    # set open_session() remembers is due by the time get() runs.
    stored = token_set(access_token="access-1", refresh_token="refresh-1", expires_at=_soon())
    async with _provider(stored) as (provider, locks, store, mock):
        route = mock.post(TOKEN_URL).respond(
            200, json=token_body(access="access-2", refresh="refresh-2", expires_in=30)
        )
        await provider.open_session()
        assert route.call_count == 1
        locks.taken = store.loads = 0
        token = await provider.get()
    assert token == "access-2"
    assert locks.taken == 1
    assert store.loads == 1
    assert route.call_count == 2


async def test_refresh_takes_the_lock_and_replaces_the_remembered_token() -> None:
    stored = token_set(access_token="access-1", refresh_token="refresh-1")
    async with _provider(stored) as (provider, locks, store, mock):
        route = mock.post(TOKEN_URL).respond(
            200, json=token_body(access="access-2", refresh="refresh-2")
        )
        await provider.open_session()
        locks.taken = store.loads = 0
        refreshed = await provider.refresh("access-1")
        assert (locks.taken, store.loads) == (1, 1)
        after = [await provider.get() for _ in range(3)]
        assert (locks.taken, store.loads) == (1, 1)
        await provider.refresh("access-2")
    assert refreshed == "access-2"
    assert after == ["access-2"] * 3
    assert locks.taken == 2
    assert route.call_count == 2


async def test_get_after_auth_expired_does_not_reuse_the_old_token() -> None:
    stored = token_set(access_token="access-1", refresh_token="refresh-1")
    async with _provider(stored) as (provider, _locks, store, mock):
        mock.post(TOKEN_URL).respond(400, json={"error": "invalid_grant"})
        await provider.open_session()
        with pytest.raises(AuthExpired):
            await provider.refresh("access-1")
        assert await store.load(USER) is None
        with pytest.raises(AuthExpired):
            await provider.get()


async def test_a_care_team_read_takes_the_lock_once() -> None:
    roles = [
        {
            "resourceType": "PractitionerRole",
            "practitioner": {"reference": f"Practitioner/dr-{n}"},
        }
        for n in range(3)
    ]
    teams = [
        {
            "resourceType": "CareTeam",
            "status": "active",
            "subject": {"reference": f"Patient/{PATIENT}"},
            "participant": [
                {"member": {"reference": f"Practitioner/dr-{n}"}, "role": [{"text": "Nurse"}]}
                for n in range(3)
            ],
        }
    ]
    fhir = FhirStub(
        {
            f"Practitioner/dr-{n}": {
                "resourceType": "Practitioner",
                "id": f"dr-{n}",
                "name": [{"text": f"Dr. {n}"}],
            }
            for n in range(3)
        },
        teams=teams,
        roles=roles,
    )
    async with open_app() as (client, app, mock):
        backend = app.state.ctx.backend
        await backend.tokens.save(USER, token_set())
        locks = _CountingLocks(backend.locks)
        backend.locks = locks
        mock.get(url__startswith="https://ehr.example/fhir/").mock(side_effect=fhir)
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        response = await client.get(
            "/v1/care-team", headers={"authorization": f"Bearer {minted.json()['grant']}"}
        )
    assert response.status_code == 200, response.text
    assert len(fhir.paths) >= 3, fhir.paths
    assert locks.taken == 1
