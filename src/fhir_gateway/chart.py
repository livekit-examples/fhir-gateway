"""Chart reads shared by the REST routes and the MCP tools.

The patient id always comes from the stored token for the grant's user.
Callers cannot pass one.

Each read owns its argument defaults and checks: None means the default, and a bad
argument raises ArgError before anything is fetched.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, Field, computed_field

from aiofhir.client import FhirClient, RequestEvent
from aiofhir.errors import AuthExpired, DiscoveryError, FhirError, TokenError
from fhir_gateway.documents import MAX_BYTES, MAX_CHARS, Unsupported, to_text
from fhir_gateway.ehrs import Connection, Ehrs
from fhir_gateway.errors import ArgError, EhrUnavailable, PatientUnbound, StoreError
from fhir_gateway.fhirpath import TYPES as FHIRPATH_TYPES
from fhir_gateway.fhirpath import FhirPathError, has_scope
from fhir_gateway.fhirpath import check as check_fhirpath
from fhir_gateway.fhirpath import evaluate as evaluate_path
from fhir_gateway.session import LockedTokenProvider
from fhir_gateway.storage import Backend
from fhir_gateway.summaries import (
    allergy_item,
    appointment_item,
    care_plan_item,
    care_team_active,
    care_team_members,
    care_team_name,
    code_text,
    condition_item,
    diagnostic_report_item,
    effective,
    encounter_item,
    group_labs,
    immunization_item,
    is_resource_id,
    labeled_codes,
    medication_display,
    medication_item,
    names_other_patient,
    names_patient,
    party_name,
    party_reference,
    past_appointment_item,
    patient_item,
    practitioner_item,
    procedure_item,
    relative_id,
    report_attachments,
)

logger = logging.getLogger(__name__)
fhir_log = logging.getLogger("fhir_gateway.fhir")

MAX_DAYS = 365
MAX_PAST_DAYS = 3650
_MAX_ATTACHMENTS = 20
_MAX_LIMIT = 50

# Argument defaults, used when a caller leaves an argument out (or sends null over MCP).
# The REST routes show the same values in their docs.
DAYS_AHEAD = 30  # upcoming appointments
VISIT_LIMIT = 10  # appointments and encounters
RESULT_LIMIT = 20  # labs, diagnostic reports, and procedures
IMMUNIZATION_LIMIT = 50
ATTACHMENT_INDEX = 0
FHIRPATH_RESULTS = 100


@dataclass(frozen=True)
class ChartDeps:
    ehrs: Ehrs
    backend: Backend
    max_pages: int


def failure_code(exc: Exception) -> str | None:
    """The error code both transports report for a chart read that raised `exc`."""
    if isinstance(exc, (AuthExpired, PatientUnbound)):
        return "reconnect_needed"
    if isinstance(exc, StoreError):
        return "store_unavailable"
    if isinstance(exc, EhrUnavailable):
        return "ehr_unavailable"
    if isinstance(exc, FhirError) and exc.status == 403:
        # Usually the app's EHR registration doesn't include this read (in Epic, its APIs).
        return "not_permitted"
    if isinstance(exc, (FhirError, TokenError, DiscoveryError)):
        return "upstream_failed"
    return None


@asynccontextmanager
async def fhir_session(
    deps: ChartDeps, user_id: str
) -> AsyncIterator[tuple[FhirClient, str, Connection]]:
    """A FHIR client for the user's stored token, the bound patient, and the user's EHR."""
    provider = LockedTokenProvider(deps.ehrs, deps.backend.tokens, deps.backend.locks, user_id)
    patient_id, ehr = await provider.open_session()
    base = ehr.ehr.fhir_base_url
    async with FhirClient(
        base,
        provider,
        profile=ehr.profile,
        timeout=10.0,
        on_request=_fhir_request_logger(base),
    ) as fhir:
        yield fhir, patient_id, ehr


def _fhir_request_logger(fhir_base_url: str) -> Callable[[RequestEvent], None]:
    """At INFO, one line per FHIR request: method, resource path, parameter names, outcome.

    aiofhir has already redacted resource ids and person-identifying values; the line
    still keeps only parameter names, because values include the patient id.
    """
    base_path = urlsplit(fhir_base_url).path.rstrip("/")

    def log(event: RequestEvent) -> None:
        parts = urlsplit(event.url)
        # Some servers (HAPI) page through the base URL itself, so an empty path is a next page.
        path = parts.path.removeprefix(base_path).lstrip("/") or "(next page)"
        names = sorted({*event.params, *(key for key, _ in parse_qsl(parts.query))})
        outcome = event.status if event.status is not None else (event.error or "failed")
        retry = f" (attempt {event.attempt})" if event.attempt > 1 else ""
        fhir_log.info(
            "FHIR %s %s params=%s -> %s %.0fms%s",
            event.method,
            path,
            ",".join(names) or "-",
            outcome,
            event.elapsed_ms,
            retry,
        )

    return log


class ChartPage(BaseModel):
    """One chart read's result, as both REST and MCP return it."""

    items: list[dict[str, Any]] = Field(description="Trimmed summaries, without the patient id.")
    truncated: bool = Field(description="True when more results existed than were returned.")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def count(self) -> int:
        return len(self.items)


