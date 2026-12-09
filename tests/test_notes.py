"""POST /v1/notes: a plain-text note on one of the signed-in patient's visits."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

import httpx
import pytest

from tests.http_app import fhir_base, open_app, signed_in_grant
from tests.support import PATIENT, token_body

WRITE = "launch/patient patient/*.rs patient/DocumentReference.write offline_access"
NOTES = f"{fhir_base()}/DocumentReference"


def _token(*, scope: str = WRITE, encounter: str | None = None) -> dict[str, object]:
    body = {**token_body(), "scope": scope}
    if encounter is not None:
        body["encounter"] = encounter
    return body


def _encounter(encounter_id: str, patient: str = PATIENT) -> dict[str, Any]:
    return {
        "resourceType": "Encounter",
        "id": encounter_id,
        "status": "planned",
        "subject": {"reference": f"Patient/{patient}"},
    }


async def _post(
    body: object,
    *,
    token: dict[str, object] | None = None,
    encounter: dict[str, Any] | int | None = None,
    created: httpx.Response | Exception | None = None,
) -> tuple[httpx.Response, list[httpx.Request]]:
    """POST body to /v1/notes with a signed-in grant. Returns the response and the creates."""
    async with open_app(token=token or _token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        if isinstance(encounter, int):
            mock.get(url__startswith=f"{fhir_base()}/Encounter/").respond(encounter)
        elif encounter is not None:
            mock.get(f"{fhir_base()}/Encounter/{encounter['id']}").respond(200, json=encounter)
        route = mock.post(NOTES)
        if isinstance(created, Exception):
            route.mock(side_effect=created)
        else:
            route.mock(
                return_value=created
                or httpx.Response(201, headers={"Location": "DocumentReference/doc-1"})
            )
        response = await client.post(
            "/v1/notes", headers={"authorization": f"Bearer {grant}"}, json=body
        )
        return response, [call.request for call in route.calls]


async def test_files_a_preliminary_progress_note_on_the_named_visit() -> None:
    response, creates = await _post(
        {"text": "Chest pain for two days.", "encounter_id": "enc-1"},
        encounter=_encounter("enc-1"),
    )
    assert response.status_code == 201, response.text
    assert response.json() == {"id": "doc-1"}
    assert len(creates) == 1
    note = json.loads(creates[0].content)
    data = note["content"][0]["attachment"].pop("data")
    assert base64.b64decode(data).decode() == "Chest pain for two days."
    assert note == {
        "resourceType": "DocumentReference",
        "status": "current",
        "docStatus": "preliminary",
        "type": {
            "coding": [
                {"system": "http://loinc.org", "code": "11506-3", "display": "Progress note"}
            ],
            "text": "Progress note",
        },
        "subject": {"reference": f"Patient/{PATIENT}"},
        "content": [{"attachment": {"contentType": "text/plain"}}],
        "context": {"encounter": [{"reference": "Encounter/enc-1"}]},
        "date": note["date"],
    }


async def test_type_and_status_are_chosen_by_name() -> None:
    response, creates = await _post(
        {
            "text": "Intake.",
            "encounter_id": "enc-1",
            "type": "history_and_physical",
            "status": "final",
        },
        encounter=_encounter("enc-1"),
    )
    assert response.status_code == 201, response.text
    note = json.loads(creates[0].content)
    assert note["type"]["coding"][0]["code"] == "34117-2"
    assert note["docStatus"] == "final"


async def test_uses_the_launch_visit_without_reading_it() -> None:
    response, creates = await _post({"text": "Seen today."}, token=_token(encounter="enc-launch"))
    assert response.status_code == 201, response.text
    note = json.loads(creates[0].content)
    assert note["context"] == {"encounter": [{"reference": "Encounter/enc-launch"}]}


async def test_a_named_visit_wins_over_the_launch_visit() -> None:
    response, creates = await _post(
        {"text": "Follow-up.", "encounter_id": "enc-2"},
        token=_token(encounter="enc-launch"),
        encounter=_encounter("enc-2"),
    )
    assert response.status_code == 201, response.text
    assert json.loads(creates[0].content)["context"]["encounter"][0]["reference"] == (
        "Encounter/enc-2"
    )


async def test_needs_a_visit() -> None:
    response, creates = await _post({"text": "No visit."})
    assert response.status_code == 400
    assert response.json() == {"error": "encounter_required"}
    assert creates == []


@pytest.mark.parametrize(
    "encounter",
    [_encounter("enc-1", patient="someone-else"), {**_encounter("enc-1"), "subject": None}, 404],
    ids=["other-patient", "no-subject", "missing"],
)
async def test_refuses_a_visit_that_is_not_the_patients(encounter: dict[str, Any] | int) -> None:
    response, creates = await _post(
        {"text": "Wrong chart.", "encounter_id": "enc-1"}, encounter=encounter
    )
    assert response.status_code == 404
    assert response.json() == {"error": "encounter_not_found"}
    assert creates == []


async def test_needs_the_write_scope() -> None:
    response, creates = await _post(
        {"text": "No scope.", "encounter_id": "enc-1"},
        token=_token(scope="launch/patient patient/*.read offline_access"),
        encounter=_encounter("enc-1"),
    )
    assert response.status_code == 403
    assert response.json()["error"] == "missing_scope"
    assert creates == []


@pytest.mark.parametrize(
    "scope",
    [
        "patient/DocumentReference.write",
        "patient/*.write",
        "user/DocumentReference.*",
        "patient/DocumentReference.c",
        "patient/*.cruds",
    ],
)
async def test_accepts_v1_and_v2_write_scopes(scope: str) -> None:
    response, _creates = await _post(
        {"text": "Scoped.", "encounter_id": "enc-1"},
        token=_token(scope=f"launch/patient {scope}"),
        encounter=_encounter("enc-1"),
    )
    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": ""},
        {"text": "   "},
        {"text": 5},
        {"text": "x" * 20_001},
        {"text": "ok", "type": "discharge_instructions"},
        {"text": "ok", "status": "amended"},
        {"text": "ok", "encounter_id": "../Patient/pt"},
        {"text": "ok", "patient": "pt-2"},
        ["text"],
    ],
    ids=[
        "empty",
        "blank",
        "spaces",
        "not-text",
        "too-long",
        "type",
        "status",
        "encounter-path",
        "patient",
        "not-object",
    ],
)
async def test_refuses_a_bad_body(body: object) -> None:
    response, creates = await _post(body, encounter=_encounter("enc-1"))
    assert response.status_code == 400
    assert creates == []


async def test_reports_the_ehrs_reason_when_it_rejects_the_note() -> None:
    outcome = {
        "resourceType": "OperationOutcome",
        "issue": [{"severity": "error", "diagnostics": "The encounter cannot hold a note."}],
    }
    response, _creates = await _post(
        {"text": "Rejected.", "encounter_id": "enc-1"},
        encounter=_encounter("enc-1"),
        created=httpx.Response(422, json=outcome),
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": "note_rejected",
        "message": "The encounter cannot hold a note.",
    }


async def test_a_lost_response_is_reported_as_unknown_and_not_resent() -> None:
    response, creates = await _post(
        {"text": "Maybe saved.", "encounter_id": "enc-1"},
        encounter=_encounter("enc-1"),
        created=httpx.ReadTimeout("slow"),
    )
    assert response.status_code == 504
    assert response.json() == {"error": "outcome_unknown"}
    assert len(creates) == 1


async def test_a_refused_create_is_not_permitted() -> None:
    response, _creates = await _post(
        {"text": "Refused.", "encounter_id": "enc-1"},
        encounter=_encounter("enc-1"),
        created=httpx.Response(403),
    )
    assert response.status_code == 403
    assert response.json() == {"error": "not_permitted"}


async def test_needs_a_grant() -> None:
    async with open_app(token=_token()) as (client, _app, _mock):
        response = await client.post("/v1/notes", json={"text": "Hi.", "encounter_id": "enc-1"})
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_grant"}


async def test_audits_the_create_without_the_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    response, _creates = await _post(
        {"text": "Private symptom text.", "encounter_id": "enc-1"},
        encounter=_encounter("enc-1"),
    )
    assert response.status_code == 201
    audits = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.audit"]
    assert any(
        "event=create" in line and "resource=DocumentReference" in line and "outcome=ok" in line
        for line in audits
    )
    assert "Private symptom text" not in caplog.text
