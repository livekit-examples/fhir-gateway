from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlparse

import jwt
import pytest

from tests.http_app import default_token, open_app, service_headers, sign_in, state_from_redirect
from tests.support import (
    ACCESS,
    AUDIENCE,
    FHIR_BASE,
    PATIENT,
    REFRESH,
    TOKEN_URL,
    USER,
    env,
    settings,
)

RETURN = "https://app.example/connected?from=gateway"


def _query(location: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(location).query)


async def test_callback_stores_tokens_and_shows_no_grant_or_patient() -> None:
    async with open_app(token=default_token()) as (client, app, _mock):
        response = await sign_in(client)
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        stored = await app.state.ctx.backend.tokens.load(USER)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "connected"}
    for secret in (PATIENT, ACCESS, REFRESH):
        assert secret not in response.text
    assert stored is not None
    assert stored.access_token == ACCESS
    assert stored.refresh_token == REFRESH
    claims = jwt.decode(minted.json()["grant"], "g" * 32, algorithms=["HS256"], audience=AUDIENCE)
    assert claims["sub"] == USER
    assert claims["purpose"] == "gateway"
    assert "patient" not in claims


async def test_callback_redirects_to_the_app_with_only_a_status() -> None:
    config = settings(app_return_urls=(RETURN,))
    async with open_app(config=config, token=default_token()) as (client, _app, _mock):
        response = await sign_in(client, config)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith("https://app.example/connected?")
    assert _query(location) == {"from": ["gateway"], "status": ["connected"]}
    for secret in (PATIENT, ACCESS, REFRESH, "grant"):
        assert secret not in location
        assert secret not in response.text


async def test_callback_without_a_patient_saves_tokens_and_reports_it() -> None:
    from aiofhir.smart.client import SmartClient

    # The server granted no patient context, so aiofhir accepts the token (it checks
    # for a patient only when launch/patient was granted) and the gateway reports it.
    body = default_token()
    body.pop("patient")
    body["scope"] = "patient/*.rs offline_access"
    for return_url in (None, RETURN):
        config = settings(smart_scope="patient/*.rs offline_access", app_return_urls=(return_url,))
        smart = SmartClient(
            FHIR_BASE,
            config.ehrs[0].client_id,
            config.smart_redirect_uri,
            scope=config.ehrs[0].scope,
        )
        async with open_app(config=config, smart=smart, token=body) as (client, app, _mock):
            response = await sign_in(client, config)
            stored = await app.state.ctx.backend.tokens.load(USER)
        if return_url is None:
            assert response.status_code == 400
            assert response.json() == {"error": "patient_unbound"}
        else:
            assert response.status_code == 303
            assert _query(response.headers["location"])["error"] == ["patient_unbound"]
            assert _query(response.headers["location"])["status"] == ["error"]
        assert stored is not None
        assert stored.patient is None


async def test_denied_sign_in_redirects_to_the_app_with_the_error() -> None:
    config = settings(app_return_urls=(RETURN,))
    async with open_app(config=config) as (client, _app, _mock):
        response = await client.get("/auth/callback", params={"error": "access_denied"})
    assert response.status_code == 303
    query = _query(response.headers["location"])
    assert query["status"] == ["error"]
    assert query["error"] == ["authorization_denied"]


