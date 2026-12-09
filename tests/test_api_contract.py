"""The REST error contract: argument checks, credentials, and request bodies, route by route."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from tests.http_app import fhir_base, open_app, service_headers, signed_in_grant
from tests.support import PATIENT, token_body

WRITE = "launch/patient patient/*.rs patient/DocumentReference.write offline_access"

CHART_GETS = [
    "/v1/patient",
    "/v1/care-team",
    "/v1/practitioners/dr-1",
    "/v1/medications",
    "/v1/appointments",
    "/v1/appointments/past",
    "/v1/encounters",
    "/v1/allergies",
    "/v1/conditions",
    "/v1/labs",
    "/v1/care-plans",
    "/v1/reports",
    "/v1/reports/r-1/document",
    "/v1/immunizations",
    "/v1/procedures",
]

BAD_ARGS = [
    ("/v1/practitioners/a_b", "invalid_practitioner"),
    ("/v1/practitioners/abc%0A", "invalid_practitioner"),
    ("/v1/appointments?days=0", "invalid_window"),
    ("/v1/appointments?days=366", "invalid_window"),
    ("/v1/appointments?limit=51", "invalid_window"),
    ("/v1/appointments/past?days=3651", "invalid_window"),
    ("/v1/appointments/past?limit=0", "invalid_window"),
    ("/v1/encounters?days=3651", "invalid_window"),
    ("/v1/encounters?limit=51", "invalid_window"),
    ("/v1/labs?days=366", "invalid_window"),
    ("/v1/labs?limit=0", "invalid_window"),
    ("/v1/reports?days=0", "invalid_window"),
    ("/v1/reports?limit=51", "invalid_window"),
    ("/v1/reports/r_1/document", "invalid_report"),
    ("/v1/reports/r-1%0A/document", "invalid_report"),
    ("/v1/reports/r-1/document?index=20", "invalid_report"),
    ("/v1/reports/r-1/document?index=-1", "invalid_report"),
    ("/v1/immunizations?limit=0", "invalid_window"),
    ("/v1/immunizations?limit=51", "invalid_window"),
    ("/v1/procedures?days=366", "invalid_window"),
    ("/v1/procedures?limit=0", "invalid_window"),
]


def _empty(request: httpx.Request) -> httpx.Response:
    """An empty chart: the patient, and no other resources."""
    path = request.url.path.removeprefix("/fhir/")
    if path == f"Patient/{PATIENT}":
        return httpx.Response(200, json={"resourceType": "Patient", "id": PATIENT})
    if "/" in path:
        return httpx.Response(404, json={"resourceType": "OperationOutcome"})
    return httpx.Response(200, json={"resourceType": "Bundle", "type": "searchset"})


def _audits(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.audit"]


@pytest.mark.parametrize(("path", "code"), BAD_ARGS)
async def test_a_bad_read_argument_is_refused_before_fhir_and_not_audited(
    path: str, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    async with open_app(token=token_body()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        fhir = mock.get(url__startswith=fhir_base()).mock(side_effect=_empty)
        caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
        caplog.clear()
        response = await client.get(path, headers={"authorization": f"Bearer {grant}"})
    assert response.status_code == 400
    assert response.json() == {"error": code}
    assert not fhir.called
    assert _audits(caplog) == []


@pytest.mark.parametrize("key", ["patient.identifier", "subject.name", "_id.x", "patient:Patient"])
async def test_a_chained_or_modified_patient_parameter_is_refused(
    key: str, caplog: pytest.LogCaptureFixture
) -> None:
    async with open_app(token=token_body()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        fhir = mock.get(url__startswith=fhir_base()).mock(side_effect=_empty)
        caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
        response = await client.get(
            "/v1/allergies", headers={"authorization": f"Bearer {grant}"}, params={key: "x"}
        )
    assert response.status_code == 400
    assert response.json() == {"error": "patient_not_allowed"}
    assert not fhir.called
    assert any("patient_not_allowed" in line for line in _audits(caplog))


async def test_range_limits_and_defaults_are_accepted() -> None:
    async with open_app(token=token_body()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=_empty)
        headers = {"authorization": f"Bearer {grant}"}
        for path in (
            *CHART_GETS,
            "/v1/appointments?days=365&limit=50",
            "/v1/appointments/past?days=3650&limit=1",
            "/v1/encounters?days=3650",
            "/v1/labs?days=365&limit=50",
            "/v1/reports/r-1/document?index=19",
            "/v1/immunizations?limit=50",
        ):
            response = await client.get(path, headers=headers)
            assert response.status_code == 200, (path, response.text)


@pytest.mark.parametrize("path", CHART_GETS)
async def test_chart_reads_need_a_valid_grant(path: str) -> None:
    async with open_app(token=token_body()) as (client, _app, _mock):
        for headers in ({}, {"authorization": "Bearer junk"}, {"authorization": "Basic abc"}):
            response = await client.get(path, headers=headers)
            assert response.status_code == 401
            assert response.json() == {"error": "invalid_grant"}


async def test_post_routes_need_their_credentials() -> None:
    note = {"text": "Hi.", "encounter_id": "enc-1"}
    query = {"resource_type": "Observation", "expression": "Observation.code"}
    async with open_app(token=token_body()) as (client, _app, _mock):
        for headers in ({}, {"authorization": "Bearer junk"}, service_headers()):
            for path, body in (("/v1/notes", note), ("/v1/fhirpath", query)):
                response = await client.post(path, headers=headers, json=body)
                assert response.status_code == 401
                assert response.json() == {"error": "invalid_grant"}
        for headers in ({}, {"x-service-key": "wrong"}, {"authorization": "Bearer junk"}):
            response = await client.post("/grants", headers=headers, json={"user_id": "alice"})
            assert response.status_code == 401
            assert response.json() == {"error": "unauthorized"}
        for headers, code in (
            ({}, "unauthorized"),
            ({"x-service-key": "wrong"}, "unauthorized"),
            ({"authorization": "Basic abc"}, "unauthorized"),
            ({"authorization": "Bearer junk"}, "invalid_grant"),
            # A bearer token is checked as a grant even with the service key.
            ({"authorization": "Bearer junk", **service_headers()}, "invalid_grant"),
        ):
            response = await client.post(
                "/auth/disconnect", headers=headers, json={"user_id": "alice"}
            )
            assert response.status_code == 401
            assert response.json() == {"error": code}


async def test_a_body_is_read_as_json_whatever_its_content_type() -> None:
    async with open_app(token=token_body()) as (client, _app, _mock):
        await signed_in_grant(client)
        for content_type in ("application/x-www-form-urlencoded", None):
            headers = service_headers()
            if content_type:
                headers["content-type"] = content_type
            minted = await client.post("/grants", headers=headers, content='{"user_id":"alice"}')
            assert minted.status_code == 200, minted.text
        headers = {**service_headers(), "content-type": "application/x-www-form-urlencoded"}
        gone = await client.post("/auth/disconnect", headers=headers, content='{"user_id":"a"}')
    assert gone.status_code == 204


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("{bad", "invalid_body"),
        ("", "invalid_body"),
        ("[]", "invalid_body"),
        ('"alice"', "invalid_body"),
        ("{}", "invalid_user"),
        ('{"user_id": 5}', "invalid_user"),
        ('{"user_id": null}', "invalid_user"),
        ('{"user_id": "  "}', "invalid_user"),
        ('{"user_id": "a/b"}', "invalid_user"),
        ('{"user_id": "a\\u0001b"}', "invalid_user"),
        (json.dumps({"user_id": "x" * 201}), "invalid_user"),
    ],
)
async def test_user_bodies_are_checked(body: str, code: str) -> None:
    async with open_app(token=token_body()) as (client, _app, _mock):
        headers = {**service_headers(), "content-type": "application/json"}
        for path in ("/grants", "/auth/disconnect"):
            response = await client.post(path, headers=headers, content=body)
            assert response.status_code == 400, path
            assert response.json() == {"error": code}, path


async def test_a_user_id_is_stripped_and_extra_fields_are_ignored() -> None:
    async with open_app(token=token_body()) as (client, _app, _mock):
        await signed_in_grant(client)
        response = await client.post(
            "/grants", headers=service_headers(), json={"user_id": "  alice ", "other": 1}
        )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "body",
    [
        "{bad",
        "[]",
        "{}",
        '{"resource_type": "Observation"}',
        '{"resource_type": 5, "expression": "Observation.code"}',
        '{"resource_type": "Observation", "expression": "x", "search_params": []}',
        '{"resource_type": "Observation", "expression": "x", "max_results": "5"}',
        '{"resource_type": "Observation", "expression": "x", "max_results": 5.0}',
        '{"resource_type": "Observation", "expression": "x", "max_results": true}',
        '{"resource_type": "Observation", "expression": "x", "max_results": null}',
    ],
)
async def test_a_malformed_fhirpath_body_is_invalid_body_even_without_a_grant(body: str) -> None:
    async with open_app(token=token_body()) as (client, _app, _mock):
        grant = await signed_in_grant(client)
        for headers in ({"authorization": f"Bearer {grant}"}, {}):
            response = await client.post(
                "/v1/fhirpath",
                headers={**headers, "content-type": "application/json"},
                content=body,
            )
            assert response.status_code == 400
            assert response.json() == {"error": "invalid_body"}


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        (
            {"resource_type": "Observation", "expression": "x", "search_params": {"category": 5}},
            "invalid_search_param",
            "category must be 1-200 characters",
        ),
        (
            {"resource_type": "Nope", "expression": "x", "search_params": {"category": 5}},
            "invalid_resource_type",
            None,
        ),
        (
            {"resource_type": "Observation", "expression": "Observation.code", "max_results": 0},
            "invalid_expression",
            "max_results must be 1-500",
        ),
    ],
)
async def test_fhirpath_arguments_are_checked_by_the_read(
    body: dict[str, Any], code: str, message: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    async with open_app(token=token_body()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        fhir = mock.get(url__startswith=fhir_base()).mock(side_effect=_empty)
        caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
        caplog.clear()
        response = await client.post(
            "/v1/fhirpath", headers={"authorization": f"Bearer {grant}"}, json=body
        )
    assert response.status_code == 400
    assert response.json()["error"] == code
    assert message is None or response.json()["message"] == message
    assert not fhir.called
    assert _audits(caplog) == []


TYPES = (
    "progress, history_and_physical, consultation, procedure, nurse, emergency, discharge_summary"
)


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        ("{bad", "invalid_body", None),
        ("[]", "invalid_body", None),
        ('{"text": "Hi.", "extra": 1}', "invalid_body", None),
        # An unknown field is named before a bad one.
        ('{"text": 5, "extra": 1}', "invalid_body", None),
        ('{"text": "Hi.", "patient": "x"}', "patient_not_allowed", None),
        ('{"text": 5, "subject": "x", "extra": 1}', "patient_not_allowed", None),
        ("{}", "invalid_note", "text must be 1-20000 characters"),
        ('{"text": "  "}', "invalid_note", "text must be 1-20000 characters"),
        (json.dumps({"text": "x" * 20001}), "invalid_note", "text must be 1-20000 characters"),
        ('{"text": "Hi.", "type": "bogus"}', "invalid_note", f"type must be one of: {TYPES}"),
        ('{"text": "Hi.", "type": []}', "invalid_note", f"type must be one of: {TYPES}"),
        ('{"text": "Hi.", "status": null}', "invalid_note", "status must be preliminary or final"),
        (
            '{"text": "Hi.", "encounter_id": 5}',
            "invalid_note",
            "encounter_id must be a FHIR resource id",
        ),
        (
            '{"text": "Hi.", "encounter_id": ""}',
            "invalid_note",
            "encounter_id must be a FHIR resource id",
        ),
        (
            '{"text": "Hi.", "encounter_id": "enc-1\\n"}',
            "invalid_note",
            "encounter_id must be a FHIR resource id",
        ),
        # Several bad fields: text, then type, then status, then encounter_id is named.
        (
            '{"text": 5, "type": "x", "status": "x", "encounter_id": 5}',
            "invalid_note",
            "text must be 1-20000 characters",
        ),
        (
            '{"text": "Hi.", "type": "x", "status": "x", "encounter_id": 5}',
            "invalid_note",
            f"type must be one of: {TYPES}",
        ),
        (
            '{"text": "Hi.", "status": "x", "encounter_id": 5}',
            "invalid_note",
            "status must be preliminary or final",
        ),
    ],
)
async def test_note_bodies_are_checked_and_refusals_audited(
    body: str, code: str, message: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    async with open_app(token={**token_body(), "scope": WRITE}) as (client, _app, mock):
        grant = await signed_in_grant(client)
        fhir = mock.route(url__startswith=fhir_base())
        caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
        caplog.clear()
        response = await client.post(
            "/v1/notes",
            headers={"authorization": f"Bearer {grant}", "content-type": "application/json"},
            content=body,
        )
    expected: dict[str, str] = {"error": code}
    if message is not None:
        expected["message"] = message
    assert response.status_code == 400
    assert response.json() == expected
    assert not fhir.called
    audited = [line for line in _audits(caplog) if "event=create" in line]
    if code == "invalid_body":
        assert audited == []
    else:
        assert len(audited) == 1
        assert f"outcome={code}" in audited[0]
        assert "resource=DocumentReference" in audited[0]


async def test_openapi_security_matches_each_routes_credentials() -> None:
    async with open_app(token=token_body()) as (_client, app, _mock):
        paths = app.openapi()["paths"]
    assert paths["/auth/start"]["get"]["security"] == [{"ServiceKey": []}]
    assert paths["/grants"]["post"]["security"] == [{"ServiceKey": []}]
    assert paths["/auth/disconnect"]["post"]["security"] == [{"ServiceKey": []}, {"Grant": []}]
    assert paths["/v1/notes"]["post"]["security"] == [{"Grant": []}]
    assert paths["/v1/fhirpath"]["post"]["security"] == [{"Grant": []}]
    for path in CHART_GETS:
        template = path.replace("dr-1", "{practitioner_id}").replace("r-1", "{report_id}")
        assert paths[template]["get"]["security"] == [{"Grant": []}], path
    assert "security" not in paths["/health"]["get"]
    assert "security" not in paths["/auth/callback"]["get"]
