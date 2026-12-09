"""evaluate_fhirpath: the fallback for questions the typed reads don't answer."""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

from fhir_gateway import fhirpath
from fhir_gateway.fhirpath import FhirPathError, check, evaluate, has_scope, scrub
from tests.http_app import (
    default_token,
    fetch_with_grant,
    fhir_base,
    open_app,
    service_headers,
    signed_in_grant,
)
from tests.support import PATIENT, USER, settings, token_set

_HBA1C = {
    "resourceType": "Observation",
    "id": "o1",
    "status": "final",
    "identifier": [{"system": "urn:lab", "value": "ACC-PHI-1"}],
    "text": {"status": "generated", "div": "<div>PHI narrative</div>"},
    "code": {"coding": [{"system": "http://loinc.org", "code": "4548-4"}], "text": "HbA1c"},
    "subject": {"reference": f"Patient/{PATIENT}", "display": "Ann Lee"},
    "valueQuantity": {"value": 6.1, "unit": "%"},
    "note": [{"text": "PHI note"}],
}
_LDL = {
    "resourceType": "Observation",
    "id": "o2",
    "status": "final",
    "code": {"text": "LDL"},
    "subject": {"reference": f"Patient/{PATIENT}"},
    "valueQuantity": {"value": 100, "unit": "mg/dL"},
}


# --- checks before anything is fetched


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("Observation", "Observation.trace('x')", None, 10), "function_not_allowed"),
        (("Observation", "Observation.subject.resolve()", None, 10), "function_not_allowed"),
        (("Observation", "Observation.`trace`('x')", None, 10), "function_not_allowed"),
        (("Observation", "defineVariable('a', 1)", None, 10), "function_not_allowed"),
        (("Observation", "Observation.code.memberOf('x')", None, 10), "function_not_allowed"),
        (("Practitioner", "Practitioner.name", None, 10), "invalid_resource_type"),
        (("Observation", "x" * 1001, None, 10), "invalid_expression"),
        (("Observation", "   ", None, 10), "invalid_expression"),
        (("Observation", "Observation.code", None, 501), "invalid_expression"),
        (("Observation", "Observation.code", {"_include": "x"}, 10), "invalid_search_param"),
        (("Observation", "Observation.code", {"patient": "x"}, 10), "invalid_search_param"),
        (("Patient", "Patient.name", {"name": "x"}, 10), "invalid_search_param"),
        (("Observation", "Observation.code", {"code": "x" * 201}, 10), "invalid_search_param"),
    ],
)
def test_check_rejects_unsafe_requests(args: tuple[Any, ...], code: str) -> None:
    with pytest.raises(FhirPathError) as caught:
        check(*args)
    assert caught.value.code == code


def test_check_allows_normal_navigation_and_functions() -> None:
    check(
        "Observation",
        "Observation.where(code.coding.code='4548-4' and status='final')"
        ".value.ofType(Quantity).value.first()",
        {"category": "laboratory"},
        100,
    )


# --- scrubbing


def test_scrub_removes_identifiers_narrative_notes_extensions_and_patient_ids() -> None:
    patient = {
        "resourceType": "Patient",
        "id": PATIENT,
        "identifier": [{"value": "SSN-PHI"}],
        "extension": [{"url": "race", "valueString": "x"}],
        "name": [{"text": "Ann Lee", "extension": [{"url": "y"}]}],
        "contact": [{"name": {"text": "Other Person"}}],
        "generalPractitioner": [{"reference": "Practitioner/dr-1", "display": "Dr. Lee"}],
    }
    assert scrub(patient) == {
        "resourceType": "Patient",
        "name": [{"text": "Ann Lee"}],
        "generalPractitioner": [{"reference": "Practitioner/dr-1", "display": "Dr. Lee"}],
    }
    cleaned = scrub(_HBA1C)
    assert "identifier" not in cleaned and "text" not in cleaned and "note" not in cleaned
    # CodeableConcept.text is data, not narrative: it stays.
    assert cleaned["code"]["text"] == "HbA1c"
    assert cleaned["subject"] == {"reference": "Patient", "display": "Ann Lee"}


# --- evaluation


async def test_evaluate_runs_over_the_collection_and_returns_json_values() -> None:
    values, truncated = await evaluate(
        [_HBA1C, _LDL],
        "Observation.value.ofType(Quantity).value",
        fhir_version="r4",
        timeout=2,
        max_results=10,
    )
    assert values == [6.1, 100] and truncated is False
    assert (await evaluate([_HBA1C, _LDL], "Observation.count()", fhir_version="r4",
                           timeout=2, max_results=10))[0] == [2]  # fmt: skip
    leaked, _ = await evaluate(
        [_HBA1C], "Observation.identifier.value | Observation.text.div | Observation.note.text",
        fhir_version="r4", timeout=2, max_results=10,
    )  # fmt: skip
    assert leaked == []


async def test_evaluate_caps_results() -> None:
    values, truncated = await evaluate(
        [_HBA1C, _LDL], "Observation.code.text", fhir_version="r4", timeout=2, max_results=1
    )
    assert values == ["HbA1c"] and truncated is True


async def test_evaluate_reports_runtime_failures_as_invalid_expression() -> None:
    no_system = {"resourceType": "Observation", "valueQuantity": {"value": 1}}
    with pytest.raises(FhirPathError) as caught:
        await evaluate(
            [no_system],
            "Observation.value.ofType(Quantity).toQuantity()",
            fhir_version="r4",
            timeout=2,
            max_results=10,
        )
    assert caught.value.code == "invalid_expression"