async def test_denied_sign_in_logs_the_ehrs_reason(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    async with open_app() as (client, _app, _mock):
        started = await client.get(
            "/auth/start", params={"user_id": USER}, headers=service_headers()
        )
        response = await client.get(
            "/auth/callback",
            params={
                "state": state_from_redirect(started),
                "error": "access_denied",
                "error_description": "Policy evaluation failed\nforged line",
            },
        )
    assert response.json() == {"error": "authorization_denied"}
    messages = [r.getMessage() for r in caplog.records]
    denied = [m for m in messages if "denied sign-in" in m]
    assert denied == [
        "ehr default denied sign-in: 'access_denied': 'Policy evaluation failed\\nforged line'"
    ]
    assert any("event=sign_in" in m and "outcome=authorization_denied" in m for m in messages)


async def test_start_requires_the_service_or_a_ticket() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        missing = await client.get("/auth/start", params={"user_id": USER})
        assert missing.status_code == 401
        assert missing.json()["error"] == "unauthorized"
        started = await client.get(
            "/auth/start",
            headers=service_headers(),
            params={"user_id": USER},
        )
    assert started.status_code == 302
    location = started.headers["location"]
    assert location.startswith("https://ehr.example/authorize?")
    assert "code_verifier" not in location


async def test_reconnect_ticket_can_start_sign_in() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        offered = await client.post(
            "/grants",
            headers=service_headers(),
            json={"user_id": USER},
        )
        assert offered.json()["error"] == "reconnect_needed"
        url = offered.json()["authorize_url"]
        assert f"user_id={USER}" in url
        assert "ticket=" in url
        path = url.removeprefix("http://gateway.example")
        started = await client.get(path)
    assert started.status_code == 302
    assert started.headers["location"].startswith("https://ehr.example/authorize?")
    assert "code_challenge=" in started.headers["location"]


async def test_callback_state_is_single_use() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        first = await sign_in(client)
        assert first.status_code == 200
        replay = await client.get("/auth/callback", params={"code": "auth-code-1", "state": "nope"})
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_callback"
    assert ACCESS not in replay.text


async def test_failed_code_exchange_logs_the_reason(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="fhir_gateway.app")
    async with open_app() as (client, _app, mock):
        mock.post(TOKEN_URL).respond(400, json={"error": "invalid_client"})
        response = await sign_in(client)
    assert response.json() == {"error": "token_exchange_failed"}
    reasons = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.app"]
    assert any("invalid_client" in reason for reason in reasons), reasons
    assert not any(ACCESS in reason or REFRESH in reason for reason in reasons)


async def test_token_without_a_patient_says_so_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    body = default_token()
    body.pop("patient")
    caplog.set_level(logging.WARNING, logger="fhir_gateway.app")
    async with open_app(config=settings(smart_scope=None), token=body) as (client, _app, _mock):
        response = await sign_in(client)
    assert response.json() == {"error": "token_exchange_failed"}
    reasons = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.app"]
    assert any("did not include a patient" in reason for reason in reasons), reasons


OTHER_APP = "https://other-app.example/done"


async def _start(client, params: dict[str, str]):  # type: ignore[no-untyped-def]
    return await client.get(
        "/auth/start", params={"user_id": USER, **params}, headers=service_headers()
    )


async def test_an_allowed_return_url_is_where_the_callback_redirects() -> None:
    config = settings(app_return_urls=(RETURN, OTHER_APP))
    async with open_app(config=config, token=default_token()) as (client, _app, _mock):
        started = await _start(client, {"return_url": OTHER_APP + "/"})
        assert started.status_code == 302, started.text
        response = await client.get(
            "/auth/callback",
            params={"code": "auth-code-1", "state": state_from_redirect(started)},
        )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith(OTHER_APP + "?")
    assert _query(location) == {"status": ["connected"]}


async def test_a_denied_sign_in_returns_to_the_app_that_started_it() -> None:
    config = settings(app_return_urls=(RETURN, OTHER_APP))
    async with open_app(config=config) as (client, _app, _mock):
        started = await _start(client, {"return_url": OTHER_APP})
        response = await client.get(
            "/auth/callback",
            params={"state": state_from_redirect(started), "error": "access_denied"},
        )
    location = response.headers["location"]
    assert location.startswith(OTHER_APP + "?")
    assert _query(location)["error"] == ["authorization_denied"]


@pytest.mark.parametrize(
    "return_url",
    [
        "https://evil.example/done",
        OTHER_APP + "/more",
        "https://other-app.example",
        OTHER_APP + "?x=1",
    ],
)
async def test_a_return_url_not_on_the_allowlist_is_refused(return_url: str) -> None:
    config = settings(app_return_urls=(RETURN, OTHER_APP))
    async with open_app(config=config) as (client, _app, _mock):
        response = await _start(client, {"return_url": return_url})
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_return_url"}


async def test_the_default_return_url_may_be_named_explicitly() -> None:
    config = settings(app_return_urls=(RETURN,))
    async with open_app(config=config) as (client, _app, _mock):
        response = await _start(client, {"return_url": RETURN})
    assert response.status_code == 302


def test_app_return_urls_is_read_from_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from fhir_gateway.config import Settings

    toml = 'default = "a"\n[a]\nname = "A"\nfhir_base_url = "https://a"\nclient_id = "c"\n'
    for name, value in env(
        EHRS_TOML=toml,
        APP_RETURN_URLS=" https://a.example/done/ , ,http://localhost:3000/cb",
    ).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    loaded = Settings.from_env()
    assert loaded.app_return_urls == ("https://a.example/done", "http://localhost:3000/cb")
    # The first page is where the browser goes when /auth/start names none.
    assert loaded.app_return_url == "https://a.example/done"
    monkeypatch.setenv("APP_RETURN_URLS", "https://ok.example,ftp://bad.example")
    with pytest.raises(ValueError, match="APP_RETURN_URLS"):
        Settings.from_env()


def test_the_old_app_return_url_variable_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    from fhir_gateway.config import Settings

    for name, value in env(APP_RETURN_URL="https://a.example/done").items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("APP_RETURN_URLS", raising=False)
    with pytest.raises(ValueError, match="APP_RETURN_URL is no longer read"):
        Settings.from_env()
