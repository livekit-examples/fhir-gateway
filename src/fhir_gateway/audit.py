"""Audit lines. They name the event and a one-way user reference, nothing clinical."""

from __future__ import annotations

import logging

from fhir_gateway.storage import storage_key

logger = logging.getLogger("fhir_gateway.audit")


def user_ref(user_id: str, secret: str) -> str:
    return storage_key(secret.encode(), user_id)[:12]


def audit(
    event: str,
    *,
    secret: str,
    user_id: str,
    outcome: str,
    resource: str = "",
    count: int | None = None,
    via: str = "rest",
    provider: str | None = None,
) -> None:
    """`provider` is the signed-in clinician's fhirUser, logged as a one-way reference."""
    if not logger.isEnabledFor(logging.INFO):
        return  # skip the HMACs
    logger.info(
        "audit event=%s via=%s user_ref=%s resource=%s outcome=%s count=%s%s",
        event,
        via,
        user_ref(user_id, secret),
        resource,
        outcome,
        "-" if count is None else count,
        f" provider_ref={user_ref(provider, secret)}" if provider else "",
    )
