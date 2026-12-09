"""Server profile hooks: per-server discovery and search quirks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


class ServerProfile:
    """Default SMART and FHIR behavior for an R4 server, and the generic profile.

    Subclass it to handle one server's quirks.
    """

    def discovery_paths(self, base: str) -> list[str]:
        root = base.rstrip("/")
        return [f"{root}/.well-known/smart-configuration"]

    def adapt_search(
        self,
        resource: str,
        params: Mapping[str, Sequence[str]],
    ) -> dict[str, list[str]]:
        del resource
        return {key: list(values) for key, values in params.items()}

    def next_page(
        self,
        params: Mapping[str, Sequence[str]],
        received: int,
    ) -> dict[str, list[str]] | None:
        """Search params for the page after one that had no `next` link, or None to stop."""
        del params, received
        return None
