# aiofhir in the gateway

`src/aiofhir` is the SMART on FHIR and FHIR R4 client the gateway is built on: sign-in, token refresh, the HTTP client, EHR profiles, and log redaction. It started as the [aiofhir](https://github.com/dmorand17/aiofhir) library (MIT, see `src/aiofhir/LICENSE`) and is now part of this repo, with its tests in `tests/aiofhir`. Change it like any other code here.

- [Profiles](profiles.md): what an EHR's `profile` setting changes, and how to add one.
- [Errors and logs](troubleshooting.md): what each aiofhir error becomes in a gateway response, and how to see aiofhir's logs.

## Which gateway module uses what

| aiofhir | Used by | For |
| --- | --- | --- |
| `smart.SmartClient` | `ehrs.py` | One client per EHR in `ehrs.toml`: discovery, the scope to ask for, and the client secret. EHR-launch entries use `SmartClient.for_ehr_launch`, with the entry's URL as the only allowed `iss` |
| `SmartClient.authorization_request`, `exchange_code` | `routes_auth.py` | `/auth/start` builds the authorize URL with PKCE; `/auth/callback` exchanges the code |
| `SmartClient.revoke` | `routes_auth.py` | `/auth/disconnect` revokes the refresh token, when the EHR has a revocation endpoint |
| `smart.tokens.TokenSet` | `storage.py` | The stored, encrypted token set: access and refresh tokens, expiry, scope, patient |
| `smart.tokens.RefreshingToken` | `session.py` | Refreshes a token set and hands the new one to `on_refresh`, which saves it, all under the user's lock |
| `client.FhirClient` | `chart.py`, `notes.py` | Every FHIR read, search and the one create (a note) |
| `client.RequestEvent` | `chart.py` | The per-request log line: method, redacted URL, status, attempt, milliseconds |
| `profiles` | `config.py` | The `profile` setting: `generic`, `epic` or `cerner` |
| `log.RedactingFilter`, `IsoFormatter` | `logging_setup.py` | Redaction on every log handler, and ISO 8601 timestamps |
| `errors` | `chart.py`, `routes_auth.py`, `session.py` | Mapped to the gateway's error codes; see [Errors and logs](troubleshooting.md) |

The gateway chooses its own scopes (`scopes.py`), so `SmartClient` always gets an explicit `scope`. aiofhir's scope derivation from the server's capabilities, `PatientRecord`, and SMART Backend Services are in `src/aiofhir` but unused.

## What one chart read does

1. `chart.fhir_session` loads the user's token set from the store and opens a `FhirClient` on that user's EHR, with its profile.
2. The client gets an access token from the gateway's `LockedTokenProvider` (`session.py`). A token that is due within 60 seconds is refreshed first, under the user's lock, and the new set is saved before it is used.
3. The search runs. `FhirClient`:
   - retries 429, 502, 503 and 504 responses, a dropped connection and a timeout up to twice, with backoff, honoring `Retry-After` up to 30 seconds. `create` is never retried;
   - on a 401, refreshes the token once and retries;
   - follows `next` links only inside the FHIR base, and drops a resource repeated across pages, with a warning;
   - sends a search whose URL would pass 2,000 characters as `POST [type]/_search`;
   - runs at most 4 requests at once per client, and stops after `MAX_PAGES` pages, marking the result truncated.
4. The gateway summarizes the resources and drops any that belong to another patient.

`FhirClient` itself doesn't restrict reads to a patient: the token's scope and the gateway's own checks do.
