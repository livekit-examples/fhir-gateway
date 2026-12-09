# athenahealth

Part of [Connecting EHRs](README.md), which covers `ehrs.toml` for every EHR.

How to connect the gateway to athenahealth (athenaOne): register an app in athena's developer portal, add it to `ehrs.toml`, and test in athena's preview (sandbox) environment. athena's docs are at [docs.athenahealth.com/api](https://docs.athenahealth.com/api/guides/overview).

## Endpoints

| | Preview (sandbox) | Production |
|---|---|---|
| FHIR R4 base | `https://api.preview.platform.athenahealth.com/fhir/r4` | `https://api.platform.athenahealth.com/fhir/r4` |
| Authorize | `https://api.preview.platform.athenahealth.com/oauth2/v1/authorize` | `https://api.platform.athenahealth.com/oauth2/v1/authorize` |
| Token | `https://api.preview.platform.athenahealth.com/oauth2/v1/token` | `https://api.platform.athenahealth.com/oauth2/v1/token` |

You only configure the FHIR base. The gateway finds the rest from `{base}/.well-known/smart-configuration`, which lists standalone and EHR launch, patient context, offline access, PKCE (S256), revocation, and SMART v1 and v2 scopes.

## Register the app

In athena's developer portal:

| Setting | Value | Why |
|---|---|---|
| Application type | **Web** | The gateway exchanges the code and keeps tokens on the server, so it's a confidential client with a secret. Browser (public) apps often get no refresh token. athena won't let you change this later without a new client id. |
| Audience | Patient-facing | Standalone patient sign-in. A clinician app launched from athenaOne is a separate registration (`launch = "ehr"`, see [Connecting EHRs](README.md#ehr-launch-clinician-apps)). |
| Redirect URIs | Every gateway callback, exactly: `http://127.0.0.1:8080/auth/callback`, `https://gateway.example/auth/callback` | Must equal that gateway's `SMART_REDIRECT_URI` |
| Scopes | `openid fhirUser launch/patient offline_access` plus read access to Patient, AllergyIntolerance, Condition, MedicationRequest, Medication, Observation, DiagnosticReport, Binary, Encounter, Appointment, Immunization, Procedure, CarePlan, CareTeam, Practitioner, Organization | What the gateway requests |

## Configure the gateway

```toml
[athena-sandbox-patient]
name = "athenahealth (sandbox) - Patient Auth"
fhir_base_url = "https://api.preview.platform.athenahealth.com/fhir/r4"
client_id = "your-client-id"
client_secret_env = "ATHENA_CLIENT_SECRET"
```

Set the secret wherever the gateway runs. Until it's set, this EHR is disabled (listed with `"enabled": false`, sign-in refused):

```bash
ATHENA_CLIENT_SECRET=...                  # .env.sandbox locally
vercel env add ATHENA_CLIENT_SECRET --environment production,preview --sensitive   # Vercel; prompts for the value
```

The clinician app's secret works the same way: `ATHENA_PROVIDER_CLIENT_SECRET`.

`profile` stays `generic`: athena follows SMART on FHIR, and the gateway has no athena-specific handling yet (see the gaps below).

## Clinician app (EHR launch)

A second registration, for clinicians who open your app from inside athenaOne with a patient's chart open. Register it like the patient app (type **Web**, the same redirect URIs), with a **launch URL** pointing at your app, for example `https://app.example/athena/launch`. athena opens that URL with `iss` and `launch`; your app forwards both to the gateway ([Connecting EHRs](README.md#ehr-launch-clinician-apps) has the handler).

```toml
[athena-sandbox-provider]
name = "athenahealth (sandbox) - Provider Launch"
fhir_base_url = "https://api.preview.platform.athenahealth.com/fhir/r4"
client_id = "your-provider-client-id"
client_secret_env = "ATHENA_PROVIDER_CLIENT_SECRET"
launch = "ehr"
```

The gateway accepts a launch only when athena's `iss` is exactly this `fhir_base_url` (a trailing slash is fine). If a launch fails with `invalid_iss`, compare the `iss` your launch URL received with the entry.

## Test in the sandbox

1. Put the entry above in `ehrs.toml` and set `ATHENA_CLIENT_SECRET` in `.env.sandbox`, then `just dev`.
2. Set `DEMO_EHR=athena-sandbox-patient` in `.env.sandbox` (or remove it to use the picker).
3. Run `just demo-rest athena-test`, with a user id that isn't signed in yet. Sign in with athena's preview test credentials (from the developer portal) and approve.
4. The browser ends on `{"status":"connected"}` and the terminal prints the chart.

athena checks the client id and redirect URI only after its login page, so a registration problem shows up after you sign in, not before.

## Known gaps on athena

From athena's CapabilityStatement (`/metadata`); not yet confirmed against live data.

| Read | athena | Effect |
|---|---|---|
| `get_upcoming_appointments`, `get_past_appointments` | Appointment search has no `patient` parameter (only `_id`, `ah-practice`, and named queries) | Likely fails. Use `get_encounters` for past visits |
| `get_active_medications` | MedicationRequest search notes "use with patient and intent" | May need `intent=order`, which the gateway doesn't send yet |
| Medication fallback | No MedicationStatement | Only matters for a patient with no active orders |
| `get_practitioner` | No PractitionerRole | Works, without roles |
| Most searches | An `ah-practice` parameter (athena's practice id) | Likely optional for searches by patient; unconfirmed |

Run each read once after signing in and note what fails; fixes go in an athena profile once confirmed.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| athena shows `"enabled": false`; the log says `ATHENA_CLIENT_SECRET is unset` (or `ATHENA_PROVIDER_CLIENT_SECRET`) | Set the secret in that environment and restart or redeploy |
| A clinician launch fails with `invalid_iss` | athena's `iss` differs from the entry's `fhir_base_url`; compare them |
| An error page after athena's login | The redirect URI isn't registered exactly, or the app isn't active in preview yet |
| `authorization_denied`; the log says `denied sign-in: 'access_denied': 'Policy evaluation failed …'` | athena refuses the whole sign-in when it includes a scope the app wasn't granted. Set `scope` on the entry to the scopes the portal lists for the app ([Connecting EHRs](README.md#the-file)) |
| `token_exchange_failed` at the callback | Wrong `ATHENA_CLIENT_SECRET` for this client id |
| A read returns `not_permitted` (403) | The app isn't allowed that resource: check its scopes in the portal, then sign in again |
| A read returns `upstream_failed` | athena rejected the search, for example appointments (see the gaps above). The gateway log names the resource and status |
