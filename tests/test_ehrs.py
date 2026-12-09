"""Several EHRs: the config file, the list, the picker, and per-user EHR routing."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from aiofhir.profiles import ServerProfile
from fhir_gateway.config import SANDBOX_EHRS, Settings, load_ehrs, parse_ehrs
from fhir_gateway.ehrs import _smart_client
from fhir_gateway.scopes import DEFAULT_SCOPE
from tests.http_app import open_app, service_headers
from tests.support import FHIR_BASE, PATIENT, USER, ehr, env, settings, token_body, token_set

OTHER_BASE = "https://other.example/fhir"
OTHER_TOKEN = "https://other.example/token"
OTHER_REVOKE = "https://other.example/revoke"
OTHER_SMART = {
    "authorization_endpoint": "https://other.example/authorize",
    "token_endpoint": OTHER_TOKEN,
    "revocation_endpoint": OTHER_REVOKE,
    "code_challenge_methods_supported": ["S256"],
    "capabilities": ["permission-patient", "launch-standalone", "permission-offline"],
}


def _two_ehrs() -> Settings:
    return settings(
        ehrs=(
            ehr(),
            ehr(id="other", name="Other <Health>", fhir_base_url=OTHER_BASE, client_id="c2"),
        )
    )


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "ehrs.toml"
    path.write_text(text)
    return path


def test_load_ehrs_applies_defaults_and_reads_the_secret_from_the_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTHER_SECRET", "s3cret")
    path = _write(
        tmp_path,
        """
default = "sandbox"

[sandbox]
name = "Sandbox"
fhir_base_url = "https://sandbox.example/fhir/"
client_id = "abc"

