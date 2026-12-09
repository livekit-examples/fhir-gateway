# Chart reads

Every read is an MCP tool and a REST route that run the same code. Responses are short summaries, not raw FHIR.

To try the REST routes in a browser, open `/docs` on a running gateway (Swagger UI; **Authorize** with a grant). `/openapi.json` is the spec, for Bruno, Postman, or a client generator.

**Calling a read.** Over REST, send the grant as a bearer token. Over MCP, connect to `/mcp` with the same header and call the tool by name with JSON arguments.

```bash
curl -s -H "Authorization: Bearer $GRANT" "$GW/v1/labs?limit=3&days=365"
```

```json
{"name": "get_labs", "arguments": {"limit": 3, "days": 365}}
```

**Every response** has the same shape:

```json
{"items": [...], "truncated": false, "count": 3}
```

`truncated` is `true` when the EHR had more than was returned (a `limit`, or the page cap `MAX_PAGES`).

**Rules for every read**

- **The patient is always the signed-in one.** No read takes a patient. REST refuses `patient`, `subject`, and `_id` with `400 patient_not_allowed`.
- **Codes.** Items carry `codes`: `{system, code, display}`. `system` is a readable name (ICD-10-CM, SNOMED CT, LOINC, RxNorm, CPT, CVX, ...) or the raw URI.
- **Optional arguments.** Leave them out or send `null` to get the default.
- **Empty fields are left out**, so an item only has the fields the EHR filled in.

Examples below come from the SMART Health IT sandbox (synthetic patients). Those marked *illustrative* show the shape where the sandbox has no data.

## From sign-in to a read

The patient flow with curl, against a local gateway (`just dev`):

```bash
GW=http://127.0.0.1:8080
KEY=<SERVICE_API_KEY>

# 1. App backend: start sign-in for your user, then send their browser to the Location.
curl -s -o /dev/null -w '%{redirect_url}\n' -H "X-Service-Key: $KEY" "$GW/auth/start?user_id=alice"
#    Another app sharing the gateway adds &return_url=<its page, listed in APP_RETURN_URLS>.

# 2. App backend: mint a grant for the agent session.
curl -s -X POST -H "X-Service-Key: $KEY" -d '{"user_id":"alice"}' "$GW/grants"
# {"grant": "eyJhbGciOiJIUzI1NiIs...", "expires_at": "2026-12-02T18:15:00+00:00", "scope": ["launch/patient", "openid", "fhirUser", "offline_access", "patient/Patient.read", ...]}

# 3. Agent: read the chart.
curl -s -H "Authorization: Bearer $GRANT" "$GW/v1/conditions"
```

```json
{
  "items": [
    {
      "id": "41d264ec-8ae7-4453-8a45-85cdc6be8782",
      "name": "Smokes tobacco daily",
      "codes": [{"system": "SNOMED CT", "code": "449868002", "display": "Smokes tobacco daily"}],
      "onset": "1954-12-20T23:11:46+00:00",
      "recorded": "1954-12-20T23:11:46+00:00"
    }
  ],
  "truncated": false,
  "count": 1
}
```

## Who and who's involved

### `get_patient` · `GET /v1/patient`

Who is signed in. No arguments.

```json
{
  "name": "Donnell Torphy",
  "birth_date": "1910-09-19",
  "sex": "male",
  "mrn": "9c154119-26ef-45d6-b560-c41380868b5f",
  "address": "547 Torphy Path Suite 36, Reading, Massachusetts 01801",
  "phone": "555-609-4131"
}
```

When the EHR names a primary care provider, the item adds `primary_care` (*illustrative*):

```json
"primary_care": [
  {"name": "Dr. Morgan Ellis", "kind": "practitioner", "practitioner_id": "ch-demo-practitioner"}
]
```

`kind` is `practitioner` or `organization`; pass a `practitioner_id` to `get_practitioner`. The patient's own FHIR id, other identifiers, email, and contacts are never returned.

### `get_care_team` · `GET /v1/care-team`

Practitioners on the patient's active care teams. No arguments. *Illustrative:*

```json
{
  "name": "Dr. Ana Heart",
  "kind": "practitioner",
  "practitioner_id": "dr-cardio-1",
  "roles": ["Cardiologist"],
  "care_teams": ["Heart failure"]
}
```

