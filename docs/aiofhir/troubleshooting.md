# Errors and logs

## What each aiofhir error becomes

The gateway never shows an aiofhir error to the agent or the browser. It maps each one to an error code, and logs the redacted message.

| aiofhir error | Raised when | Chart read (`chart.failure_code`) | Sign-in callback |
| --- | --- | --- | --- |
| `AuthExpired` | The EHR refused the refresh token, or there is none | `reconnect_needed`; the stored tokens are deleted | `token_exchange_failed` |
| `FhirError`, status 403 | The EHR's access policy refused the read; in Epic, usually an API missing from the app's registration | `not_permitted` | |
| `FhirError`, other status | A read or search failed after retries | `upstream_failed` | |
| `TokenError` | The token endpoint refused the request, or a patient-context token came back without a patient | `upstream_failed` | `token_exchange_failed` |
| `DiscoveryError` | The SMART configuration is missing or unusable, or the EHR doesn't support PKCE S256 | `upstream_failed`; at `/auth/start`, `502 upstream_failed` | `token_exchange_failed` |
| `TokenPersistError` | Saving a refreshed token set failed | The gateway saves the new set once more (`session.py`); if that fails too, `store_unavailable` | |

At `/auth/disconnect`, a `DiscoveryError` from `revoke` means the EHR has no revocation endpoint. That's normal (the SMART Health IT launcher has none): the gateway deletes the stored tokens anyway.

## Common problems

| Symptom | Cause |
| --- | --- |
| `upstream_failed` on every read, with `DiscoveryError` in the log | The `fhir_base_url` is wrong, or the EHR serves its SMART configuration at another path; that needs a [profile](profiles.md#adding-a-profile) |
| `not_permitted` for one read, the others work | The EHR app registration or the EHR's `scope` in `ehrs.toml` doesn't include that resource type |
| `token_exchange_failed` with "did not include a patient" in the log | The user who signed in isn't a patient (an admin, say), or the EHR dropped the patient scopes for their role |
| Users are signed out after a refresh | A rotated refresh token wasn't saved. The gateway refreshes under a per-user lock in Redis, so check that every replica uses the same `REDIS_URL` |

## Logs

`LOG_LEVEL` sets both the `fhir_gateway` and `aiofhir` loggers (`logging_setup.py`), so aiofhir's own `AIOFHIR_LOG_LEVEL` isn't needed. At `DEBUG`, aiofhir logs discovery, refreshes and retries, and the gateway logs every FHIR request through `FhirClient`'s `on_request` hook.

Redaction is on every handler: aiofhir's `RedactingFilter` removes bearer tokens, token fields, `Patient/` and `User/` ids, and identifying search values in URLs, from the message and the traceback. It is best effort: a bare id with no context can't be recognized, so treat logs as sensitive. `httpx` and `httpcore` stay at `WARNING`, because at `DEBUG` they log the `Authorization` header.

`FhirError.outcome` holds the EHR's raw OperationOutcome, which can contain PHI. The gateway never logs it; keep it that way.
