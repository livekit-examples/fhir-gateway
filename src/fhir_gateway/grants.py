"""Short-lived HS256 grants. A grant names the app user, never a FHIR token."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from fhir_gateway.config import Settings
from fhir_gateway.errors import GrantError

logger = logging.getLogger(__name__)

_GRANT_PURPOSE = "gateway"
_SIGNIN_PURPOSE = "signin"


@dataclass(frozen=True)
class Grant:
    user_id: str
    expires_at: datetime


def issue_grant(
    settings: Settings,
    user_id: str,
    *,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    return _issue(settings, user_id, _GRANT_PURPOSE, settings.grant_ttl_seconds, now)


def verify_grant(token: str, settings: Settings) -> Grant:
    return _verify(token, settings, purpose=_GRANT_PURPOSE)


def grant_from_header(authorization: str | None, settings: Settings) -> Grant:
    """Verify the grant in an `Authorization: Bearer` header. Raises GrantError."""
    token = bearer(authorization)
    if token is None:
        logger.debug("grant rejected: no bearer token")
        raise GrantError()
    return verify_grant(token, settings)


def bearer(authorization: str | None) -> str | None:
    if authorization is None:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def check_user_id(value: str | None) -> str:
    """An app's id for its user, stripped: 1-200 characters, none of / ? # & or controls.

    Raises ValueError otherwise.
    """
    if value is None:
        raise ValueError("user_id is missing")
    user_id = value.strip()
    if not user_id or len(user_id) > 200:
        raise ValueError("user_id must be 1-200 characters")
    if any(ord(char) < 32 or char in "/?#&" for char in user_id):
        raise ValueError("user_id has / ? # & or a control character")
    return user_id


def issue_signin_ticket(settings: Settings, user_id: str, *, now: datetime | None = None) -> str:
    """A browser ticket that may open /auth/start. It cannot call a record route."""
    return _issue(settings, user_id, _SIGNIN_PURPOSE, settings.signin_ttl_seconds, now)[0]


def verify_signin_ticket(token: str, settings: Settings) -> str:
    return _verify(token, settings, purpose=_SIGNIN_PURPOSE).user_id


def _issue(
    settings: Settings, user_id: str, purpose: str, ttl_seconds: int, now: datetime | None
) -> tuple[str, datetime]:
    moment = now or datetime.now(UTC)
    expires = moment + timedelta(seconds=ttl_seconds)
    payload: dict[str, Any] = {
        "sub": user_id,
        "aud": settings.grant_audience,
        "iat": int(moment.timestamp()),
        "exp": int(expires.timestamp()),
        "purpose": purpose,
    }
    return jwt.encode(payload, settings.grant_secret, algorithm="HS256"), expires


def _verify(token: str, settings: Settings, *, purpose: str) -> Grant:
    if not token or token.count(".") != 2:
        logger.debug("grant rejected: not a JWT")
        raise GrantError()
    try:
        claims = jwt.decode(
            token,
            settings.grant_secret,
            algorithms=["HS256"],
            audience=settings.grant_audience,
            options={"require": ["exp", "sub", "aud", "iat"]},
        )
    except jwt.InvalidTokenError as exc:
        # The exception type names the reason (ExpiredSignatureError, InvalidAudienceError, ...).
        logger.debug("grant rejected: %s", type(exc).__name__)
        raise GrantError() from exc
    if not isinstance(claims, dict):
        raise GrantError()
    if claims.get("purpose") != purpose:
        logger.debug("grant rejected: purpose %r, expected %r", claims.get("purpose"), purpose)
        raise GrantError()
    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id:
        raise GrantError()
    exp = claims.get("exp")
    if not isinstance(exp, int):
        raise GrantError()
    return Grant(
        user_id=user_id,
        expires_at=datetime.fromtimestamp(exp, UTC),
    )
