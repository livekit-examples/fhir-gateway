"""EHR launch: the EHR opens the app, the app forwards iss and launch, the token carries
the patient the clinician has open."""

from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest

from fhir_gateway.config import Settings
from tests.http_app import open_app, service_headers
from tests.support import FHIR_BASE, PATIENT, USER, ehr, settings, token_body

CLINIC_BASE = "https://clinic.example/fhir"
CLINIC_TOKEN = "https://clinic.example/token"
CLINIC_SMART = {
    "authorization_endpoint": "https://clinic.example/authorize",
    "token_endpoint": CLINIC_TOKEN,
    "code_challenge_methods_supported": ["S256"],
    "capabilities": ["launch-ehr", "context-ehr-patient", "permission-patient"],
}


def _config() -> Settings:
    return settings(
        ehrs=(
            ehr(),
            ehr(
                id="clinic",
                name="Clinic (EHR launch)",
                fhir_base_url=CLINIC_BASE,
                client_id="clinician-app",
                scope=None,
                launch="ehr",
            ),
        )
    )


def _start(iss: str | None, launch: str | None, **extra: str) -> dict[str, str]:
    params = {"user_id": USER, **extra}
    if iss is not None:
        params["iss"] = iss
    if launch is not None:
        params["launch"] = launch
    return params