Role names vary by EHR; some only say "Practitioner".

### `get_practitioner` · `GET /v1/practitioners/{practitioner_id}`

Details for a practitioner from `primary_care` or the care team.

```bash
curl -s -H "Authorization: Bearer $GRANT" "$GW/v1/practitioners/dr-cardio-1"
```

```json
{"name": "get_practitioner", "arguments": {"practitioner_id": "dr-cardio-1"}}
```

*Illustrative:*

```json
{
  "name": "Ana Heart",
  "qualifications": ["MD"],
  "phone": "555-0102",
  "roles": [
    {"role": "Physician", "specialties": ["Cardiology"], "organization": "Main St Clinic",
     "locations": ["Main St, Suite 2"], "phone": "555-0103"}
  ]
}
```

Only the patient's own practitioners can be looked up. Anyone else returns no items, so a grant can't browse the EHR's staff directory.

## Medications, allergies, conditions

### `get_active_medications` · `GET /v1/medications`

No arguments. Uses active MedicationRequests, and MedicationStatements when there are none.

```json
{
  "id": "73d1661d-ee72-4673-869d-77487532ae56",
  "source": "MedicationRequest",
  "status": "active",
  "name": "24hr nicotine transdermal patch",
  "start": "1952-12-15T23:11:46+00:00",
  "codes": [{"system": "RxNorm", "code": "198031", "display": "24hr nicotine transdermal patch"}]
}
```

When the EHR has them, items also carry `dosage` and `prescriber`.

### `get_allergies` · `GET /v1/allergies`

No arguments. Skips resolved, inactive, refuted, and entered-in-error allergies. *Illustrative:*

```json
{
  "id": "allergy-1",
  "substance": "Penicillin",
  "criticality": "high",
  "onset": "2015-03-02",
  "codes": [{"system": "RxNorm", "code": "7980", "display": "Penicillin"}],
  "reactions": [{"manifestation": "Hives", "severity": "moderate"}]
}
```

### `get_active_conditions` · `GET /v1/conditions`

No arguments. Uses the problem list when there is one, otherwise all active conditions.

```json
{
  "id": "41d264ec-8ae7-4453-8a45-85cdc6be8782",
  "name": "Smokes tobacco daily",
  "codes": [{"system": "SNOMED CT", "code": "449868002", "display": "Smokes tobacco daily"}],
  "onset": "1954-12-20T23:11:46+00:00",
  "recorded": "1954-12-20T23:11:46+00:00"
}
```

## Labs and reports

### `get_labs` · `GET /v1/labs`

| Argument | Default | Range |
|---|---|---|
| `limit` | 20 | 1-50 |
| `days` | all | 1-365 days back |

```json
{
  "id": "c06fc522-8ad1-4491-9962-f99181a6fc38",
  "name": "Glucose",
  "codes": [{"system": "LOINC", "code": "2339-0", "display": "Glucose"}],
  "value": "92.00616098465927",
  "unit": "mg/dL",
  "date": "1991-11-14T23:11:46+00:00"
}
```

Items can also carry `reference_range`, `interpretation`, and `abnormal: true`. A panel groups its member results under it.

### `get_diagnostic_reports` · `GET /v1/reports`

Same `limit` and `days` as labs. Newest first; skips cancelled and entered-in-error reports.

```json
{
  "id": "249360b5-edc4-43f6-85b8-8fda2584233d",
  "name": "U.S. standard certificate of death - 2003 revision",
  "codes": [{"system": "LOINC", "code": "69409-1", "display": "U.S. standard certificate of death - 2003 revision"}],
  "category": "Laboratory",
  "status": "final",
  "date": "1992-06-22T23:11:46+00:00",
  "results": ["Cause of Death [US Standard Certificate of Death]"]
}
```

Reports can also carry `performer`, `interpreter`, `conclusion` (200 characters at most), and `attachments`: `[{"index": 0, "content_type": "application/pdf", "title": "Report"}]`. Read an attachment with `get_report_document`.

### `get_report_document` · `GET /v1/reports/{report_id}/document`

| Argument | Default | Range |
|---|---|---|
| `report_id` | required | an `id` from `get_diagnostic_reports` |
| `index` | 0 | an `index` from its `attachments` |

```bash
curl -s -H "Authorization: Bearer $GRANT" "$GW/v1/reports/ct-chest-1/document?index=0"
```

