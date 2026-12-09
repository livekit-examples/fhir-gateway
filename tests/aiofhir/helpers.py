"""Shared test doubles and fixtures data."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from aiofhir.profiles import ServerProfile

FIXTURES = Path(__file__).parent / "fixtures"
# A CapabilityStatement listing the usual patient-compartment types with a
# `patient` search parameter, plus Medication (no patient) and Practitioner (read only).
STATEMENT: dict[str, Any] = json.loads((FIXTURES / "capability-statement.json").read_text())


class TenantProfile(ServerProfile):
    """A test profile for a multi-tenant server with no `next` links.

    It pages with `_offset` (default page 50) and also looks for the SMART
    configuration at `/w/{tenant}/{project}/api/v1/.well-known/smart-configuration`.
    """

    def next_page(
        self, params: Mapping[str, Sequence[str]], received: int
    ) -> dict[str, list[str]] | None:
        size = int(params["_count"][0]) if params.get("_count") else 50
        if size <= 0 or received < size:
            return None
        offset = int(params["_offset"][0]) if params.get("_offset") else 0
        return {**{k: list(v) for k, v in params.items()}, "_offset": [str(offset + received)]}

    def discovery_paths(self, base: str) -> list[str]:
        primary = super().discovery_paths(base)[0]
        parsed = urlsplit(base.rstrip("/"))
        parts = [part for part in parsed.path.split("/") if part]
        if "w" not in parts or len(parts) < parts.index("w") + 3:
            return [primary]
        tenant, project = parts[parts.index("w") + 1 : parts.index("w") + 3]
        path = f"/w/{tenant}/{project}/api/v1/.well-known/smart-configuration"
        return [primary, urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))]


class StaticToken:
    """A token provider that always hands out the same access token."""

    def __init__(self, value: str = "token") -> None:
        self.value = value

    async def get(self) -> str:
        return self.value

    async def refresh(self, stale: str | None = None) -> str:
        return self.value


def bundle(*resources: dict[str, Any], next_url: str | None = None) -> dict[str, Any]:
    """A searchset Bundle of `resources`, with a `next` link when given."""
    body: dict[str, Any] = {
        "resourceType": "Bundle",
        "entry": [{"resource": resource} for resource in resources],
    }
    if next_url is not None:
        body["link"] = [{"relation": "next", "url": next_url}]
    return body
