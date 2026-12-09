"""Saving refreshed tokens before using them, token revocation, and extra scopes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from aiofhir import TokenPersistError
from aiofhir.errors import DiscoveryError, TokenError
from aiofhir.smart import ClientAssertionKey, RefreshingToken, SmartClient, TokenSet

BASE = "https://fhir.example/r4"
TOKEN = "https://auth.example/token"
REVOKE = "https://auth.example/revoke"
WHEN = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _config(auth_methods: list[str], *, revocation: bool = True) -> dict[str, object]:
    config: dict[str, object] = {
        "authorization_endpoint": "https://auth.example/authorize",
        "token_endpoint": TOKEN,
        "code_challenge_methods_supported": ["S256"],
        "capabilities": ["permission-patient", "permission-v2", "launch-standalone"],
        "scopes_supported": ["patient/*.rs", "launch/patient", "offline_access"],
        "token_endpoint_auth_methods_supported": auth_methods,
    }
    if revocation:
        config["revocation_endpoint"] = REVOKE
    return config


def _tokens(access: str, refresh: str, expires_in: timedelta) -> TokenSet:
    return TokenSet(
        access_token=access,
        refresh_token=refresh,
        expires_at=WHEN + expires_in,
        scope="patient/*.rs offline_access",
        patient="pt-1",
        encounter=None,
        need_patient_banner=None,
        id_token=None,
        fhir_user=None,
    )


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


# Saving a refreshed set before using it


async def _refreshing(on_refresh: object) -> tuple[RefreshingToken, respx.Route]:
    smart = SmartClient(BASE, "my-app", "https://my.app/callback", clock=lambda: WHEN)
    holder = RefreshingToken(
        smart,
        _tokens("access-old", "refresh-old", timedelta(seconds=10)),  # due now
        on_refresh=on_refresh,  # type: ignore[arg-type]
        clock=lambda: WHEN,
    )
    route = respx.post(TOKEN).respond(
        200, json={"access_token": "access-new", "refresh_token": "refresh-new", "expires_in": 3600}
    )
    return holder, route


async def test_the_new_set_is_saved_before_the_holder_uses_it() -> None:
    seen_during_save: list[str] = []

    async def save(tokens: TokenSet) -> None:
        seen_during_save.append(holder.tokens.access_token)

    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        holder, _ = await _refreshing(save)
        assert await holder.get() == "access-new"
    assert seen_during_save == ["access-old"]  # not switched until saved
    assert holder.tokens.refresh_token == "refresh-new"


async def test_a_failed_save_raises_with_the_unsaved_set_and_keeps_the_old_one() -> None:
    async def save(tokens: TokenSet) -> None:
        raise OSError("disk full")

    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        holder, _ = await _refreshing(save)
        with pytest.raises(TokenPersistError) as caught:
            await holder.get()
    error = caught.value
    assert error.tokens.refresh_token == "refresh-new"  # the caller can save it again
    assert holder.tokens.refresh_token == "refresh-old"
    assert isinstance(error.__cause__, OSError)
    for text in (str(error), repr(error)):
        assert "access-new" not in text and "refresh-new" not in text


# Revocation (RFC 7009)


async def test_revoke_posts_the_token_with_the_token_endpoints_client_auth() -> None:
    smart = SmartClient(BASE, "my-app", "", client_secret="s3cret")
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(
            200, json=_config(["client_secret_basic"])
        )
        route = respx.post(REVOKE).respond(200)
        await smart.revoke("refresh-1", token_type_hint="refresh_token")
    request = route.calls.last.request
    assert _form(request) == {"token": "refresh-1", "token_type_hint": "refresh_token"}
    assert request.headers["Authorization"].startswith("Basic ")


async def test_a_public_client_revokes_with_its_client_id_only() -> None:
    smart = SmartClient(BASE, "my-app", "https://my.app/callback")
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        route = respx.post(REVOKE).respond(200)
        await smart.revoke("access-1")
    assert _form(route.calls.last.request) == {"client_id": "my-app", "token": "access-1"}
    assert "Authorization" not in route.calls.last.request.headers


async def test_revoke_signs_an_assertion_for_the_token_endpoint() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    smart = SmartClient(
        BASE, "my-job", "", private_key=ClientAssertionKey(pem, key_id="k1"), clock=lambda: WHEN
    )
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(
            200, json=_config(["private_key_jwt"])
        )
        route = respx.post(REVOKE).respond(200)
        await smart.revoke("access-1")
    assertion = _form(route.calls.last.request)["client_assertion"]
    claims = jwt.decode(assertion, options={"verify_signature": False})
    assert claims["aud"] == TOKEN and claims["iss"] == claims["sub"] == "my-job"


async def test_a_server_without_a_revocation_endpoint_raises_discovery_error() -> None:
    smart = SmartClient(BASE, "my-app", "")
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(
            200, json=_config(["none"], revocation=False)
        )
        with pytest.raises(DiscoveryError, match="revocation_endpoint"):
            await smart.revoke("access-1")


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": "unsupported_token_type"}),
        httpx.Response(503),
    ],
)
async def test_a_refused_revocation_raises_token_error_without_the_token(
    response: httpx.Response,
) -> None:
    smart = SmartClient(BASE, "my-app", "")
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        respx.post(REVOKE).mock(return_value=response)
        with pytest.raises(TokenError, match="Revocation failed") as caught:
            await smart.revoke("secret-refresh-token", token_type_hint="refresh_token")
    assert "secret-refresh-token" not in str(caught.value)


# Extra scopes


async def test_extra_scopes_are_added_to_the_derived_scope_once() -> None:
    smart = SmartClient(
        BASE,
        "my-app",
        "https://my.app/callback",
        extra_scopes=["patient/Observation.rs launch/patient", "user/Practitioner.rs"],
    )
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        request = await smart.authorization_request()
    scope = httpx.URL(request.url).params["scope"].split()
    assert scope[:2] == ["patient/*.rs", "launch/patient"]  # derived first
    assert scope[-2:] == ["patient/Observation.rs", "user/Practitioner.rs"]
    assert scope.count("launch/patient") == 1


async def test_extra_scopes_also_follow_an_explicit_scope() -> None:
    smart = SmartClient(
        BASE, "my-app", "https://my.app/callback", scope="patient/Patient.rs", extra_scopes=["x"]
    )
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        request = await smart.authorization_request()
    assert httpx.URL(request.url).params["scope"] == "patient/Patient.rs x"


# redirect_uri and the requested scope


async def test_sign_in_without_a_redirect_uri_fails_before_any_request() -> None:
    smart = SmartClient(BASE, "my-job")  # fine for backend services and refresh
    with respx.mock:  # no routes: any request would fail the test
        with pytest.raises(ValueError, match="redirect_uri"):
            await smart.authorization_request()
        with pytest.raises(ValueError, match="redirect_uri"):
            await smart.exchange_code("code", "verifier")


async def test_requested_scope_is_what_sign_in_asks_for() -> None:
    smart = SmartClient(BASE, "my-app", "https://my.app/callback", extra_scopes=["x"])
    with respx.mock:
        respx.get(f"{BASE}/.well-known/smart-configuration").respond(200, json=_config(["none"]))
        scope = await smart.requested_scope()
        request = await smart.authorization_request()
    assert (
        scope
        == httpx.URL(request.url).params["scope"]
        == "patient/*.rs launch/patient offline_access x"
    )
