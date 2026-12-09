from __future__ import annotations

import httpx

from fhir_gateway.grants import issue_grant
from tests.http_app import (
    default_token,
    fhir_base,
    open_app,
    service_headers,
    signed_in_grant,
)
from tests.support import PATIENT, USER, condition_bundle, settings, token_set


async def test_conditions_drop_another_patient_and_reject_a_caller_patient() -> None:
    seen: list[str] = []

    def capture(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=condition_bundle())

    async with open_app(token=default_token()) as (client, app, mock):
        grant = await signed_in_grant(client)
        headers = {"authorization": f"Bearer {grant}"}
        mock.get(url__startswith=f"{fhir_base()}/Condition").mock(side_effect=capture)
        rejected = await client.get(
            "/v1/conditions",
            headers=headers,
            params={"patient": "someone-else"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"] == "patient_not_allowed"
        assert seen == []
        allowed = await client.get("/v1/conditions", headers=headers)
        stored = await app.state.ctx.backend.tokens.load(USER)
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert body["count"] == 1
    assert body["items"][0]["name"] == "Asthma"
    assert body["items"][0]["id"] == "cond-asthma"
    assert "ShouldNotAppear" not in allowed.text
    assert PATIENT not in allowed.text
    assert seen
    assert f"patient={PATIENT}" in seen[0]
    assert "someone-else" not in seen[0]
    assert stored is not None


async def test_missing_patient_does_not_call_fhir() -> None:
    called = {"n": 0}

    def capture(_request: httpx.Request) -> httpx.Response:
        called["n"] += 1
        return httpx.Response(500, json={})

    async with open_app(token=default_token()) as (client, app, mock):
        await app.state.ctx.backend.tokens.save(USER, token_set(patient=None))
        minted = await client.post(
            "/grants",
            headers=service_headers(),
            json={"user_id": USER},
        )
        assert minted.status_code == 401
        assert minted.json()["error"] == "reconnect_needed"
        grant, _ = issue_grant(settings(), USER)
        mock.get(url__startswith=fhir_base()).mock(side_effect=capture)
        read = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {grant}"},
        )
    assert read.status_code == 401
    assert read.json()["error"] == "reconnect_needed"
    assert "user_id=alice" in read.json()["authorize_url"]
    assert called["n"] == 0
