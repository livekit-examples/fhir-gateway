"""Chart routes under /v1: the reads, the optional FHIRPath query, and filing a note.

Every route takes an agent grant. The patient always comes from the user's stored SMART
token, never from the request.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from fhir_gateway import api_docs as docs
from fhir_gateway.chart import (
    ATTACHMENT_INDEX,
    DAYS_AHEAD,
    IMMUNIZATION_LIMIT,
    READS,
    RESULT_LIMIT,
    VISIT_LIMIT,
    ChartDeps,
    ChartPage,
    active_conditions,
    active_medications,
    allergies,
    care_plans,
    care_team,
    diagnostic_reports,
    encounters,
    failure_code,
    fhirpath,
    immunizations,
    past_appointments,
    patient,
    practitioner,
    procedures,
    recent_labs,
    report_document,
    upcoming_appointments,
)
from fhir_gateway.errors import ArgError
from fhir_gateway.fhirpath import FhirPathError
from fhir_gateway.grants import Grant
from fhir_gateway.http_common import (
    FAILURE_STATUS,
    ApiError,
    AppContext,
    GrantDep,
    audit_event,
    context,
    error_response,
    json_object,
    reconnect_response,
)
from fhir_gateway.notes import NoteBody, NoteError, file_note, invalid_note_reason

# The name these lines had before the routes left app.py; log filters and tests use it.
logger = logging.getLogger("fhir_gateway.app")

_FORBIDDEN_PARAMS = frozenset({"patient", "subject", "_id"})
_NOTE_RESOURCE = "DocumentReference"


def chart_router(*, fhirpath_enabled: bool) -> APIRouter:
    """The /v1 routes, in the order they appear in the OpenAPI document.

    POST /v1/fhirpath is only there when FHIRPATH_ENABLED is set.
    """
    router = APIRouter()

    def get(path: str, endpoint: Callable[..., Awaitable[JSONResponse]], tool: str) -> None:
        router.add_api_route(path, endpoint, methods=["GET"], **docs.chart_route(tool))

    get("/v1/patient", patient_details, "get_patient")
    get("/v1/care-team", care_team_list, "get_care_team")
    get("/v1/practitioners/{practitioner_id}", practitioner_details, "get_practitioner")
    get("/v1/medications", medications, "get_active_medications")
    get("/v1/appointments", appointments, "get_upcoming_appointments")
    get("/v1/appointments/past", appointments_past, "get_past_appointments")
    get("/v1/encounters", encounter_list, "get_encounters")
    get("/v1/allergies", allergy_list, "get_allergies")
    get("/v1/conditions", conditions, "get_active_conditions")
    get("/v1/labs", labs, "get_labs")
    get("/v1/care-plans", care_plan_list, "get_care_plans")
    get("/v1/reports", reports, "get_diagnostic_reports")
    get("/v1/reports/{report_id}/document", report_text, "get_report_document")
    if fhirpath_enabled:
        router.add_api_route(
            "/v1/fhirpath",
            fhirpath_route,
            methods=["POST"],
            **docs.chart_route("evaluate_fhirpath"),
            openapi_extra=docs.json_body(docs.FhirPathBody),
        )
    get("/v1/immunizations", immunization_list, "get_immunizations")
    get("/v1/procedures", procedure_list, "get_procedures")
    router.add_api_route(
        "/v1/notes",
        note_create,
        methods=["POST"],
        tags=["Notes"],
        summary="File a clinical note",
        description="File a plain-text note on one of the signed-in patient's visits, as a "
        "DocumentReference. Sent to the EHR once: after `outcome_unknown`, check the chart "
        "before sending it again.",
        status_code=201,
        responses={201: {"model": docs.NoteCreated}, **docs.NOTE_ERRORS},
        openapi_extra=docs.json_body(NoteBody),
    )
    return router


async def patient_details(request: Request, grant: GrantDep) -> JSONResponse:
    return await _read(request, grant, "get_patient", patient)


async def care_team_list(request: Request, grant: GrantDep) -> JSONResponse:
    return await _read(request, grant, "get_care_team", care_team)


async def practitioner_details(
    request: Request,
    grant: GrantDep,
    practitioner_id: str = Path(description="From primary_care or the care team."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_practitioner",
        lambda d, u: practitioner(d, u, practitioner_id),
    )


async def medications(request: Request, grant: GrantDep) -> JSONResponse:
    return await _read(request, grant, "get_active_medications", active_medications)


async def appointments(
    request: Request,
    grant: GrantDep,
    days: int = Query(default=DAYS_AHEAD, description="Days ahead to include, 1-365."),
    limit: int = Query(default=VISIT_LIMIT, description="Maximum appointments, 1-50."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_upcoming_appointments",
        lambda d, u: upcoming_appointments(d, u, days=days, limit=limit),
    )


async def appointments_past(
    request: Request,
    grant: GrantDep,
    days: int | None = Query(
        default=None, description="Only appointments from this many days back, 1-3650."
    ),
    limit: int = Query(default=VISIT_LIMIT, description="Maximum appointments, 1-50."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_past_appointments",
        lambda d, u: past_appointments(d, u, days=days, limit=limit),
    )


async def encounter_list(
    request: Request,
    grant: GrantDep,
    days: int | None = Query(
        default=None, description="Only encounters from this many days back, 1-3650."
    ),
    limit: int = Query(default=VISIT_LIMIT, description="Maximum encounters, 1-50."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_encounters",
        lambda d, u: encounters(d, u, days=days, limit=limit),
    )


async def allergy_list(request: Request, grant: GrantDep) -> JSONResponse:
    return await _read(request, grant, "get_allergies", allergies)


async def conditions(request: Request, grant: GrantDep) -> JSONResponse:
    return await _read(request, grant, "get_active_conditions", active_conditions)


async def labs(
    request: Request,
    grant: GrantDep,
    days: int | None = Query(
        default=None, description="Only results from this many days back, 1-365."
    ),
    limit: int = Query(default=RESULT_LIMIT, description="Maximum results, 1-50."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_labs",
        lambda d, u: recent_labs(d, u, limit=limit, days=days),
    )


async def care_plan_list(request: Request, grant: GrantDep) -> JSONResponse:
    return await _read(request, grant, "get_care_plans", care_plans)


async def reports(
    request: Request,
    grant: GrantDep,
    days: int | None = Query(
        default=None, description="Only reports from this many days back, 1-365."
    ),
    limit: int = Query(default=RESULT_LIMIT, description="Maximum reports, 1-50."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_diagnostic_reports",
        lambda d, u: diagnostic_reports(d, u, limit=limit, days=days),
    )


async def report_text(
    request: Request,
    grant: GrantDep,
    report_id: str = Path(description="An `id` from GET /v1/reports."),
    index: int = Query(
        default=ATTACHMENT_INDEX, description="Attachment position, from `attachments`."
    ),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_report_document",
        lambda d, u: report_document(d, u, report_id, index),
    )


async def _fhirpath_body(request: Request) -> docs.FhirPathBody:
    """The FHIRPath request. Any bad field is 400 `invalid_body`; the read checks the rest."""
    try:
        return docs.FhirPathBody.model_validate(await json_object(request))
    except ValidationError:
        raise ApiError(400, "invalid_body") from None


async def fhirpath_route(
    request: Request,
    # Before the grant, so a malformed body is invalid_body even without one.
    body: Annotated[docs.FhirPathBody, Depends(_fhirpath_body)],
    grant: GrantDep,
) -> JSONResponse:
    timeout = context(request).settings.fhirpath_timeout_seconds
    return await _read(
        request,
        grant,
        "evaluate_fhirpath",
        lambda d, u: fhirpath(
            d,
            u,
            body.resource_type,
            body.expression,
            search_params=body.search_params,
            max_results=body.max_results,
            timeout=timeout,
        ),
    )


async def immunization_list(
    request: Request,
    grant: GrantDep,
    limit: int = Query(default=IMMUNIZATION_LIMIT, description="Maximum immunizations, 1-50."),
) -> JSONResponse:
    return await _read(
        request, grant, "get_immunizations", lambda d, u: immunizations(d, u, limit=limit)
    )


async def procedure_list(
    request: Request,
    grant: GrantDep,
    days: int | None = Query(
        default=None, description="Only procedures from this many days back, 1-365."
    ),
    limit: int = Query(default=RESULT_LIMIT, description="Maximum procedures, 1-50."),
) -> JSONResponse:
    return await _read(
        request,
        grant,
        "get_procedures",
        lambda d, u: procedures(d, u, limit=limit, days=days),
    )


async def _note_body(request: Request, grant: GrantDep) -> NoteBody:
    """The note to file. A patient or subject in it, or a bad field, is refused and audited;
    an unknown field is 400 `invalid_body`."""
    body = await json_object(request)
    ctx = context(request)
    if _FORBIDDEN_PARAMS & set(body):
        audit_event(ctx, "create", grant.user_id, "patient_not_allowed", resource=_NOTE_RESOURCE)
        raise ApiError(400, "patient_not_allowed")
    try:
        return NoteBody.model_validate(body)
    except ValidationError as exc:
        if any(error["type"] == "extra_forbidden" for error in exc.errors()):
            raise ApiError(400, "invalid_body") from None
        audit_event(ctx, "create", grant.user_id, "invalid_note", resource=_NOTE_RESOURCE)
        raise ApiError(400, "invalid_note", invalid_note_reason(exc)) from None


async def note_create(
    request: Request, grant: GrantDep, note: Annotated[NoteBody, Depends(_note_body)]
) -> JSONResponse:
    ctx = context(request)
    resource = _NOTE_RESOURCE
    user_id = grant.user_id
    try:
        note_id = await file_note(
            ctx.chart,
            user_id,
            text=note.text,
            note_type=note.type,
            status=note.status,
            encounter_id=note.encounter_id,
        )
    except NoteError as exc:
        audit_event(ctx, "create", user_id, exc.code, resource=resource)
        content = {"error": exc.code}
        if exc.message and exc.code in {"note_rejected", "missing_scope"}:
            content["message"] = exc.message
        return JSONResponse(content, status_code=exc.status)
    except Exception as exc:
        return _failure_response(ctx, exc, user_id, "create", resource)
    audit_event(ctx, "create", user_id, "ok", resource=resource, count=1)
    return JSONResponse({"id": note_id}, status_code=201)


async def _read(
    request: Request,
    grant: Grant,
    tool: str,
    read: Callable[[ChartDeps, str], Awaitable[ChartPage]],
) -> JSONResponse:
    """Run one chart read for the grant's user. The patient always comes from the stored token."""
    ctx = context(request)
    resource = READS[tool].resource
    # A modifier (patient:Patient) or a chain (patient.identifier) still names the patient.
    if any(
        re.split(r"[:.]", key, maxsplit=1)[0] in _FORBIDDEN_PARAMS for key in request.query_params
    ):
        audit_event(ctx, "read", grant.user_id, "patient_not_allowed", resource=resource)
        return error_response(400, "patient_not_allowed")
    try:
        page = await read(ctx.chart, grant.user_id)
    except ArgError as exc:
        content = {"error": exc.code}
        if exc.explain:
            content["message"] = str(exc)
        return JSONResponse(content, status_code=400)
    except FhirPathError as exc:
        audit_event(ctx, "read", grant.user_id, exc.code, resource=resource)
        status = 403 if exc.code == "missing_scope" else 400
        return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=status)
    except Exception as exc:
        return _failure_response(ctx, exc, grant.user_id, "read", resource)
    body = page.model_dump()
    audit_event(ctx, "read", grant.user_id, "ok", resource=resource, count=len(page.items))
    return JSONResponse(body)


def _failure_response(
    ctx: AppContext, exc: Exception, user_id: str, event: str, resource: str
) -> JSONResponse:
    """The error response for a chart read or note create that raised `exc`.

    Re-raises an exception that isn't a known chart failure.
    """
    code = failure_code(exc)
    if code is None:
        raise exc
    if code == "reconnect_needed":
        return reconnect_response(ctx, user_id, event, resource=resource)
    logger.warning("%s %s failed", resource, event)
    audit_event(ctx, event, user_id, code, resource=resource)
    return error_response(FAILURE_STATUS[code], code)
