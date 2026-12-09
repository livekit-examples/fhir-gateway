"""OpenAPI documentation for the REST routes: schemes, models, and response tables.

The security schemes never reject a request (auto_error=False): the app checks
the credentials itself and answers with its own error codes. The request body
models are the ones the routes validate.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi.security import APIKeyHeader, HTTPBearer
from pydantic import AfterValidator, BaseModel, Field, WithJsonSchema

from fhir_gateway.chart import FHIRPATH_RESULTS, READS, ChartPage
from fhir_gateway.grants import check_user_id

DESCRIPTION = """
Lets an AI agent read a patient's chart from a SMART on FHIR EHR without ever
holding a FHIR token or choosing the patient.

**Flow**

1. The app backend starts SMART sign-in for its own user id with
   `GET /auth/start` (service key) and sends the browser to the redirect.
2. The EHR redirects to `GET /auth/callback`. The gateway stores the user's
   tokens, encrypted, and sends the browser back to the allowlisted `return_url`
   the app passed to `/auth/start`, or else to the first of `APP_RETURN_URLS`.
3. The app backend mints a short-lived grant with `POST /grants` and gives it
   to the agent.
4. The agent calls the `/v1/...` chart reads (or the same tools over MCP at
   `/mcp`) with `Authorization: Bearer <grant>`.

**Credentials**

- **ServiceKey** (`X-Service-Key`): the app backend's key. Never give it to an agent.
- **Grant** (`Authorization: Bearer`): the agent's credential, an HS256 JWT
  that expires after `GRANT_TTL_SECONDS`.

