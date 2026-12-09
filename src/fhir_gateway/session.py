"""Load, refresh, and save one user's tokens under that user's lock.

The lock covers the whole refresh. A compare-and-swap on the blob cannot: the
authorization server may already have rotated the refresh token before the
loser writes. If this process still loses (the lock expired, or another writer
slipped through), one reload on AuthExpired uses the winner's new token.

A provider lives for one request. It remembers the token set it last loaded, so
get() hands out that access token without the lock or the store until it is due.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from aiofhir.errors import AuthExpired, TokenPersistError
from aiofhir.smart.tokens import RefreshingToken, TokenSet
from fhir_gateway.ehrs import Connection, Ehrs
from fhir_gateway.errors import EhrUnavailable, PatientUnbound, StoreError
from fhir_gateway.storage import Locks, TokenStore

logger = logging.getLogger(__name__)


class LockedTokenProvider:
    """TokenProvider backed by the store. FhirClient calls get() and refresh()."""

    def __init__(
        self,
        ehrs: Ehrs,
        store: TokenStore,
        locks: Locks,
        user_id: str,
    ) -> None:
        self._ehrs = ehrs
        self._store = store
        self._locks = locks
        self._user_id = user_id
        self._key = store.storage_key(user_id)
        self._tokens: TokenSet | None = None

    async def get(self) -> str:
        tokens = self._tokens
        if tokens is not None and not _due(tokens):
            return tokens.access_token
        async with self._locks.lock(self._key):
            access, _patient, _ehr = await self._unlocked(force=False, stale=None)
            return access

    async def refresh(self, stale: str | None = None) -> str:
        async with self._locks.lock(self._key):
            access, _patient, _ehr = await self._unlocked(force=True, stale=stale)
            return access

    async def open_session(self) -> tuple[str, Connection]:
        """Refresh if the access token is due. Return the bound patient id and the EHR."""
        async with self._locks.lock(self._key):
            _access, patient, ehr = await self._unlocked(force=False, stale=None)
            return patient, ehr

    async def _unlocked(self, *, force: bool, stale: str | None) -> tuple[str, str, Connection]:
        # Forget the old set first, so a failure (such as AuthExpired) leaves nothing to reuse.
        self._tokens = None
        tokens, ehr = await self._require()
        try:
            return await self._use(tokens, ehr, force=force, stale=stale)
        except AuthExpired:
            again = await self._store.load(self._user_id)
            if (
                again is not None
                and again.refresh_token
                and again.refresh_token != tokens.refresh_token
            ):
                logger.info("refresh token changed under the lock; retrying once")
                try:
                    return await self._use(again, ehr, force=force, stale=stale)
                except AuthExpired:
                    await self._store.delete(self._user_id)
                    raise
            await self._store.delete(self._user_id)
            raise

    async def _use(
        self, tokens: TokenSet, ehr: Connection, *, force: bool, stale: str | None
    ) -> tuple[str, str, Connection]:
        async def save(refreshed: TokenSet) -> None:
            await self._store.save(self._user_id, refreshed, ehr.ehr.id)

        holder = RefreshingToken(ehr.smart, tokens, on_refresh=save)
        try:
            access = await holder.refresh(stale) if force else await holder.get()
        except TokenPersistError as exc:
            # The server issued exc.tokens and may have retired the stored refresh
            # token, so save the new set once more before giving up.
            refreshed = exc.tokens
            try:
                await save(refreshed)
            except StoreError:
                raise
            except Exception as save_exc:
                raise StoreError() from save_exc
            patient = _patient(refreshed)
            self._tokens = refreshed
            return refreshed.access_token, patient, ehr
        patient = _patient(holder.tokens)
        self._tokens = holder.tokens
        return access, patient, ehr

    async def _require(self) -> tuple[TokenSet, Connection]:
        found = await self._store.load_with_ehr(self._user_id)
        if found is None:
            raise AuthExpired()
        tokens, ehr_id = found
        ehr = self._ehrs.find(ehr_id)
        if ehr is not None and not ehr.ehr.enabled:
            # Turned off or missing its secret: keep the tokens for when it's back.
            raise EhrUnavailable()
        if ehr is None:
            # The user's EHR was removed from the config: they must pick another.
            logger.info("stored tokens belong to an EHR that is no longer configured")
            await self._store.delete(self._user_id)
            raise AuthExpired()
        _patient(tokens)
        return tokens, ehr


def _due(tokens: TokenSet) -> bool:
    """The rule aiofhir uses: refresh 60 seconds before expiry.

    Same as _RenewingToken._due in aiofhir/smart/tokens.py, which is private.
    """
    return tokens.expires_at <= datetime.now(UTC) + timedelta(seconds=60)


def _patient(tokens: TokenSet) -> str:
    patient = tokens.patient
    if patient is None or not patient.strip():
        raise PatientUnbound()
    return patient
