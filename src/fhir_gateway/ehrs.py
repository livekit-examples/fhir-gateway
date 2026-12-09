"""The configured EHRs, each with its own SMART client and vendor profile."""

from __future__ import annotations

from dataclasses import dataclass

from aiofhir.profiles import ServerProfile
from aiofhir.smart.client import SmartClient
from fhir_gateway.config import PROFILES, Ehr, Settings
from fhir_gateway.scopes import DEFAULT_SCOPE, EHR_LAUNCH_SCOPE


@dataclass(frozen=True)
class Connection:
    ehr: Ehr
    smart: SmartClient
    profile: ServerProfile


class Ehrs:
    """Look up an EHR by id. None means the default EHR, as for tokens stored before
    a user's EHR was recorded."""

    def __init__(self, settings: Settings, *, smart: SmartClient | None = None) -> None:
        self.default = settings.default_ehr
        self._connections: dict[str, Connection] = {}
        for ehr in settings.ehrs:
            profile = build_profile(ehr.profile)
            # A test may hand in the default EHR's client.
            client = smart if smart is not None and ehr.id == self.default else None
            self._connections[ehr.id] = Connection(
                ehr=ehr,
                smart=client or _smart_client(ehr, settings.smart_redirect_uri, profile),
                profile=profile,
            )

    def find(self, ehr_id: str | None) -> Connection | None:
        return self._connections.get(ehr_id or self.default)

    def standalone(self, ehr_id: str | None) -> Connection | None:
        """An EHR a user can pick (enabled or not). EHR-launch entries are only reached by `iss`."""
        found = self.find(ehr_id)
        return found if found is not None and found.ehr.launch == "standalone" else None

    def by_issuer(self, iss: str) -> Connection | None:
        """The EHR-launch entry whose FHIR URL is `iss`. Anything else is rejected: `iss`
        comes from the launch URL, so anyone can choose it."""
        wanted = iss.strip().rstrip("/")
        for connection in self._connections.values():
            if connection.ehr.launch == "ehr" and connection.ehr.fhir_base_url == wanted:
                return connection
        return None

    def __len__(self) -> int:
        """How many enabled EHRs a user can pick from (EHR-launch entries are not pickable)."""
        return sum(1 for item in self.listing() if item["enabled"])

    def listing(self) -> list[dict[str, str | bool | list[str]]]:
        """Id, display name, enabled flag, and requested scopes of each pickable EHR.

        No URLs, client ids, or the reason an EHR is disabled. The scopes are no secret:
        every sign-in's authorize URL carries them.
        """
        return [
            {
                "id": c.ehr.id,
                "name": c.ehr.name,
                "enabled": c.ehr.enabled,
                # Every client here has an explicit scope: sign-in asks for exactly it.
                "scope": (c.smart.scope or "").split(),
            }
            for c in self._connections.values()
            if c.ehr.launch == "standalone"
        ]


def build_profile(name: str) -> ServerProfile:
    return PROFILES.get(name, ServerProfile)()


def _smart_client(ehr: Ehr, redirect_uri: str, profile: ServerProfile) -> SmartClient:
    if ehr.launch == "ehr":
        # The issuer is fixed to this entry's URL; /auth/start matches `iss` to it first.
        return SmartClient.for_ehr_launch(
            ehr.fhir_base_url,
            allowed_issuers=[ehr.fhir_base_url],
            client_id=ehr.client_id,
            redirect_uri=redirect_uri,
            scope=ehr.scope or EHR_LAUNCH_SCOPE,
            client_secret=ehr.client_secret,
            profile=profile,
        )
    return SmartClient(
        ehr.fhir_base_url,
        ehr.client_id,
        redirect_uri,
        # Ask only for what the chart reads use, not a wildcard the server advertises.
        scope=ehr.scope or DEFAULT_SCOPE,
        client_secret=ehr.client_secret,
        profile=profile,
    )
