"""FhirClient.create: one POST, never resent unless the server refused the token."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from aiofhir import Created, FhirClient
from aiofhir.client import RequestEvent
from aiofhir.errors import FhirError
from tests.aiofhir.helpers import StaticToken

BASE = "http://fhir.example/r4"
NOTE = {
    "resourceType": "DocumentReference",
    "status": "current",
    "subject": {"reference": "Patient/pt-1"},
}


class FakeTokens:
    def __init__(self) -> None:
        self.token = "old-token"
        self.refreshes = 0

    async def get(self) -> str:
        return self.token

    async def refresh(self, stale: str | None = None) -> str:
        self.refreshes += 1
        self.token = "new-token"
        return self.token


def _client(sleeps: list[float] | None = None, **kwargs: object) -> FhirClient:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return FhirClient(BASE, StaticToken("tok"), sleep=sleep, **kwargs)  # type: ignore[arg-type]


async def test_create_posts_the_resource_as_fhir_json() -> None:
    with respx.mock:
        route = respx.post(f"{BASE}/DocumentReference").respond(
            201, headers={"Location": f"{BASE}/DocumentReference/doc-1/_history/1"}
        )
        async with _client() as fhir:
            await fhir.create(NOTE)
    request = route.calls.last.request
    assert request.headers["Content-Type"] == "application/fhir+json"
    assert request.headers["Accept"] == "application/fhir+json"
    assert request.headers["Authorization"] == "Bearer tok"
    assert json.loads(request.content) == NOTE


async def test_create_takes_the_id_from_location_when_there_is_no_body() -> None:
    location = f"{BASE}/DocumentReference/doc-1/_history/1"
    with respx.mock:
        respx.post(f"{BASE}/DocumentReference").respond(201, headers={"Location": location})
        async with _client() as fhir:
            created = await fhir.create(NOTE)
    assert created == Created(id="doc-1", location=location, resource=None)


async def test_create_reads_a_location_without_history() -> None:
    with respx.mock:
        respx.post(f"{BASE}/DocumentReference").respond(
            201, headers={"Location": "DocumentReference/doc-2"}
        )
        async with _client() as fhir:
            created = await fhir.create(NOTE)
    assert created.id == "doc-2"


async def test_create_prefers_the_returned_resource() -> None:
    body = {**NOTE, "id": "doc-3"}
    with respx.mock:
        respx.post(f"{BASE}/DocumentReference").respond(201, json=body)
        async with _client() as fhir:
            created = await fhir.create(NOTE)
    assert created == Created(id="doc-3", location=None, resource=body)


async def test_create_ignores_a_location_for_another_type() -> None:
    with respx.mock:
        respx.post(f"{BASE}/DocumentReference").respond(
            201, headers={"Location": f"{BASE}/Patient/pt-1"}
        )
        async with _client() as fhir:
            created = await fhir.create(NOTE)
    assert created.id is None


@pytest.mark.parametrize(
    "resource",
    [{}, {"resourceType": "not a type"}, {"resourceType": "../Patient"}],
    ids=["missing", "invalid", "path"],
)
async def test_create_refuses_a_resource_without_a_valid_type(resource: dict[str, str]) -> None:
    async with _client() as fhir:
        with pytest.raises(ValueError, match="resource type"):
            await fhir.create(resource)


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_create_is_not_resent_after_a_server_error(status: int) -> None:
    sleeps: list[float] = []
    with respx.mock:
        route = respx.post(f"{BASE}/DocumentReference").respond(status)
        async with _client(sleeps) as fhir:
            with pytest.raises(FhirError) as caught:
                await fhir.create(NOTE)
    assert caught.value.status == status
    assert route.call_count == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("down"), httpx.ReadError("reset"), httpx.ReadTimeout("slow")],
    ids=lambda error: type(error).__name__,
)
async def test_create_is_not_resent_after_a_transport_error(error: Exception) -> None:
    with respx.mock:
        route = respx.post(f"{BASE}/DocumentReference").mock(side_effect=error)
        async with _client() as fhir:
            with pytest.raises(FhirError):
                await fhir.create(NOTE)
    assert route.call_count == 1


async def test_create_refreshes_once_after_a_401() -> None:
    tokens = FakeTokens()
    with respx.mock:
        route = respx.post(f"{BASE}/DocumentReference").mock(
            side_effect=[
                httpx.Response(401),
                httpx.Response(201, headers={"Location": "DocumentReference/doc-1"}),
            ]
        )
        async with FhirClient(BASE, tokens) as fhir:
            created = await fhir.create(NOTE)
    assert created.id == "doc-1"
    assert tokens.refreshes == 1
    assert route.calls.last.request.headers["Authorization"] == "Bearer new-token"
    assert json.loads(route.calls.last.request.content) == NOTE


async def test_create_raises_the_operation_outcome() -> None:
    outcome = {
        "resourceType": "OperationOutcome",
        "issue": [{"severity": "error", "diagnostics": "encounter is required"}],
    }
    with respx.mock:
        respx.post(f"{BASE}/DocumentReference").respond(422, json=outcome)
        async with _client() as fhir:
            with pytest.raises(FhirError) as caught:
                await fhir.create(NOTE)
    assert caught.value.status == 422
    assert caught.value.outcome == outcome


async def test_create_hook_sees_the_request_but_not_the_body() -> None:
    events: list[RequestEvent] = []
    with respx.mock:
        respx.post(f"{BASE}/DocumentReference").respond(
            201, headers={"Location": "DocumentReference/doc-1"}
        )
        async with _client(on_request=events.append) as fhir:
            await fhir.create(NOTE)
    assert [(e.method, e.url, e.params, e.status) for e in events] == [
        ("POST", f"{BASE}/DocumentReference", {}, 201)
    ]
    assert "pt-1" not in repr(events)
