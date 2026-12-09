"""Care plans, diagnostic reports, immunizations, and procedures."""

from __future__ import annotations

from typing import Any

import httpx

from tests.http_app import default_token, fetch_with_grant, fhir_base, open_app, signed_in_grant
from tests.support import PATIENT, bundle, days_ago


def _mine(resource: dict[str, Any], key: str = "subject") -> dict[str, Any]:
    return {**resource, key: {"reference": f"Patient/{PATIENT}"}}


async def _get(
    resource_type: str, resources: list[dict[str, Any]], path: str, **params: Any
) -> tuple[httpx.Response, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path.endswith(f"/{resource_type}")
        assert request.url.params["patient"] == PATIENT
        return httpx.Response(200, json=bundle(resources))

    return await fetch_with_grant(path, respond, params=params), seen


async def test_care_plans_keep_active_plans() -> None:
    plans = [
        _mine(
            {
                "resourceType": "CarePlan",
                "id": "plan-1",
                "status": "active",
                "category": [{"text": "Hyperlipidemia clinical management plan"}],
                "description": "Lower LDL",
                "period": {"start": "2024-01-01"},
                "addresses": [{"reference": "Condition/c1", "display": "Hyperlipidemia"}],
                "activity": [
                    {
                        "detail": {
                            "code": {"text": "Low salt diet education"},
                            "status": "completed",
                        }
                    },
                    {"detail": {"description": "Walk daily", "status": "in-progress"}},
                    {"detail": {"description": "Walk daily", "status": "in-progress"}},
                    {"reference": {"display": "Statin order"}},
                    {"detail": {}},
                ],
            }
        ),
        _mine({"resourceType": "CarePlan", "id": "plan-old", "status": "completed"}),
        {
            "resourceType": "CarePlan",
            "id": "plan-other",
            "status": "active",
            "subject": {"reference": "Patient/someone-else"},
        },
    ]
    response, seen = await _get("CarePlan", plans, "/v1/care-plans")
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [
        {
            "id": "plan-1",
            "title": "Hyperlipidemia clinical management plan",
            "description": "Lower LDL",
            "start": "2024-01-01",
            "addresses": ["Hyperlipidemia"],
            "activities": [
                {"name": "Low salt diet education", "status": "completed"},
                {"name": "Walk daily", "status": "in-progress"},
                {"name": "Statin order"},
            ],
        }
    ]
    assert seen[0].url.params["status"] == "active"


async def test_diagnostic_reports_newest_first_listing_attachments_without_their_data() -> None:
    reports = [
        _mine(
            {
                "resourceType": "DiagnosticReport",
                "id": "older",
                "status": "final",
                "code": {"text": "Lipid panel"},
                "effectiveDateTime": days_ago(30),
            }
        ),
        _mine(
            {
                "resourceType": "DiagnosticReport",
                "id": "newer",
                "status": "final",
                "code": {"text": "Chest X-ray"},
                "category": [{"coding": [{"code": "RAD", "display": "Radiology"}]}],
                "effectiveDateTime": days_ago(2),
                "performer": [{"display": "Main St Imaging"}],
                "resultsInterpreter": [{"display": "Dr. Okafor"}],
                "conclusion": "No acute findings.",
                "result": [{"display": "Impression"}, {"reference": "Observation/x"}],
                "presentedForm": [
                    {
                        "contentType": "application/pdf",
                        "title": "Report",
                        "data": "UEhJLXJlcG9ydA==",
                    }
                ],
            }
        ),
        _mine(
            {
                "resourceType": "DiagnosticReport",
                "id": "cancelled",
                "status": "cancelled",
                "effectiveDateTime": days_ago(1),
            }
        ),
        _mine(
            {
                "resourceType": "DiagnosticReport",
                "id": "too-old",
                "status": "final",
                "effectiveDateTime": days_ago(200),
            }
        ),
    ]
    response, seen = await _get("DiagnosticReport", reports, "/v1/reports", days=90)
    assert response.status_code == 200, response.text
    body = response.json()
    # Cancelled and out-of-window reports are dropped, even when the server returns them.
    assert [item["id"] for item in body["items"]] == ["newer", "older"]
    assert body["items"][0] == {
        "id": "newer",
        "name": "Chest X-ray",
        "category": "Radiology",
        "status": "final",
        "date": reports[1]["effectiveDateTime"],
        "performer": "Main St Imaging",
        "interpreter": "Dr. Okafor",
        "conclusion": "No acute findings.",
        "results": ["Impression"],
        "attachments": [{"index": 0, "content_type": "application/pdf", "title": "Report"}],
    }
    assert "UEhJ" not in response.text
    assert seen[0].url.params["_sort"] == "-date"
    assert seen[0].url.params["date"].startswith("ge")


async def test_immunizations_keep_completed_doses() -> None:
    doses = [
        _mine(
            {
                "resourceType": "Immunization",
                "id": "flu",
                "status": "completed",
                "vaccineCode": {
                    "coding": [{"system": "http://hl7.org/fhir/sid/cvx", "code": "141"}],
                    "text": "Influenza",
                },
                "occurrenceDateTime": "2025-10-01",
                "protocolApplied": [{"doseNumberPositiveInt": 2}],
            },
            key="patient",
        ),
        _mine(
            {
                "resourceType": "Immunization",
                "id": "refused",
                "status": "not-done",
                "vaccineCode": {"text": "Shingles"},
                "occurrenceDateTime": "2025-11-01",
            },
            key="patient",
        ),
        {
            "resourceType": "Immunization",
            "id": "other",
            "status": "completed",
            "vaccineCode": {"text": "ShouldNotAppear"},
            "patient": {"reference": "Patient/someone-else"},
        },
    ]
    response, _seen = await _get("Immunization", doses, "/v1/immunizations")
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [
        {
            "id": "flu",
            "name": "Influenza",
            "codes": [{"system": "CVX", "code": "141"}],
            "date": "2025-10-01",
            "dose": "2",
        }
    ]


async def test_procedures_keep_completed_and_in_progress() -> None:
    entries = [
        _mine(
            {
                "resourceType": "Procedure",
                "id": "xray",
                "status": "completed",
                "code": {"text": "Chest X-ray"},
                "performedDateTime": "2024-11-01",
                "reasonCode": [{"text": "Persistent cough"}],
                "reasonReference": [{"display": "Bronchitis"}],
                "performer": [{"actor": {"display": "Dr. Lee"}}],
                "bodySite": [{"text": "Chest"}],
            }
        ),
        _mine(
            {
                "resourceType": "Procedure",
                "id": "therapy",
                "status": "in-progress",
                "code": {"text": "Physical therapy"},
                "performedPeriod": {"start": "2025-01-05"},
            }
        ),
        _mine({"resourceType": "Procedure", "id": "planned", "status": "preparation"}),
    ]
    response, _seen = await _get("Procedure", entries, "/v1/procedures")
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [
        {
            "id": "therapy",
            "name": "Physical therapy",
            "status": "in-progress",
            "date": "2025-01-05",
        },
        {
            "id": "xray",
            "name": "Chest X-ray",
            "status": "completed",
            "date": "2024-11-01",
            "reasons": ["Persistent cough", "Bronchitis"],
            "performers": ["Dr. Lee"],
            "body_site": "Chest",
        },
    ]


async def test_history_reads_reject_an_out_of_range_window() -> None:
    for path, params in (
        ("/v1/reports", {"days": 0}),
        ("/v1/immunizations", {"limit": 51}),
        ("/v1/procedures", {"limit": 0}),
    ):
        response, seen = await _get("Procedure", [], path, **params)
        assert response.status_code == 400, path
        assert response.json()["error"] == "invalid_window"
        assert seen == []


async def test_mcp_history_tools() -> None:
    dose = _mine(
        {
            "resourceType": "Immunization",
            "status": "completed",
            "vaccineCode": {"text": "Influenza"},
            "occurrenceDateTime": "2025-10-01",
        },
        key="patient",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        found = [dose] if request.url.path.endswith("/Immunization") else []
        return httpx.Response(200, json=bundle(found))

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        headers = {
            "accept": "application/json, text/event-stream",
            "authorization": f"Bearer {grant}",
        }
        results: dict[str, Any] = {}
        for name in (
            "get_care_plans",
            "get_diagnostic_reports",
            "get_immunizations",
            "get_procedures",
        ):
            response = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": {}},
                },
            )
            assert response.status_code == 200, response.text
            results[name] = response.json()["result"]
    for name, result in results.items():
        assert result.get("isError") is not True, name
    assert results["get_immunizations"]["structuredContent"]["items"][0]["name"] == "Influenza"


