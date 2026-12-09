# Clinical notes

`POST /v1/notes` files a plain-text note on one of the signed-in patient's visits, as a FHIR `DocumentReference`. It works for both patient sign-ins and clinician (EHR launch) sign-ins. It is REST only: an agent doesn't call it as an MCP tool, so an app decides when a note is filed.

## Turn it on

1. Add `patient/DocumentReference.write` to the EHR's `scope` list in `ehrs.toml`. That list replaces the default scopes exactly, so it also lists the reads ([`scope`](ehrs/README.md#the-file)). Leave the write out for an app the EHR hasn't allowed to write.
2. Allow the write in the EHR's app registration. In Epic, select **DocumentReference.Create (Clinical Notes)** and **Encounter.Read (Patient Chart)** ([Epic](ehrs/epic.md)).
3. Users signed in before the change sign in again, so their token carries the new scope. Until then, a note returns `403 missing_scope`.

## A request

```bash
curl -s -X POST -H "Authorization: Bearer $GRANT" -H "Content-Type: application/json" \
  "$GW/v1/notes" -d '{
    "text": "Reason for visit: chest pain for two days.",
    "encounter_id": "enc-1",
    "type": "history_and_physical",
    "status": "preliminary"
  }'
```

```json
{"id": "doc-1"}
```

| Field | Required | Default | Meaning |
|---|---|---|---|
| `text` | yes | | The note, plain text, 1-20,000 characters |
| `encounter_id` | when the sign-in has no visit | the EHR launch's visit | One of the patient's Encounter ids |
| `type` | no | `progress` | `progress`, `history_and_physical`, `consultation`, `procedure`, `nurse`, `emergency`, or `discharge_summary`. Sent as its LOINC code |
| `status` | no | `preliminary` | `preliminary`: a clinician reviews and signs it in the EHR. `final`: filed as signed |

**Rules**

- **The patient is always the signed-in one.** A body with `patient` or `subject` returns `400 patient_not_allowed`.
- **The visit must be the patient's.** The gateway reads the named Encounter first. One that doesn't exist, or names another patient, returns `404 encounter_not_found` and nothing is filed. A visit from the EHR launch is used as given.
- **A note is sent once.** If the EHR doesn't answer after the note was sent, it may be filed: the gateway returns `504 outcome_unknown`, and the app should check the chart before sending it again.
- **Every note is audited** (`event=create resource=DocumentReference`), without its text.

The note's shape follows Epic's DocumentReference.Create (Clinical Notes): `text/plain` content, a LOINC note type, and one encounter. In Epic, a patient can also file to a visit that hasn't happened yet (pre-charting), with `status` `preliminary`.

## Errors

| Situation | Response |
|---|---|
| Body isn't a note: empty or long text, unknown `type` or `status`, a bad `encounter_id`, or another field | `400 invalid_note` or `400 invalid_body` |
| No `encounter_id`, and the sign-in has no visit | `400 encounter_required` |
| The sign-in didn't grant the write scope | `403 missing_scope` |
| The EHR refused the request (HTTP 403) | `403 not_permitted` |
| The visit doesn't exist or isn't the patient's | `404 encounter_not_found` |
| The EHR rejected the note (HTTP 400, 409, 412, 422) | `422 note_rejected`, with the EHR's reason in `message` |
| The EHR didn't answer after the note was sent | `504 outcome_unknown` |

Grant, sign-in, and EHR errors are the same as for the [reads](../README.md#errors).
