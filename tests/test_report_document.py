"""get_report_document: one attachment of one of the patient's reports, as text."""

from __future__ import annotations

import base64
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


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _report(report_id: str, *forms: dict[str, Any], patient: str = PATIENT) -> dict[str, Any]:
    return {
        "resourceType": "DiagnosticReport",
        "id": report_id,
        "status": "final",
        "subject": {"reference": f"Patient/{patient}"},
        "presentedForm": list(forms),
    }


async def test_inline_and_binary_attachments_are_read_as_text() -> None:
    html = "<html><body><h1>CT Chest</h1><p>IMPRESSION: No acute findings.</p></body></html>"
    fhir = FhirStub(
        {
            "DiagnosticReport/r1": _report(
                "r1",
                {"contentType": "text/plain", "title": "Summary", "data": _b64("Normal study.")},
                {"contentType": "text/html", "title": "Full report", "url": "Binary/b1"},
                {"contentType": "text/html", "url": f"{fhir_base()}/Binary/b2"},
            ),
            "Binary/b1": {"resourceType": "Binary", "contentType": "text/html", "data": _b64(html)},
            "Binary/b2": {
                "resourceType": "Binary",
                "contentType": "text/plain",
                "data": _b64("ok"),
            },
        }
    )
    inline = await fetch_with_grant("/v1/reports/r1/document", fhir)
    binary = await fetch_with_grant("/v1/reports/r1/document?index=1", fhir)
    absolute = await fetch_with_grant("/v1/reports/r1/document?index=2", fhir)
    assert inline.status_code == 200, inline.text
    assert inline.json()["items"] == [
        {
            "report": "r1",
            "index": 0,
            "content_type": "text/plain",
            "title": "Summary",
            "text": "Normal study.",
        }
    ]
    assert binary.json()["items"][0]["text"] == "CT Chest\n\nIMPRESSION: No acute findings."
    assert binary.json()["items"][0]["title"] == "Full report"
    assert absolute.json()["items"][0]["text"] == "ok"
    assert PATIENT not in binary.text


async def test_another_patients_report_and_a_missing_attachment_return_nothing() -> None:
    fhir = FhirStub(
        {
            "DiagnosticReport/theirs": _report(
                "theirs", {"contentType": "text/plain", "url": "Binary/b9"}, patient="someone-else"
            ),
            "DiagnosticReport/r1": _report("r1", {"contentType": "text/plain", "data": _b64("x")}),
            "Binary/b9": {"resourceType": "Binary", "contentType": "text/plain", "data": _b64("x")},
        }
    )
    empty = {"items": [], "truncated": False, "count": 0}
    theirs = await fetch_with_grant("/v1/reports/theirs/document", fhir)
    past_end = await fetch_with_grant("/v1/reports/r1/document?index=3", fhir)
    missing = await fetch_with_grant("/v1/reports/nope/document", fhir)
    assert theirs.json() == empty
    assert past_end.json() == empty
    assert missing.json() == empty
    # Another patient's Binary is never requested.
    assert "Binary/b9" not in fhir.paths


async def test_unreadable_attachments_return_a_note_instead_of_failing() -> None:
    fhir = FhirStub(
        {
            "DiagnosticReport/r1": _report(
                "r1",
                {"contentType": "text/plain", "url": "https://elsewhere.example/Binary/b1"},
                {"contentType": "image/jpeg", "data": _b64("jpeg")},
                {"contentType": "text/plain", "url": "Binary/locked"},
            ),
            "Binary/locked": 403,
        }
    )
    elsewhere = (await fetch_with_grant("/v1/reports/r1/document", fhir)).json()["items"][0]
    image = (await fetch_with_grant("/v1/reports/r1/document?index=1", fhir)).json()["items"][0]
    refused = (await fetch_with_grant("/v1/reports/r1/document?index=2", fhir)).json()["items"][0]
    assert elsewhere["text"] == "" and "not stored on this FHIR server" in elsewhere["note"]
    assert image["text"] == "" and "can't be read as text" in image["note"]
    assert refused["text"] == "" and "refused the attachment (403)" in refused["note"]
    assert not any("elsewhere" in path for path in fhir.paths)


async def test_long_text_is_cut_and_marked_truncated() -> None:
    long = "word " * 5000
    fhir = FhirStub(
        {"DiagnosticReport/r1": _report("r1", {"contentType": "text/plain", "data": _b64(long)})}
    )
    body = (await fetch_with_grant("/v1/reports/r1/document", fhir)).json()
    assert len(body["items"][0]["text"]) == 20_000
    assert body["truncated"] is True


async def test_bad_report_id_or_index_is_rejected_before_any_fhir_call() -> None:
    fhir = FhirStub({})
    bad_id = await fetch_with_grant("/v1/reports/bad%20id/document", fhir)
    bad_index = await fetch_with_grant("/v1/reports/r1/document?index=20", fhir)
    assert bad_id.status_code == 400 and bad_id.json() == {"error": "invalid_report"}
    assert bad_index.status_code == 400
    assert fhir.paths == []


async def test_mcp_report_document_tool() -> None:
    fhir = FhirStub(
        {"DiagnosticReport/r1": _report("r1", {"contentType": "text/plain", "data": _b64("hi")})}
    )

    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=fhir)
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
                "params": {
                    "name": "get_report_document",
                    "arguments": {"report_id": "r1", "index": None},
                },
            },
        )
    result = response.json()["result"]
    assert result.get("isError") is not True, result
    assert result["structuredContent"]["items"][0]["text"] == "hi"
