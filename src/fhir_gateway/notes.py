"""Clinical notes: file a plain-text note on one of the signed-in patient's visits.

The note is a DocumentReference with the shape Epic's DocumentReference.Create
(Clinical Notes) accepts, which is plain FHIR R4: a LOINC note type, `text/plain`
content, the patient as subject, and one encounter. The patient always comes from
the sign-in; a visit named in the request is read first and must be that patient's.
"""

from __future__ import annotations

import base64
import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from aiofhir import FhirClient
from aiofhir.errors import FhirError
from fhir_gateway.chart import ChartDeps, fhir_session
from fhir_gateway.scopes import scope_allows
from fhir_gateway.summaries import belongs_to_patient, is_resource_id

logger = logging.getLogger(__name__)

# Epic's supported LOINC note types. Discharge and patient instructions can't be filed.
NOTE_TYPES: dict[str, tuple[str, str]] = {
    "progress": ("11506-3", "Progress note"),
    "history_and_physical": ("34117-2", "History & Physical"),
    "consultation": ("11488-4", "Consultation"),
    "procedure": ("28570-0", "Procedure note"),
    "nurse": ("34746-8", "Nurse note"),
    "emergency": ("34111-5", "Emergency department note"),
    "discharge_summary": ("18842-5", "Discharge summary"),
}
MAX_NOTE_CHARS = 20_000


class NoteError(Exception):
    """A note that can't be filed. `code` is the API error; `status` its HTTP status."""

    def __init__(self, code: str, status: int, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.status = status
        self.message = message


def _check_text(text: str) -> str:
    if not text.strip() or len(text) > MAX_NOTE_CHARS:
        raise ValueError("text is blank or too long")
    return text


def _check_encounter_id(encounter_id: str | None) -> str | None:
    if encounter_id is not None and not is_resource_id(encounter_id):
        raise ValueError("encounter_id is not a FHIR resource id")
    return encounter_id


# The body of POST /v1/notes. It refuses a note the EHR would never accept.
class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, AfterValidator(_check_text)] = Field(
        description=f"The note, plain text, 1-{MAX_NOTE_CHARS} characters.",
        examples=["Reason for visit: chest pain for two days."],
    )
    encounter_id: Annotated[str | None, AfterValidator(_check_encounter_id)] = Field(
        default=None,
        description="The visit to file to, one of the patient's Encounter ids. Defaults to "
        "the visit the EHR launch opened; required when the sign-in has none.",
        examples=["enc-1"],
    )
    type: Literal[tuple(NOTE_TYPES)] = Field(  # type: ignore[valid-type]
        default="progress", description="Note type, sent as its LOINC code."
    )
    status: Literal["preliminary", "final"] = Field(
        default="preliminary",
        description="`preliminary`: a clinician reviews and signs it in the EHR. "
        "`final`: filed as signed.",
    )


# What invalid_note says about each field. When several are bad, the first one here is named.
_FIELD_PROBLEMS = {
    "text": f"text must be 1-{MAX_NOTE_CHARS} characters",
    "type": f"type must be one of: {', '.join(NOTE_TYPES)}",
    "status": "status must be preliminary or final",
    "encounter_id": "encounter_id must be a FHIR resource id",
}


def invalid_note_reason(exc: ValidationError) -> str:
    """The invalid_note message for a NoteBody whose fields failed validation."""
    bad = {error["loc"][0] for error in exc.errors()}
    return next(problem for field, problem in _FIELD_PROBLEMS.items() if field in bad)


async def file_note(
    deps: ChartDeps,
    user_id: str,
    *,
    text: str,
    note_type: str = "progress",
    status: str = "preliminary",
    encounter_id: str | None = None,
) -> str | None:
    """File the note and return its id (None when the EHR doesn't say). Sent once."""
    stored = await deps.backend.tokens.load(user_id)
    # SMART v1 `patient/DocumentReference.write` or `patient/*.*`, or v2 `.c`.
    if stored is not None and not scope_allows(
        stored.scope, "DocumentReference", v1="write", v2="c"
    ):
        raise NoteError(
            "missing_scope", 403, "the sign-in did not grant patient/DocumentReference.write"
        )
    encounter = encounter_id or (stored.encounter if stored is not None else None)
    if not encounter:
        raise NoteError("encounter_required", 400, "name the visit with encounter_id")
    async with fhir_session(deps, user_id) as (fhir, patient_id, _ehr):
        if encounter_id:
            await _check_visit(fhir, encounter_id, patient_id)
        try:
            created = await fhir.create(_note(text, note_type, status, patient_id, encounter))
        except FhirError as exc:
            if exc.status == 0:
                # Timed out or dropped after sending: the EHR may have filed it.
                raise NoteError("outcome_unknown", 504) from exc
            if exc.status in {400, 409, 412, 422}:
                # The redacted message, without aiofhir's "FHIR request failed (422): ".
                reason = str(exc).split("): ", 1)[-1]
                raise NoteError("note_rejected", 422, reason) from exc
            raise
    return created.id


async def _check_visit(fhir: FhirClient, encounter_id: str, patient_id: str) -> None:
    """The named visit must be one of the patient's; another patient's looks like not found."""
    try:
        visit = await fhir.read("Encounter", encounter_id)
    except FhirError as exc:
        if exc.status in {400, 404, 410}:
            raise NoteError("encounter_not_found", 404) from exc
        raise
    if visit.get("resourceType") != "Encounter" or not belongs_to_patient(visit, patient_id):
        logger.info("named encounter does not belong to the signed-in patient")
        raise NoteError("encounter_not_found", 404)


def _note(
    text: str, note_type: str, status: str, patient_id: str, encounter: str
) -> dict[str, Any]:
    code, display = NOTE_TYPES[note_type]
    return {
        "resourceType": "DocumentReference",
        "status": "current",
        "docStatus": status,
        "type": {
            "coding": [{"system": "http://loinc.org", "code": code, "display": display}],
            "text": display,
        },
        "subject": {"reference": f"Patient/{patient_id}"},
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "content": [
            {
                "attachment": {
                    "contentType": "text/plain",
                    "data": base64.b64encode(text.encode()).decode(),
                }
            }
        ],
        "context": {"encounter": [{"reference": f"Encounter/{encounter}"}]},
    }