@dataclass(frozen=True)
class Read:
    """One chart read: its FHIR resource type, and how it's described to agents and in the docs.

    Every item's `codes` is a list of {system, code, display}; system is a readable name
    for ICD-10-CM, ICD-10, ICD-10-PCS, SNOMED CT, LOINC, RxNorm, NDC, CPT, and CVX, and
    the URI otherwise.
    """

    resource: str
    summary: str
    description: str


# Keyed by MCP tool name. The REST route for each read uses the same text.
READS: dict[str, Read] = {
    "get_patient": Read(
        "Patient",
        "Patient",
        "Show who is signed in: the patient's display name, birth date, administrative sex "
        "(FHIR gender), medical record number (the identifier typed MR), home address, and "
        "phone (mobile, else home), and `primary_care`: the patient's primary care provider "
        "(FHIR generalPractitioner), each with name, kind (practitioner or organization), and "
        "a `practitioner_id` for get_practitioner. No patient resource id, other identifiers, "
        "email, or contacts. Returns one item, or none when the server returns no Patient. The "
        "patient is the one on the caller's grant, not an argument.",
    ),
    "get_care_team": Read(
        "CareTeam",
        "Care team",
        "List the practitioners on the patient's active care teams, such as specialists. Each "
        "item has the name, a `practitioner_id` for get_practitioner, the roles they hold, and "
        "the care teams they are on. Role names vary by EHR, and some only say the person is a "
        "member. The patient is the one on the caller's grant, not an argument.",
    ),
    "get_practitioner": Read(
        "Practitioner",
        "Practitioner",
        "Show details for one practitioner of this patient: name, qualifications (for example "
        "MD), work phone, and each role with its specialties, organization, locations, and "
        "phone. `practitioner_id` comes from get_patient's primary_care or from get_care_team. "
        "Returns none when that practitioner is not the patient's primary care provider or on "
        "an active care team.",
    ),
    "get_active_medications": Read(
        "MedicationRequest",
        "Active medications",
        "List the patient's current medications. Uses active MedicationRequest resources, and "
        "active MedicationStatement resources when the request search is empty or the server "
        "has no MedicationRequest. Each item has the name, dose, prescriber, start date, and "
        "codes (usually RxNorm); names and codes come from the codeable concept or a referenced"
        " Medication. The patient is the one on the caller's grant, not an argument.",
    ),
    "get_upcoming_appointments": Read(
        "Appointment",
        "Upcoming appointments",
        "List the patient's upcoming appointments from now through `days` (default 30, maximum "
        "365). Status is booked, pending, or proposed. Results are soonest first, at most "
        "`limit` (default 10, maximum 50). The patient is the one on the caller's grant, not an"
        " argument.",
    ),
    "get_past_appointments": Read(
        "Appointment",
        "Past appointments",
        "List the patient's past appointments, newest first, at most `limit` (default 10, "
        "maximum 50). `days`, when set, keeps appointments from that many days back (maximum "
        "3650); unset, it goes back as far as the record does. Each item has the status "
        "(fulfilled, arrived, or checked-in means attended; noshow means missed; cancelled; "
        "booked can mean the EHR never updated it), start, end, service, location, and "
        "practitioner. The patient is the one on the caller's grant, not an argument.",
    ),
    "get_encounters": Read(
        "Encounter",
        "Encounters",
        "List the patient's visits and stays (office, emergency, inpatient, telehealth), newest "
        "first, at most `limit` (default 10, maximum 50). `days`, when set, keeps encounters "
        "from that many days back (maximum 3650); unset, it goes back as far as the record "
        "does. Skips planned, cancelled, and entered-in-error encounters. Each item has the "
        "type and codes, encounter_class (for example ambulatory, emergency, inpatient), "
        "status (finished, in-progress, ...), start and end, reasons, diagnoses, "
        "practitioners, locations, and the organization. The patient is the one on the "
        "caller's grant, not an argument.",
    ),
    "get_allergies": Read(
        "AllergyIntolerance",
        "Allergies",
        "List allergies and intolerances that are still relevant. Skips entries whose clinical "
        "status is resolved or inactive, and entries whose verification status is "
        "entered-in-error or refuted. Each item has the substance and its codes, reactions with"
        " severity, criticality, and the onset or recorded date. The patient is the one on the "
        "caller's grant, not an argument.",
    ),
    "get_active_conditions": Read(
        "Condition",
        "Active conditions",
        "List the patient's active conditions. Uses the problem list when the server has one, "
        "and otherwise returns all active conditions, which can include diagnoses recorded at "
        "visits. Each item has the display name, onset, recorded date, and codes, each labeled "
        "with its system (for example ICD-10-CM or SNOMED CT). The patient is the one on the "
        "caller's grant, not an argument.",
    ),
    "get_labs": Read(
        "Observation",
        "Labs",
        "List laboratory results, newest first. `limit` defaults to 20 (maximum 50). "
        "`days`, when set, keeps results from that many days back (maximum 365). Each item has "
        "the test name and codes (usually LOINC), value and unit (or a string or coded value), "
        "reference range, interpretation, and effective date. A panel's hasMember observations "
        "that are already in the same page are grouped under it; members that are only a "
        "reference are named, not fetched. The patient is the one on the caller's grant, not an"
        " argument.",
    ),
    "get_care_plans": Read(
        "CarePlan",
        "Care plans",
        "List the patient's active care plans. Each item has the title (or its category), "
        "description, start and end dates, the conditions it addresses, and up to 20 planned "
        "activities with their status. The patient is the one on the caller's grant, not an "
        "argument.",
    ),
    "get_diagnostic_reports": Read(
        "DiagnosticReport",
        "Diagnostic reports",
        "List diagnostic reports (lab panels, imaging, pathology), newest first. `limit` "
        "defaults to 20 (maximum 50). `days`, when set, keeps reports from that many days back "
        "(maximum 365). Skips cancelled and entered-in-error reports. Each item has the name and"
        " codes, category, status, date, performer, interpreter, the written conclusion (at "
        "most 200 characters), the names of up to 20 results, and `attachments` (index, "
        "content_type, title, size) holding the full report. Read an attachment's text with "
        "get_report_document; use get_labs for result values. The patient is the one on "
        "the caller's grant, not an argument.",
    ),
    "get_report_document": Read(
        "Binary",
        "Report document",
        "Read the full text of one diagnostic report's attachment, such as a radiology or "
        "pathology report. Pass `report_id` (an item `id` from get_diagnostic_reports) and "
        "`index` (from that item's `attachments`, default 0). Returns one item with the "
        "report id, index, content_type, title, and `text`, cut at 20,000 characters "
        "(`truncated` is then true). Text, HTML, RTF, and PDF are read; for anything else, "
        "or a scanned PDF with no text, `text` is empty and `note` says why. Returns no items "
        "when the report is not this patient's or has no attachment at that index.",
    ),
    "evaluate_fhirpath": Read(
        "FHIRPath",
        "FHIRPath fallback",
        "Fallback for questions no other tool answers: evaluate a FHIRPath expression over the "
        f"patient's resources of one `resource_type` ({', '.join(FHIRPATH_TYPES)}). Try the "
        "typed tools first: they are faster and their output is ready to read aloud. The "
        "expression starts with the resource type and runs over all fetched resources, for "
        "example `Observation.where(code.coding.code='4548-4').value.ofType(Quantity).value` "
        "(HbA1c values), `MedicationRequest.where(status='active').medicationCodeableConcept."
        "text`, `AllergyIntolerance.code.text`, `Immunization.where(vaccineCode.text."
        "contains('Influenza')).occurrence`, or `Patient.name.where(use='official').given."
        'first()`. `search_params` narrows the fetch, for example {"category": '
        '"laboratory"} for Observation. Identifiers, narrative, notes, and extensions are '
        "removed before evaluation; resolve() and trace() are not available. Returns up to "
        '`max_results` (default 100) items, each {"value": ...}. An empty list can mean a '
        "wrong path as well as no data. Errors name the problem (invalid_expression, "
        "function_not_allowed, invalid_search_param, missing_scope, evaluation_timeout): fix "
        "the expression and retry.",
    ),
    "get_immunizations": Read(
        "Immunization",
        "Immunizations",
        "List completed immunizations, newest first, at most `limit` (default 50, maximum 50). "
        "Each item has the vaccine name and codes (usually CVX), date, and dose number when "
        "recorded. The patient is the one on the caller's grant, not an argument.",
    ),
    "get_procedures": Read(
        "Procedure",
        "Procedures",
        "List completed and in-progress procedures, newest first. `limit` defaults to 20 "
        "(maximum 50). `days`, when set, keeps procedures from that many days back (maximum "
        "365). Each item has the name and codes, status, date, reasons, performers, and body "
        "site. The patient is the one on the caller's grant, not an argument.",
    ),
}


