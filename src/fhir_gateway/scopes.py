"""SMART scopes the gateway asks for.

By default the gateway requests only what its chart reads use (DEFAULT_SCOPE),
not the whole-record wildcard a server may advertise. An EHR's `scope` list in
ehrs.toml replaces it exactly, for an EHR that refuses scopes its app wasn't
granted; a read whose scope is left out then fails with not_permitted.

The reads use the SMART v1 `.read` form, which the SMART Health IT launcher,
Epic, and Oracle Health all accept.
"""

from __future__ import annotations

import re

# The chart tools read these. Medication.read and Organization.read are only used to
# name a reference.
REQUIRED_READS: tuple[str, ...] = (
    "patient/Patient.read",
    "patient/MedicationRequest.read",
    "patient/MedicationStatement.read",
    "patient/Appointment.read",
    "patient/Medication.read",
    "patient/AllergyIntolerance.read",
    "patient/Condition.read",
    "patient/Observation.read",
    "patient/CareTeam.read",
    "patient/Practitioner.read",
    "patient/PractitionerRole.read",
    "patient/Organization.read",
    "patient/CarePlan.read",
    "patient/DiagnosticReport.read",
    "patient/Immunization.read",
    "patient/Procedure.read",
    "patient/Encounter.read",
    "patient/Binary.read",
)

# Patient context, an id token naming the user, and a refresh token, plus the reads.
DEFAULT_SCOPE = " ".join(
    ("launch/patient", "openid", "fhirUser", "offline_access", *REQUIRED_READS)
)
# EHR launch: the launch context (the patient the clinician has open) instead of a
# patient picker. The patient/ reads keep the token bound to that one patient.
EHR_LAUNCH_SCOPE = " ".join(("launch", "openid", "fhirUser", "offline_access", *REQUIRED_READS))


def scope_allows(granted: str, resource_type: str, *, v1: str, v2: str) -> bool:
    """True when a granted scope allows the action on resource_type, or none are named.

    `v1` is the SMART v1 action (`patient/Observation.read`, `patient/*.*`); `v2` the
    letters a v2 scope must all have (`patient/Observation.rs`).
    """
    scopes = granted.split()
    if not scopes:
        return True
    pattern = rf"(?:patient|user)/(\*|[A-Za-z]+)\.({v1}|\*|[cruds]+)"
    for scope in scopes:
        match = re.fullmatch(pattern, scope)
        if match is None or match.group(1) not in {"*", resource_type}:
            continue
        action = match.group(2)
        if action in {v1, "*"} or set(v2) <= set(action):
            return True
    return False
