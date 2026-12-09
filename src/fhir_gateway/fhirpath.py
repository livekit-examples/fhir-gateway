"""FHIRPath over the signed-in patient's resources: the fallback for questions the typed
reads don't answer.

Safety lives here, in order: the expression's length and functions are checked before
anything is fetched; resources are scrubbed of identifiers, narrative, notes, extensions,
and patient references before evaluation; evaluation runs off the event loop with a
timeout; results are capped and made JSON-safe. Nothing here logs a value.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from decimal import Decimal
from typing import Any

from fhirpathpy import compile as compile_path
from fhirpathpy.models import models
from fhirpathpy.parser import parse

from fhir_gateway.scopes import scope_allows

logger = logging.getLogger(__name__)

MAX_EXPRESSION = 1000
MAX_RESULTS = 500
MAX_RESOURCES = 500
MAX_RESULT_CHARS = 50_000

# The resource types the gateway searches by patient (Patient is read by id). Practitioner,
# Organization, Medication, and Binary are only reached through these, never listed.
TYPES = (
    "Patient",
    "MedicationRequest",
    "MedicationStatement",
    "Appointment",
    "AllergyIntolerance",
    "Condition",
    "Observation",
    "CareTeam",
    "CarePlan",
    "DiagnosticReport",
    "Immunization",
    "Procedure",
    "Encounter",
)

# Search parameters an expression's fetch may add, per type. Never patient, subject,
# _include, _revinclude, or _has: those reach other patients or other resources.
SEARCH_PARAMS: dict[str, frozenset[str]] = {
    "MedicationRequest": frozenset({"status", "intent", "category", "authoredon"}),
    "MedicationStatement": frozenset({"status", "category", "effective"}),
    "Appointment": frozenset({"date", "status", "service-category", "service-type"}),
    "AllergyIntolerance": frozenset({"clinical-status", "category", "criticality"}),
    "Condition": frozenset({"category", "clinical-status", "code", "onset-date"}),
    "Observation": frozenset({"category", "code", "date", "status"}),
    "CareTeam": frozenset({"status", "category"}),
    "CarePlan": frozenset({"status", "category", "date"}),
    "DiagnosticReport": frozenset({"category", "code", "date", "status"}),
    "Immunization": frozenset({"date", "status", "vaccine-code"}),
    "Procedure": frozenset({"date", "status", "code", "category"}),
    "Encounter": frozenset({"date", "status", "class", "type"}),
}
_MAX_PARAM_VALUE = 200

# FHIRPath's own functions, minus trace (prints values to stdout, so to the logs),
# resolve (would fetch), defineVariable, and the terminology and profile functions.
FUNCTIONS = frozenset(
    {
        # existence and filtering
        "empty", "exists", "all", "allTrue", "anyTrue", "allFalse", "anyFalse",
        "subsetOf", "supersetOf", "count", "distinct", "isDistinct", "where", "select",
        "repeat", "ofType", "as", "is", "single", "first", "last", "tail", "skip",
        "take", "intersect", "exclude", "union", "combine", "iif", "not", "hasValue",
        "children", "descendants", "aggregate", "sort",
        # conversion
        "toBoolean", "convertsToBoolean", "toInteger", "convertsToInteger", "toDecimal",
        "convertsToDecimal", "toString", "convertsToString", "toDate", "convertsToDate",
        "toDateTime", "convertsToDateTime", "toTime", "convertsToTime", "toQuantity",
        "convertsToQuantity",
        # strings
        "indexOf", "substring", "startsWith", "endsWith", "contains", "upper", "lower",
        "replace", "matches", "replaceMatches", "length", "toChars", "trim", "split",
        "join", "encode", "decode",
        # math and dates
        "abs", "ceiling", "exp", "floor", "ln", "log", "power", "round", "sqrt",
        "truncate", "sum", "min", "max", "avg", "now", "today", "timeOfDay",
    }
)  # fmt: skip

# Removed from every resource before evaluation: what the typed reads never return.
_TOP_LEVEL_SCRUB = frozenset({"text", "contained", "meta", "note", "implicitRules"})
_ANYWHERE_SCRUB = frozenset({"identifier", "extension", "modifierExtension"})
# Patient fields about other people (contacts, linked records) or a photo.
_PATIENT_SCRUB = frozenset({"contact", "photo", "link"})
_PATIENT_REFERENCE = re.compile(r"(^|/)Patient/[^/]+")


class FhirPathError(Exception):
    """A rejected or failed expression. `code` is the error code; the message is safe to
    show the agent and never contains data."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def check(
    resource_type: str,
    expression: str,
    search_params: dict[str, str] | None,
    max_results: int,
) -> None:
    """Reject a request before anything is fetched."""
    if resource_type not in TYPES:
        raise FhirPathError(
            "invalid_resource_type", f"resource_type must be one of: {', '.join(TYPES)}"
        )
    if not expression.strip() or len(expression) > MAX_EXPRESSION:
        raise FhirPathError(
            "invalid_expression", f"expression must be 1-{MAX_EXPRESSION} characters"
        )
    if max_results < 1 or max_results > MAX_RESULTS:
        raise FhirPathError("invalid_expression", f"max_results must be 1-{MAX_RESULTS}")
    allowed = SEARCH_PARAMS.get(resource_type, frozenset())
    for key, value in (search_params or {}).items():
        if key not in allowed:
            names = ", ".join(sorted(allowed)) or "none"
            raise FhirPathError(
                "invalid_search_param",
                f"{key} is not allowed for {resource_type}; allowed: {names}",
            )
        if not isinstance(value, str) or not value or len(value) > _MAX_PARAM_VALUE:
            raise FhirPathError(
                "invalid_search_param", f"{key} must be 1-{_MAX_PARAM_VALUE} characters"
            )
    blocked = sorted(set(functions(expression)) - FUNCTIONS)
    if blocked:
        raise FhirPathError("function_not_allowed", f"function not allowed: {', '.join(blocked)}")