```json
{"name": "get_report_document", "arguments": {"report_id": "ct-chest-1", "index": 0}}
```

*Illustrative:*

```json
{
  "report": "ct-chest-1",
  "index": 0,
  "content_type": "text/html",
  "title": "Full report",
  "text": "CT Chest\n\nIMPRESSION: No acute findings."
}
```

Text, HTML, RTF, and PDF are read, up to 20,000 characters (`truncated: true` beyond). For anything else, or a scanned PDF with no text, `text` is empty and `note` says why. A report that isn't this patient's returns no items.

## Visits

### `get_upcoming_appointments` · `GET /v1/appointments`

| Argument | Default | Range |
|---|---|---|
| `days` | 30 | 1-365 days ahead |
| `limit` | 10 | 1-50 |

Booked, pending, or proposed appointments, soonest first. *Illustrative:*

```json
{
  "id": "appt-1",
  "status": "booked",
  "start": "2026-12-10T15:00:00Z",
  "end": "2026-12-10T15:30:00Z",
  "service": "Follow-up",
  "location": "North Clinic",
  "practitioner": "Dr. Adler"
}
```

### `get_past_appointments` · `GET /v1/appointments/past`

| Argument | Default | Range |
|---|---|---|
| `days` | all history | 1-3650 days back |
| `limit` | 10 | 1-50 |

Newest first, same fields as upcoming. `status` tells the story: `fulfilled`, `arrived`, or `checked-in` (attended), `noshow` (missed), `cancelled`, or `booked` (many EHRs never update a past appointment).

```json
{"name": "get_past_appointments", "arguments": {"limit": 5}}
```

### `get_encounters` · `GET /v1/encounters`

Same `days` and `limit` as past appointments. Visits and stays, newest first; skips planned, cancelled, and entered-in-error encounters.

```json
{
  "id": "344707a4-56da-43b6-925d-2cbec7053498",
  "type": "Death Certification",
  "codes": [{"system": "SNOMED CT", "code": "308646001", "display": "Death Certification"}],
  "encounter_class": "AMB",
  "status": "finished",
  "start": "1992-06-22T23:11:46+00:00",
  "end": "1992-06-22T23:26:46+00:00"
}
```

Encounters can also carry `reasons`, `diagnoses`, `practitioners`, `locations`, and `organization`.

## Prevention and plans

### `get_immunizations` · `GET /v1/immunizations`

| Argument | Default | Range |
|---|---|---|
| `limit` | 50 | 1-50 |

```json
{
  "id": "c93dfd60-3713-413d-9260-1e51d8526872",
  "name": "Influenza, seasonal, injectable, preservative free",
  "codes": [{"system": "CVX", "code": "140", "display": "Influenza, seasonal, injectable, preservative free"}],
  "date": "1991-10-21T23:11:46+00:00"
}
```

### `get_procedures` · `GET /v1/procedures`

`limit` (20, 1-50) and `days` (all, 1-365). Completed and in-progress procedures, newest first.

```json
{
  "id": "3f6506d8-cffd-479d-aa22-27240a3a6bd3",
  "name": "Documentation of current medications",
  "codes": [{"system": "SNOMED CT", "code": "428191000124101", "display": "Documentation of current medications"}],
  "status": "completed",
  "date": "1990-10-15T23:11:46+00:00"
}
```

Procedures can also carry `reasons`, `performers`, and `body_site`.

### `get_care_plans` · `GET /v1/care-plans`

No arguments. Active care plans.

```json
{
  "id": "72ec1ef5-b8ab-4390-ac53-7037f2a7ea9a",
  "title": "Demential management",
  "start": "1985-09-16T23:11:46+00:00",
  "activities": [
    {"name": "Education about dementia", "status": "in-progress"},
    {"name": "Promotion of use of memory skills", "status": "in-progress"}
  ],
  "codes": [{"system": "SNOMED CT", "code": "386257007", "display": "Demential management"}]
}
```

Care plans can also carry `description`, `end`, and `addresses` (the conditions they treat). On Epic, this read needs a category the gateway doesn't send yet (see [ehrs/epic.md](ehrs/epic.md)).

## Anything else

For questions no read answers, use the FHIRPath fallback: [fhirpath.md](fhirpath.md).