async def test_encounters_go_back_without_a_window_and_skip_planned_and_cancelled() -> None:
    def visit(identifier: str, status: str, days: int, **extra: Any) -> dict[str, Any]:
        return _mine({"resourceType": "Encounter", "id": identifier, "status": status,
                      "period": {"start": days_ago(days)}, **extra})  # fmt: skip

    entries = [
        visit(
            "office-2023",
            "finished",
            1100,
            type=[{"text": "Office visit"}],
            **{"class": {"code": "AMB", "display": "ambulatory"}},
            reasonCode=[{"text": "Annual physical"}],
            diagnosis=[{"condition": {"display": "Hypertension"}}],
            participant=[{"individual": {"display": "Dr. Lee"}}],
            location=[{"location": {"display": "North Clinic"}}],
            serviceProvider={"display": "Main Health"},
        ),
        visit("stay", "in-progress", 2),
        visit("planned", "planned", 1),
        visit("cancelled", "cancelled", 5),
        visit("mistake", "entered-in-error", 6),
    ]
    response, seen = await _get("Encounter", entries, "/v1/encounters")
    windowed, seen_windowed = await _get("Encounter", entries, "/v1/encounters", days=30)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == ["stay", "office-2023"]
    assert items[1] == {
        "id": "office-2023",
        "type": "Office visit",
        "encounter_class": "ambulatory",
        "status": "finished",
        "start": entries[0]["period"]["start"],
        "reasons": ["Annual physical"],
        "diagnoses": ["Hypertension"],
        "practitioners": ["Dr. Lee"],
        "locations": ["North Clinic"],
        "organization": "Main Health",
    }
    assert "date" not in seen[0].url.params
    assert [item["id"] for item in windowed.json()["items"]] == ["stay"]
    assert seen_windowed[0].url.params["date"].startswith("ge")


async def test_mcp_lists_days_and_limit_on_the_lookback_tools() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        grant = await signed_in_grant(client)
        listed = await client.post(
            "/mcp",
            headers={
                "accept": "application/json, text/event-stream",
                "authorization": f"Bearer {grant}",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
    tools = {tool["name"]: tool for tool in listed.json()["result"]["tools"]}
    for name in ("get_encounters", "get_past_appointments"):
        properties = tools[name]["inputSchema"]["properties"]
        assert set(properties) == {"days", "limit"}, name
        assert "3650" in tools[name]["description"]