The MCP endpoint (`/mcp`, streamable HTTP) takes the same grant and is not
described in this spec.
""".strip()

TAGS = [
    {"name": "Sign-in", "description": "SMART on FHIR sign-in and disconnect."},
    {"name": "Grants", "description": "Short-lived agent credentials, minted by the app backend."},
    {
        "name": "Chart",
        "description": "Chart reads for the agent, as the signed-in patient.",
    },
    {
        "name": "Notes",
        "description": "Plain-text clinical notes filed to the signed-in patient's chart. "
        "The EHR's `scope` must include `patient/DocumentReference.write`.",
    },
    {"name": "Health", "description": "Liveness and readiness."},
]

SERVICE_KEY = APIKeyHeader(
    name="X-Service-Key",
    scheme_name="ServiceKey",
    description="App backend key (SERVICE_API_KEY). Keep it out of agents and browsers.",
    auto_error=False,
)
GRANT = HTTPBearer(
    scheme_name="Grant",
    bearerFormat="JWT",
    description="Grant from POST /grants.",
    auto_error=False,
)


class UserBody(BaseModel):
    user_id: Annotated[str, AfterValidator(check_user_id)] = Field(
        description="Your app's id for the user: 1-200 characters, none of / ? # & or controls.",
        examples=["alice"],
    )


class GrantResponse(BaseModel):
    grant: str = Field(description="HS256 JWT for Authorization: Bearer.")
    expires_at: str = Field(
        description="UTC expiry, ISO 8601.", examples=["2026-11-30T18:15:00+00:00"]
    )
    scope: list[str] = Field(
        description="The scopes the EHR granted at sign-in. Empty when the EHR named none, "
        "which the gateway treats as allowing every read.",
        examples=[["launch/patient", "patient/Observation.read", "offline_access"]],
    )


class SignInStatus(BaseModel):
    status: Literal["connected"]


class ErrorResponse(BaseModel):
    error: str = Field(description="Error code.", examples=["invalid_grant"])


class ReconnectResponse(BaseModel):
    error: Literal["reconnect_needed"]
    authorize_url: str = Field(
        description="Browser link that restarts sign-in. Carries a short-lived ticket, so show it "
        "to the user in the app; don't pass it through the agent."
    )


class EhrEntry(BaseModel):
    id: str = Field(description="Pass as `ehr` on /auth/start.", examples=["smarthealthit"])
    name: str = Field(description="Display name.", examples=["SMART Health IT launcher"])
    enabled: bool = Field(
        description="False when the EHR is turned off or missing its secret: show it as "
        "unavailable. /auth/start refuses it with ehr_unavailable."
    )
    scope: list[str] = Field(
        description="The scopes sign-in requests from this EHR: the default, or the EHR's "
        "`scope` in ehrs.toml.",
        examples=[
            ["launch/patient", "openid", "fhirUser", "offline_access", "patient/Patient.read"]
        ],
    )


class EhrList(BaseModel):
    default: str = Field(description="Id used when /auth/start gets no `ehr`.")
    ehrs: list[EhrEntry]


class FhirPathBody(BaseModel):
    resource_type: str = Field(examples=["Observation"])
    expression: str = Field(
        description="FHIRPath, at most 1000 characters, starting with the resource type.",
        examples=["Observation.where(code.coding.code='4548-4').value.ofType(Quantity).value"],
    )
    # Values are strings, but any value is let through for the allowlist check, which
    # names the parameter in its invalid_search_param error.
    search_params: dict[str, Annotated[Any, WithJsonSchema({"type": "string"})]] | None = Field(
        default=None,
        description="Allowlisted search parameters.",
        examples=[{"category": "laboratory"}],
    )
    max_results: int = Field(default=FHIRPATH_RESULTS, strict=True, description="1-500.")


class HealthResponse(BaseModel):
    status: Literal["ok"]


class NoteCreated(BaseModel):
    id: str | None = Field(description="The DocumentReference id, when the EHR returns one.")


def json_body(model: type[BaseModel]) -> dict[str, Any]:
    """openapi_extra for a JSON request body that a dependency parses into `model`."""
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


CHART_ERRORS: dict[int | str, dict[str, Any]] = {
    400: _error(
        "`patient_not_allowed`: a `patient`, `subject`, or `_id` query parameter was sent. "
        "`invalid_window`: `days` or `limit` out of range (`days` is 1-365, or 1-3650 for past "
        "appointments and encounters; `limit` is 1-50). "
        "`invalid_practitioner`: the practitioner id is not a FHIR resource id. "
        "`invalid_report`: the report id is not a FHIR resource id, or `index` is not 0-19."
    ),
    401: {
        "model": ErrorResponse | ReconnectResponse,
        "description": "`invalid_grant`: grant missing, expired, or wrong. Mint a new one. "
        "`reconnect_needed`: the EHR link is gone and the user must sign in again.",
    },
    403: _error(
        "`not_permitted`: the EHR refused the read, usually because the app's EHR "
        "registration doesn't include it (in Epic, the app's APIs)."
    ),
    502: _error("`upstream_failed`: the EHR returned an error."),
    503: _error(
        "`store_unavailable`: the token store failed. `ehr_unavailable`: the user's EHR is "
        "disabled for now. Neither is a sign-out."
    ),
}


def chart_route(tool: str) -> dict[str, Any]:
    """Decorator arguments for one chart read, described by its MCP tool's text."""
    read = READS[tool]
    return {
        "tags": ["Chart"],
        "summary": read.summary,
        "description": f"{read.description} Same as the MCP tool `{tool}`.",
        "responses": {200: {"model": ChartPage}, **CHART_ERRORS},
    }


NOTE_ERRORS: dict[int | str, dict[str, Any]] = {
    400: _error(
        "`invalid_body` or `invalid_note`: the body is not a valid note. "
        "`patient_not_allowed`: the body named a patient or subject. "
        "`encounter_required`: no `encounter_id`, and the sign-in has no visit."
    ),
    401: CHART_ERRORS[401],
    403: _error(
        "`missing_scope`: the sign-in did not grant `patient/DocumentReference.write` "
        "(add it to the EHR's `scope` and sign in again). `not_permitted`: the EHR refused."
    ),
    404: _error("`encounter_not_found`: the visit doesn't exist or isn't this patient's."),
    422: _error("`note_rejected`: the EHR refused the note; `message` says why."),
    502: CHART_ERRORS[502],
    503: CHART_ERRORS[503],
    504: _error(
        "`outcome_unknown`: the EHR didn't answer after the note was sent, so it may be "
        "filed. Check the chart before sending it again."
    ),
}
