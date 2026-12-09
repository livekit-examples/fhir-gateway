"""Encrypted token blobs and single-use sign-in state.

The row key is an HMAC of the app user id. The blob is MultiFernet ciphertext of
`TokenSet.to_dict()`. A decrypt failure raises StoreError; it must not look like
a user who signed out.

Two backends: MemoryDB with in-process locks when REDIS_URL is unset (one
process, local development), and RedisDB with Redis locks when it is set. Any
deployment with more than one process (Vercel, several replicas) needs Redis, so
that two processes never refresh the same rotating refresh token at once.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator, Awaitable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple, Protocol

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from redis.asyncio import Redis
from redis.exceptions import RedisError

from aiofhir.smart.tokens import TokenSet
from fhir_gateway.config import Settings
from fhir_gateway.errors import StoreError

logger = logging.getLogger(__name__)

KEY_PREFIX = "fhir-gateway:"
# Covers one token load plus a refresh call to the authorization server.
LOCK_TTL_SECONDS = 30
LOCK_WAIT_SECONDS = 30


class DB(Protocol):
    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> None: ...
    async def blob_get(self, key: str) -> bytes | None: ...
    async def blob_put(self, key: str, value: bytes) -> None: ...
    async def blob_delete(self, key: str) -> None: ...
    async def state_put(self, key: str, value: bytes, *, ttl_seconds: int) -> None: ...
    async def state_pop(self, key: str) -> bytes | None: ...


class Locks(Protocol):
    def lock(self, key: str) -> AbstractAsyncContextManager[None]: ...


class TokenStore:
    def __init__(self, db: DB, fernet: MultiFernet, hmac_secret: bytes) -> None:
        self._db = db
        self._fernet = fernet
        self._secret = hmac_secret

    def storage_key(self, user_id: str) -> str:
        return storage_key(self._secret, user_id)

    async def load(self, user_id: str) -> TokenSet | None:
        found = await self.load_with_ehr(user_id)
        return None if found is None else found[0]

    async def load_with_ehr(self, user_id: str) -> tuple[TokenSet, str | None] | None:
        """The user's tokens and the id of the EHR they belong to.

        The id is None for tokens saved before the EHR was recorded: the default EHR.
        """
        raw = await self._db.blob_get(self.storage_key(user_id))
        if raw is None:
            return None
        try:
            data, tokens = read_blob(self._fernet, bytes(raw))
        except InvalidToken as exc:
            logger.warning("stored token blob failed to decrypt")
            raise StoreError() from exc
        except ValueError as exc:
            logger.warning("stored token blob could not be read")
            raise StoreError() from exc
        ehr = data.get("ehr")
        return tokens, ehr if isinstance(ehr, str) and ehr else None

    async def save(self, user_id: str, tokens: TokenSet, ehr: str | None = None) -> None:
        """Save the tokens with their EHR's id. None is the default EHR."""
        payload: dict[str, object] = tokens.to_dict()
        if ehr is not None:
            payload["ehr"] = ehr
        blob = self._fernet.encrypt(json.dumps(payload).encode())
        await self._db.blob_put(self.storage_key(user_id), blob)

    async def delete(self, user_id: str) -> None:
        await self._db.blob_delete(self.storage_key(user_id))


class SignIn(NamedTuple):
    user_id: str
    verifier: str
    ehr: str | None
    return_url: str | None


class EncryptedStateStore:
    """PKCE verifier, app user id, chosen EHR, and return page for one in-flight sign-in."""

    def __init__(self, db: DB, fernet: MultiFernet) -> None:
        self._db = db
        self._fernet = fernet

    async def put_signin(
        self,
        state: str,
        user_id: str,
        verifier: str,
        ttl_seconds: int,
        ehr: str | None = None,
        return_url: str | None = None,
    ) -> None:
        data = {
            "state": state,
            "user_id": user_id,
            "verifier": verifier,
            "ehr": ehr,
            "return_url": return_url,
        }
        payload = json.dumps(data).encode()
        await self._db.state_put(state, self._fernet.encrypt(payload), ttl_seconds=ttl_seconds)

    async def pop_signin(self, state: str) -> SignIn | None:
        """The user id, PKCE verifier, EHR id, and return URL for a stored, unexpired state.

        Single use.
        """
        raw = await self._db.state_pop(state)
        if raw is None:
            return None
        try:
            data = json.loads(self._fernet.decrypt(bytes(raw)))
        except InvalidToken, json.JSONDecodeError, TypeError, ValueError:
            logger.warning("sign-in state failed to decrypt")
            return None
        if not isinstance(data, dict):
            return None
        user_id = data.get("user_id")
        verifier = data.get("verifier")
        saved = data.get("state")
        if not all(isinstance(value, str) and value for value in (user_id, verifier, saved)):
            return None
        if saved != state:
            return None
        ehr = data.get("ehr")
        return_url = data.get("return_url")
        return SignIn(
            str(user_id),
            str(verifier),
            ehr if isinstance(ehr, str) and ehr else None,
            return_url if isinstance(return_url, str) and return_url else None,
        )


