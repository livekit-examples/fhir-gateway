"""Gateway errors. Messages stay fixed so a token or patient id cannot leak into them."""

from __future__ import annotations


class GatewayError(Exception):
    """Base error for this service."""


class GrantError(GatewayError):
    """The caller did not present a usable grant."""

    def __init__(self) -> None:
        super().__init__("invalid grant")


class ArgError(GatewayError):
    """A chart read refused its arguments, before fetching anything, so it isn't audited.

    `code` is the REST error code, sent with status 400, and the message says what to
    fix: it is the MCP tool error. With `explain`, as for FHIRPath, REST also returns the
    message and MCP starts it with the code.
    """

    def __init__(self, code: str, message: str, *, explain: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.explain = explain


class StoreError(GatewayError):
    """The token store could not be read or written. This is not a sign-out."""

    def __init__(self) -> None:
        super().__init__("token store failed")


class EhrUnavailable(GatewayError):
    """The user's EHR is disabled (turned off, or its secret is missing). Not a sign-out:
    the stored tokens are kept and work again once the EHR is enabled."""

    def __init__(self) -> None:
        super().__init__("ehr unavailable")


class PatientUnbound(GatewayError):
    """The stored token has no patient, so a record query must not run."""

    def __init__(self) -> None:
        super().__init__("patient unbound")
