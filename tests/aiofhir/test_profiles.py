"""Profile search quirks. PatientRecord stays free of vendor branches."""

from __future__ import annotations

import respx

from aiofhir import FhirClient, PatientRecord
from aiofhir.profiles import CernerProfile, EpicProfile, GenericProfile
from tests.aiofhir.helpers import STATEMENT, StaticToken

_GE = "ge2026-06-01T12:00:00Z"
_LT = "lt2026-08-30T12:00:00Z"
_OPEN_LT = "lt9999-12-31T00:00:00Z"


def test_generic_adapt_search_passes_params_through() -> None:
    params = {"date": [_GE, _LT], "_sort": ["date"]}
    assert GenericProfile().adapt_search("Appointment", params) == {
        "date": [_GE, _LT],
        "_sort": ["date"],
    }


def test_epic_adapt_search_drops_sort() -> None:
    adapted = EpicProfile().adapt_search(
        "Appointment",
        {"patient": ["pt-1"], "date": [_GE, _LT], "_sort": ["date"]},
    )
    assert "_sort" not in adapted
    assert adapted["patient"] == ["pt-1"]
    assert adapted["date"] == [_GE, _LT]


def test_epic_adapt_search_drops_sort_for_observations() -> None:
    adapted = EpicProfile().adapt_search(
        "Observation",
        {"category": ["laboratory"], "_sort": ["date"]},
    )
    assert adapted == {"category": ["laboratory"]}


def test_cerner_adapt_search_adds_lt_bound_when_only_ge_is_present() -> None:
    adapted = CernerProfile().adapt_search(
        "Appointment",
        {"patient": ["pt-1"], "date": [_GE], "_sort": ["date"]},
    )
    assert adapted["date"] == [_GE, _OPEN_LT]
    assert adapted["_sort"] == ["date"]


def test_cerner_adapt_search_keeps_an_existing_lt_bound() -> None:
    adapted = CernerProfile().adapt_search("Appointment", {"date": [_GE, _LT]})
    assert adapted["date"] == [_GE, _LT]


def test_cerner_does_not_add_lt_to_other_resources() -> None:
    adapted = CernerProfile().adapt_search("Observation", {"date": [_GE]})
    assert adapted["date"] == [_GE]


def test_epic_and_cerner_use_the_standard_discovery_path() -> None:
    base = "http://fhir.example/r4/"
    expected = ["http://fhir.example/r4/.well-known/smart-configuration"]
    assert EpicProfile().discovery_paths(base) == expected
    assert CernerProfile().discovery_paths(base) == expected


async def test_appointment_search_drops_sort_on_epic() -> None:
    with respx.mock:
        respx.get("http://fhir.example/r4/metadata").respond(200, json=STATEMENT)
        route = respx.get("http://fhir.example/r4/Appointment").respond(
            200, json={"resourceType": "Bundle", "entry": []}
        )
        fhir = FhirClient(
            "http://fhir.example/r4",
            StaticToken(),
            profile=EpicProfile(),
            sleep=_no_sleep,
        )
        record = PatientRecord(fhir, patient_id="pt-1")
        async with fhir:
            await record.search_raw("Appointment", {"_sort": "date"})
    assert "_sort" not in route.calls.last.request.url.params
    assert route.calls.last.request.url.params.get_list("patient") == ["pt-1"]


async def test_appointment_search_gains_lt_on_cerner() -> None:
    with respx.mock:
        respx.get("http://fhir.example/r4/metadata").respond(200, json=STATEMENT)
        route = respx.get("http://fhir.example/r4/Appointment").respond(
            200, json={"resourceType": "Bundle", "entry": []}
        )
        fhir = FhirClient(
            "http://fhir.example/r4",
            StaticToken(),
            profile=CernerProfile(),
            sleep=_no_sleep,
        )
        record = PatientRecord(fhir, patient_id="pt-1")
        async with fhir:
            await record.search_raw("Appointment", {"date": [_GE]})
    assert route.calls.last.request.url.params.get_list("date") == [_GE, _OPEN_LT]


async def _no_sleep(_seconds: float) -> None:
    return None


def test_the_generic_profile_is_the_base_profile() -> None:
    from aiofhir.profiles import ServerProfile

    assert GenericProfile is ServerProfile
    assert isinstance(FhirClient("http://fhir.example/r4", StaticToken()).profile, ServerProfile)
