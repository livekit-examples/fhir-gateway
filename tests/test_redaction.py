from __future__ import annotations

import logging

import pytest

from aiofhir.log import RedactingFilter
from fhir_gateway.logging_setup import configure_logging
from tests.http_app import default_token, open_app, signed_in_grant
from tests.support import ACCESS, PATIENT, REFRESH, USER


def test_redacting_filter_scrubs_bearer_tokens_and_patient_queries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    configure_logging("INFO")
    caplog.set_level(logging.INFO)
    record_logger = logging.getLogger("fhir_gateway.redaction_test")
    record_logger.info("Authorization: Bearer %s", ACCESS)
    record_logger.info("search patient=%s subject=Patient/%s", PATIENT, PATIENT)
    text = caplog.text
    assert ACCESS not in text
    assert PATIENT not in text
    assert "[redacted]" in text
    filters = [item for handler in logging.getLogger().handlers for item in handler.filters]
    assert any(isinstance(item, RedactingFilter) for item in filters)


async def test_sign_in_and_read_logs_omit_tokens_and_patient_ids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    async with open_app(token=default_token()) as (client, app, mock):
        from tests.http_app import fhir_base
        from tests.support import condition_bundle

        mock.get(url__startswith=f"{fhir_base()}/Condition").respond(200, json=condition_bundle())
        grant = await signed_in_grant(client)
        await client.get("/v1/conditions", headers={"authorization": f"Bearer {grant}"})
        stored = await app.state.ctx.backend.tokens.load(USER)
    assert stored is not None
    text = caplog.text
    assert ACCESS not in text
    assert REFRESH not in text
    assert PATIENT not in text
    assert grant not in text
    assert USER not in text
    assert "event=sign_in" in text
    assert "event=read" in text
