from __future__ import annotations

from aiofhir.scrub import scrub


def test_scrub_removes_token_fields_and_bearer_values() -> None:
    raw = '{"access_token": "access-secret", "note": "Bearer access-secret"}'
    cleaned = scrub(raw)
    assert "access-secret" not in cleaned
    assert '"access_token": "[redacted]"' in cleaned
    assert "Bearer [redacted]" in cleaned