async def test_evaluate_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(_expression: str, _model: object) -> Any:
        def run(_data: object, _context: object) -> list[Any]:
            time.sleep(1)
            return []

        return run

    monkeypatch.setattr(fhirpath, "compile_path", slow)
    with pytest.raises(FhirPathError) as caught:
        await evaluate([_LDL], "Observation", fhir_version="r4", timeout=0.05, max_results=1)
    assert caught.value.code == "evaluation_timeout"


@pytest.mark.parametrize(
    ("granted", "resource_type", "allowed"),
    [
        ("launch/patient patient/Observation.read", "Observation", True),
        ("patient/Observation.rs", "Observation", True),
        ("patient/Observation.r", "Observation", False),
        ("patient/Patient.r", "Patient", True),
        ("patient/*.read", "Encounter", True),
        ("patient/*.rs", "Encounter", True),
        ("patient/Condition.read openid", "Observation", False),
        ("", "Observation", True),
    ],
)
def test_has_scope(granted: str, resource_type: str, allowed: bool) -> None:
    assert has_scope(granted, resource_type) is allowed


# --- over REST and MCP


async def _post(body: dict[str, Any], respond: Any) -> httpx.Response:
    return await fetch_with_grant("/v1/fhirpath", respond, method="POST", json=body)


async def test_rest_evaluates_over_the_patients_search_with_allowed_params() -> None:
    seen: list[httpx.Request] = []
    other = {**_LDL, "id": "o3", "subject": {"reference": "Patient/someone-else"}}

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        entries = [{"resource": r} for r in (_HBA1C, _LDL, other)]
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": entries})

    response = await _post(
        {
            "resource_type": "Observation",
            "expression": "Observation.where(code.coding.code='4548-4').value.ofType(Quantity)",
            "search_params": {"category": "laboratory"},
        },
        respond,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [{"value": {"value": 6.1, "unit": "%"}}],
        "truncated": True,  # the other patient's Observation was dropped
        "count": 1,
    }
    params = seen[0].url.params
    assert params["patient"] == PATIENT and params["category"] == "laboratory"


async def test_rest_patient_is_read_by_id_and_scrubbed() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(f"/Patient/{PATIENT}")
        return httpx.Response(
            200,
            json={
                "resourceType": "Patient",
                "id": PATIENT,
                "identifier": [{"value": "SSN-PHI"}],
                "name": [{"use": "official", "given": ["Ann"], "family": "Lee"}],
            },
        )

    names = await _post(
        {"resource_type": "Patient", "expression": "Patient.name.given.first()"}, respond
    )
    hidden = await _post(
        {"resource_type": "Patient", "expression": "Patient.id | Patient.identifier.value"},
        respond,
    )
    assert names.json()["items"] == [{"value": "Ann"}]
    assert hidden.json()["items"] == []
    assert PATIENT not in hidden.text


async def test_rest_rejects_before_fetching_and_maps_errors() -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(403, json={"resourceType": "OperationOutcome"})

    blocked = await _post(
        {"resource_type": "Observation", "expression": "Observation.trace('x')"}, respond
    )
    assert blocked.status_code == 400
    assert blocked.json() == {
        "error": "function_not_allowed",
        "message": "function not allowed: trace",
    }
    assert calls == []
    refused = await _post(
        {"resource_type": "Condition", "expression": "Condition.code.text"}, respond
    )
    assert refused.status_code == 403
    assert refused.json()["error"] == "missing_scope"


async def test_missing_scope_is_reported_without_calling_the_ehr() -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"resourceType": "Bundle"})

    async with open_app(token=default_token()) as (client, app, mock):
        await app.state.ctx.backend.tokens.save(
            USER, token_set(scope="launch/patient patient/Patient.read")
        )
        minted = await client.post("/grants", headers=service_headers(), json={"user_id": USER})
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        response = await client.post(
            "/v1/fhirpath",
            headers={"authorization": f"Bearer {minted.json()['grant']}"},
            json={"resource_type": "Observation", "expression": "Observation.code"},
        )
    assert response.status_code == 403
    assert response.json() == {
        "error": "missing_scope",
        "message": "the sign-in did not grant patient/Observation.read",
    }
    assert calls == []


async def test_mcp_tool_and_its_errors() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        entries = [{"resource": _HBA1C}]
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": entries})

    async def call(client: httpx.AsyncClient, grant: str, args: dict[str, Any]) -> Any:
        response = await client.post(
            "/mcp",
            headers={
                "accept": "application/json, text/event-stream",
                "authorization": f"Bearer {grant}",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "evaluate_fhirpath", "arguments": args},
            },
        )
        return response.json()["result"]

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        ok = await call(
            client,
            grant,
            {"resource_type": "Observation", "expression": "Observation.code.text",
             "search_params": None, "max_results": None},
        )  # fmt: skip
        bad = await call(
            client, grant, {"resource_type": "Observation", "expression": "Observation.trace('x')"}
        )
    assert ok.get("isError") is not True, ok
    assert ok["structuredContent"]["items"] == [{"value": "HbA1c"}]
    assert bad["isError"] is True
    assert bad["content"][0]["text"] == "function_not_allowed: function not allowed: trace"


async def test_disabled_removes_the_route_and_the_tool() -> None:
    async with open_app(config=settings(fhirpath_enabled=False), token=default_token()) as (
        client,
        _app,
        _mock,
    ):
        grant = await signed_in_grant(client)
        headers = {"authorization": f"Bearer {grant}"}
        route = await client.post("/v1/fhirpath", headers=headers, json={})
        listed = await client.post(
            "/mcp",
            headers={**headers, "accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
    assert route.status_code in {404, 405}
    names = [tool["name"] for tool in listed.json()["result"]["tools"]]
    assert "evaluate_fhirpath" not in names and "get_patient" in names
