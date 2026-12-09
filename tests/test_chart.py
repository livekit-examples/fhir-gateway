from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import respx

from fhir_gateway.app import create_app
from fhir_gateway.config import Settings
from fhir_gateway.scopes import DEFAULT_SCOPE, REQUIRED_READS
from fhir_gateway.storage import backend_from_settings
from tests.http_app import (
    default_token,
    fhir_base,
    open_app,
    service_headers,
    signed_in_grant,
)
from tests.support import DISCOVERY_URL, PATIENT, SMART, USER, bundle, days_ago, settings


async def test_active_medications_resolve_a_reference_and_keep_the_token_patient() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if (
            "/Medication/" in url
            and "/MedicationRequest" not in url
            and "/MedicationStatement" not in url
        ):
            return httpx.Response(
                200,
                json={
                    "resourceType": "Medication",
                    "id": "med-1",
                    "code": {
                        "text": "Lisinopril",
                        "coding": [
                            {
                                "system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                                "code": "29046",
                                "display": "lisinopril",
                            }
                        ],
                    },
                },
            )
        if "MedicationRequest" in url:
            assert f"patient={PATIENT}" in url
            assert "someone-else" not in url
            return httpx.Response(
                200,
                json=bundle(
                    [
                        {
                            "resourceType": "MedicationRequest",
                            "id": "order-1",
                            "status": "active",
                            "medicationReference": {"reference": "Medication/med-1"},
                            "dosageInstruction": [{"text": "10 mg daily"}],
                            "requester": {"display": "Dr. Adler"},
                            "authoredOn": "2024-01-15",
                            "subject": {"reference": f"Patient/{PATIENT}"},
                        },
                        {
                            "resourceType": "MedicationRequest",
                            "id": "order-other",
                            "status": "active",
                            "medicationCodeableConcept": {"text": "ShouldNotAppear"},
                            "subject": {"reference": "Patient/someone-else"},
                        },
                    ]
                ),
            )
        return httpx.Response(404, json={})

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.get(
            "/v1/medications",
            headers={"authorization": f"Bearer {grant}"},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 1
    assert body["items"][0]["name"] == "Lisinopril"
    assert body["items"][0]["dosage"] == "10 mg daily"
    assert body["items"][0]["prescriber"] == "Dr. Adler"
    assert body["items"][0]["start"] == "2024-01-15"
    assert body["items"][0]["source"] == "MedicationRequest"
    # Codes come from the referenced Medication, labeled with their system.
    assert body["items"][0]["codes"] == [
        {"system": "RxNorm", "code": "29046", "display": "lisinopril"}
    ]
    assert PATIENT not in response.text
    assert "ShouldNotAppear" not in response.text


async def test_active_medications_fall_back_to_statements() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if "MedicationStatement" in url:
            return httpx.Response(
                200,
                json=bundle(
                    [
                        {
                            "resourceType": "MedicationStatement",
                            "id": "stmt-1",
                            "status": "active",
                            "medicationCodeableConcept": {"text": "Ibuprofen"},
                            "dosage": [],
                            "subject": {"reference": f"Patient/{PATIENT}"},
                        }
                    ]
                ),
            )
        if "MedicationRequest" in url:
            return httpx.Response(200, json=bundle([]))
        return httpx.Response(404, json={})

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.get(
            "/v1/medications",
            headers={"authorization": f"Bearer {grant}"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["name"] == "Ibuprofen"
    assert response.json()["items"][0]["source"] == "MedicationStatement"
    assert any("MedicationStatement" in url for url in seen)


def _stamp(days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def test_upcoming_appointments_are_sorted_and_bounded() -> None:
    soon = _stamp(2)
    later = _stamp(10)

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert f"patient={PATIENT}" in url
        return httpx.Response(
            200,
            json=bundle(
                [
                    {
                        "resourceType": "Appointment",
                        "id": "later",
                        "status": "booked",
                        "start": later,
                        "end": later,
                        "appointmentType": {"text": "Follow-up"},
                        "participant": [
                            {
                                "actor": {
                                    "reference": "Practitioner/dr-1",
                                    "display": "Dr. Adler",
                                }
                            },
                            {
                                "actor": {
                                    "reference": "Location/clinic",
                                    "display": "North Clinic",
                                }
                            },
                            {"actor": {"reference": f"Patient/{PATIENT}"}},
                        ],
                    },
                    {
                        "resourceType": "Appointment",
                        "id": "soon",
                        "status": "pending",
                        "start": soon,
                        "end": soon,
                        "serviceType": [{"text": "Lab draw"}],
                        "participant": [],
                    },
                    {
                        "resourceType": "Appointment",
                        "id": "done",
                        "status": "fulfilled",
                        "start": _stamp(1),
                        "participant": [],
                    },
                    {
                        "resourceType": "Appointment",
                        "id": "far",
                        "status": "booked",
                        "start": _stamp(40),
                        "participant": [],
                    },
                    {
                        "resourceType": "Appointment",
                        "id": "other",
                        "status": "booked",
                        "start": _stamp(3),
                        "subject": {"reference": "Patient/someone-else"},
                    },
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.get(
            "/v1/appointments",
            headers={"authorization": f"Bearer {grant}"},
            params={"days": 30, "limit": 10},
        )
        rejected = await client.get(
            "/v1/appointments",
            headers={"authorization": f"Bearer {grant}"},
            params={"patient": "someone-else"},
        )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == ["soon", "later"]
    assert items[0]["service"] == "Lab draw"
    assert items[1]["practitioner"] == "Dr. Adler"
    assert items[1]["location"] == "North Clinic"
    assert items[1]["service"] == "Follow-up"
    assert PATIENT not in response.text
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "patient_not_allowed"


async def _authorize_scope(config: Settings) -> list[str]:
    app = create_app(config, backend=backend_from_settings(config))
    with respx.mock(assert_all_called=False) as mock:
        mock.get(DISCOVERY_URL).respond(200, json=SMART)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                started = await client.get(
                    "/auth/start",
                    params={"user_id": USER},
                    headers=service_headers(config),
                )
    assert started.status_code == 302, started.text
    return parse_qs(urlparse(started.headers["location"]).query)["scope"][0].split()


async def test_default_scope_is_only_what_the_gateway_reads() -> None:
    # SMART advertises patient/*.rs; the gateway must not ask for the whole record.
    scope = await _authorize_scope(settings(smart_scope=None))
    assert sorted(scope) == sorted(DEFAULT_SCOPE.split())
    assert not any("*" in part for part in scope)
    for read in REQUIRED_READS:
        assert read in scope


async def test_smart_scope_override_is_requested_exactly() -> None:
    # An EHR can refuse a whole sign-in over one scope its app wasn't granted (athena).
    scope = await _authorize_scope(
        settings(smart_scope="launch/patient openid offline_access patient/Patient.read")
    )
    assert scope == ["launch/patient", "openid", "offline_access", "patient/Patient.read"]


def _coding(code: str) -> dict[str, object]:
    return {"coding": [{"code": code}]}


async def test_allergies_skip_resolved_inactive_and_refuted() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert "AllergyIntolerance" in url
        assert f"patient={PATIENT}" in url
        assert "someone-else" not in url
        return httpx.Response(
            200,
            json=bundle(
                [
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "alg-1",
                        "clinicalStatus": _coding("active"),
                        "verificationStatus": _coding("confirmed"),
                        "code": {"text": "Penicillin"},
                        "criticality": "high",
                        "onsetDateTime": "2018-05-01",
                        "reaction": [
                            {
                                "manifestation": [{"text": "Hives"}],
                                "severity": "moderate",
                            }
                        ],
                        "patient": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "resolved",
                        "clinicalStatus": _coding("resolved"),
                        "code": {"text": "ResolvedAllergy"},
                        "patient": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "inactive",
                        "clinicalStatus": _coding("inactive"),
                        "code": {"text": "InactiveAllergy"},
                        "patient": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "error",
                        "clinicalStatus": _coding("active"),
                        "verificationStatus": _coding("entered-in-error"),
                        "code": {"text": "ErrorAllergy"},
                        "patient": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "refuted",
                        "verificationStatus": _coding("refuted"),
                        "code": {"text": "RefutedAllergy"},
                        "patient": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "recorded",
                        "code": {"text": "Latex"},
                        "recordedDate": "2020-02-02",
                        "patient": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "AllergyIntolerance",
                        "id": "other",
                        "clinicalStatus": _coding("active"),
                        "code": {"text": "ShouldNotAppear"},
                        "patient": {"reference": "Patient/someone-else"},
                    },
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.get(
            "/v1/allergies",
            headers={"authorization": f"Bearer {grant}"},
        )
        rejected = await client.get(
            "/v1/allergies",
            headers={"authorization": f"Bearer {grant}"},
            params={"patient": "someone-else"},
        )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == ["alg-1", "recorded"]
    assert items[0]["substance"] == "Penicillin"
    assert items[0]["criticality"] == "high"
    assert items[0]["onset"] == "2018-05-01"
    assert items[0]["reactions"] == [{"manifestation": "Hives", "severity": "moderate"}]
    assert items[1]["substance"] == "Latex"
    assert items[1]["onset"] == "2020-02-02"
    assert "ShouldNotAppear" not in response.text
    assert "ResolvedAllergy" not in response.text
    assert PATIENT not in response.text
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "patient_not_allowed"


async def test_active_conditions_prefer_the_problem_list_and_fall_back() -> None:
    calls: list[str] = []

    def prefer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        assert f"patient={PATIENT}" in url
        assert "clinical-status=active" in url
        return httpx.Response(
            200,
            json=bundle(
                [
                    {
                        "resourceType": "Condition",
                        "id": "problem",
                        "clinicalStatus": _coding("active"),
                        "category": [_coding("problem-list-item")],
                        "code": {
                            "text": "Hypertension",
                            "coding": [{"code": "I10", "display": "Essential hypertension"}],
                        },
                        "onsetDateTime": "2019-04-01",
                        "recordedDate": "2019-04-02",
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "Condition",
                        "id": "visit",
                        "clinicalStatus": _coding("active"),
                        "category": [_coding("encounter-diagnosis")],
                        "code": {"text": "EncounterOnly"},
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "Condition",
                        "id": "resolved",
                        "clinicalStatus": _coding("resolved"),
                        "category": [_coding("problem-list-item")],
                        "code": {"text": "OldProblem"},
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    },
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=prefer)
        response = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {grant}"},
        )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == ["problem"]
    assert items[0]["name"] == "Hypertension"
    assert items[0]["codes"] == [{"code": "I10", "display": "Essential hypertension"}]
    assert items[0]["onset"] == "2019-04-01"
    assert items[0]["recorded"] == "2019-04-02"
    assert "EncounterOnly" not in response.text
    assert len(calls) == 1
    assert "category=problem-list-item" in calls[0]

    fallback_calls: list[str] = []

    def unsupported(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        fallback_calls.append(url)
        if "category=" in url:
            return httpx.Response(400, json={"resourceType": "OperationOutcome"})
        return httpx.Response(
            200,
            json=bundle(
                [
                    {
                        "resourceType": "Condition",
                        "id": "active-1",
                        "clinicalStatus": _coding("active"),
                        "category": [_coding("encounter-diagnosis")],
                        "code": {"text": "Asthma", "coding": [{"code": "J45"}]},
                        "recordedDate": "2021-01-01",
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    }
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=unsupported)
        response = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {grant}"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["name"] == "Asthma"
    assert response.json()["items"][0]["codes"] == [{"code": "J45"}]
    assert len(fallback_calls) == 2
    assert "category=" not in fallback_calls[1]

    # A server that accepts the category filter but keeps no problem list (Synthea,
    # and many EHRs) returns nothing for it. Fall back to all active conditions.
    empty_calls: list[str] = []

    def no_problem_list(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        empty_calls.append(url)
        if "category=" in url:
            return httpx.Response(200, json=bundle([]))
        return httpx.Response(
            200,
            json=bundle(
                [
                    {
                        "resourceType": "Condition",
                        "id": "visit-dx",
                        "clinicalStatus": _coding("active"),
                        "category": [_coding("encounter-diagnosis")],
                        "code": {"text": "Hypertension"},
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    }
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=no_problem_list)
        response = await client.get(
            "/v1/conditions",
            headers={"authorization": f"Bearer {grant}"},
        )
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == ["visit-dx"]
    assert len(empty_calls) == 2
    assert "category=problem-list-item" in empty_calls[0]
    assert "category=" not in empty_calls[1]


async def test_recent_labs_group_panels_without_extra_reads() -> None:
    urls: list[str] = []
    glucose = days_ago(1)
    panel_date = days_ago(2)
    wbc_date = days_ago(2)
    old = days_ago(40)

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        urls.append(url)
        assert "Observation" in url
        assert "category=laboratory" in url
        assert f"patient={PATIENT}" in url
        assert "/Observation/" not in url
        return httpx.Response(
            200,
            json=bundle(
                [
                    {
                        "resourceType": "Observation",
                        "id": "panel",
                        "code": {"text": "CBC"},
                        "effectiveDateTime": panel_date,
                        "subject": {"reference": f"Patient/{PATIENT}"},
                        "hasMember": [
                            {"reference": "Observation/wbc"},
                            {"reference": "Observation/missing", "display": "Platelets"},
                            *({"reference": f"Observation/extra-{index}"} for index in range(12)),
                        ],
                    },
                    {
                        "resourceType": "Observation",
                        "id": "wbc",
                        "code": {"text": "WBC"},
                        "valueQuantity": {"value": 12.4, "unit": "10*3/uL"},
                        "referenceRange": [
                            {
                                "low": {"value": 4.0, "unit": "10*3/uL"},
                                "high": {"value": 11.0, "unit": "10*3/uL"},
                            }
                        ],
                        "interpretation": [{"coding": [{"code": "H", "display": "High"}]}],
                        "effectiveDateTime": wbc_date,
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "Observation",
                        "id": "glucose",
                        "code": {"text": "Glucose"},
                        "valueString": "Positive",
                        "effectiveDateTime": glucose,
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "Observation",
                        "id": "old",
                        "code": {"text": "OldLab"},
                        "valueQuantity": {"value": 1, "unit": "mg/dL"},
                        "effectiveDateTime": old,
                        "subject": {"reference": f"Patient/{PATIENT}"},
                    },
                    {
                        "resourceType": "Observation",
                        "id": "other",
                        "code": {"text": "ShouldNotAppear"},
                        "valueString": "nope",
                        "effectiveDateTime": glucose,
                        "subject": {"reference": "Patient/someone-else"},
                    },
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        bounded = await client.get(
            "/v1/labs",
            headers={"authorization": f"Bearer {grant}"},
            params={"days": 30, "limit": 20},
        )
        bounded_urls = list(urls)
        urls.clear()
        open_window = await client.get(
            "/v1/labs",
            headers={"authorization": f"Bearer {grant}"},
        )
        rejected = await client.get(
            "/v1/labs",
            headers={"authorization": f"Bearer {grant}"},
            params={"patient": "someone-else"},
        )
        invalid = await client.get(
            "/v1/labs",
            headers={"authorization": f"Bearer {grant}"},
            params={"limit": 0},
        )
    assert bounded.status_code == 200, bounded.text
    body = bounded.json()
    assert [item["id"] for item in body["items"]] == ["glucose", "panel"]
    assert body["truncated"] is True
    assert "OldLab" not in bounded.text
    assert "ShouldNotAppear" not in bounded.text
    assert PATIENT not in bounded.text
    assert body["items"][0]["value"] == "Positive"
    panel = body["items"][1]
    assert panel["name"] == "CBC"
    assert panel["members_truncated"] is True
    assert [member.get("name") for member in panel["members"]] == ["WBC", "Platelets"]
    wbc = panel["members"][0]
    assert wbc["name"] == "WBC"
    assert wbc["value"] == "12.4"
    assert wbc["unit"] == "10*3/uL"
    assert wbc["reference_range"] == "4-11 10*3/uL"
    assert wbc["interpretation"] == "High"
    assert wbc["abnormal"] is True
    assert panel["members"][1] == {"name": "Platelets"}
    assert bounded_urls
    assert all("date=ge" in url and "_sort=-date" in url for url in bounded_urls)
    assert all("/Observation/" not in url for url in bounded_urls)
    assert open_window.status_code == 200, open_window.text
    assert any(item["id"] == "old" for item in open_window.json()["items"])
    assert urls
    assert "date=ge" not in urls[-1]
    assert "_sort=-date" in urls[-1]
    assert rejected.status_code == 400
    assert invalid.status_code == 400
    assert invalid.json()["error"] == "invalid_window"


async def test_patient_reads_the_token_patient_and_keeps_only_identity_fields() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "resourceType": "Patient",
                "id": PATIENT,
                "identifier": [
                    {"system": "urn:ssn", "value": "SSN-PHI-1"},
                    {
                        "type": {"coding": [{"code": "MR"}]},
                        "system": "urn:mrn",
                        "value": "MRN-PHI-1",
                    },
                ],
                "name": [
                    {"use": "old", "given": ["Former"], "family": "Name"},
                    {"use": "usual", "given": ["Annie"]},
                    {"use": "official", "given": ["Ann", "Marie"], "family": "Lee"},
                ],
                "birthDate": "1970-04-02",
                "gender": "female",
                "address": [
                    {"use": "old", "city": "Shelbyville"},
                    {
                        "use": "home",
                        "line": ["1 Main St"],
                        "city": "Springfield",
                        "state": "MA",
                        "postalCode": "01101",
                    },
                ],
                "telecom": [
                    {"system": "email", "value": "ann@example.test"},
                    {"system": "phone", "use": "work", "value": "555-0199"},
                    {"system": "phone", "use": "mobile", "value": "555-0100"},
                ],
            },
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.get("/v1/patient", headers={"authorization": f"Bearer {grant}"})
        rejected = await client.get(
            "/v1/patient",
            headers={"authorization": f"Bearer {grant}"},
            params={"patient": "someone-else"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [
        {
            "name": "Ann Marie Lee",
            "birth_date": "1970-04-02",
            "sex": "female",
            "mrn": "MRN-PHI-1",
            "address": "1 Main St, Springfield, MA 01101",
            "phone": "555-0100",
        }
    ]
    assert seen == [f"{fhir_base()}/Patient/{PATIENT}"]
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "patient_not_allowed"


async def test_patient_returns_nothing_for_another_patient_resource() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"resourceType": "Patient", "id": "someone-else", "name": [{"text": "X"}]}
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.get("/v1/patient", headers={"authorization": f"Bearer {grant}"})
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "truncated": False, "count": 0}


async def test_past_appointments_go_back_without_a_window_and_keep_their_status() -> None:
    seen: list[httpx.Request] = []

    def appointment(identifier: str, status: str, days: int, **extra: object) -> dict[str, object]:
        return {
            "resourceType": "Appointment",
            "id": identifier,
            "status": status,
            "start": _stamp(days),
            "participant": [{"actor": {"reference": f"Patient/{PATIENT}"}}],
            **extra,
        }

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=bundle(
                [
                    appointment(
                        "visit-2023", "fulfilled", -1100, serviceType=[{"text": "Physical"}]
                    ),
                    appointment("missed", "noshow", -30),
                    appointment("cancelled", "cancelled", -10),
                    appointment("never-updated", "booked", -5),
                    appointment("mistake", "entered-in-error", -3),
                    appointment("request", "proposed", -2),
                    appointment("tomorrow", "booked", 1),
                    {
                        **appointment("other", "fulfilled", -4),
                        "subject": {"reference": "Patient/someone-else"},
                    },
                ]
            ),
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        headers = {"authorization": f"Bearer {grant}"}
        mock.get(url__startswith=f"{fhir_base()}/Appointment").mock(side_effect=respond)
        everything = await client.get("/v1/appointments/past", headers=headers)
        recent = await client.get("/v1/appointments/past?days=60&limit=2", headers=headers)
        too_far = await client.get("/v1/appointments/past?days=3651", headers=headers)
    assert everything.status_code == 200, everything.text
    items = everything.json()["items"]
    assert [(i["id"], i["status"]) for i in items] == [
        ("never-updated", "booked"),
        ("cancelled", "cancelled"),
        ("missed", "noshow"),
        ("visit-2023", "fulfilled"),
    ]
    assert items[-1]["service"] == "Physical"
    first = seen[0].url.params
    assert first.get_list("date")[0].startswith("lt")
    assert len(first.get_list("date")) == 1
    assert first["_sort"] == "-date"
    assert [i["id"] for i in recent.json()["items"]] == ["never-updated", "cancelled"]
    assert recent.json()["truncated"] is True
    assert seen[1].url.params.get_list("date")[0].startswith("ge")
    assert too_far.status_code == 400
    assert too_far.json()["error"] == "invalid_window"


async def test_a_read_the_ehr_refuses_is_not_permitted() -> None:
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=f"{fhir_base()}/Encounter").mock(
            return_value=httpx.Response(403, json={"resourceType": "OperationOutcome"})
        )
        refused = await client.get("/v1/encounters", headers={"authorization": f"Bearer {grant}"})
    assert refused.status_code == 403
    assert refused.json() == {"error": "not_permitted"}
