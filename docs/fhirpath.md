# FHIRPath fallback

`evaluate_fhirpath` (MCP) and `POST /v1/fhirpath` (REST) answer questions the [typed reads](reads.md) don't: a field they trim, a filter by code, or a combination. It evaluates a [FHIRPath](https://hl7.org/fhirpath/) expression over the signed-in patient's resources of one type. Agents should try the typed reads first: they're faster and their output is ready to read aloud.

## A request

```bash
curl -s -X POST -H "Authorization: Bearer $GRANT" -H "Content-Type: application/json" \
  "$GW/v1/fhirpath" -d '{
    "resource_type": "Observation",
    "expression": "Observation.where(code.coding.code='\''2339-0'\'').value.ofType(Quantity).value",
    "search_params": {"category": "laboratory"},
    "max_results": 3
  }'
```

Over MCP, the same arguments:

```json
{
  "name": "evaluate_fhirpath",
  "arguments": {
    "resource_type": "Observation",
    "expression": "Observation.where(code.coding.code='2339-0').value.ofType(Quantity).value",
    "search_params": {"category": "laboratory"},
    "max_results": 3
  }
}
```

```json
{
  "items": [{"value": 87.28721226699079}, {"value": 97.52761663751653}, {"value": 86.67428262877408}],
  "truncated": true,
  "count": 3
}
```

| Argument | Required | Notes |
|---|---|---|
| `resource_type` | yes | One type, listed below |
| `expression` | yes | Starts with the resource type; up to 1,000 characters |
| `search_params` | no | Narrows what's fetched before evaluating, such as `{"category": "laboratory"}` |
| `max_results` | no | 1-500, default 100 |

The expression runs over **all** fetched resources together, so `count()`, `distinct()`, and `first()` work across them. Each result is `{"value": ...}`. An empty list can mean a wrong path as well as no data.

## Examples

Checked against the SMART Health IT sandbox.

| Question | `resource_type` | `search_params` | Expression |
|---|---|---|---|
| Latest glucose value | Observation | `{"category": "laboratory"}` | `Observation.where(code.coding.code='2339-0').value.ofType(Quantity).value.first()` |
| Which lab tests are on file | Observation | `{"category": "laboratory"}` | `Observation.code.text.distinct()` |
| Systolic blood pressures | Observation | `{"category": "vital-signs"}` | `Observation.where(code.coding.code='55284-4').component.where(code.coding.code='8480-6').value.ofType(Quantity).value` |
| Body weights | Observation | `{"category": "vital-signs"}` | `Observation.where(code.text='Body Weight').value.ofType(Quantity).value` |
| How many flu shots | Immunization | | `Immunization.where(vaccineCode.text.contains('Influenza')).count()` |
| Each vaccine with its date | Immunization | | `Immunization.select(vaccineCode.text + ' on ' + occurrence.ofType(dateTime).toString())` |
| Resolved conditions | Condition | | `Condition.where(clinicalStatus.coding.code='resolved').code.text` |
| Kinds of visits | Encounter | | `Encounter.type.text.distinct()` |
| Stopped medications | MedicationRequest | | `MedicationRequest.where(status='stopped').medicationCodeableConcept.text` |
| Official first name | Patient | | `Patient.name.where(use='official').given.first()` |
| Preferred language | Patient | | `Patient.communication.language.text` |

Codes differ between EHRs. Blood pressure, for example, is LOINC `55284-4` in this sandbox and often `85354-9` elsewhere. When unsure, list what's there first (`Observation.code.text.distinct()`), then filter.

## Rules

| | |
|---|---|
| **Patient** | Always the signed-in patient. There's no patient argument. |
| **Types** | Patient (read by id), MedicationRequest, MedicationStatement, Appointment, AllergyIntolerance, Condition, Observation, CareTeam, CarePlan, DiagnosticReport, Immunization, Procedure, Encounter. |
| **Scrubbed first** | Resources lose identifiers, narrative (`text`), notes, `contained`, `meta`, and extensions. Patient references become `Patient`; the Patient resource loses its id, contacts, photo, and links. An expression sees nothing the typed reads would hide. |
| **Functions** | FHIRPath's filtering, navigation, string, math, date, and conversion functions. `trace`, `resolve`, `defineVariable`, `memberOf`, and unknown functions are refused before anything is fetched. |
| **Search parameters** | Per type, for example `category`, `code`, `date`, `status` (Observation) or `date`, `status`, `class`, `type` (Encounter). `patient`, `subject`, `_include`, `_revinclude`, and `_has` are never accepted. |
| **Limits** | 1,000-character expressions, `MAX_PAGES` pages and 500 resources fetched, 500 results and 50,000 characters returned, and 2 seconds to evaluate (`FHIRPATH_TIMEOUT_SECONDS`). |
| **FHIR version** | The EHR's `fhir_version` in [ehrs.toml](ehrs/README.md) (`r4` by default, or `r5`) sets the type model for `ofType()` and choice types. |
| **Logs** | The expression's hash, the result count, time, and outcome. Never values. |
| **Off switch** | `FHIRPATH_ENABLED=false` removes the route and the tool. |

## Errors

Each error has a code and a message the agent can act on. Over MCP they're tool errors: `function_not_allowed: function not allowed: trace`.

| Code | REST | When |
|---|---|---|
| `invalid_expression` | 400 | Won't parse, fails to evaluate, or an argument is out of range |
| `function_not_allowed` | 400 | Uses a refused function |
| `invalid_search_param` | 400 | A search parameter isn't allowed for that type |
| `invalid_resource_type` | 400 | A type not in the list |
| `evaluation_timeout` | 400 | Took longer than the timeout |
| `missing_scope` | 403 | The sign-in didn't grant read access to that type, or the EHR refused it |

```json
{"error": "function_not_allowed", "message": "function not allowed: trace"}
```
