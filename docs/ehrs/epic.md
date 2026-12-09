# Epic

Part of [Connecting EHRs](README.md), which covers `ehrs.toml` for every EHR.

How to connect the gateway to Epic: register an app on [fhir.epic.com](https://fhir.epic.com), add it to `ehrs.toml`, and test in Epic's sandbox. Patients sign in with a standalone launch; clinicians open your app from inside Epic with an [EHR launch](#clinician-app-ehr-launch).

Epic's sandbox FHIR URL is `https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4`. The gateway finds the sign-in endpoints from it.

## Register the app

Create the app under **Build Apps** on fhir.epic.com.

| Setting | Value | Why |
|---|---|---|
| Application audience | **Patients** | The gateway uses a patient-facing standalone launch: the patient signs in and the token is bound to them. |
| SMART on FHIR version | **R4** | Every read uses R4 resources. |
| Confidential client | **Yes**, with a client secret | Epic generally issues refresh tokens only to confidential clients. Without one, users must sign in again about every hour. The gateway supports a client secret; it does not support JWT (private key) client authentication yet. |
| Redirect URIs | Every gateway callback you use, for example `http://127.0.0.1:8080/auth/callback` and `https://gateway.example/auth/callback` | Epic rejects a sign-in whose redirect URI is not an exact match. It must equal that gateway's `SMART_REDIRECT_URI`. |

### Incoming APIs

Select these R4 APIs. Epic splits several resources by category or source; the variant matters. Epic refuses any read the app did not select, and the gateway reports it as `not_permitted`.

| Gateway read | Epic APIs (R4) |
|---|---|
| `get_patient`, primary care names | Patient.Read, Practitioner.Read (Organizational Directory), PractitionerRole.Read (Organizational Directory), Organization.Read (Organizational Directory) |
| `get_active_medications` | MedicationRequest.Search (Signed Medication Order), Medication.Read |
| `get_upcoming_appointments`, `get_past_appointments` | Appointment.Search (Appointments) |
| `get_allergies` | AllergyIntolerance.Search |
| `get_active_conditions` | Condition.Search (Problems), Condition.Search (Encounter Diagnosis) |
| `get_labs` | Observation.Search (Labs) |
| `get_diagnostic_reports` | DiagnosticReport.Search (Results) |
| `get_immunizations` | Immunization.Search |
| `get_procedures` | Procedure.Search (Orders), Procedure.Search (Surgeries) |
| `get_encounters` | Encounter.Search (Patient Chart) |
| `get_report_document` | DiagnosticReport.Read (Results), Binary.Read (Results). If the catalog also lists Binary.Read for Clinical Notes or Radiology Results, select those too: Epic stores some report text there. |
| `get_care_plans` | CarePlan.Search (Longitudinal Plan of Care) |
| `get_care_team` | CareTeam.Search (Longitudinal) |
| `get_practitioner` | Practitioner.Read and PractitionerRole.Search (Organizational Directory). It also checks the link with Patient.Read and CareTeam.Search. |
| `evaluate_fhirpath` | Nothing extra: it uses the APIs above for whichever type it reads |
| `POST /v1/notes` ([notes](../notes.md)) | DocumentReference.Create (Clinical Notes), and Encounter.Read (Patient Chart) to check a named visit. Also add `patient/DocumentReference.write` to the entry's `scope` |

- **Read and Search.** A Read fetches one record by id; a Search lists the patient's records. Selecting both variants of a resource does no harm.
- **Organizational Directory or Outside Record.** Organizational Directory is the health system's own clinics, departments, and staff: what a patient's PCP and care team refer to. Outside Record covers data imported from other systems, usually through Care Everywhere. Leave the Outside Record variants off unless you want imported records; then select them on the search APIs too.
- **Labels.** Epic's catalog names can differ slightly from the table. Pick the closest match.
- **Not offered.** Epic does not appear to offer MedicationStatement in R4. The gateway only uses it when a patient has no active medication orders.

Changes to an app take time to reach the sandbox, often up to a day. Until then, sign-in fails with `invalid_client`.

## Configure the gateway

Add it to `ehrs.toml` ([`ehrs.example.toml`](../../ehrs.example.toml) has an `epic-sandbox-patient` entry):

```toml
[epic-sandbox-patient]
name = "Epic (sandbox) - Patient Auth"
fhir_base_url = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
client_id = "your-non-production-client-id"
profile = "epic"
# client_secret_env = "EPIC_CLIENT_SECRET"
```

- **Client id.** The app's Non-Production Client ID, from its page on fhir.epic.com.
- **Secret.** For a confidential client, set `EHR_EPIC_SANDBOX_PATIENT_CLIENT_SECRET` in your env file and in your platform's secrets (Sensitive on Vercel). To use another name, such as `EPIC_CLIENT_SECRET`, uncomment `client_secret_env`; the EHR is then disabled until that variable is set. Never put the secret in `ehrs.toml`.
- **Profile.** `epic` applies Epic-specific handling.
- **Scopes.** Leave `scope` out. The gateway asks for `launch/patient openid fhirUser offline_access` plus a `.read` scope per resource; Epic grants what the app's Incoming APIs allow. To [file notes](../notes.md), set `scope` to that list plus `patient/DocumentReference.write`.

Restart or redeploy, then `GET /ehrs` lists Epic.

## Test in the sandbox

1. With the entry above in `ehrs.toml`, start the gateway: `just dev`.
2. In `.env.sandbox`, set `DEMO_EHR=epic-sandbox-patient` (or remove it to use the picker).
3. Run `just demo-rest camila`, with a user id that is not signed in yet.
4. On Epic's MyChart login, sign in as a test patient, for example `fhircamila` / `epicepic1` (Camila Lopez) or `fhirderrick` / `epicepic1` (Derrick Lin). Epic's sandbox documentation lists the others.
5. Approve access. The browser ends on `{"status":"connected"}` and the terminal prints the chart.

Use a throwaway browser profile if MyChart remembers a previous login (see [testing.md](../testing.md#your-own-ehr)).

To check the stored link afterwards, `uv run --env-file .env.sandbox python scripts/tokens.py --user camila` shows the EHR, when the access token expires, and whether a refresh token was issued.

## Known gaps on Epic

| Read | Status |
|---|---|
| `get_care_plans` | Fails. Epic requires a `category` on CarePlan searches, and the gateway does not send one yet. |
| `get_active_medications` | Fails only for a patient with no active orders, if Epic rejects the MedicationStatement fallback. |
| Primary care names, `get_practitioner` | Not yet verified. Epic may expect a different scope form for Practitioner; if it refuses, primary care entries keep their id but lose their name, and `get_practitioner` fails. |

Run every read once against the sandbox and note what fails before relying on it.

## Clinician app (EHR launch)

For clinicians who open your app from inside Epic with a patient's chart open, register a second app. The gateway handles it as an EHR launch: the token is bound to the patient in context, so every read works exactly as in the patient flow.

| Setting | Value |
|---|---|
| Application audience | **Clinicians or Administrative Users** |
| SMART on FHIR version | **R4** |
| Launch type | **EHR launch** (launched from Hyperspace or the EHR's activity), not standalone |
| Launch URL | Your app's URL, for example `https://app.example/epic/launch`. Epic opens it with `iss` and `launch`. |
| Redirect URI | The gateway's `/auth/callback` (its `SMART_REDIRECT_URI`) |
| Incoming APIs | The same list as the patient app, above |

Add it to `ehrs.toml` with `launch = "ehr"`. It shares the FHIR URL with the patient entry; its own client id tells them apart:

```toml
[epic-sandbox-clinician]
name = "Epic (sandbox) - Clinician"
fhir_base_url = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
client_id = "your-clinician-app-non-production-client-id"
profile = "epic"
launch = "ehr"
```

Your launch URL forwards Epic's `iss` and `launch` to the gateway's `/auth/start` with a new session id; [Connecting EHRs](README.md#ehr-launch-clinician-apps) has the handler code. To try the flow before Epic is set up, use the launcher's simulated EHR launch: [testing.md](../testing.md#ehr-launch).

## Backend client for API testing

For calling Epic's FHIR API directly from Bruno, Postman, or curl, register a second app whose audience is **Backend Systems**. It is separate from the gateway: a backend token belongs to the app, not to a patient, so it can read any patient the app's APIs allow. Never give the gateway a backend client; it relies on the patient coming from the user's own sign-in.

- [Epic: backend OAuth 2.0 guide](https://fhir.epic.com/Documentation?docId=oauth2&section=BackendOAuth2Guide)
- [SMART App Launch: Backend Services](https://hl7.org/fhir/smart-app-launch/backend-services.html)

How it works:

| Step | Detail |
|---|---|
| Key pair | Generate an RSA key pair and upload the public key to the app as its Sandbox public key. Epic prefers RS384. A new key can take up to an hour to reach the sandbox. |
| Client assertion | A JWT signed with the private key. `iss` and `sub` are the Non-Production Client ID, `aud` is the token endpoint, `exp` is at most 5 minutes ahead, and `jti` is unique (151 characters at most). |
| Token request | `POST https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token`, form-encoded: `grant_type=client_credentials`, `client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer`, `client_assertion=<the JWT>`. |
| Token | An access token for the app, with no refresh token and no patient. Request a new one when it expires. |
| Patients | No patient is chosen at sign-in. Find a patient's FHIR id with a Patient search (for example by name and birth date), then read their records by id. |

Bruno and Postman don't sign JWT assertions on their own, so mint the token with [`scripts/epic_token.py`](../../scripts/epic_token.py) and paste it as `Authorization: Bearer <token>`:

1. Create `~/.config/fhir-gateway/epic-backend.pem` (private key, outside the repo) and `epic-backend.crt`, then upload the `.crt` as the backend app's Sandbox public key:
   ```bash
   mkdir -p ~/.config/fhir-gateway && (umask 077; openssl req -x509 -newkey rsa:2048 -nodes -keyout ~/.config/fhir-gateway/epic-backend.pem -out ~/.config/fhir-gateway/epic-backend.crt -subj /CN=fhir-gateway-epic-backend -days 1825)
   ```
2. Add to your env file, for example `.env.sandbox`:
   ```bash
   EPIC_BACKEND_CLIENT_ID=<the backend app's Non-Production Client ID>
   EPIC_BACKEND_PRIVATE_KEY=~/.config/fhir-gateway/epic-backend.pem
   ```
3. `uv run --env-file .env.sandbox python scripts/epic_token.py | pbcopy` copies a token. Its expiry and granted scope go to the terminal. Add `--scope "system/Patient.read"` to ask for a specific scope; by default it asks for the system reads Epic advertises.

Optional: `EPIC_BACKEND_FHIR_BASE_URL` (default: Epic's sandbox) and `EPIC_BACKEND_KEY_ID` (default: the key's RFC 7638 thumbprint, sent as the JWT's `kid`). The script is [`scripts/epic_token.py`](../../scripts/epic_token.py); it uses aiofhir's backend support, as the gateway's own code would.

## Production Epic customers

The sandbox app is not enough to read real patients.

- **Client id.** Each customer uses the app's Production Client ID. Epic issues it once the app is ready for production and the customer activates it.
- **FHIR URL.** Each customer has its own FHIR base URL. Epic publishes them in its endpoint directory on open.epic.com.
- **One entry per customer.** Add each as its own `ehrs.toml` entry with `profile = "epic"`, so users pick their health system from the dropdown.
- **Redirect URI.** The production gateway's `SMART_REDIRECT_URI` must be one of the app's registered redirect URIs.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Epic shows "Something went wrong trying to authorize the client", or `invalid_client` | Epic doesn't know the client yet: the app isn't marked **Ready for Sandbox**, hasn't synced (up to a day), or the id is the Production one. Also check the redirect URI matches exactly |
| `token_exchange_failed` at the callback | Wrong or missing client secret, or a public client sending a secret |
| A read returns `not_permitted` | That API is not selected on the app. |
| A read returns `upstream_failed` | It needs a category the gateway does not send, or Epic failed. The gateway log names the resource and Epic's status. |
| `reconnect_needed` about an hour after sign-in | No refresh token: the app is not confidential, or offline access was not granted. `scripts/tokens.py` shows `refresh: NO`. |
