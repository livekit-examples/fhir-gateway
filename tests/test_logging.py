"""Logging: LOG_LEVEL reaches the gateway under uvicorn, and logs never carry secrets."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from aiofhir.log import RedactingFilter
from fhir_gateway.grants import issue_grant
from fhir_gateway.logging_setup import configure_logging
from tests.http_app import default_token, fhir_base, open_app, signed_in_grant
from tests.support import ACCESS, PATIENT, REFRESH, USER, settings

_NAMES = ("", "uvicorn", "fhir_gateway", "aiofhir", "httpx", "httpcore")


@pytest.fixture
def restore_logging() -> Iterator[None]:
    saved = {
        name: (logging.getLogger(name).level, list(logging.getLogger(name).handlers))
        for name in _NAMES
    }
    yield
    for name, (level, handlers) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers[:] = handlers


@pytest.mark.usefixtures("restore_logging")
def test_debug_reaches_the_gateway_even_when_uvicorn_has_handlers() -> None:
    # Under uvicorn only its own loggers have handlers. The gateway must still
    # install one, or its INFO and DEBUG lines are dropped.
    logging.getLogger("uvicorn").addHandler(logging.StreamHandler())
    logging.getLogger().handlers.clear()
    configure_logging("DEBUG")
    configure_logging("DEBUG")  # idempotent: one handler, not two

    ours = [h for h in logging.getLogger().handlers if h.get_name() == "fhir-gateway"]
    assert len(ours) == 1
    assert any(isinstance(f, RedactingFilter) for f in ours[0].filters)
    assert logging.getLogger("fhir_gateway").getEffectiveLevel() == logging.DEBUG
    assert logging.getLogger("aiofhir").getEffectiveLevel() == logging.DEBUG
    # Other libraries stay at INFO, and httpx never logs Authorization headers.
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("httpx").level == logging.WARNING


class _PlatformHandler(logging.Handler):
    """Like Vercel's VCLogHandler: the bare message, plus a traceback it builds from
    exc_info itself, ignoring formatters and exc_text."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + "".join(traceback.format_exception(*record.exc_info))
        self.lines.append(message)


@pytest.mark.usefixtures("restore_logging")
def test_an_existing_root_handler_is_reused_not_duplicated() -> None:
    # On Vercel the runtime puts its own handler on the root logger. A second
    # handler would print every line twice.
    platform = _PlatformHandler()
    logging.getLogger().handlers[:] = [platform]
    configure_logging("INFO")
    configure_logging("INFO")

    assert logging.getLogger().handlers == [platform]
    assert any(isinstance(f, RedactingFilter) for f in platform.filters)
    logging.getLogger("fhir_gateway.test").info("one line")
    assert platform.lines == ["one line"]


@pytest.mark.usefixtures("restore_logging")
def test_a_reused_handler_gets_redacted_tracebacks() -> None:
    platform = _PlatformHandler()
    logging.getLogger().handlers[:] = [platform]
    configure_logging("INFO")
    try:
        raise RuntimeError(f"upstream said Bearer {ACCESS} for Patient/{PATIENT}")
    except RuntimeError:
        logging.getLogger("fhir_gateway.test").exception("request failed")

    [line] = platform.lines
    assert line.startswith("request failed\nTraceback")
    assert "RuntimeError" in line and "Patient/[id]" in line
    assert ACCESS not in line
    assert PATIENT not in line


async def test_debug_logs_requests_without_query_strings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="fhir_gateway")
    config = settings(log_level="DEBUG")
    async with open_app(config=config, token=default_token()) as (client, _app, _mock):
        grant = await signed_in_grant(client, config)
        await client.get(
            "/v1/conditions",
            params={"patient": "someone-else"},
            headers={"authorization": f"Bearer {grant}"},
        )
    lines = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.requests"]
    assert any(line.startswith("GET /v1/conditions 400") for line in lines), lines
    assert any(line.startswith("GET /auth/callback 200") for line in lines), lines
    text = "\n".join(lines)
    for secret in ("someone-else", "code=", "state=", grant, ACCESS):
        assert secret not in text


async def test_rejected_grant_logs_why_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    expired, _ = issue_grant(settings(), USER, now=datetime.now(UTC) - timedelta(hours=1))
    caplog.set_level(logging.DEBUG, logger="fhir_gateway")
    async with open_app(config=settings(log_level="DEBUG")) as (client, _app, _mock):
        response = await client.get(
            "/v1/conditions", headers={"authorization": f"Bearer {expired}"}
        )
    assert response.status_code == 401
    reasons = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.grants"]
    assert any("ExpiredSignatureError" in reason for reason in reasons), reasons
    assert not any(expired in reason for reason in reasons)


async def test_searches_log_parameter_names_not_values(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="fhir_gateway")
    config = settings(log_level="DEBUG")
    async with open_app(config=config, token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client, config)
        mock.get(url__startswith=f"{fhir_base()}/AllergyIntolerance").respond(
            200, json={"resourceType": "Bundle", "type": "searchset", "entry": []}
        )
        await client.get("/v1/allergies", headers={"authorization": f"Bearer {grant}"})
    lines = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.chart"]
    assert any("AllergyIntolerance" in line and "patient" in line for line in lines), lines
    assert not any(PATIENT in line for line in lines)


