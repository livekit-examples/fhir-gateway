# Testing

How to test the gateway: offline, against the public [SMART Health IT launcher](https://launch.smarthealthit.org) (no account needed, synthetic patients, built in: the gateway uses it when no EHR list is configured), and against your own EHR. The steps work for any EHR; the launcher is the default because it needs no registration. Vendor-specific sandbox steps are in [Epic](ehrs/epic.md#test-in-the-sandbox) [athenahealth](ehrs/athena.md#test-in-the-sandbox), and [Haste Health](ehrs/haste.md#test-in-the-sandbox).

## Offline

```bash
just check   # ruff, format check, mypy, pytest
```

SMART and FHIR are mocked, so this needs no network.

## Against the sandbox

```bash
just dev      # terminal 1: gateway on http://127.0.0.1:8080
just demo-rest    # terminal 2: sign in, mint a grant, call the reads over REST
just demo-mcp     # the same over MCP
```

The first `just dev` writes `.env.sandbox` with fresh secrets. Its `DEMO_EHR` decides how sign-in looks:

| `DEMO_EHR` in `.env.sandbox` | What you get |
|---|---|
| `smarthealthit-auto` (default) | No browser: one preselected patient, no login or approval screens |
| `smarthealthit` | A browser with the launcher's login, patient picker, and approval screens |
| unset | A browser with the gateway's EHR picker first |

With a browser, finish within a few minutes and don't reload: a sign-in is single use and expires after 10 minutes. The browser ends on `{"status":"connected"}` and the terminal prints the chart.

The user id (`just demo-rest bob`) is your app's label for the user. The EHR never sees it; who logs in decides the patient.

## EHR launch

A clinician app opened from inside the EHR, with the launcher standing in for Epic.

**No browser:**

```bash
just dev                                                              # terminal 1
uv run --env-file .env.sandbox python examples/sandbox/ehr_launch.py auto  # terminal 2
```

It plays both the EHR and your app: builds a launch for a preselected clinician and patient (`--patient`, `--provider` change them), forwards it to `/auth/start`, completes sign-in, and calls a few reads.

**Through the launcher's UI:**

1. Add `APP_RETURN_URLS=http://127.0.0.1:8090/done` to `.env.sandbox` and restart `just dev`.
2. Run `uv run --env-file .env.sandbox python examples/sandbox/ehr_launch.py serve`: a small app at `http://127.0.0.1:8090/launch`.
3. On [launch.smarthealthit.org](https://launch.smarthealthit.org), choose **Provider EHR Launch** (R4), pick a clinician and a patient, set **App Launch URL** to `http://127.0.0.1:8090/launch`, and click **Launch**. The app shows the session and the patient's reads.

[`examples/sandbox/ehr_launch.py`](../examples/sandbox/ehr_launch.py) is a model for your own launch handler. Neither path tests Epic itself; that needs a registered clinician app.

## By hand

```bash
set -a; source .env.sandbox; set +a     # GATEWAY_URL and SERVICE_API_KEY

# Sign in (prints the EHR's login URL; open it in a browser)
curl -s -o /dev/null -w '%{redirect_url}\n' \
  -H "X-Service-Key: $SERVICE_API_KEY" "$GATEWAY_URL/auth/start?user_id=bob"

# Mint a grant
GRANT=$(curl -s -X POST -H "X-Service-Key: $SERVICE_API_KEY" -d '{"user_id":"bob"}' \
  "$GATEWAY_URL/grants" | python3 -c 'import sys,json;print(json.load(sys.stdin)["grant"])')

# Read
curl -s -H "Authorization: Bearer $GRANT" "$GATEWAY_URL/v1/patient" | python3 -m json.tool
curl -s -H "Authorization: Bearer $GRANT" "$GATEWAY_URL/v1/labs?limit=5" | python3 -m json.tool
curl -s -H "Authorization: Bearer $GRANT" "$GATEWAY_URL/v1/encounters?limit=3" | python3 -m json.tool

# A caller can't pick the patient: 400 patient_not_allowed
curl -s -H "Authorization: Bearer $GRANT" "$GATEWAY_URL/v1/conditions?patient=other"
```

Every route with examples is in [reads.md](reads.md). Two other ways in:

- **Swagger UI** at http://127.0.0.1:8080/docs. Use **Authorize** to set the service key or a grant.
- **MCP Inspector:** `npx @modelcontextprotocol/inspector`, choose Streamable HTTP, enter `http://127.0.0.1:8080/mcp`, and add the header `Authorization: Bearer <grant>`.

## Signing in again

A user with stored tokens gets a grant without a login. To force a new sign-in, disconnect them (prints `204`), or use a new user id:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$GATEWAY_URL/auth/disconnect" \
  -H "X-Service-Key: $SERVICE_API_KEY" -d '{"user_id":"bob"}'
```

Restarting `just dev` forgets everyone, because it keeps tokens in memory.

## The token store

To inspect stored tokens, run Redis and point the gateway at it:

```bash
docker run -d --name fhir-gateway-redis -p 127.0.0.1:6379:6379 redis:7-alpine
echo 'REDIS_URL=redis://127.0.0.1:6379/0' >> .env.sandbox
just dev
```

[`scripts/tokens.py`](../scripts/tokens.py) shows what's stored without printing any token or patient id:

```bash
uv run --env-file .env.sandbox python scripts/tokens.py --user bob
```

```
1 stored user(s), 0 sign-in(s) in progress

bob
  ehr:          smarthealthit-auto
  written:      2026-11-30 13:06:16
  access token: expires 2026-11-30 14:06:16 (in 59m 59s)
  refresh:      yes
  patient:      yes
  scope:        launch/patient openid fhirUser offline_access patient/Patient.read …
```

**Check a refresh** without waiting an hour:

```bash
uv run --env-file .env.sandbox python scripts/tokens.py --expire bob   # mark the access token expired
just demo-rest bob                                                     # the next read refreshes it
uv run --env-file .env.sandbox python scripts/tokens.py --user bob     # `written` is now, with a new expiry
```

Redis keys: `fhir-gateway:blob:<key>` (one per user, encrypted), `fhir-gateway:state:<state>` (a sign-in in progress, expires on its own), and `fhir-gateway:lock:<key>` (held briefly during a refresh).

## Your own EHR

1. Register a SMART client with the EHR. Its redirect URI is the gateway's `/auth/callback` (locally `http://127.0.0.1:8080/auth/callback`).
2. Add it to your `ehrs.toml` ([ehrs](ehrs/README.md)). For Epic, follow [ehrs/epic.md](ehrs/epic.md).
3. Use your own env file, for example `.env.ehr`: `just dev .env.ehr`, then `just demo-rest bob .env.ehr`.
4. Log in as a patient, in a throwaway browser profile so an existing EHR session isn't reused:

   ```bash
   BROWSER="open -na 'Google Chrome' --args --user-data-dir=$(mktemp -d) %s" just demo-rest bob .env.ehr
   ```

## Troubleshooting

The browser shows the callback's error; the gateway's terminal logs the reason. `just dev` logs at DEBUG: every request and search detail (never values or tokens). `LOG_LEVEL=INFO just dev` quiets it.

| You see | Cause | Fix |
|---|---|---|
| The chart prints without a login | The user already has stored tokens | [Sign in again](#signing-in-again) |
| `token_exchange_failed`, logged `did not include a patient` | No patient selected, or the account has none (often an admin login) | Pick a patient; log in as a patient |
| `token_exchange_failed`, logged `invalid_client` or `invalid_scope` | The EHR's client registration doesn't match | Check the client id, redirect URI, and scopes |
| `invalid_callback` | The sign-in expired, was reloaded, or came from an old window | Start again without reloading |
| `reconnect_needed` from a read | Tokens gone, no patient, or the refresh failed | Sign in again |
| `401 unauthorized` | The service key doesn't match the running gateway | Source the env file that gateway uses |
| `address already in use` | Another gateway is on port 8080 | Stop it or use another port |
| Epic: "Something went wrong trying to authorize the client" | Epic doesn't know the client yet | See [ehrs/epic.md](ehrs/epic.md#troubleshooting) |
