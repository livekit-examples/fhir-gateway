"""Primary care on get_patient, the care team, and practitioner details."""

from __future__ import annotations

from typing import Any

from tests.http_app import (
    FhirStub,
    default_token,
    fetch_with_grant,
    fhir_base,
    open_app,
    signed_in_grant,
)
from tests.support import PATIENT

_DR_ELLIS = {
    "resourceType": "Practitioner",
    "id": "dr-ellis",
    "name": [{"use": "official", "given": ["Morgan"], "family": "Ellis", "prefix": ["Dr."]}],
    "qualification": [{"code": {"text": "MD"}}],
    "telecom": [
        {"system": "email", "value": "ellis@example.test"},
        {"system": "phone", "use": "home", "value": "555-0001"},
        {"system": "phone", "use": "work", "value": "555-0002"},
    ],
}


def _patient(*general_practitioner: dict[str, Any]) -> dict[str, Any]:
    return {
        "resourceType": "Patient",
        "id": PATIENT,
        "name": [{"text": "Ann Lee"}],
        "generalPractitioner": list(general_practitioner),
    }


def _team(
    *members: tuple[str, str, str], status: str = "active", name: str = "", patient: str = PATIENT
) -> dict[str, Any]:
    """A CareTeam; each member is (reference, display, role text)."""
    return {
        "resourceType": "CareTeam",
        "status": status,
        "name": name,
        "subject": {"reference": f"Patient/{patient}"},
        "participant": [
            {
                "role": [{"text": role}] if role else [],
                "member": {"reference": reference, "display": display}
                if display
                else {"reference": reference},
            }
            for reference, display, role in members
        ],
    }


async def test_patient_names_primary_care_from_display_or_a_read() -> None:
    fhir = FhirStub(
        {
            f"Patient/{PATIENT}": _patient(
                {"reference": "Practitioner/dr-shown", "display": "Dr. Shown"},
                {"reference": "Practitioner/dr-ellis"},
                {"reference": "PractitionerRole/role-1"},
                {"reference": "Organization/clinic"},
                {"reference": "Practitioner/dr-hidden"},
            ),
            "Practitioner/dr-ellis": _DR_ELLIS,
            "PractitionerRole/role-1": {
                "resourceType": "PractitionerRole",
                "practitioner": {"reference": "Practitioner/dr-role", "display": "Dr. Role"},
            },
            "Organization/clinic": {"resourceType": "Organization", "name": "Main St Clinic"},
            "Practitioner/dr-hidden": 403,
        }
    )
    response = await fetch_with_grant("/v1/patient", fhir)
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["primary_care"] == [
        {"name": "Dr. Shown", "kind": "practitioner", "practitioner_id": "dr-shown"},
        {"name": "Morgan Ellis", "kind": "practitioner", "practitioner_id": "dr-ellis"},
        {"name": "Dr. Role", "kind": "practitioner", "practitioner_id": "dr-role"},
        {"name": "Main St Clinic", "kind": "organization"},
        # A refused read keeps the entry without a name instead of failing the call.
        {"kind": "practitioner", "practitioner_id": "dr-hidden"},
    ]
    # A reference with a display is not read.
    assert "Practitioner/dr-shown" not in fhir.paths


async def test_patient_without_primary_care_has_no_field() -> None:
    fhir = FhirStub({f"Patient/{PATIENT}": _patient()})
    response = await fetch_with_grant("/v1/patient", fhir)
    assert response.status_code == 200, response.text
    assert "primary_care" not in response.json()["items"][0]


async def test_care_team_merges_members_and_skips_inactive_teams_and_the_patient() -> None:
    fhir = FhirStub(
        {"Practitioner/dr-ellis": _DR_ELLIS},
        teams=[
            _team(
                (f"Patient/{PATIENT}", "Ann Lee", "Patient"),
                ("Practitioner/dr-cardio", "Dr. Heart", "Cardiologist"),
                ("Practitioner/dr-ellis", "", "Primary care"),
                name="Cardiology",
            ),
            _team(("Practitioner/dr-cardio", "Dr. Heart", "Consultant"), name="Heart failure"),
            _team(("Practitioner/dr-old", "Dr. Old", "Oncologist"), status="inactive"),
            _team(("Practitioner/dr-other", "Dr. Other", "Surgeon"), patient="someone-else"),
        ],
    )
    response = await fetch_with_grant("/v1/care-team", fhir)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == [
        {
            "name": "Dr. Heart",
            "kind": "practitioner",
            "practitioner_id": "dr-cardio",
            "roles": ["Cardiologist", "Consultant"],
            "care_teams": ["Cardiology", "Heart failure"],
        },
        {
            "name": "Morgan Ellis",
            "kind": "practitioner",
            "practitioner_id": "dr-ellis",
            "roles": ["Primary care"],
            "care_teams": ["Cardiology"],
        },
    ]
    # The team naming another patient was dropped, so the page is marked truncated.
    assert body["truncated"] is True
    assert "Ann Lee" not in response.text