async def test_ehr_launch_binds_the_launched_patient_and_reads_from_that_ehr(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
    id_token = jwt.encode({"fhirUser": "Practitioner/dr-PHI-1"}, "k" * 32, algorithm="HS256")
    reads: list[str] = []

    def patient(request: httpx.Request) -> httpx.Response:
        reads.append(str(request.url))
        return httpx.Response(200, json={"resourceType": "Patient", "id": PATIENT})

    async with open_app(config=_config()) as (client, _app, mock):
        mock.get(f"{CLINIC_BASE}/.well-known/smart-configuration").respond(200, json=CLINIC_SMART)
        mock.post(CLINIC_TOKEN).respond(
            200, json={**token_body(), "id_token": id_token, "encounter": "enc-1"}
        )
        mock.get(url__startswith=f"{CLINIC_BASE}/Patient").mock(side_effect=patient)
        started = await client.get(
            "/auth/start",
            params=_start(f"{CLINIC_BASE}/", "launch-abc"),
            headers=service_headers(),
        )
        assert started.status_code == 302, started.text
        query = parse_qs(urlparse(started.headers["location"]).query)
        done = await client.get("/auth/callback", params={"code": "c", "state": query["state"][0]})
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        got = await client.get(
            "/v1/patient", headers={"authorization": f"Bearer {minted.json()['grant']}"}
        )
    assert started.headers["location"].startswith("https://clinic.example/authorize?")
    assert query["launch"] == ["launch-abc"]
    assert query["aud"] == [CLINIC_BASE]
    assert query["client_id"] == ["clinician-app"]
    scopes = query["scope"][0].split()
    assert "launch" in scopes and "launch/patient" not in scopes
    assert "patient/Observation.read" in scopes and not any(s.startswith("user/") for s in scopes)
    assert done.status_code == 200, done.text
    assert got.status_code == 200, got.text
    assert reads == [f"{CLINIC_BASE}/Patient/{PATIENT}"]
    signed_in = [r.getMessage() for r in caplog.records if "outcome=signed_in" in r.getMessage()]
    assert len(signed_in) == 1 and "provider_ref=" in signed_in[0]
    assert "dr-PHI-1" not in caplog.text


async def test_an_issuer_that_is_not_an_ehr_launch_entry_is_rejected_before_any_request() -> None:
    async with open_app(config=_config()) as (client, _app, mock):
        evil = mock.get(url__startswith="https://evil.example").respond(200, json={})
        rejected = [
            await client.get("/auth/start", params=_start(iss, "x"), headers=service_headers())
            # unknown, a standalone entry's URL, and a near miss
            for iss in ("https://evil.example/fhir", FHIR_BASE, f"{CLINIC_BASE}/extra")
        ]
    for response in rejected:
        assert response.status_code == 400
        assert response.json() == {"error": "invalid_iss"}
    assert not evil.called


@pytest.mark.parametrize(
    ("params", "headers"),
    [
        (_start(CLINIC_BASE, None), True),
        (_start(None, "x"), True),
        (_start(CLINIC_BASE, "x", ehr="clinic"), True),
        (_start(CLINIC_BASE, "x", ticket="t"), False),
    ],
)
async def test_a_launch_needs_both_values_and_the_service_key(
    params: dict[str, str], headers: bool
) -> None:
    async with open_app(config=_config()) as (client, _app, _mock):
        response = await client.get(
            "/auth/start", params=params, headers=service_headers() if headers else {}
        )
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_launch"}


async def test_ehr_launch_entries_are_not_pickable() -> None:
    async with open_app(config=_config()) as (client, _app, _mock):
        listed = await client.get("/ehrs")
        picked = await client.get(
            "/auth/start", params={"user_id": USER, "ehr": "clinic"}, headers=service_headers()
        )
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        link = urlparse(minted.json()["authorize_url"])
        # One pickable EHR left, so a ticket link goes straight to it: no picker page.
        ticket_link = await client.get(f"{link.path}?{link.query}")
    assert [e["id"] for e in listed.json()["ehrs"]] == ["default"]
    assert picked.status_code == 400 and picked.json() == {"error": "invalid_ehr"}
    assert ticket_link.status_code == 302


async def test_a_launch_without_a_patient_is_reported() -> None:
    body = token_body()
    body.pop("patient")
    body["scope"] = "launch openid patient/Patient.read"
    async with open_app(config=_config()) as (client, _app, mock):
        mock.get(f"{CLINIC_BASE}/.well-known/smart-configuration").respond(200, json=CLINIC_SMART)
        mock.post(CLINIC_TOKEN).respond(200, json=body)
        started = await client.get(
            "/auth/start", params=_start(CLINIC_BASE, "x"), headers=service_headers()
        )
        state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
        done = await client.get("/auth/callback", params={"code": "c", "state": state})
    assert done.status_code == 400
    assert done.json() == {"error": "patient_unbound"}


def test_config_rejects_a_bad_launch_and_an_ehr_launch_default(tmp_path: object) -> None:
    from pathlib import Path

    from fhir_gateway.config import load_ehrs

    base = Path(str(tmp_path))
    entry = 'name = "A"\nfhir_base_url = "https://a"\nclient_id = "c"\n'
    bad = base / "bad.toml"
    bad.write_text('default = "a"\n[a]\n' + entry + 'launch = "provider"\n')
    with pytest.raises(ValueError, match="launch must be one of"):
        load_ehrs(bad)
    wrong_default = base / "default.toml"
    wrong_default.write_text('default = "b"\n[a]\n' + entry + "[b]\n" + entry + 'launch = "ehr"\n')
    with pytest.raises(ValueError, match='default must be an EHR with launch = "standalone"'):
        load_ehrs(wrong_default)


async def test_a_launch_to_a_disabled_ehr_launch_entry_is_refused() -> None:
    config = settings(
        ehrs=(
            ehr(),
            ehr(
                id="clinic",
                name="Clinic",
                fhir_base_url=CLINIC_BASE,
                client_id="clinician-app",
                launch="ehr",
                enabled=False,
            ),
        )
    )
    async with open_app(config=config) as (client, _app, mock):
        discovery = mock.get(f"{CLINIC_BASE}/.well-known/smart-configuration").respond(
            200, json=CLINIC_SMART
        )
        response = await client.get(
            "/auth/start", params=_start(CLINIC_BASE, "x"), headers=service_headers()
        )
    assert response.status_code == 400
    assert response.json() == {"error": "ehr_unavailable"}
    assert not discovery.called