def _checked_limit(limit: int | None, default: int) -> int:
    """`limit`, or `default` when it's None. Raises ArgError unless it's 1-50."""
    limit = default if limit is None else limit
    if limit < 1 or limit > _MAX_LIMIT:
        raise ArgError("invalid_window", f"limit must be 1-{_MAX_LIMIT}")
    return limit


def _check_days(days: int | None, max_days: int = MAX_DAYS) -> None:
    """Raises ArgError unless `days` is None or 1-`max_days`."""
    if days is not None and (days < 1 or days > max_days):
        raise ArgError("invalid_window", f"days must be 1-{max_days}")


async def patient(deps: ChartDeps, user_id: str) -> ChartPage:
    """The token's Patient: name, birth date, sex, MRN, address, phone, and primary care."""
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        resource = await fhir.read("Patient", patient_id)
        if not _is_patient(resource, patient_id):
            return ChartPage(items=[], truncated=False)
        primary_care = await _primary_care(fhir, resource)
    item = patient_item(resource)
    if primary_care:
        item["primary_care"] = primary_care
    return ChartPage(items=[item] if item else [], truncated=False)


async def care_team(deps: ChartDeps, user_id: str) -> ChartPage:
    """Practitioners on the patient's active CareTeams, one item each, with roles and teams."""
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        teams, truncated = await _search(fhir, patient_id, "CareTeam", {}, deps.max_pages)
        members = [
            (care_team_name(team), member, role)
            for team in teams
            if care_team_active(team)
            for member, role in care_team_members(team)
        ]
        # Each distinct reference is named once, from the first member that carries it.
        first: dict[str, dict[str, Any]] = {}
        for _team_name, member, _role in members:
            first.setdefault(_party_key(member), member)
        parties = await _gather(*(_party(fhir, member) for member in first.values()))
        named = dict(zip(first, parties, strict=True))
        merged: dict[str, dict[str, Any]] = {}
        for team_name, member, role in members:
            party = named[_party_key(member)]
            person = party.get("practitioner_id") or party.get("name")
            if not person:
                continue
            item = merged.setdefault(person, {**party, "roles": [], "care_teams": []})
            for field, value in (("roles", role), ("care_teams", team_name)):
                if value and value not in item[field]:
                    item[field].append(value)
    items = [{key: value for key, value in item.items() if value} for item in merged.values()]
    return ChartPage(items=items, truncated=truncated)


