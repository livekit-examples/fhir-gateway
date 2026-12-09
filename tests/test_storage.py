from __future__ import annotations

import asyncio
import logging
import pathlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from cryptography.fernet import Fernet, MultiFernet
from fakeredis import FakeAsyncRedis, FakeServer

from aiofhir.smart.client import SmartClient
from fhir_gateway.ehrs import Ehrs
from fhir_gateway.errors import StoreError
from fhir_gateway.session import LockedTokenProvider
from fhir_gateway.storage import (
    DB,
    Backend,
    EncryptedStateStore,
    LocalLocks,
    MemoryDB,
    RedisDB,
    RedisLocks,
    TokenStore,
)
from tests.support import (
    ACCESS,
    DISCOVERY_URL,
    FHIR_BASE,
    PATIENT,
    REFRESH,
    SMART,
    TOKEN_URL,
    USER,
    settings,
    token_set,
)


def _redis_db(server: FakeServer | None = None) -> RedisDB:
    return RedisDB("redis://test", client=FakeAsyncRedis(server=server or FakeServer()))


@pytest.fixture(params=["memory", "redis"])
async def db(request: pytest.FixtureRequest) -> AsyncIterator[DB]:
    store: DB = MemoryDB() if request.param == "memory" else _redis_db()
    await store.open()
    yield store
    await store.close()


def _store(db: DB, key: bytes | None = None) -> TokenStore:
    fernet_key = key or Fernet.generate_key()
    return TokenStore(db, MultiFernet([Fernet(fernet_key)]), b"h" * 32)


async def test_tokens_at_rest_are_not_plaintext(db: DB) -> None:
    store = _store(db)
    await store.save(USER, token_set())
    raw = await db.blob_get(store.storage_key(USER))
    assert raw is not None
    assert ACCESS.encode() not in raw
    assert REFRESH.encode() not in raw
    assert b"access_token" not in raw
    loaded = await store.load(USER)
    assert loaded is not None
    assert loaded.access_token == ACCESS
    assert loaded.patient == "pt-PHI-77"


async def test_storage_key_hides_the_user_id(db: DB) -> None:
    store = _store(db)
    key = store.storage_key(USER)
    assert key != USER
    assert USER not in key