class LocalLocks:
    """One asyncio lock per key. Enough for a single process."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    @asynccontextmanager
    async def lock(self, key: str) -> AsyncIterator[None]:
        async with self._guard:
            inner = self._locks.get(key)
            if inner is None:
                inner = asyncio.Lock()
                self._locks[key] = inner
        async with inner:
            yield


class RedisLocks:
    """One Redis lock per key, shared by every process on the same Redis.

    The lock expires after LOCK_TTL_SECONDS so a crashed holder can't block a user
    forever. redis-py releases it only if this holder still owns it.
    """

    def __init__(self, db: RedisDB) -> None:
        self._db = db

    @asynccontextmanager
    async def lock(self, key: str) -> AsyncIterator[None]:
        held = self._db.client.lock(
            f"{KEY_PREFIX}lock:{key}",
            timeout=LOCK_TTL_SECONDS,
            blocking_timeout=LOCK_WAIT_SECONDS,
        )
        try:
            acquired = await held.acquire()
        except RedisError as exc:
            raise StoreError() from exc
        if not acquired:
            logger.warning("timed out waiting for a token lock")
            raise StoreError()
        try:
            yield
        finally:
            try:
                await held.release()
            except RedisError:
                logger.warning("token lock release failed; it expires on its own")


class MemoryDB:
    """Process memory. Local development and tests: every restart signs users out."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}
        self._states: dict[str, tuple[bytes, datetime]] = {}

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def ping(self) -> None:
        pass

    async def blob_get(self, key: str) -> bytes | None:
        return self._blobs.get(key)

    async def blob_put(self, key: str, value: bytes) -> None:
        self._blobs[key] = value

    async def blob_delete(self, key: str) -> None:
        self._blobs.pop(key, None)

    async def state_put(self, key: str, value: bytes, *, ttl_seconds: int) -> None:
        now = datetime.now(UTC)
        self._states = {k: v for k, v in self._states.items() if v[1] > now}
        self._states[key] = (value, now + timedelta(seconds=ttl_seconds))

    async def state_pop(self, key: str) -> bytes | None:
        row = self._states.pop(key, None)
        if row is None or row[1] <= datetime.now(UTC):
            return None
        return row[0]


class RedisDB:
    """Redis, shared by every gateway process. Required when running more than one.

    A token blob is a hash {blob, updated_at}. Sign-in state is a string with a TTL,
    read and deleted in one GETDEL so it is single-use across processes.
    """

    def __init__(self, url: str, *, client: Redis | None = None) -> None:
        self._url = url
        self._client = client

    @property
    def client(self) -> Redis:
        if self._client is None:
            raise StoreError()
        return self._client

    async def open(self) -> None:
        if self._client is None:
            self._client = Redis.from_url(self._url)

    async def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def ping(self) -> None:
        await self._call(self.client.ping())

    async def blob_get(self, key: str) -> bytes | None:
        value = await self._call(self.client.hget(blob_key(key), "blob"))
        return None if value is None else _bytes(value)

    async def blob_put(self, key: str, value: bytes) -> None:
        await self._call(
            self.client.hset(blob_key(key), mapping={"blob": value, "updated_at": _now()})
        )

    async def blob_delete(self, key: str) -> None:
        await self._call(self.client.delete(blob_key(key)))

    async def state_put(self, key: str, value: bytes, *, ttl_seconds: int) -> None:
        await self._call(self.client.set(state_key(key), value, ex=ttl_seconds))

    async def state_pop(self, key: str) -> bytes | None:
        value = await self._call(self.client.getdel(state_key(key)))
        return None if value is None else _bytes(value)

    async def _call[T](self, pending: Awaitable[T]) -> T:
        try:
            return await pending
        except RedisError as exc:
            logger.warning("redis call failed: %s", type(exc).__name__)
            raise StoreError() from exc


@dataclass
class Backend:
    db: DB
    tokens: TokenStore
    states: EncryptedStateStore
    locks: Locks


def make_fernet(settings: Settings) -> MultiFernet:
    try:
        return MultiFernet([Fernet(key) for key in settings.fernet_keys])
    except (ValueError, TypeError) as exc:
        raise ValueError("FERNET_KEYS must be comma-separated Fernet keys") from exc


def backend_from_settings(settings: Settings) -> Backend:
    fernet = make_fernet(settings)
    secret = settings.store_hmac_secret.encode()
    db: DB
    locks: Locks
    if settings.redis_url:
        logger.info("token store: Redis")
        db = RedisDB(settings.redis_url)
        locks = RedisLocks(db)
    else:
        logger.warning(
            "token store: in memory, for local testing only. Sign-ins and tokens are "
            "lost on restart and not shared between processes; set REDIS_URL to deploy"
        )
        db = MemoryDB()
        locks = LocalLocks()
    return Backend(
        db=db,
        tokens=TokenStore(db, fernet, secret),
        states=EncryptedStateStore(db, fernet),
        locks=locks,
    )


def storage_key(secret: bytes, user_id: str) -> str:
    """The row key for a user: an HMAC of the app user id, so the store never holds it."""
    return hmac.new(secret, user_id.encode(), hashlib.sha256).hexdigest()


def read_blob(fernet: MultiFernet, raw: bytes) -> tuple[dict[str, Any], TokenSet]:
    """A stored blob's dict and its tokens.

    Raises InvalidToken if it doesn't decrypt, ValueError if it can't be read.
    """
    data = json.loads(fernet.decrypt(raw))
    if not isinstance(data, dict):
        raise ValueError("stored token blob is not an object")
    try:
        return data, TokenSet.from_dict(data)
    except (KeyError, TypeError) as exc:
        raise ValueError("stored token blob has no valid tokens") from exc


def blob_key(key: str) -> str:
    """The Redis key of a token row (`key` is a storage_key)."""
    return f"{KEY_PREFIX}blob:{key}"


def state_key(key: str) -> str:
    return f"{KEY_PREFIX}state:{key}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _bytes(value: object) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return value.tobytes()
    raise StoreError()