async def practitioner(deps: ChartDeps, user_id: str, practitioner_id: str) -> ChartPage:
    """One practitioner and their roles, only when linked to the token's patient."""
    if not is_resource_id(practitioner_id):
        raise ArgError("invalid_practitioner", "practitioner_id must be a FHIR resource id")
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        if not await _linked(fhir, patient_id, practitioner_id, deps.max_pages):
            return ChartPage(items=[], truncated=False)
        resource, (roles, truncated) = await _gather(
            fhir.read("Practitioner", practitioner_id), _roles(fhir, practitioner_id)
        )
    if resource.get("resourceType") != "Practitioner":
        return ChartPage(items=[], truncated=False)
    item = practitioner_item(resource, roles)
    return ChartPage(items=[item] if item else [], truncated=truncated)


async def _gather(*awaitables: Awaitable[Any]) -> list[Any]:
    """Await all at once and return their results in order.

    Once all have finished, the first failure in order raises, as if awaited one by one.
    """
    results = await asyncio.gather(*awaitables, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


def _is_patient(resource: dict[str, Any], patient_id: str) -> bool:
    return resource.get("resourceType") == "Patient" and resource.get("id") in (None, patient_id)


async def _primary_care(fhir: FhirClient, patient: dict[str, Any]) -> list[dict[str, str]]:
    references = patient.get("generalPractitioner")
    if not isinstance(references, list):
        return []
    parties = await _gather(*(_party(fhir, reference) for reference in references))
    return [party for party in parties if party]


def _party_key(member: object) -> str:
    kind, ident, _display = party_reference(member)
    return f"{kind}/{ident}"


async def _party(fhir: FhirClient, value: object) -> dict[str, str]:
    """Name a Practitioner, PractitionerRole, or Organization reference: its display, else a read.

    A PractitionerRole is read for its practitioner, so the item carries a
    practitioner_id that get_practitioner accepts. A failed read leaves the name out.
    """
    kind, ident, name = party_reference(value)
    if kind == "PractitionerRole":
        role = await _read_optional(fhir, kind, ident)
        kind, ident, role_name = party_reference(role.get("practitioner") if role else None)
        name = name or role_name
        if kind != "Practitioner":
            kind, ident = "Practitioner", ""
    if not name and ident:
        resource = await _read_optional(fhir, kind, ident)
        name = party_name(resource) if resource else ""
    fields = {
        "name": name,
        "kind": kind.lower(),
        "practitioner_id": ident if kind == "Practitioner" else "",
    }
    return {key: value for key, value in fields.items() if value}


async def _read_optional(fhir: FhirClient, kind: str, ident: str) -> dict[str, Any] | None:
    """Read one referenced resource. None when the server refuses or returns another type."""
    try:
        resource = await fhir.read(kind, ident)
    except FhirError:
        logger.info("%s reference could not be read", kind)
        return None
    return resource if resource.get("resourceType") == kind else None


async def _linked(fhir: FhirClient, patient_id: str, practitioner_id: str, max_pages: int) -> bool:
    """True when the practitioner is the patient's primary care or on an active care team."""
    patient = await fhir.read("Patient", patient_id)
    if _is_patient(patient, patient_id):
        for party in await _primary_care(fhir, patient):
            if party.get("practitioner_id") == practitioner_id:
                return True
    teams, _truncated = await _search(fhir, patient_id, "CareTeam", {}, max_pages)
    for team in teams:
        if not care_team_active(team):
            continue
        for member, _role in care_team_members(team):
            kind, ident, _display = party_reference(member)
            if kind == "PractitionerRole":
                ident = (await _party(fhir, member)).get("practitioner_id", "")
            if ident == practitioner_id:
                return True
    return False


async def _roles(fhir: FhirClient, practitioner_id: str) -> tuple[list[dict[str, Any]], bool]:
    """The practitioner's active PractitionerRoles. None when the server can't search them."""
    try:
        result = await fhir.search(
            "PractitionerRole", {"practitioner": practitioner_id}, max_pages=1
        )
    except FhirError:
        logger.info("PractitionerRole search failed")
        return [], False
    roles = [
        role
        for role in result.resources
        if role.get("resourceType") == "PractitionerRole"
        and role.get("active") is not False
        and party_reference(role.get("practitioner"))[:2] == ("Practitioner", practitioner_id)
    ]
    return roles, result.truncated


async def active_medications(deps: ChartDeps, user_id: str) -> ChartPage:
    """Active MedicationRequests, or MedicationStatements when those are absent."""
    max_pages = deps.max_pages
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        requests, request_truncated = await _search(
            fhir, patient_id, "MedicationRequest", {"status": "active"}, max_pages
        )
        items = await _medication_items(fhir, requests, source="MedicationRequest")
        truncated = request_truncated
        if not items:
            try:
                statements, statement_truncated = await _search(
                    fhir,
                    patient_id,
                    "MedicationStatement",
                    {"status": "active"},
                    max_pages,
                )
            except FhirError:
                logger.info("MedicationStatement search is not available")
                statements, statement_truncated = (), False
            if statements:
                items = await _medication_items(fhir, statements, source="MedicationStatement")
                truncated = statement_truncated
    return ChartPage(items=items, truncated=truncated)


async def upcoming_appointments(
    deps: ChartDeps,
    user_id: str,
    *,
    days: int | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> ChartPage:
    """Booked, pending, or proposed appointments from now through `days`."""
    limit = _checked_limit(limit, VISIT_LIMIT)
    days = DAYS_AHEAD if days is None else days
    _check_days(days)
    moment = now or datetime.now(UTC)
    until = moment + timedelta(days=days)
    return await _appointments(
        deps,
        user_id,
        {"date": [f"ge{_instant(moment)}", f"lt{_instant(until)}"]},
        appointment_item,
        start=moment,
        end=until,
        limit=limit,
        newest_first=False,
    )


async def _appointments(
    deps: ChartDeps,
    user_id: str,
    params: dict[str, str | list[str]],
    build: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    start: datetime,
    end: datetime,
    limit: int,
    newest_first: bool,
) -> ChartPage:
    """Appointments that start in [start, end) and that `build` keeps, sorted by start."""
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        resources, truncated = await _search(
            fhir, patient_id, "Appointment", params, deps.max_pages
        )
    kept: list[tuple[str, dict[str, Any]]] = []
    for resource in resources:
        if not _starts_in_window(resource, start, end):
            continue
        item = build(resource)
        if item is None or not isinstance(item.get("start"), str):
            continue
        kept.append((item["start"], item))
    kept.sort(key=lambda pair: pair[0], reverse=newest_first)
    hidden = len(kept) > limit
    shown = [item for _start, item in kept[:limit]]
    return ChartPage(items=shown, truncated=truncated or hidden)


async def _search(
    fhir: FhirClient,
    patient_id: str,
    resource_type: str,
    params: dict[str, str | list[str]],
    max_pages: int,
) -> tuple[tuple[dict[str, Any], ...], bool]:
    """Search one type for the token's patient and drop anything naming another patient.

    Not aiofhir's PatientRecord.search_raw: that has no such filter, and it reads /metadata
    once per FhirClient, which here is once per request.
    """
    merged: dict[str, str | list[str]] = dict(params)
    merged["patient"] = patient_id
    result = await fhir.search(resource_type, merged, max_pages=max_pages)
    kept = tuple(
        resource
        for resource in result.resources
        if resource.get("resourceType") == resource_type
        and not names_other_patient(resource, patient_id)
    )
    # Parameter names only: values include the patient id.
    logger.debug(
        "search %s params=%s: %d returned, %d kept, more on server: %s",
        resource_type,
        ",".join(sorted(merged)),
        len(result.resources),
        len(kept),
        result.truncated,
    )
    return kept, result.truncated or len(kept) != len(result.resources)


async def _medication_items(
    fhir: FhirClient,
    resources: tuple[dict[str, Any], ...],
    *,
    source: str,
) -> list[dict[str, Any]]:
    concepts: list[object] = []
    to_read: list[str | None] = []
    for resource in resources:
        # The request's own concept, or the referenced Medication's code when it has none.
        concept = resource.get("medicationCodeableConcept")
        medication_id = None
        if not code_text(concept):
            concept, medication_id = _referenced_code(resource)
        concepts.append(concept)
        to_read.append(medication_id)
    # Each distinct Medication is read once, all at the same time.
    ids = list(dict.fromkeys(ident for ident in to_read if ident is not None))
    codes = await _gather(*(_medication_code(fhir, ident) for ident in ids))
    read = dict(zip(ids, codes, strict=True))
    items: list[dict[str, Any]] = []
    for resource, concept, medication_id in zip(resources, concepts, to_read, strict=True):
        if medication_id is not None:
            concept = read[medication_id]
        item = medication_item(
            resource,
            name=code_text(concept) or medication_display(resource),
            source=source,
            codes=labeled_codes(concept),
        )
        if item is not None:
            items.append(item)
    return items


def _referenced_code(resource: dict[str, Any]) -> tuple[object, str | None]:
    """A contained Medication's code, or the id of a relative Medication/{id} to read.

    Absolute references (another server) are not followed. (None, None) when neither.
    """
    value = resource.get("medicationReference")
    if not isinstance(value, dict):
        return None, None
    reference = value.get("reference")
    reference = reference.strip() if isinstance(reference, str) else ""
    if reference.startswith("#"):
        for contained in resource.get("contained") or []:
            if isinstance(contained, dict) and contained.get("id") == reference[1:]:
                return contained.get("code"), None
        return None, None
    return None, relative_id(reference, "Medication")


async def _medication_code(fhir: FhirClient, medication_id: str) -> object:
    try:
        medication = await fhir.read("Medication", medication_id)
    except FhirError:
        logger.info("medication reference could not be read")
        return None
    return medication.get("code")


async def past_appointments(
    deps: ChartDeps,
    user_id: str,
    *,
    days: int | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> ChartPage:
    """Appointments that started before now (and within `days`, when set), newest first."""
    limit = _checked_limit(limit, VISIT_LIMIT)
    _check_days(days, MAX_PAST_DAYS)
    moment = now or datetime.now(UTC)
    since = moment - timedelta(days=days) if days is not None else None
    dates = [f"lt{_instant(moment)}"]
    if since is not None:
        dates.insert(0, f"ge{_instant(since)}")
    return await _appointments(
        deps,
        user_id,
        {"date": dates, "_sort": "-date"},
        past_appointment_item,
        start=since or datetime.min.replace(tzinfo=UTC),
        end=moment,
        limit=limit,
        newest_first=True,
    )


def _starts_in_window(resource: dict[str, Any], start: datetime, end: datetime) -> bool:
    raw = resource.get("start")
    moment = _parse_instant(raw) if isinstance(raw, str) else None
    return moment is not None and start <= moment < end


async def allergies(deps: ChartDeps, user_id: str) -> ChartPage:
    """Allergies that are not resolved, inactive, refuted, or entered in error."""
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        resources, truncated = await _search(
            fhir, patient_id, "AllergyIntolerance", {}, deps.max_pages
        )
    items = [item for item in (allergy_item(resource) for resource in resources) if item]
    return ChartPage(items=items, truncated=truncated)


async def active_conditions(deps: ChartDeps, user_id: str) -> ChartPage:
    """Active conditions from the problem list, or all active conditions when it has none.

    Many servers (and Synthea data) record only encounter diagnoses, so an empty
    problem list falls back the same way as a server that rejects the filter.
    """
    problem_list = True
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        try:
            resources, truncated = await _search(
                fhir,
                patient_id,
                "Condition",
                {"clinical-status": "active", "category": "problem-list-item"},
                deps.max_pages,
            )
        except FhirError:
            logger.info("Condition category filter is not available")
            resources, truncated = (), False
        if not resources:
            problem_list = False
            resources, truncated = await _search(
                fhir, patient_id, "Condition", {"clinical-status": "active"}, deps.max_pages
            )
    items = [
        item
        for item in (
            condition_item(resource, problem_list_only=problem_list) for resource in resources
        )
        if item
    ]
    return ChartPage(items=items, truncated=truncated)


async def recent_labs(
    deps: ChartDeps,
    user_id: str,
    *,
    limit: int | None = None,
    days: int | None = None,
    now: datetime | None = None,
) -> ChartPage:
    """Recent laboratory observations, panels grouped from the same page."""
    limit = _checked_limit(limit, RESULT_LIMIT)
    _check_days(days)
    moment = now or datetime.now(UTC)
    params: dict[str, str | list[str]] = {"category": "laboratory", "_sort": "-date"}
    if days is not None:
        params["date"] = f"ge{_instant(moment - timedelta(days=days))}"
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        resources, truncated = await _search(
            fhir, patient_id, "Observation", params, deps.max_pages
        )
    if days is not None:
        start = moment - timedelta(days=days)
        resources = tuple(resource for resource in resources if _on_or_after(resource, start))
    grouped, capped = group_labs(resources)
    grouped.sort(key=_item_date, reverse=True)
    hidden = len(grouped) > limit
    return ChartPage(items=grouped[:limit], truncated=truncated or capped or hidden)


async def care_plans(deps: ChartDeps, user_id: str) -> ChartPage:
    """Active CarePlans."""
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        resources, truncated = await _search(
            fhir, patient_id, "CarePlan", {"status": "active"}, deps.max_pages
        )
    items = [item for item in map(care_plan_item, resources) if item is not None]
    return ChartPage(items=items, truncated=truncated)


async def diagnostic_reports(
    deps: ChartDeps,
    user_id: str,
    *,
    limit: int | None = None,
    days: int | None = None,
    now: datetime | None = None,
) -> ChartPage:
    """DiagnosticReports, newest first."""
    limit = _checked_limit(limit, RESULT_LIMIT)
    _check_days(days)
    return await _history(
        deps, user_id, "DiagnosticReport", diagnostic_report_item, limit=limit, days=days, now=now
    )


async def encounters(
    deps: ChartDeps,
    user_id: str,
    *,
    days: int | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> ChartPage:
    """Encounters that happened or are happening, newest first."""
    limit = _checked_limit(limit, VISIT_LIMIT)
    _check_days(days, MAX_PAST_DAYS)
    return await _history(
        deps,
        user_id,
        "Encounter",
        encounter_item,
        limit=limit,
        days=days,
        now=now,
        date_key="start",
    )


async def report_document(
    deps: ChartDeps, user_id: str, report_id: str, index: int | None = None
) -> ChartPage:
    """The text of one attachment of one of the patient's DiagnosticReports.

    The report must name the token's patient. Only its own attachments are read:
    inline data, or a Binary on the same FHIR server. The caller never names a Binary.
    """
    if not is_resource_id(report_id):
        raise ArgError("invalid_report", "report_id must be a FHIR resource id")
    index = ATTACHMENT_INDEX if index is None else index
    if index < 0 or index >= _MAX_ATTACHMENTS:
        raise ArgError("invalid_report", f"index must be 0-{_MAX_ATTACHMENTS - 1}")
    empty = ChartPage(items=[], truncated=False)
    async with fhir_session(deps, user_id) as (fhir, patient_id, ehr):
        base = ehr.ehr.fhir_base_url
        try:
            report = await fhir.read("DiagnosticReport", report_id)
        except FhirError as exc:
            if exc.status in {404, 410}:
                return empty
            raise
        if report.get("resourceType") != "DiagnosticReport" or not names_patient(
            report, patient_id
        ):
            return empty
        forms = report.get("presentedForm")
        if not isinstance(forms, list) or index >= len(forms):
            return empty
        form = forms[index]
        if not isinstance(form, dict):
            return empty
        meta = next((a for a in report_attachments(report) if a["index"] == index), {})
        content_type = str(meta.get("content_type", ""))
        text, note = "", ""
        try:
            data, content_type = await _attachment_data(fhir, base, form, content_type)
            # Decoding and extracting the text (PDF parsing) are CPU work: off the event loop.
            text = await asyncio.to_thread(_attachment_text, content_type, data)
        except Unsupported as exc:
            note = str(exc)
    item = {
        "report": report_id,
        "index": index,
        "content_type": content_type,
        "title": meta.get("title", ""),
        "text": text[:MAX_CHARS],
        "note": note,
    }
    return ChartPage(
        items=[{k: v for k, v in item.items() if v or k in {"index", "text"}}],
        truncated=len(text) > MAX_CHARS,
    )


async def _attachment_data(
    fhir: FhirClient, base: str, form: dict[str, Any], content_type: str
) -> tuple[str, str]:
    """The attachment's base64 data and content type: inline, or its Binary on this server."""
    inline = form.get("data")
    if isinstance(inline, str):
        return inline, content_type
    size = form.get("size")
    if isinstance(size, int) and size > MAX_BYTES:
        raise Unsupported(f"the attachment is larger than {MAX_BYTES // (1024 * 1024)} MB")
    binary_id = _binary_id(form.get("url"), base)
    if binary_id is None:
        raise Unsupported("the attachment is not stored on this FHIR server, so it was not read")
    try:
        binary = await fhir.read("Binary", binary_id)
    except FhirError as exc:
        logger.info("report attachment could not be read: %s", exc.status)
        raise Unsupported(f"the EHR refused the attachment ({exc.status})") from exc
    data = binary.get("data")
    if binary.get("resourceType") != "Binary" or not isinstance(data, str):
        raise Unsupported("the EHR returned no attachment data")
    kind = binary.get("contentType")
    return data, kind if isinstance(kind, str) and kind else content_type


def _attachment_text(content_type: str, data: str) -> str:
    return to_text(content_type, _decode(data))


def _decode(data: str) -> bytes:
    if len(data) > MAX_BYTES * 4 // 3 + 4:
        raise Unsupported(f"the attachment is larger than {MAX_BYTES // (1024 * 1024)} MB")
    try:
        return base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise Unsupported("the attachment data is not valid base64") from exc


def _binary_id(url: object, base: str) -> str | None:
    """The id of a Binary on this FHIR server: a relative `Binary/{id}` or under `base`."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    prefix = base.rstrip("/") + "/"
    if url.startswith(prefix):
        url = url[len(prefix) :]
    # A plain id: unlike other references, no /_history/ version.
    kind, _, ident = url.partition("/")
    return ident if kind == "Binary" and is_resource_id(ident) else None


async def fhirpath(
    deps: ChartDeps,
    user_id: str,
    resource_type: str,
    expression: str,
    *,
    search_params: dict[str, str] | None = None,
    max_results: int | None = None,
    timeout: float = 2.0,
) -> ChartPage:
    """Evaluate a FHIRPath expression over the token's patient's resources.

    The expression and search parameters are checked against the allowlists first.
    """
    max_results = FHIRPATH_RESULTS if max_results is None else max_results
    try:
        check_fhirpath(resource_type, expression, search_params, max_results)
    except FhirPathError as exc:
        raise ArgError(exc.code, str(exc), explain=True) from exc
    stored = await deps.backend.tokens.load(user_id)
    if stored is not None and not has_scope(stored.scope, resource_type):
        raise FhirPathError(
            "missing_scope", f"the sign-in did not grant patient/{resource_type}.read"
        )
    async with fhir_session(deps, user_id) as (fhir, patient_id, ehr):
        try:
            if resource_type == "Patient":
                found = await fhir.read("Patient", patient_id)
                resources = [found] if _is_patient(found, patient_id) else []
                truncated = False
            else:
                kept, truncated = await _search(
                    fhir, patient_id, resource_type, dict(search_params or {}), deps.max_pages
                )
                resources = list(kept)
        except FhirError as exc:
            if exc.status == 403:
                raise FhirPathError(
                    "missing_scope", f"the EHR refused {resource_type} for this sign-in"
                ) from exc
            raise
        version = ehr.ehr.fhir_version
    results, cut = await evaluate_path(
        resources, expression, fhir_version=version, timeout=timeout, max_results=max_results
    )
    return ChartPage(items=[{"value": value} for value in results], truncated=truncated or cut)


async def immunizations(deps: ChartDeps, user_id: str, *, limit: int | None = None) -> ChartPage:
    """Completed Immunizations, newest first."""
    limit = _checked_limit(limit, IMMUNIZATION_LIMIT)
    return await _history(deps, user_id, "Immunization", immunization_item, limit=limit)


async def procedures(
    deps: ChartDeps,
    user_id: str,
    *,
    limit: int | None = None,
    days: int | None = None,
    now: datetime | None = None,
) -> ChartPage:
    """Completed and in-progress Procedures, newest first."""
    limit = _checked_limit(limit, RESULT_LIMIT)
    _check_days(days)
    return await _history(
        deps, user_id, "Procedure", procedure_item, limit=limit, days=days, now=now
    )


async def _history(
    deps: ChartDeps,
    user_id: str,
    resource_type: str,
    build: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    limit: int,
    days: int | None = None,
    now: datetime | None = None,
    date_key: str = "date",
) -> ChartPage:
    """Search one dated type, keep what `build` keeps, and return the newest `limit` items.

    Items are dated by their `date_key` field.

    The server is asked to sort and filter by date, and the result is sorted and
    filtered again here, because not every server honors either.
    """
    start = (now or datetime.now(UTC)) - timedelta(days=days) if days is not None else None
    params: dict[str, str | list[str]] = {"_sort": "-date"}
    if start is not None:
        params["date"] = f"ge{_instant(start)}"
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        resources, truncated = await _search(
            fhir, patient_id, resource_type, params, deps.max_pages
        )

    def dated(item: dict[str, Any]) -> str:
        return _item_date(item, date_key)

    items = [
        item
        for item in map(build, resources)
        if item is not None and (start is None or _date_on_or_after(dated(item), start))
    ]
    items.sort(key=dated, reverse=True)
    return ChartPage(items=items[:limit], truncated=truncated or len(items) > limit)


def _item_date(item: dict[str, Any], key: str = "date") -> str:
    value = item.get(key)
    return value if isinstance(value, str) else ""


def _on_or_after(resource: dict[str, Any], start: datetime) -> bool:
    return _date_on_or_after(effective(resource), start)


def _date_on_or_after(raw: str, start: datetime) -> bool:
    if not raw:
        return False
    moment = _parse_instant(raw)
    if moment is None:
        return raw >= _instant(start)[:10]
    return moment >= start


def _parse_instant(raw: str) -> datetime | None:
    """An ISO 8601 date or date-time, as UTC when it has no offset. None when unparseable."""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _instant(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