def functions(expression: str) -> list[str]:
    """The name of every function the expression calls. Unparseable is invalid."""
    try:
        tree = parse(expression)  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise FhirPathError("invalid_expression", "the expression could not be parsed") from exc
    found: list[str] = []
    stack: list[Any] = [tree]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        if node.get("type") == "Functn":
            for child in node.get("children") or []:
                if isinstance(child, dict) and child.get("type") == "Identifier":
                    found.append(str(child.get("text") or "").strip("`"))
        stack.extend(node.get("children") or [])
    return found


def scrub(resource: dict[str, Any]) -> dict[str, Any]:
    """A copy without identifiers, narrative, notes, extensions, or patient references."""
    dropped = _TOP_LEVEL_SCRUB | _ANYWHERE_SCRUB
    cleaned = {k: _scrub_value(v) for k, v in resource.items() if k not in dropped}
    if resource.get("resourceType") == "Patient":
        cleaned = {k: v for k, v in cleaned.items() if k not in _PATIENT_SCRUB}
        cleaned.pop("id", None)
    return cleaned


def _scrub_value(value: Any) -> Any:
    if isinstance(value, dict):
        out = {k: _scrub_value(v) for k, v in value.items() if k not in _ANYWHERE_SCRUB}
        reference = out.get("reference")
        if isinstance(reference, str) and _PATIENT_REFERENCE.search(reference):
            out["reference"] = "Patient"
        return out
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    return value


async def evaluate(
    resources: list[dict[str, Any]],
    expression: str,
    *,
    fhir_version: str,
    timeout: float,
    max_results: int,
) -> tuple[list[Any], bool]:
    """Evaluate against scrubbed resources off the event loop. Returns (results, truncated)."""
    model = models[fhir_version]
    started = time.perf_counter()
    digest = hashlib.sha256(expression.encode()).hexdigest()[:12]
    outcome = "ok"
    count = 0

    def work() -> list[Any]:
        # Compiling and scrubbing are CPU work too, so they run in the thread as well.
        try:
            run = compile_path(expression, model)
        except Exception as exc:
            raise FhirPathError("invalid_expression", _reason(exc)) from exc
        data = [scrub(resource) for resource in resources[:MAX_RESOURCES]]
        # fhirpathpy evaluates a list of resources as one collection; its stub says Mapping.
        return list(run(data, {}))  # type: ignore[arg-type]

    try:
        try:
            raw = await asyncio.wait_for(asyncio.to_thread(work), timeout)
        except TimeoutError as exc:
            # The thread can't be stopped; the caps on input and expression bound it.
            raise FhirPathError(
                "evaluation_timeout", f"the expression took longer than {timeout:g}s"
            ) from exc
        except FhirPathError:
            raise
        except Exception as exc:
            raise FhirPathError("invalid_expression", _reason(exc)) from exc
        results, truncated = _limit([json_safe(item) for item in raw], max_results)
        truncated = truncated or len(resources) > MAX_RESOURCES
        count = len(results)
        return results, truncated
    except FhirPathError as exc:
        outcome = exc.code
        raise
    finally:
        logger.info(
            "fhirpath expr=%s results=%d %.0fms -> %s",
            digest,
            count,
            (time.perf_counter() - started) * 1000,
            outcome,
        )


def _reason(exc: Exception) -> str:
    """The evaluator's message when it describes the expression, not the data."""
    text = str(exc)
    if text.startswith("Not implemented: "):
        return f"unknown function: {text.removeprefix('Not implemented: ')[:60]}"
    if "arity" in text or "Cannot" in text or "Expected" in text:
        return text[:200]
    return f"the expression failed to evaluate ({type(exc).__name__})"


def _limit(results: list[Any], max_results: int) -> tuple[list[Any], bool]:
    kept: list[Any] = []
    size = 0
    for item in results[:max_results]:
        size += len(str(item))
        if size > MAX_RESULT_CHARS:
            return kept, True
        kept.append(item)
    return kept, len(results) > max_results


def json_safe(value: Any) -> Any:
    """Decimals to numbers, FHIRPath's own types (dates, quantities) to strings."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str, float)):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return str(value)


def has_scope(granted: str, resource_type: str) -> bool:
    """True when the granted scopes allow reading resource_type, or name no scopes at all.

    Accepts SMART v1 (`patient/Observation.read`, `patient/*.read`) and v2
    (`patient/Observation.rs`). Patient is read by id, so it needs only `r`.
    """
    return scope_allows(
        granted, resource_type, v1="read", v2="r" if resource_type == "Patient" else "rs"
    )
