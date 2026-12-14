# Connecting EHRs

The EHRs users can sign in to are a TOML list, usually `ehrs.toml`. It's gitignored: copy [`ehrs.example.toml`](../../ehrs.example.toml) to start. The gateway reads the list once, at startup, from the first of:

1. `EHRS_TOML`: the list's text itself, in an environment variable (multi-line is fine). For platforms that hold config as secrets.
2. The file `EHRS_FILE` names. It must exist; a missing file stops startup.
3. `ehrs.toml` in the working directory.
4. Only when `PUBLIC_BASE_URL` is on localhost, the built-in sandboxes: the three [SMART Health IT launcher](https://launch.smarthealthit.org) entries (`smarthealthit`, `smarthealthit-auto`, `smarthealthit-ehr-launch`), so `just sandbox` needs no file. Any list replaces them entirely; copy them from the end of `ehrs.example.toml` to keep them.

Each user's sign-in remembers its EHR, so every read, refresh, and disconnect goes to the right one.

**Vendor guides:** [Epic](epic.md), [athenahealth](athena.md), [Haste Health](haste.md). Any other SMART on FHIR server works with the generic setup below. To update the list on Vercel, see [Changing the list](#changing-the-list).

## The file

```toml
default = "epic"                   # optional: used when a sign-in names no EHR

[epic]                             # the EHR's id: lowercase letters, digits, - and _
name = "Epic"                      # optional: shown in the picker
fhir_base_url = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
client_id = "your-client-id"
profile = "epic"
```

Without `default`, it's the first entry that isn't `launch = "ehr"`.

| Setting | Required | Default | Meaning |
|---|---|---|---|
| `name` | no | the id | Display name in the picker |
| `fhir_base_url` | yes | | The FHIR server. The gateway finds the sign-in endpoints from its `.well-known/smart-configuration` |
| `client_id` | yes | | Your app's client id at this EHR. Not a secret |
| `client_secret_env` | no | `EHR_<ID>_CLIENT_SECRET` | The **name** of the environment variable holding the client secret. Named here, it's required: the EHR is disabled until it's set. Left out, the gateway reads `EHR_<ID>_CLIENT_SECRET` (id uppercased, `-` as `_`) and, if that's unset, treats the EHR as a public client |
| `profile` | no | `generic` | EHR quirks: `generic`, `epic`, or `cerner` (Oracle Health) |
| `scope` | no | the base scopes and every read | A list that replaces the requested scopes exactly. A read whose scope is left out returns `not_permitted`. The default list is in [`ehrs.example.toml`](../../ehrs.example.toml) |
| `fhir_version` | no | `r4` | `r4` or `r5`, used by the [FHIRPath fallback](../fhirpath.md) |
| `launch` | no | `standalone` | `ehr` for a clinician app opened from inside the EHR ([below](#ehr-launch-clinician-apps)) |
| `enabled` | no | `true` | `false` turns the EHR off without removing it |

Every EHR uses the gateway's one callback, `SMART_REDIRECT_URI`, so register that URL with each. The gateway refuses to start if the file is invalid, and the error names the EHR and setting.

**Disabled EHRs.** An EHR is disabled by `enabled = false`, or automatically when the variable its `client_secret_env` names is unset (an unset `EHR_<ID>_CLIENT_SECRET` doesn't disable it). The gateway still starts and logs why (`ehr athena-sandbox-patient is disabled: ATHENA_CLIENT_SECRET is unset`). A disabled EHR:

- shows in `GET /ehrs` with `"enabled": false`, so your app can grey it out, and is left out of the picker;
- refuses new sign-ins with `400 ehr_unavailable`, including EHR launches;
- keeps its users' stored sign-ins: their reads return `503 ehr_unavailable` until it's enabled again, then work without signing in.

## Examples

**A public sandbox** (no secret):

```toml
[my-launcher]
fhir_base_url = "https://launch.smarthealthit.org/v/r4/sim/WzMsIiIsIiIsIkFVVE8iLDAsMCwwLCIiLCIiLCIiLCIiLCIiLCIiLCIiLDAsMSwiIl0/fhir"
client_id = "fhir-gateway-sandbox"
```

To change the sandbox patient or options, build a URL at https://launch.smarthealthit.org and use its FHIR Server URL as `fhir_base_url`.

**Epic, patient sign-in** ([Epic guide](epic.md)):

```toml
[epic-sandbox-patient]
name = "Epic (sandbox) - Patient Auth"
fhir_base_url = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
client_id = "your-non-production-client-id"
profile = "epic"
```

**A confidential client.** Client secrets never go in the file; it has no field for one. Name the variable instead, and set it wherever the gateway runs:

```toml
[oracle-health]
name = "Oracle Health"
fhir_base_url = "https://fhir-myrecord.cerner.com/r4/<tenant-id>"
client_id = "your-client-id"
client_secret_env = "ORACLE_CLIENT_SECRET"
profile = "cerner"
```

```bash
ORACLE_CLIENT_SECRET=...   # .env locally
vercel env add ORACLE_CLIENT_SECRET --environment production,preview --sensitive   # Vercel; prompts for the value
```

Without `client_secret_env`, the same entry reads `EHR_ORACLE_HEALTH_CLIENT_SECRET` if it's set.

**A second list**, such as a personal sandbox: put it in another file and point that environment at it with `EHRS_FILE=<path>` in its `.env` file.

## Choosing an EHR at sign-in

**Your app's own dropdown.** List the EHRs, then pass the chosen id:

```bash
curl -s "$GW/ehrs"
```

```json
{
  "default": "athena-sandbox-patient",
  "ehrs": [
    {
      "id": "athena-sandbox-patient",
      "name": "athenahealth (sandbox) - Patient Auth",
      "enabled": true,
      "scope": ["launch/patient", "openid", "fhirUser", "offline_access",
                "patient/Patient.read", "patient/AllergyIntolerance.read"]
    },
    {
      "id": "epic-sandbox-patient",
      "name": "Epic (sandbox) - Patient Auth",
      "enabled": false,
      "scope": ["launch/patient", "openid", "fhirUser", "offline_access",
                "patient/Patient.read", "patient/MedicationRequest.read",
                "patient/MedicationStatement.read", "patient/Appointment.read"]
    }
  ]
}
```

`scope` is what sign-in requests: the EHR's `scope` from `ehrs.toml`, or the default (base scopes plus every read; shortened above). A read whose scope isn't listed returns `not_permitted`.

```bash
curl -s -o /dev/null -w '%{redirect_url}\n' -H "X-Service-Key: $KEY" \
  "$GW/auth/start?user_id=alice&ehr=epic-sandbox-patient"
```

`GET /ehrs` needs no credentials: it lists only ids, names, whether each is enabled, and the requested scopes, which every sign-in's authorize URL shows anyway. No URLs or client ids. Show disabled ones as unavailable. Without `ehr`, `/auth/start` uses `default`.

**The gateway's picker.** The `authorize_url` in a `reconnect_needed` response opens a page with a dropdown of the EHRs, then continues to the chosen one. With a single EHR, it skips straight to it.

**Switching EHRs.** Sign the user in again and pick another. The new sign-in replaces the old one and revokes its refresh token at the old EHR.

## EHR launch (clinician apps)

A clinician opens your app from inside the EHR, and the session is bound to the patient whose chart they have open. Every read then works as in the patient flow.

The flow is diagrammed in the [README](../../README.md#clinician-ehr-launch). The setup:

1. Add an entry with `launch = "ehr"`. It can share a FHIR URL with a patient entry; its client id tells them apart.

   ```toml
   [epic-sandbox-clinician]
   name = "Epic (sandbox) - Clinician"
   fhir_base_url = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
   client_id = "your-clinician-app-client-id"
   profile = "epic"
   launch = "ehr"
   ```

2. The EHR opens **your app's** launch URL with `iss` and `launch`. Your backend forwards both to the gateway with the service key, using a new `user_id` per launch, and sends the browser where the gateway says:

   ```python
   # Your app's launch URL, for example with FastAPI
   @app.get("/epic/launch")
   async def epic_launch(iss: str, launch: str):
       session = new_session_id()  # one per launch: two open patients, two sessions
       r = httpx.get(
           f"{GW}/auth/start",
           headers={"X-Service-Key": KEY},
           params={"user_id": session, "iss": iss, "launch": launch},
       )
       return RedirectResponse(r.headers["location"])
   ```

3. After sign-in returns to the first of `APP_RETURN_URLS` (or the `return_url` you passed; see [integration.md](../integration.md)), mint grants for that session with `POST /grants {"user_id": session}`.

The gateway accepts `iss` only if it is exactly the `fhir_base_url` of a `launch = "ehr"` entry; anything else gets `400 invalid_iss` before any request. By default it asks for `launch` plus the same `patient/` read scopes, so the token itself can only read that one patient. Some EHRs give clinician apps only `user/` scopes (athena, for example), which reach every patient the clinician can see. The gateway still reads only the launch patient and drops records about anyone else, but the token is broader: set `scope` without `offline_access`, so no refresh token with that reach is stored and a launch ends when the access token expires (`reconnect_needed`; launch again from the EHR). A launch from a screen with no patient fails with `patient_unbound`. EHR-launch entries never appear in `GET /ehrs` or the picker, and the sign-in audit line records a one-way reference to the clinician (`provider_ref`).

To try it without an EHR, see [testing.md](../testing.md#ehr-launch).

## Changing the list

The gateway reads the list once, at startup: change it, then restart or redeploy.

### Configuring EHRs on your platform

- **Vercel:** a Sensitive variable, `vercel env add EHRS_TOML --environment production,preview --sensitive --force --yes < ehrs.toml`, then redeploy.
- **AWS:** store `ehrs.toml` in Secrets Manager or SSM Parameter Store and inject it as the `EHRS_TOML` environment variable (an ECS task definition's `secrets`, or App Runner's runtime secrets).
- **GCP:** store it in Secret Manager and expose it as `EHRS_TOML` (Cloud Run `--set-secrets EHRS_TOML=<secret>:latest`), or mount it as a file and set `EHRS_FILE`.
- **Docker / Kubernetes:** mount the file at `/app/ehrs.toml` (or anywhere, with `EHRS_FILE`), or set `EHRS_TOML`. Restart the container.

Client secrets go in the same secret store, one variable each (`EHR_<ID>_CLIENT_SECRET` or the name in `client_secret_env`).

**Check a list before deploying it:** `just dev` with it as `./ehrs.toml`. A bad list fails at startup and names the EHR and setting.

**Keep your `ehrs.toml`.** Secret stores such as Vercel's Sensitive variables can't be read back. Your local file may be the only readable copy; keep it somewhere shared, such as a password manager, if others deploy too.

**Effects on users:**

- **Removing an EHR** signs its users out: their next read returns `reconnect_needed`.
- **Turning one off** (`enabled = false`) keeps their sign-ins; reads return `ehr_unavailable` until it's back.
- **Sign-ins from before** the EHR list existed belong to `default`.

Managing EHRs without a file is on the [roadmap](../../ROADMAP.md).