async def test_practitioner_details_for_the_primary_care_provider() -> None:
    fhir = FhirStub(
        {
            f"Patient/{PATIENT}": _patient(
                {"reference": "Practitioner/dr-ellis", "display": "Dr. Ellis"}
            ),
            "Practitioner/dr-ellis": _DR_ELLIS,
        },
        roles=[
            {
                "resourceType": "PractitionerRole",
                "practitioner": {"reference": "Practitioner/dr-ellis"},
                "code": [{"text": "Physician"}],
                "specialty": [{"text": "Family medicine"}, {"text": "Family medicine"}],
                "organization": {"display": "Main St Clinic"},
                "location": [{"display": "Main St, Suite 2"}],
                "telecom": [{"system": "phone", "use": "work", "value": "555-0003"}],
            },
            {
                "resourceType": "PractitionerRole",
                "active": False,
                "practitioner": {"reference": "Practitioner/dr-ellis"},
                "specialty": [{"text": "Retired role"}],
            },
        ],
    )
    response = await fetch_with_grant("/v1/practitioners/dr-ellis", fhir)
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [
        {
            "name": "Morgan Ellis",
            "qualifications": ["MD"],
            "phone": "555-0002",
            "roles": [
                {
                    "role": "Physician",
                    "specialties": ["Family medicine"],
                    "organization": "Main St Clinic",
                    "locations": ["Main St, Suite 2"],
                    "phone": "555-0003",
                }
            ],
        }
    ]
    # Linked through primary care, so the care team was not searched.
    assert "CareTeam" not in fhir.paths


async def test_practitioner_details_for_a_care_team_member() -> None:
    fhir = FhirStub(
        {f"Patient/{PATIENT}": _patient(), "Practitioner/dr-cardio": _DR_ELLIS},
        teams=[_team(("Practitioner/dr-cardio", "Dr. Heart", "Cardiologist"))],
    )
    response = await fetch_with_grant("/v1/practitioners/dr-cardio", fhir)
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 1


async def test_practitioner_not_linked_to_the_patient_is_not_read() -> None:
    fhir = FhirStub(
        {f"Patient/{PATIENT}": _patient(), "Practitioner/dr-stranger": _DR_ELLIS},
        teams=[_team(("Practitioner/dr-old", "Dr. Old", "Oncologist"), status="inactive")],
    )
    response = await fetch_with_grant("/v1/practitioners/dr-stranger", fhir)
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "truncated": False, "count": 0}
    assert "Practitioner/dr-stranger" not in fhir.paths


async def test_practitioner_id_must_be_a_resource_id() -> None:
    fhir = FhirStub({})
    response = await fetch_with_grant("/v1/practitioners/bad%20id", fhir)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_practitioner"
    assert fhir.paths == []


async def test_mcp_care_team_and_practitioner_tools() -> None:
    fhir = FhirStub(
        {f"Patient/{PATIENT}": _patient(), "Practitioner/dr-cardio": _DR_ELLIS},
        teams=[_team(("Practitioner/dr-cardio", "Dr. Heart", "Cardiologist"))],
    )
    headers = {"accept": "application/json, text/event-stream"}

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = await client.post(
            "/mcp",
            headers={**headers, "authorization": f"Bearer {grant}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert response.status_code == 200, response.text
        return dict(response.json()["result"])

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=fhir)
        team = await call("get_care_team", {})
        details = await call("get_practitioner", {"practitioner_id": "dr-cardio"})
        invalid = await call("get_practitioner", {"practitioner_id": "../Patient"})
    assert team.get("isError") is not True
    assert team["structuredContent"]["items"][0]["practitioner_id"] == "dr-cardio"
    assert details["structuredContent"]["items"][0]["qualifications"] == ["MD"]
    assert invalid["isError"] is True
    assert "practitioner_id must be a FHIR resource id" in invalid["content"][0]["text"]
