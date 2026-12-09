from __future__ import annotations

import httpx
import pytest
import respx

from aiofhir.errors import DiscoveryError
from aiofhir.profiles import GenericProfile
from aiofhir.smart import SmartClient
from aiofhir.smart.discovery import discover
from tests.aiofhir.helpers import TenantProfile

BASE = "http://h.example/w/my-health/lk-demo/api/v1/fhir"
PRIMARY = f"{BASE}/.well-known/smart-configuration"
FALLBACK = "http://h.example/w/my-health/lk-demo/api/v1/.well-known/smart-configuration"

CONFIG = {
    "authorization_endpoint": "http://h.example/authorize",
    "token_endpoint": "http://h.example/token",
    "code_challenge_methods_supported": ["S256"],
    "capabilities": ["permission-patient", "permission-v2"],
    "scopes_supported": ["patient/*.rs"],
}


def test_a_profile_can_add_a_fallback_discovery_path() -> None:
    paths = TenantProfile().discovery_paths(BASE + "/")
    assert paths == [PRIMARY, FALLBACK]


def test_generic_discovery_path_is_standard() -> None:
    assert GenericProfile().discovery_paths("http://fhir.example/r4/") == [
        "http://fhir.example/r4/.well-known/smart-configuration"
    ]


async def test_discovery_uses_fallback_when_primary_is_missing() -> None:
    with respx.mock:
        respx.get(PRIMARY).respond(404)
        fallback = respx.get(FALLBACK).respond(200, json=CONFIG)
        found = await discover(BASE, TenantProfile(), httpx.AsyncClient())
    assert found.authorization_endpoint == "http://h.example/authorize"
    assert fallback.called


async def test_discovery_does_not_call_fallback_when_primary_succeeds() -> None:
    with respx.mock:
        respx.get(PRIMARY).respond(200, json=CONFIG)
        fallback = respx.get(FALLBACK).respond(200, json=CONFIG)
        await discover(BASE, TenantProfile(), httpx.AsyncClient())
    assert not fallback.called


async def test_discovery_is_cached_per_base() -> None:
    with respx.mock:
        route = respx.get(PRIMARY).respond(200, json=CONFIG)
        client = httpx.AsyncClient()
        await discover(BASE, TenantProfile(), client)
        await discover(BASE, TenantProfile(), client)
    assert route.call_count == 1


async def test_discovery_fails_when_every_path_fails() -> None:
    with respx.mock:
        respx.get(PRIMARY).respond(404)
        respx.get(FALLBACK).respond(404)
        with pytest.raises(DiscoveryError):
            await discover(BASE, TenantProfile(), httpx.AsyncClient())


async def test_sign_in_requires_s256() -> None:
    body = {**CONFIG, "code_challenge_methods_supported": ["plain"]}
    with respx.mock:
        respx.get(PRIMARY).respond(200, json=body)
        smart = SmartClient(BASE, "app", "http://localhost/cb", profile=TenantProfile())
        with pytest.raises(DiscoveryError, match="S256"):
            await smart.authorization_request()


async def test_backend_services_needs_no_pkce() -> None:
    """client_credentials uses no PKCE, so a server that lists no S256 still works."""
    body = {
        **CONFIG,
        "code_challenge_methods_supported": [],
        "scopes_supported": ["system/*.rs"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic"],
    }
    with respx.mock:
        respx.get(PRIMARY).respond(200, json=body)
        respx.post("http://h.example/token").respond(
            200, json={"access_token": "system-access", "expires_in": 300}
        )
        smart = SmartClient(BASE, "job", client_secret="s", profile=TenantProfile())
        tokens = await smart.client_credentials()
    assert tokens.scope == "system/*.rs"


async def test_a_backend_only_server_needs_no_authorization_endpoint() -> None:
    body = {
        "token_endpoint": "http://h.example/token",
        "capabilities": ["client-confidential-symmetric", "permission-v2"],
        "scopes_supported": ["system/*.rs"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic"],
    }
    with respx.mock:
        respx.get(PRIMARY).respond(200, json=body)
        respx.post("http://h.example/token").respond(
            200, json={"access_token": "system-access", "expires_in": 300}
        )
        smart = SmartClient(
            BASE, "job", "http://localhost/cb", client_secret="s", profile=TenantProfile()
        )
        tokens = await smart.client_credentials()
        assert tokens.scope == "system/*.rs"
        with pytest.raises(DiscoveryError, match="authorization_endpoint"):
            await smart.authorization_request()
