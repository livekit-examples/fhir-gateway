"""Errors raised by the FHIR and SMART clients."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiofhir.log import redact_text

if TYPE_CHECKING:
    from aiofhir.smart.tokens import TokenSet


class AiofhirError(Exception):
    """Base error for aiofhir."""


class DiscoveryError(AiofhirError):
    """SMART discovery failed or the server cannot be used."""


class StateMismatch(AiofhirError):
    """The OAuth state parameter did not match the saved value."""


class TokenError(AiofhirError):
    """The token endpoint returned a response the client cannot use."""


class FhirError(AiofhirError):
    """A FHIR request failed.

    The message is redacted (tokens, person references and identifying search
    values), because servers often echo ids or names in their diagnostics and the
    message ends up in logs, tracebacks and user-facing output. The server's raw
    OperationOutcome, when there was one, is kept on `outcome`. It can hold PHI:
    do not log it.
    """

    def __init__(self, status: int, message: str, *, outcome: dict[str, Any] | None = None) -> None:
        self.status = status
        self.outcome = outcome
        super().__init__(f"FHIR request failed ({status}): {redact_text(message)}")


class AuthExpired(AiofhirError):
    """The authorization is no longer usable: the user must sign in again.

    The message contains no token or patient id. Write your own wording for users.
    """

    def __init__(self) -> None:
        super().__init__("The SMART authorization expired or was revoked; sign in again.")


class TokenPersistError(AiofhirError):
    """`on_refresh` failed to save a refreshed token set.

    The server has already issued the new set, and may have retired the old
    refresh token, so the new set is on `tokens`: save it again, then build a new
    `RefreshingToken` from it. The holder that raised keeps its old set. Neither
    the message nor `repr()` includes a token; the save's own error is the
    `__cause__`.
    """

    def __init__(self, tokens: TokenSet) -> None:
        self.tokens = tokens
        super().__init__("Saving the refreshed tokens failed; save `tokens` from this error.")
