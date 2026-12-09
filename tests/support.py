"""Shared fixtures for offline gateway tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.fernet import Fernet

from aiofhir.smart.tokens import TokenSet
from fhir_gateway.config import Ehr, Settings

FHIR_BASE = "https://ehr.example/fhir"
TOKEN_URL = "https://ehr.example/token"
DISCOVERY_URL = f"{FHIR_BASE}/.well-known/smart-configuration"
PATIENT = "pt-PHI-77"
ACCESS = "access-PHI-TOKEN"
REFRESH = "refresh-PHI-TOKEN"
USER = "alice"
AUDIENCE = "fhir-gateway"

SMART: dict[str, Any] = {
    "authorization_endpoint": "https://ehr.example/authorize",
    "token_endpoint": TOKEN_URL,
    "code_challenge_methods_supported": ["S256"],
    "capabilities": ["permission-patient", "launch-standalone", "permission-offline"],
    "scopes_supported": ["patient/*.rs", "launch/patient", "offline_access"],
}


def ehr(**overrides: object) -> Ehr:
    """The test EHR. Overrides replace its fields, for example a second EHR's id and URL."""
    base: dict[str, object] = {
        "id": "default",
        "name": "Test EHR",
        "fhir_base_url": FHIR_BASE,
        "client_id": "gateway-client",
        "scope": "launch/patient patient/*.rs offline_access",
    }
    base.update(overrides)
    return Ehr(**base)  # type: ignore[arg-type]


def settings(**overrides: object) -> Settings:
    """Settings for one test EHR. `smart_scope` sets that EHR's scope."""
    fernet = overrides.pop("fernet_key", None)
    key = fernet if isinstance(fernet, str) else Fernet.generate_key().decode()
    scope = overrides.pop("smart_scope", "launch/patient patient/*.rs offline_access")
    base: dict[str, object] = {
        "ehrs": (ehr(scope=scope),),
        "default_ehr": "default",
        "smart_redirect_uri": "http://localhost:8080/auth/callback",
        "fernet_keys": (key,),
        "grant_secret": "g" * 32,
        "grant_audience": AUDIENCE,
        "grant_ttl_seconds": 900,
        "signin_ttl_seconds": 600,
        "service_api_key": "s" * 24,
        "store_hmac_secret": "h" * 32,
        "redis_url": None,
        "state_ttl_seconds": 600,
        "public_base_url": "http://gateway.example",
        "log_level": "INFO",
        "max_pages": 3,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def token_set(**overrides: object) -> TokenSet:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "access_token": ACCESS,
        "refresh_token": REFRESH,
        "expires_at": now + timedelta(hours=1),
        "scope": "launch/patient patient/*.rs offline_access",
        "patient": PATIENT,
        "encounter": None,
        "need_patient_banner": None,
        "id_token": None,
        "fhir_user": None,
    }
    values.update(overrides)
    return TokenSet(**values)  # type: ignore[arg-type]


def token_body(
    *,
    access: str = ACCESS,
    refresh: str = REFRESH,
    patient: str | None = PATIENT,
    expires_in: int = 3600,
) -> dict[str, object]:
    body: dict[str, object] = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": expires_in,
        "token_type": "bearer",
        "scope": "launch/patient patient/*.rs offline_access",
    }
    if patient is not None:
        body["patient"] = patient
    return body


def condition_bundle() -> dict[str, Any]:
    return bundle(
        [
            {
                "resourceType": "Condition",
                "id": "cond-asthma",
                "clinicalStatus": {"coding": [{"code": "active"}]},
                "code": {"text": "Asthma"},
                "onsetDateTime": "2020-04-01",
                "subject": {"reference": f"Patient/{PATIENT}"},
            },
            {
                "resourceType": "Condition",
                "id": "cond-other",
                "clinicalStatus": {"coding": [{"code": "active"}]},
                "code": {"text": "ShouldNotAppear"},
                "subject": {"reference": "Patient/someone-else"},
            },
        ]
    )


def bundle(resources: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "resourceType": "Bundle",
        "type": "searchset",
        "entry": [{"resource": resource} for resource in resources],
    }


def days_ago(days: int) -> str:
    """A FHIR dateTime `days` before now."""
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def env(**overrides: str) -> dict[str, str]:
    """The variables Settings.from_env requires. Overrides add or replace variables."""
    values = {
        "FERNET_KEYS": Fernet.generate_key().decode(),
        "SMART_REDIRECT_URI": "http://127.0.0.1:8080/auth/callback",
        "PUBLIC_BASE_URL": "http://127.0.0.1:8080",
        "GRANT_SECRET": "g" * 32,
        "SERVICE_API_KEY": "s" * 24,
        "STORE_HMAC_SECRET": "h" * 32,
    }
    values.update(overrides)
    return values