async def test_decrypt_failure_is_not_a_missing_user(
    db: DB, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(db)
    await store.save(USER, token_set())
    await db.blob_put(store.storage_key(USER), b"not-a-token")
    caplog.set_level(logging.WARNING)
    with pytest.raises(StoreError):
        await store.load(USER)
    assert ACCESS not in caplog.text
    assert REFRESH not in caplog.text
    assert "decrypt" in caplog.text


async def test_fernet_rotation_reads_a_blob_written_by_the_previous_key(db: DB) -> None:
    old = Fernet.generate_key()
    new = Fernet.generate_key()
    await _store(db, old).save(USER, token_set())
    loaded = await TokenStore(db, MultiFernet([Fernet(new), Fernet(old)]), b"h" * 32).load(USER)
    assert loaded is not None
    assert loaded.refresh_token == REFRESH


async def test_delete_forgets_the_user(db: DB) -> None:
    store = _store(db)
    await store.save(USER, token_set())
    await store.delete(USER)
    assert await store.load(USER) is None


async def test_redis_keeps_ciphertext_and_user_id_out_of_redis() -> None:
    server = FakeServer()
    db = _redis_db(server)
    store = _store(db)
    await store.save(USER, token_set())
    raw = FakeAsyncRedis(server=server)
    keys = [key async for key in raw.scan_iter()]
    values = [v for key in keys for v in (await raw.hgetall(key)).values()]
    dumped = b" ".join(keys + values)
    assert ACCESS.encode() not in dumped
    assert REFRESH.encode() not in dumped
    assert USER.encode() not in dumped


async def test_sign_in_state_is_single_use(db: DB) -> None:
    states = EncryptedStateStore(db, MultiFernet([Fernet(Fernet.generate_key())]))
    await states.put_signin("state-1", USER, "verifier-1", 60)
    assert await states.pop_signin("state-1") == (USER, "verifier-1", None, None)
    assert await states.pop_signin("state-1") is None


async def test_expired_sign_in_state_is_gone(db: DB) -> None:
    await db.state_put("state-1", b"payload", ttl_seconds=1)
    await asyncio.sleep(1.1)
    assert await db.state_pop("state-1") is None


@pytest.mark.parametrize(
    "make_locks",
    [
        lambda: (LocalLocks(),) * 2,
        # Two processes: separate clients and locks on one Redis server.
        lambda: (lambda s: (RedisLocks(_redis_db(s)), RedisLocks(_redis_db(s))))(FakeServer()),
    ],
    ids=["local", "redis"],
)
async def test_lock_serializes_a_key(make_locks: Callable[[], tuple[object, object]]) -> None:
    first, second = make_locks()
    order: list[str] = []

    async def worker(name: str, locks: object) -> None:
        assert isinstance(locks, LocalLocks | RedisLocks)
        async with locks.lock("same"):
            order.append(f"{name}-start")
            await asyncio.sleep(0.01)
            order.append(f"{name}-end")

    await asyncio.gather(worker("a", first), worker("b", second))
    assert order in (
        ["a-start", "a-end", "b-start", "b-end"],
        ["b-start", "b-end", "a-start", "a-end"],
    )


def test_settings_need_the_ehrs_file_they_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("FERNET_KEYS", Fernet.generate_key().decode())
    monkeypatch.setenv("EHRS_FILE", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("EHRS_TOML", raising=False)
    with pytest.raises(ValueError, match="missing.toml cannot be read"):
        from fhir_gateway.config import Settings

        Settings.from_env()


def test_settings_builder_accepts_overrides() -> None:
    built = settings(log_level="DEBUG")
    assert built.log_level == "DEBUG"
    assert built.grant_ttl_seconds == 900


async def test_two_processes_on_one_redis_refresh_once() -> None:
    fernet = MultiFernet([Fernet(Fernet.generate_key())])
    server = FakeServer()

    def process() -> Backend:
        db = _redis_db(server)
        return Backend(
            db=db,
            tokens=TokenStore(db, fernet, b"h" * 32),
            states=EncryptedStateStore(db, fernet),
            locks=RedisLocks(db),
        )

    a, b = process(), process()
    calls = 0

    async def token(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        if "refresh_token=refresh-1" not in request.content.decode():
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

    smart = SmartClient(
        FHIR_BASE, "gateway-client", "http://localhost:8080/auth/callback", profile=None
    )
    ehrs = Ehrs(settings(), smart=smart)
    expiring = token_set(
        access_token="access-1",
        refresh_token="refresh-1",
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    await a.tokens.save(USER, expiring)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(DISCOVERY_URL).respond(200, json=SMART)
        mock.post(TOKEN_URL).mock(side_effect=token)
        got = await asyncio.gather(
            LockedTokenProvider(ehrs, a.tokens, a.locks, USER).get(),
            LockedTokenProvider(ehrs, b.tokens, b.locks, USER).get(),
        )
    assert list(got) == ["access-2", "access-2"]
    assert calls == 1


LOCAL = "http://127.0.0.1:8080"
PUBLIC = "https://gateway.example"


def test_vercel_requires_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    from fhir_gateway.config import _redis_url

    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(ValueError, match="REDIS_URL is required"):
        _redis_url(PUBLIC)
    monkeypatch.setenv("REDIS_URL", "redis://cache.example:6379")
    with pytest.raises(ValueError, match="rediss://"):
        _redis_url(PUBLIC)
    monkeypatch.setenv("REDIS_URL", "rediss://cache.example:6379")
    assert _redis_url(PUBLIC) == "rediss://cache.example:6379"


@pytest.mark.parametrize(
    "redirect",
    [LOCAL, "http://localhost:8080", "http://[::1]:8080"],
)
def test_a_local_gateway_may_keep_tokens_in_memory(
    redirect: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fhir_gateway.config import _redis_url

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert _redis_url(redirect) is None


def test_a_deployed_gateway_requires_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    from fhir_gateway.config import _redis_url

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(ValueError, match="REDIS_URL is required"):
        _redis_url(PUBLIC)
    # Unset, the gateway can't tell it is local, so it asks for Redis.
    with pytest.raises(ValueError, match="PUBLIC_BASE_URL"):
        _redis_url(None)
    # A private network may run Redis without TLS; only Vercel insists on rediss://.
    monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6379")
    assert _redis_url(PUBLIC) == "redis://cache.internal:6379"


def test_the_memory_store_is_announced_at_startup(caplog: pytest.LogCaptureFixture) -> None:
    from fhir_gateway.storage import backend_from_settings

    caplog.set_level(logging.INFO, logger="fhir_gateway.storage")
    backend_from_settings(settings())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("in memory" in message for message in warnings)


def test_redis_url_must_be_a_redis_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from fhir_gateway.config import _redis_url

    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    assert _redis_url(LOCAL) == "redis://localhost:6379/0"
    monkeypatch.setenv("REDIS_URL", "localhost:6379")
    with pytest.raises(ValueError, match="redis://"):
        _redis_url(LOCAL)
