"""MCP auth and the chart tools, over streamable HTTP."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from fhir_gateway.grants import issue_grant
from tests.http_app import default_token, fhir_base, open_app, signed_in_grant
from tests.support import USER, settings

_ACCEPT = "application/json, text/event-stream"


def _rpc(method: str, params: dict[str, Any], *, request_id: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def _headers(grant: str | None) -> dict[str, str]:
    headers = {"accept": _ACCEPT, "content-type": "application/json"}
    if grant is not None:
        headers["authorization"] = f"Bearer {grant}"
    return headers


async def _post(
    client: httpx.AsyncClient,
    grant: str | None,
    method: str,
    params: dict[str, Any],
) -> httpx.Response:
    return await client.post("/mcp", headers=_headers(grant), json=_rpc(method, params))


async def test_mcp_rejects_a_missing_expired_or_wrong_audience_grant() -> None:
    async with open_app(token=default_token()) as (client, _app, _mock):
        missing = await _post(
            client,
            None,
            "tools/call",
            {"name": "get_active_medications", "arguments": {}},
        )
        expired = await _post(
            client,
            issue_grant(settings(), USER, now=datetime.now(UTC) - timedelta(hours=1))[0],
            "tools/call",
            {"name": "get_active_medications", "arguments": {}},
        )
        wrong = await _post(
            client,
            issue_grant(settings(grant_audience="other-service"), USER)[0],
            "tools/call",
            {"name": "get_active_medications", "arguments": {}},
        )
    # RFC 6750: no credentials gets a bare challenge; bad credentials get invalid_token.
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"].startswith("Bearer")
    for response in (expired, wrong):
        assert response.status_code == 401
        assert response.json()["error"] == "invalid_token"


async def test_mcp_lists_tools_and_reads_medications_for_the_grant() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "Appointment" in url:
            return httpx.Response(
                200, json={"resourceType": "Bundle", "type": "searchset", "entry": []}
            )
        if "MedicationRequest" in url:
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "type": "searchset",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "MedicationRequest",
                                "id": "order-1",
                                "status": "active",
                                "medicationCodeableConcept": {"text": "Lisinopril"},
                                "subject": {"reference": "Patient/pt-PHI-77"},
                            }
                        }
                    ],
                },
            )
        return httpx.Response(404, json={})

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        listed = await _post(client, grant, "tools/list", {})
        called = await _post(
            client,
            grant,
            "tools/call",
            {"name": "get_active_medications", "arguments": {}},
        )
        appointments = await _post(
            client,
            grant,
            "tools/call",
            {"name": "get_upcoming_appointments", "arguments": {"days": 30, "limit": 10}},
        )
    assert listed.status_code == 200, listed.text
    names = [tool["name"] for tool in listed.json()["result"]["tools"]]
    assert "get_patient" in names
    assert "get_active_medications" in names
    assert "get_upcoming_appointments" in names
    assert "get_allergies" in names
    assert "get_active_conditions" in names
    assert "get_labs" in names
    labs_tool = next(
        tool for tool in listed.json()["result"]["tools"] if tool["name"] == "get_labs"
    )
    assert "limit" in labs_tool["inputSchema"]["properties"]
    assert "days" in labs_tool["inputSchema"]["properties"]
    assert "patient" not in labs_tool["inputSchema"]["properties"]
    allergy_tool = next(
        tool for tool in listed.json()["result"]["tools"] if tool["name"] == "get_allergies"
    )
    assert "patient" not in allergy_tool["inputSchema"].get("properties", {})
    appointment_tool = next(
        tool
        for tool in listed.json()["result"]["tools"]
        if tool["name"] == "get_upcoming_appointments"
    )
    assert "days" in appointment_tool["inputSchema"]["properties"]
    assert "limit" in appointment_tool["inputSchema"]["properties"]
    assert "patient" not in appointment_tool["inputSchema"]["properties"]
    assert called.status_code == 200, called.text
    assert "Lisinopril" in called.text
    assert called.json()["result"].get("isError") is not True
    # No appointments were mocked; an empty list is still a successful tool result.
    assert appointments.status_code == 200, appointments.text


async def test_mcp_calls_allergies_conditions_and_labs() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "AllergyIntolerance" in url:
            resource = {
                "resourceType": "AllergyIntolerance",
                "id": "alg-1",
                "clinicalStatus": {"coding": [{"code": "active"}]},
                "code": {"text": "Penicillin"},
                "patient": {"reference": "Patient/pt-PHI-77"},
            }
        elif "Condition" in url:
            if "category=" in url:
                return httpx.Response(400, json={"resourceType": "OperationOutcome"})
            resource = {
                "resourceType": "Condition",
                "id": "cond-1",
                "clinicalStatus": {"coding": [{"code": "active"}]},
                "code": {"text": "Asthma"},
                "subject": {"reference": "Patient/pt-PHI-77"},
            }
        elif "Observation" in url:
            resource = {
                "resourceType": "Observation",
                "id": "lab-1",
                "code": {"text": "Glucose"},
                "valueQuantity": {"value": 90, "unit": "mg/dL"},
                "effectiveDateTime": "2026-11-01T00:00:00Z",
                "subject": {"reference": "Patient/pt-PHI-77"},
            }
        else:
            return httpx.Response(404, json={})
        return httpx.Response(
            200,
            json={"resourceType": "Bundle", "type": "searchset", "entry": [{"resource": resource}]},
        )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        allergies = await _post(
            client, grant, "tools/call", {"name": "get_allergies", "arguments": {}}
        )
        conditions = await _post(
            client, grant, "tools/call", {"name": "get_active_conditions", "arguments": {}}
        )
        labs = await _post(
            client,
            grant,
            "tools/call",
            {"name": "get_labs", "arguments": {"limit": 5}},
        )
    assert allergies.status_code == 200, allergies.text
    assert allergies.json()["result"].get("isError") is not True
    assert "Penicillin" in allergies.text
    assert conditions.status_code == 200, conditions.text
    assert "Asthma" in conditions.text
    assert labs.status_code == 200, labs.text
    assert "Glucose" in labs.text
    assert "pt-PHI" not in allergies.text


async def test_mcp_reconnect_needed_is_a_tool_error() -> None:
    async with open_app(token=default_token()) as (client, app, _mock):
        grant = await signed_in_grant(client)
        await app.state.ctx.backend.tokens.delete(USER)
        called = await _post(
            client,
            grant,
            "tools/call",
            {"name": "get_active_medications", "arguments": {}},
        )
    assert called.status_code == 200, called.text
    result = called.json()["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "reconnect_needed" in text
    assert "pt-PHI" not in text


async def test_mcp_tools_treat_null_arguments_as_their_defaults() -> None:
    # Models often send null for an optional argument instead of leaving it out.
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"resourceType": "Bundle", "type": "searchset"})

    calls = {
        "get_upcoming_appointments": {"days": None, "limit": None},
        "get_past_appointments": {"days": None, "limit": None},
        "get_encounters": {"days": None, "limit": None},
        "get_labs": {"limit": None, "days": None},
        "get_diagnostic_reports": {"limit": None, "days": None},
        "get_immunizations": {"limit": None},
        "get_procedures": {"limit": None, "days": None},
    }
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        results = {
            name: (
                await _post(client, grant, "tools/call", {"name": name, "arguments": arguments})
            ).json()["result"]
            for name, arguments in calls.items()
        }
    for name, result in results.items():
        assert result.get("isError") is not True, (name, result)


async def test_mcp_a_read_the_ehr_refuses_is_not_permitted() -> None:
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=f"{fhir_base()}/Encounter").mock(
            return_value=httpx.Response(403, json={"resourceType": "OperationOutcome"})
        )
        called = await _post(
            client, grant, "tools/call", {"name": "get_encounters", "arguments": {}}
        )
    result = called.json()["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith("not_permitted:")


async def test_mcp_bad_arguments_are_tool_errors_before_any_fhir_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, dict[str, Any], str]] = [
        ("get_upcoming_appointments", {"days": 366}, "days must be 1-365"),
        ("get_upcoming_appointments", {"days": 0, "limit": 0}, "limit must be 1-50"),
        ("get_past_appointments", {"days": 3651}, "days must be 1-3650"),
        ("get_encounters", {"limit": 51}, "limit must be 1-50"),
        ("get_labs", {"days": 0}, "days must be 1-365"),
        ("get_diagnostic_reports", {"limit": 0}, "limit must be 1-50"),
        ("get_immunizations", {"limit": 51}, "limit must be 1-50"),
        ("get_procedures", {"days": 366}, "days must be 1-365"),
        (
            "get_practitioner",
            {"practitioner_id": "a_b"},
            "practitioner_id must be a FHIR resource id",
        ),
        ("get_report_document", {"report_id": "r_1"}, "report_id must be a FHIR resource id"),
        ("get_report_document", {"report_id": "r1", "index": 20}, "index must be 0-19"),
        (
            "evaluate_fhirpath",
            {"resource_type": "Observation", "expression": "Observation.code", "max_results": 0},
            "invalid_expression: max_results must be 1-500",
        ),
        (
            "evaluate_fhirpath",
            {"resource_type": "Observation", "expression": "x", "search_params": {"patient": "x"}},
            "invalid_search_param: patient is not allowed for Observation; allowed: ",
        ),
    ]
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        fhir = mock.get(url__startswith=fhir_base())
        caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
        caplog.clear()
        results = [
            (
                await _post(client, grant, "tools/call", {"name": name, "arguments": arguments})
            ).json()["result"]
            for name, arguments, _text in calls
        ]
    for (name, _arguments, text), result in zip(calls, results, strict=True):
        assert result["isError"] is True, name
        assert result["content"][0]["text"].startswith(text), (name, result)
    assert not fhir.called
    assert not [r for r in caplog.records if r.name == "fhir_gateway.audit"]
