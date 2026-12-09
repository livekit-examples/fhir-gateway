"""ClientCredentialsToken: a backend token, renewed when due or after a 401."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from aiofhir.smart import ClientCredentialsToken, TokenSet

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


class _Smart:
    def __init__(self) -> None:
        self.calls: list[str | None] = []

    async def client_credentials(self, scope: str | None = None) -> TokenSet:
        self.calls.append(scope)
        await asyncio.sleep(0)
        return TokenSet(
            access_token=f"token-{len(self.calls)}",
            refresh_token=None,
            expires_at=NOW + timedelta(minutes=5),
            scope=scope or "system/*.rs",
            patient=None,
            encounter=None,
            need_patient_banner=None,
            id_token=None,
            fhir_user=None,
        )


async def test_the_first_get_requests_a_token_and_later_gets_reuse_it() -> None:
    smart = _Smart()
    provider = ClientCredentialsToken(smart, "system/Patient.rs", clock=lambda: NOW)
    assert provider.tokens is None
    assert await provider.get() == "token-1"
    assert await provider.get() == "token-1"
    assert smart.calls == ["system/Patient.rs"]


async def test_a_token_due_within_a_minute_is_renewed() -> None:
    smart = _Smart()
    now = [NOW]
    provider = ClientCredentialsToken(smart, clock=lambda: now[0])
    await provider.get()
    now[0] = NOW + timedelta(minutes=4, seconds=1)
    assert await provider.get() == "token-2"


async def test_concurrent_gets_share_one_request() -> None:
    smart = _Smart()
    provider = ClientCredentialsToken(smart, clock=lambda: NOW)
    tokens = await asyncio.gather(*(provider.get() for _ in range(5)))
    assert set(tokens) == {"token-1"}
    assert len(smart.calls) == 1


async def test_refresh_after_a_401_renews_only_the_rejected_token() -> None:
    smart = _Smart()
    provider = ClientCredentialsToken(smart, clock=lambda: NOW)
    rejected = await provider.get()
    assert await provider.refresh(rejected) == "token-2"
    # A second request rejected with the old token reuses the new one.
    assert await provider.refresh(rejected) == "token-2"
    assert len(smart.calls) == 2
