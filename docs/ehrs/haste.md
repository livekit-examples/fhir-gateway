# Haste Health

Part of [Connecting EHRs](README.md), which covers `ehrs.toml` for every EHR.

How to connect the gateway to [Haste Health](https://haste.health/), an open-source FHIR R4 server with a hosted option and a built-in SMART on FHIR authorization server: register a client application in a Haste project, add it to `ehrs.toml`, and sign in as a patient. Haste's docs are at [haste.health/docs](https://haste.health/docs/auth/authentication/smart_on_fhir).

## Endpoints

Every Haste project has its own base URL:

```
https://api.haste.health/w/<tenant>/<project>/api/v1/fhir
```

`<tenant>` is your Haste account and `<project>` a project inside it (each project has its own data, users, and policies). A self-hosted server uses its own host in place of `api.haste.health`. The Admin App's **Settings** page shows the FHIR base URL and the OIDC endpoints for the project.

You only configure the FHIR base. The gateway finds the rest from `{base}/.well-known/smart-configuration`, which lists standalone and EHR launch, patient context, offline access, PKCE (S256), public and confidential clients, and SMART v1 and v2 scopes.

Use the base without a version segment. Haste still answers the older `.../api/v1/fhir/r4` form, but access tokens are issued for the version-less base ([Haste: Intro to FHIR](https://haste.health/docs/api/rest_api/fhir/intro)).

## Register the app

In the project's Admin App, open **ClientApplication**, choose **New ClientApplication**, and fill in the form (or paste JSON on the JSON tab), then **Actions → Create** ([Haste: Client Registration](https://haste.health/docs/auth/authentication/client_registration)). Haste has no dynamic client registration.

| Setting | Value | Why |
|---|---|---|
| Client ID | Any unique id, for example `fhir-gateway` | Goes in `client_id` |
| Grant types | `authorization_code`, `refresh_token` | Sign-in, and refresh so reads keep working after the access token expires |
| Response types | `code` | Haste's registration examples show `token`; the gateway uses the authorization code flow |
| Redirect URIs | Every gateway callback, exactly: `http://127.0.0.1:8080/auth/callback`, `https://gateway.example/auth/callback` | Must equal that gateway's `SMART_REDIRECT_URI` |
| Scope | `openid fhirUser launch/patient offline_access patient/*.rs` | What the gateway requests (see [scopes](#scopes) below) |
| Secret | Optional | Set one for a confidential client; leave it out for a public client (PKCE only) |

The same as JSON:

```json
{
  "resourceType": "ClientApplication",
  "id": "fhir-gateway",
  "name": "FHIR Gateway",
  "grantType": ["authorization_code", "refresh_token"],
  "responseTypes": "code",
  "redirectUri": ["http://127.0.0.1:8080/auth/callback"],
  "scope": "openid fhirUser launch/patient offline_access patient/*.rs"
}
```

## Configure the gateway

A public client:

```toml
[haste-sandbox-patient]
name = "Haste Health (sandbox) - Patient Auth"
fhir_base_url = "https://api.haste.health/w/<tenant>/<project>/api/v1/fhir"
client_id = "fhir-gateway"
scope = ["launch/patient", "openid", "fhirUser", "offline_access", "patient/*.rs"]
```

`scope` must match the ClientApplication's scopes; without it, Haste refuses the gateway's default per-resource scopes ([scopes](#scopes)).

For a confidential client, name the secret's variable too, and set it wherever the gateway runs. Until it's set, this EHR is disabled:

```toml
client_secret_env = "HASTE_CLIENT_SECRET"
```

```bash
HASTE_CLIENT_SECRET=...                  # .env.sandbox locally
vercel env add HASTE_CLIENT_SECRET --environment production,preview --sensitive   # Vercel; prompts for the value
```

`profile` stays `generic`: Haste follows SMART on FHIR, and the gateway has no Haste-specific handling.

## Test data and patient sign-in

**Data.** Load Synthea patients with the `haste-health` CLI ([Haste: Load Sample Data](https://haste.health/docs/getting_started/load_sample_data)): the `hospitalInformation*.json` and `practitionerInformation*.json` bundles once per project, then one transaction per patient bundle. Hosted tenants are rate limited per 15-minute window; the free tier fits about 20 patients per window.

**Patient sign-in.** Standalone launch has no patient picker: the token's patient is the signed-in Haste user's own, from a `Membership` in the project whose `link` points at a Patient ([Haste: Membership](https://haste.health/docs/auth/authorization/membership)). A user with no linked patient, such as a tenant admin, gets a token with no `patient`, and the gateway refuses the sign-in with `patient_unbound`.

To sign in as a Synthea patient, in the project's console create a Membership for your Haste user, linked to one of the loaded patients:

```json
{
  "resourceType": "Membership",
  "user": { "reference": "User/<your-user-id>" },
  "link": { "reference": "Patient/<synthea-patient-id>" }
}
```

A Membership only grants entry: what the user can read comes from the `AccessPolicyV2` its `AccessPolicyV2Assignment` points at ([Haste: Identity & access control](https://haste.health/docs/core_concepts/identity_access_control)), so the user also needs a policy that lets them read that patient's records.

## Test in the sandbox

Sign in through Haste and run a FHIR read end to end:

1. Put the entry above in `ehrs.toml` (and `HASTE_CLIENT_SECRET` in `.env.sandbox` for a confidential client), then `just dev`. A bad entry stops startup and names the setting.
2. Check the gateway sees it: `curl -s http://127.0.0.1:8080/ehrs` lists `haste-sandbox-patient` with `"enabled": true`.
3. Set `DEMO_EHR=haste-sandbox-patient` in `.env.sandbox` (or remove `DEMO_EHR` to use the picker).
4. Run `just demo-rest haste-test`, with a user id that isn't signed in yet. The browser opens Haste's login: sign in as the patient user and approve.
5. The browser ends on `{"status":"connected"}` and the terminal prints each read. `get_patient` returning the linked Synthea patient confirms sign-in and a basic FHIR query both work.

With `REDIS_URL` set, `uv run --env-file .env.sandbox python scripts/tokens.py --user haste-test` shows whether the stored sign-in has a patient and a refresh token.

## Scopes

Haste allows only scopes listed on the ClientApplication, matched exactly. The gateway's default scopes name each resource in SMART v1 form (`patient/Patient.read`, ...), so with a client registered for `patient/*.rs`, Haste refuses the sign-in with `invalid_scope`: "Requested scope 'patient/Patient.read' is not allowed". Set `scope` on the entry to match the client; the gateway accepts `patient/*.rs` for every read:

```toml
scope = ["launch/patient", "openid", "fhirUser", "offline_access", "patient/*.rs"]
```

Haste's own docs disagree about `patient/` scopes: the SMART page says they're bound to the launch patient, while the client registration page says they aren't enforced yet and that patient-level requests are rejected, recommending `user/` scopes. If reads fail with `not_permitted` or `upstream_failed` (403) after a good sign-in, that's the likely cause. `user/*.rs` reaches every patient the user can see; the gateway still reads only the signed-in patient, but leave `offline_access` out with `user/` scopes so no refresh token with that reach is stored (as for [athena's clinician app](README.md#ehr-launch-clinician-apps)).

## Known gaps on Haste

Not yet confirmed against live data.

| Area | Haste | Effect |
|---|---|---|
| Scope matching | Only the ClientApplication's scopes, exactly | Set `scope` on the entry ([scopes](#scopes)) |
| `patient/` scopes | Docs conflict on enforcement (see [scopes](#scopes)) | Reads may be refused after sign-in |
| Patient context | Only for users linked to a Patient | Users without a link can't sign in through the gateway |
| FHIR version | R4 only; a project's version is fixed when it's created | Keep `fhir_version` at its default, `r4` |

Run each read once after signing in and note what fails.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Haste shows `"enabled": false`; the log says `HASTE_CLIENT_SECRET is unset` | Set the secret in that environment and restart, or drop `client_secret_env` for a public client |
| Haste answers `invalid_scope`: "Requested scope 'patient/Patient.read' is not allowed" | The entry has no `scope`, so the gateway asks for its defaults. Set `scope` to the client's scopes ([scopes](#scopes)) |
| An error from Haste before or after its login page | The redirect URI isn't registered exactly, the client id is wrong, or the app lacks `authorization_code` |
| Sign-in ends at `?status=error&error=patient_unbound` | The Haste user you signed in as has no Membership linked to a Patient ([patient sign-in](#test-data-and-patient-sign-in)) |
| `token_exchange_failed` at the callback | Wrong client secret, or a public client sending one |
| A read returns `not_permitted` (403) | A scope the app wasn't granted, or Haste's `patient/` enforcement (see [scopes](#scopes)) |
| `reconnect_needed` about an hour after sign-in | No refresh token: the app lacks the `refresh_token` grant or `offline_access` |