async def test_mcp_tool_calls_are_audited(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="fhir_gateway.audit")
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=f"{fhir_base()}/AllergyIntolerance").respond(
            200, json={"resourceType": "Bundle", "type": "searchset", "entry": []}
        )
        response = await client.post(
            "/mcp",
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "authorization": f"Bearer {grant}",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_allergies", "arguments": {}},
            },
        )
    assert response.status_code == 200, response.text
    audits = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.audit"]
    reads = [a for a in audits if "event=read" in a]
    assert any(
        "via=mcp" in a and "resource=AllergyIntolerance" in a and "outcome=ok" in a for a in reads
    ), audits
    for secret in (USER, PATIENT, ACCESS, REFRESH, grant):
        assert not any(secret in a for a in audits)


async def test_info_logs_each_fhir_request_without_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "/Medication/" in str(request.url):
            return httpx.Response(200, json={"resourceType": "Medication", "code": {"text": "X"}})
        return httpx.Response(
            200,
            json={
                "resourceType": "Bundle",
                "type": "searchset",
                "entry": [
                    {
                        "resource": {
                            "resourceType": "MedicationRequest",
                            "id": "mr-1",
                            "status": "active",
                            "medicationReference": {"reference": "Medication/med-42"},
                            "subject": {"reference": f"Patient/{PATIENT}"},
                        }
                    }
                ],
            },
        )

    caplog.set_level(logging.INFO, logger="fhir_gateway")
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=fhir_base()).mock(side_effect=respond)
        await client.get("/v1/medications", headers={"authorization": f"Bearer {grant}"})
    lines = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.fhir"]
    assert any(
        line.startswith("FHIR GET MedicationRequest params=patient,status -> 200") for line in lines
    ), lines
    assert any(line.startswith("FHIR GET Medication/") for line in lines), lines
    text = "\n".join(lines)
    for secret in (PATIENT, "med-42", ACCESS, grant):
        assert secret not in text


async def _call_mcp(
    client: httpx.AsyncClient, grant: str | None, method: str, params: Mapping[str, object]
) -> httpx.Response:
    headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    if grant is not None:
        headers["authorization"] = f"Bearer {grant}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await client.post("/mcp", headers=headers, json=body)


async def test_info_logs_each_mcp_request_and_rejection(caplog: pytest.LogCaptureFixture) -> None:
    allergies = {"name": "get_allergies", "arguments": {}}
    caplog.set_level(logging.INFO, logger="fhir_gateway")
    async with open_app(token=default_token()) as (client, _app, mock):
        grant = await signed_in_grant(client)
        mock.get(url__startswith=f"{fhir_base()}/AllergyIntolerance").respond(
            200, json={"resourceType": "Bundle", "type": "searchset", "entry": []}
        )
        await _call_mcp(client, grant, "tools/list", {})
        await _call_mcp(client, grant, "tools/call", allergies)
        rejected = await _call_mcp(client, None, "tools/call", allergies)
    assert rejected.status_code == 401
    mcp = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.mcp"]
    assert any(line.startswith("MCP tools/list -> ok") for line in mcp), mcp
    assert any(line.startswith("MCP tools/call get_allergies -> ok") for line in mcp), mcp
    requests = [
        r.getMessage()
        for r in caplog.records
        if r.name == "fhir_gateway.requests" and r.levelno == logging.INFO
    ]
    assert any(line.startswith("POST /mcp 401") for line in requests), requests
    assert not any(grant in line for line in mcp + requests)


async def test_info_logs_the_error_code_of_a_failed_tool(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="fhir_gateway")
    async with open_app(token=default_token()) as (client, app, _mock):
        grant = await signed_in_grant(client)
        await app.state.ctx.backend.tokens.delete(USER)  # the EHR link is gone
        await _call_mcp(client, grant, "tools/call", {"name": "get_allergies", "arguments": {}})
    mcp = [r.getMessage() for r in caplog.records if r.name == "fhir_gateway.mcp"]
    assert any(
        line.startswith("MCP tools/call get_allergies -> reconnect_needed") for line in mcp
    ), mcp
    # A dead EHR link is normal, not a server error: nothing at ERROR.
    errors = [f"{r.name}: {r.getMessage()}" for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == []


@pytest.mark.usefixtures("restore_logging")
def test_fastmcp_logs_go_through_the_gateway_handler() -> None:
    saved = (logging.getLogger("fastmcp").propagate, list(logging.getLogger("fastmcp").handlers))
    try:
        configure_logging("INFO")
        fastmcp = logging.getLogger("fastmcp")
        assert fastmcp.propagate is True
        assert fastmcp.handlers == []
        assert logging.getLogger("mcp.server.streamable_http").level == logging.WARNING
    finally:
        logging.getLogger("fastmcp").propagate, logging.getLogger("fastmcp").handlers[:] = saved