[other]
name = "Other"
fhir_base_url = "https://other.example/fhir"
client_id = "def"
client_secret_env = "OTHER_SECRET"
profile = "Epic"
scope = ["launch/patient", "openid"]
""",
    )
    ehrs, default = load_ehrs(path)
    assert default == "sandbox"
    sandbox, other = ehrs
    assert (sandbox.id, sandbox.fhir_base_url, sandbox.profile) == (
        "sandbox",
        "https://sandbox.example/fhir",
        "generic",
    )
    assert sandbox.client_secret is None and sandbox.scope is None
    assert sandbox.fhir_version == "r4"
    assert (other.client_secret, other.profile, other.scope) == (
        "s3cret",
        "epic",
        "launch/patient openid",
    )


_OK = 'name = "A"\nfhir_base_url = "https://a"\nclient_id = "c"\n'


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('default = "a"\nname = "x"\n[a]\n', "must be a table"),
        ('default = "b"\n[a]\n' + _OK, "default"),
        ('default = "a"\n[a]\n' + _OK + "foo = 1\n", "unknown setting foo"),
        ('default = "a"\n[a]\n' + _OK + 'profile = "x"\n', "profile must be one of"),
        ('default = "a"\n[a]\n' + _OK + 'enabled = "no"\n', "enabled must be true or false"),
        ('default = "a"\n[a]\n' + _OK.replace("https", "ftp"), "http or https"),
        ('default = "a"\n[a]\nname = "A"\nfhir_base_url = "https://a"\n', "client_id"),
        ('default = "a"\n[a]\n' + _OK + 'fhir_version = "r3"\n', "fhir_version must be one of"),
        ('default = "a"\n[a]\n' + _OK + 'scope = "openid"\n', "scope must be a non-empty list"),
        ('default = "a"\n[a]\n' + _OK + "scope = []\n", "scope must be a non-empty list"),
        ('default = "a"\n[a]\n' + _OK + 'scope = ["openid", ""]\n', "scope must be a non-empty"),
    ],
)
def test_load_ehrs_rejects_a_bad_file(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load_ehrs(_write(tmp_path, body))


async def test_ehr_list_has_ids_names_enabled_and_scopes_only() -> None:
    config = settings(ehrs=(ehr(), ehr(id="other", name="Other <Health>", scope=None)))
    async with open_app(config=config) as (client, _app, _mock):
        response = await client.get("/ehrs")
    assert response.status_code == 200
    assert response.json() == {
        "default": "default",
        "ehrs": [
            {
                "id": "default",
                "name": "Test EHR",
                "enabled": True,
                "scope": ["launch/patient", "patient/*.rs", "offline_access"],
            },
            {
                "id": "other",
                "name": "Other <Health>",
                "enabled": True,
                "scope": DEFAULT_SCOPE.split(),
            },
        ],
    }


@pytest.mark.parametrize("scope", ["launch/patient openid patient/Patient.read", None])
async def test_ehr_list_scope_is_what_sign_in_requests(scope: str | None) -> None:
    config = settings(ehrs=(ehr(scope=scope),))
    # The client the gateway builds, not the test default, so the default scope applies.
    smart = _smart_client(config.ehrs[0], config.smart_redirect_uri, ServerProfile())
    async with open_app(config=config, smart=smart) as (client, _app, _mock):
        listed = (await client.get("/ehrs")).json()["ehrs"][0]["scope"]
        started = await client.get(
            "/auth/start", params={"user_id": USER}, headers=service_headers()
        )
    sent = parse_qs(urlparse(started.headers["location"]).query)["scope"][0].split()
    assert listed == sent


async def test_a_ticket_link_shows_the_picker_when_there_are_several_ehrs() -> None:
    async with open_app(config=_two_ehrs()) as (client, _app, _mock):
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        link = urlparse(minted.json()["authorize_url"])
        page = await client.get(f"{link.path}?{link.query}")
        unknown = await client.get(f"{link.path}?{link.query}&ehr=nope")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy  # no scripts
    # Chrome applies form-action to the redirect after the submit, and /auth/start
    # redirects to the EHR's sign-in page: any form-action blocks Continue.
    assert "form-action" not in policy
    assert '<option value="other">Other &lt;Health&gt;</option>' in page.text
    assert '<option value="default" selected>Test EHR</option>' in page.text
    assert parse_qs(link.query)["ticket"][0] in page.text
    assert unknown.status_code == 400
    assert unknown.json() == {"error": "invalid_ehr"}


async def test_sign_in_to_a_chosen_ehr_routes_reads_and_switching_revokes_there() -> None:
    reads: list[str] = []
    revoked: list[str] = []

    def patient(request: httpx.Request) -> httpx.Response:
        reads.append(str(request.url))
        return httpx.Response(200, json={"resourceType": "Patient", "id": PATIENT})

    def revoke(request: httpx.Request) -> httpx.Response:
        revoked.append(request.content.decode())
        return httpx.Response(200)

    async with open_app(config=_two_ehrs(), token=token_body()) as (client, app, mock):
        mock.get(f"{OTHER_BASE}/.well-known/smart-configuration").respond(200, json=OTHER_SMART)
        mock.post(OTHER_TOKEN).respond(200, json=token_body(refresh="other-refresh"))
        mock.post(OTHER_REVOKE).mock(side_effect=revoke)
        mock.get(url__startswith=f"{OTHER_BASE}/Patient").mock(side_effect=patient)
        mock.get(url__startswith=f"{FHIR_BASE}/Patient").mock(side_effect=patient)

        async def sign_in(ehr_id: str) -> None:
            started = await client.get(
                "/auth/start",
                params={"user_id": USER, "ehr": ehr_id},
                headers=service_headers(),
            )
            assert started.status_code == 302, started.text
            state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
            done = await client.get("/auth/callback", params={"code": "c", "state": state})
            assert done.status_code == 200, done.text

        async def read() -> None:
            minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
            grant = minted.json()["grant"]
            got = await client.get("/v1/patient", headers={"authorization": f"Bearer {grant}"})
            assert got.status_code == 200, got.text

        await sign_in("other")
        stored = await app.state.ctx.backend.tokens.load_with_ehr(USER)
        await read()
        await sign_in("default")
        await read()
    assert stored is not None and stored[1] == "other"
    assert reads == [f"{OTHER_BASE}/Patient/{PATIENT}", f"{FHIR_BASE}/Patient/{PATIENT}"]
    # Switching to the default EHR revoked the other EHR's refresh token at the other EHR.
    assert len(revoked) == 1 and "other-refresh" in revoked[0]


async def test_tokens_saved_without_an_ehr_use_the_default() -> None:
    seen: list[str] = []

    def patient(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"resourceType": "Patient", "id": PATIENT})

    async with open_app(config=_two_ehrs()) as (client, app, mock):
        await app.state.ctx.backend.tokens.save(USER, token_set())
        mock.get(url__startswith=FHIR_BASE).mock(side_effect=patient)
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        got = await client.get(
            "/v1/patient", headers={"authorization": f"Bearer {minted.json()['grant']}"}
        )
    assert got.status_code == 200, got.text
    assert seen == [f"{FHIR_BASE}/Patient/{PATIENT}"]


async def test_tokens_for_an_ehr_no_longer_configured_need_a_new_sign_in() -> None:
    async with open_app(config=_two_ehrs()) as (client, app, _mock):
        await app.state.ctx.backend.tokens.save(USER, token_set(), "removed")
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        got = await client.get(
            "/v1/patient", headers={"authorization": f"Bearer {minted.json()['grant']}"}
        )
        stored = await app.state.ctx.backend.tokens.load(USER)
    assert got.status_code == 401
    assert got.json()["error"] == "reconnect_needed"
    assert stored is None


def _settings_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name, value in env().items():
        monkeypatch.setenv(name, value)
    for name in ("EHRS_FILE", "EHRS_TOML", "EHRS_TOML_BASE64", "REDIS_URL", "VERCEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def test_settings_read_ehrs_toml_then_ehrs_file_then_ehrs_toml_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings_env(monkeypatch, tmp_path)
    _write(tmp_path, 'default = "a"\n[a]\n' + _OK)
    assert [e.id for e in Settings.from_env().ehrs] == ["a"]
    other = tmp_path / "local.toml"
    other.write_text('default = "b"\n[b]\n' + _OK)
    monkeypatch.setenv("EHRS_FILE", str(other))
    assert Settings.from_env().default_ehr == "b"
    # EHRS_TOML (the text itself, from a platform secret) wins over both.
    monkeypatch.setenv("EHRS_TOML", "\n[c]\n" + _OK + "\n[d]\n" + _OK)
    assert [e.id for e in Settings.from_env().ehrs] == ["c", "d"]
    monkeypatch.setenv("EHRS_TOML", "default = ")
    with pytest.raises(ValueError, match="EHRS_TOML is not valid TOML"):
        Settings.from_env()


def test_a_leftover_ehrs_toml_base64_stops_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings_env(monkeypatch, tmp_path)
    monkeypatch.setenv("EHRS_TOML", 'default = "a"\n[a]\n' + _OK)
    monkeypatch.setenv("EHRS_TOML_BASE64", "ZGVmYXVsdA==")
    with pytest.raises(ValueError, match="EHRS_TOML_BASE64 is no longer read: set EHRS_TOML"):
        Settings.from_env()


def test_without_an_ehr_list_the_sandboxes_are_built_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings_env(monkeypatch, tmp_path)
    built = Settings.from_env()
    assert [e.id for e in built.ehrs] == [
        "smarthealthit",
        "smarthealthit-auto",
        "smarthealthit-ehr-launch",
    ]
    assert built.default_ehr == "smarthealthit"
    assert [e.launch for e in built.ehrs] == ["standalone", "standalone", "ehr"]
    # A list replaces them entirely.
    _write(tmp_path, "[a]\n" + _OK)
    assert [e.id for e in Settings.from_env().ehrs] == ["a"]
    # A file EHRS_FILE names must exist: no silent fallback to the sandboxes.
    monkeypatch.setenv("EHRS_FILE", str(tmp_path / "missing.toml"))
    with pytest.raises(ValueError, match="missing.toml cannot be read"):
        Settings.from_env()


def test_a_deployed_gateway_requires_an_ehr_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings_env(monkeypatch, tmp_path)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("REDIS_URL", "redis://cache.internal")
    with pytest.raises(ValueError, match="EHRS_TOML or EHRS_FILE is required"):
        Settings.from_env()
    monkeypatch.delenv("PUBLIC_BASE_URL")
    with pytest.raises(ValueError, match="EHRS_TOML or EHRS_FILE is required"):
        Settings.from_env()
    monkeypatch.setenv("EHRS_TOML", "[a]\n" + _OK)
    assert [e.id for e in Settings.from_env().ehrs] == ["a"]


def test_name_default_and_client_secret_have_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EHR_MY_EHR_CLIENT_SECRET", "s3cret")
    monkeypatch.delenv("EHR_OTHER_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("NOPE_UNSET", raising=False)
    entry = 'fhir_base_url = "https://a"\nclient_id = "c"\n'
    body = (
        '[launch]\n' + entry + 'launch = "ehr"\n'
        + '[my-ehr]\n' + entry
        + '[other]\n' + entry
        + '[named]\n' + entry + 'client_secret_env = "NOPE_UNSET"\n'
    )  # fmt: skip
    (launch, mine, other, named), default = parse_ehrs(body, "ehrs.toml")
    # The first standalone entry is the default; the name defaults to the id.
    assert default == "my-ehr"
    assert (mine.name, other.name) == ("my-ehr", "other")
    # EHR_<ID>_CLIENT_SECRET is read when set; unset, the EHR is a public client.
    assert (mine.client_secret, mine.enabled) == ("s3cret", True)
    assert (other.client_secret, other.enabled) == (None, True)
    # An EHR that names its variable is still disabled while that variable is unset.
    assert (named.enabled, named.disabled_reason) == (False, "NOPE_UNSET is unset")
    # Only EHR-launch entries: the first one is the default.
    assert parse_ehrs("[x]\n" + entry + 'launch = "ehr"\n', "ehrs.toml")[1] == "x"


def test_the_example_loads_and_lists_the_built_in_sandboxes() -> None:
    example = Path(__file__).parent.parent / "ehrs.example.toml"
    load_ehrs(example)
    text = example.read_text()
    tail = text[text.index("# The built-in sandboxes") :].splitlines()
    commented = "\n".join(line[2:] for line in tail if re.match(r"# (\[|\w+ = )", line))
    assert tomllib.loads(commented) == tomllib.loads(SANDBOX_EHRS)


def test_a_missing_secret_or_enabled_false_disables_the_ehr_instead_of_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOPE_UNSET", raising=False)
    body = (
        'default = "a"\n[a]\n' + _OK
        + '[b]\n' + _OK + 'client_secret_env = "NOPE_UNSET"\n'
        + '[c]\n' + _OK + "enabled = false\n"
    )  # fmt: skip
    a, b, c = load_ehrs(_write(tmp_path, body))[0]
    assert (a.enabled, a.disabled_reason) == (True, None)
    assert (b.enabled, b.disabled_reason) == (False, "NOPE_UNSET is unset")
    assert (c.enabled, c.disabled_reason) == (False, "enabled = false")


def _with_disabled_other() -> Settings:
    return settings(
        ehrs=(
            ehr(),
            ehr(id="other", name="Other", fhir_base_url=OTHER_BASE, client_id="c2", enabled=False),
        )
    )


async def test_a_disabled_ehr_is_listed_but_cannot_be_picked_or_signed_in_to() -> None:
    async with open_app(config=_with_disabled_other()) as (client, _app, mock):
        discovery = mock.get(f"{OTHER_BASE}/.well-known/smart-configuration").respond(
            200, json=OTHER_SMART
        )
        listed = await client.get("/ehrs")
        started = await client.get(
            "/auth/start", params={"user_id": USER, "ehr": "other"}, headers=service_headers()
        )
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        link = urlparse(minted.json()["authorize_url"])
        # One enabled EHR left, so the ticket link skips the picker and goes straight to it.
        ticket_link = await client.get(f"{link.path}?{link.query}")
    other = listed.json()["ehrs"][1]
    assert (other["id"], other["name"], other["enabled"]) == ("other", "Other", False)
    assert started.status_code == 400 and started.json() == {"error": "ehr_unavailable"}
    assert ticket_link.status_code == 302
    assert not discovery.called


async def test_users_of_a_disabled_ehr_keep_their_tokens_and_get_ehr_unavailable() -> None:
    async with open_app(config=_with_disabled_other()) as (client, app, mock):
        await app.state.ctx.backend.tokens.save(USER, token_set(), "other")
        fhir = mock.get(url__startswith=OTHER_BASE).respond(200, json={})
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        read = await client.get(
            "/v1/patient", headers={"authorization": f"Bearer {minted.json()['grant']}"}
        )
        stored = await app.state.ctx.backend.tokens.load_with_ehr(USER)
    assert read.status_code == 503
    assert read.json() == {"error": "ehr_unavailable"}
    assert stored is not None and stored[1] == "other"
    assert not fhir.called


def test_ehrs_example_shows_the_default_scope() -> None:
    lines = (Path(__file__).parent.parent / "ehrs.example.toml").read_text().splitlines()
    start = lines.index("# scope = [")
    end = lines.index("# ]", start)
    example = "\n".join(line.removeprefix("#").strip() for line in lines[start : end + 1])
    assert sorted(tomllib.loads(example)["scope"]) == sorted(DEFAULT_SCOPE.split())


async def test_the_picker_keeps_the_return_url() -> None:
    config = settings(
        ehrs=_two_ehrs().ehrs,
        app_return_urls=("https://app.example/done", "https://other-app.example/done"),
    )
    async with open_app(config=config) as (client, _app, _mock):
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        link = urlparse(minted.json()["authorize_url"])
        query = f"{link.query}&return_url=https%3A%2F%2Fother-app.example%2Fdone"
        page = await client.get(f"{link.path}?{query}")
        evil = f"{link.query}&return_url=https%3A%2F%2Fevil.example"
        refused = await client.get(f"{link.path}?{evil}")
    assert page.status_code == 200
    assert (
        '<input type="hidden" name="return_url" value="https://other-app.example/done">'
        in page.text
    )
    assert refused.status_code == 400
    assert refused.json() == {"error": "invalid_return_url"}
