<h1 align="center">fhir-gateway</h1>

<p align="center">
  <em>SMART on FHIR for AI agents, without handing them a FHIR token</em>
</p>

<p align="center">
  <a href="https://github.com/livekit-examples/fhir-gateway/actions/workflows/ci.yml"><img src="https://github.com/livekit-examples/fhir-gateway/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.14%2B-blue.svg" alt="Python 3.14+"></a>
  <a href="https://hl7.org/fhir/smart-app-launch/"><img src="https://img.shields.io/badge/FHIR-R4%20%C2%B7%20SMART-orange.svg" alt="FHIR R4, SMART on FHIR"></a>
  <a href="https://docs.livekit.io/agents/"><img src="https://img.shields.io/badge/LiveKit-Agents-black.svg" alt="LiveKit Agents"></a>
</p>

<hr/>

> [!WARNING]
> **An example, not for production use.** This repository shows one way to connect a LiveKit agent to an EHR. It is not a supported product, and it is not a HIPAA compliance product: it comes with no warranty and no business associate agreement (BAA). Use synthetic or sandbox data. Before anything touches real patient data, do your own security, privacy and compliance review.

fhir-gateway lets a [LiveKit](https://docs.livekit.io/agents/) voice agent read a patient's chart from an EHR. It signs the user in with SMART on FHIR, keeps their tokens encrypted, and makes every FHIR request itself. The agent calls chart tools over MCP or REST with a short-lived grant and gets compact, readable summaries back. It never sees a FHIR token and can't choose which patient it reads. Any agent that speaks MCP or HTTP can use it the same way; [`examples/livekit_agent`](examples/livekit_agent) is a working LiveKit voice agent built on it.

## ✨ Why a gateway

- **No EHR credentials in the agent.** The agent holds a 15-minute grant that only this gateway accepts. FHIR tokens never leave the server.
- **The agent can't choose the patient.** Every read runs as the patient on the user's sign-in. No tool takes a patient, and any record naming another patient is dropped.
- **Less PHI reaches the model.** Reads return short summaries (names, values, dates), not raw FHIR. Identifiers, notes, and narrative are left out.
- **SMART on FHIR in one place.** Sign-in, PKCE, scopes, token refresh, revocation, several EHRs, and EHR quirks (Epic, Oracle Health, athenahealth) live here instead of in every agent. The SMART and FHIR client underneath is [aiofhir](https://github.com/dmorand17/aiofhir), vendored in `src/aiofhir`.

## 🚀 Quick start

Requires Python 3.14+, [uv](https://docs.astral.sh/uv/), and [just](https://just.systems/). This runs against the public [SMART Health IT launcher](https://launch.smarthealthit.org), so no EHR account is needed:

```bash
just sync
just dev         # terminal 1: the gateway on http://127.0.0.1:8080, API docs at /docs
just demo-rest   # terminal 2: sign in a synthetic patient, mint a grant, call the reads
just demo-mcp    # terminal 2: the same over MCP
```

For your own EHR, run the same gateway with your EHR list:

1. Register a SMART app with the EHR, with `http://127.0.0.1:8080/auth/callback` as its redirect URI. [docs/ehrs](docs/ehrs/README.md) has a guide for each supported EHR.
2. `cp ehrs.example.toml ehrs.toml`, keep your EHRs, and set their `client_id`s. This list replaces the built-in sandboxes.
3. In `.env.sandbox` (the first `just dev` writes it):
   - add each EHR's client secret as `EHR_<ID>_CLIENT_SECRET`, for example `EHR_EPIC_CLIENT_SECRET`, or under the name its `client_secret_env` gives. A public client has no secret;
   - set `DEMO_EHR` to your EHR's id, or remove it to pick from a list at sign-in.
4. Restart `just dev`, then run `just demo-rest`: it opens the EHR's login page in your browser.

To deploy, start from [`.env.example`](.env.example) and see [Deploy](#-deploy).

## 🧪 Examples

| Example | Shows | Needs |
|---|---|---|
| [`examples/sandbox`](examples/sandbox) | The app backend and the agent as scripts: sign-in, grants, every read over REST and MCP, and an EHR launch. Run with `just demo-rest` and `just demo-mcp` | Nothing: the public SMART Health IT launcher |
| [`examples/livekit_agent`](examples/livekit_agent) | A LiveKit voice agent with chart tools. The app backend mints a grant and hands it to the agent at dispatch; the agent never holds the service key. Run with `just agent` | A LiveKit Cloud project, and a user signed in once |

[docs/livekit-agents.md](docs/livekit-agents.md) walks through the LiveKit integration: dispatch, the grant, MCP or REST tools, and refreshing an expired grant.

## 🧭 How it works

Your **app backend** holds the service key: it starts sign-in and mints grants. The **agent** only ever holds a grant. There are two ways a session begins.

### Patient sign-in

The patient signs in to their EHR from your app. The token is bound to their own record.

```mermaid
sequenceDiagram
    autonumber
    actor User as Patient (browser)
    participant App as App backend
    participant Agent as AI agent
    participant GW as FHIR gateway
    participant EHR as EHR

    App->>GW: GET /auth/start?user_id (service key)
    GW-->>User: redirect to the EHR
    User->>EHR: log in and approve
    EHR->>GW: GET /auth/callback?code
    Note over GW: tokens stored, encrypted
    App->>GW: POST /grants {user_id} (service key)
    GW-->>App: grant (JWT, 15 min)
    App->>Agent: grant
    Agent->>GW: MCP tool or GET /v1/... (Bearer grant)
    GW->>EHR: FHIR search as the signed-in patient
    GW-->>Agent: short summary
```

### Clinician (EHR launch)

A clinician opens your app from inside the EHR with a patient's chart open. The token is bound to that patient. Setup: [docs/ehrs](docs/ehrs/README.md#ehr-launch-clinician-apps).

```mermaid
sequenceDiagram
    autonumber
    actor Clinician as Clinician (in the EHR)
    participant EHR as EHR
    participant App as App backend
    participant GW as FHIR gateway
    participant Agent as AI agent

    Clinician->>EHR: open your app from a patient's chart
    EHR->>App: GET your launch URL?iss&launch
    App->>GW: GET /auth/start?user_id=session&iss&launch (service key)
    Note over GW: iss must match a launch = "ehr" entry
    GW-->>Clinician: redirect to the EHR's authorize page
    EHR->>GW: GET /auth/callback?code (approved silently)
    Note over GW: token bound to the launched patient
    App->>GW: POST /grants {user_id: session} (service key)
    GW-->>App: grant
    App->>Agent: grant
    Agent->>GW: MCP tool or GET /v1/... (Bearer grant)
    GW->>EHR: FHIR search as the launched patient
```

What differs: the EHR starts the flow, not your app; the patient comes from the clinician's open chart, not from who logs in; and each launch gets its own session id. After sign-in, grants and reads are the same.

### In practice

[docs/reads.md](docs/reads.md#from-sign-in-to-a-read) walks the patient flow with curl, from `/auth/start` to a read. Over MCP, the agent connects to `/mcp` with `Authorization: Bearer <grant>` and calls a tool such as `get_active_conditions`.

## 🔒 Security model

- **Grants** are HS256 JWTs: audience-pinned, short-lived, with no patient id or FHIR token inside. Sign-in tickets can't be used as grants.
- **Tokens** are encrypted with Fernet and stored under an HMAC of your user id. Refreshes happen under a per-user lock.
- **Patients** come only from the sign-in. REST refuses `patient`, `subject`, and `_id` parameters, and records naming another patient are dropped.
- **Logs** never contain tokens, grants, patient ids, or clinical values. Audit lines record the event, outcome, and a one-way user reference.

## 🏥 Supported EHRs

Any FHIR R4 server that supports SMART on FHIR can be added in `ehrs.toml` ([example](ehrs.example.toml)). These are configured or tested so far:

| EHR / FHIR server | Patient sign-in | Clinician (EHR launch) | Status | Guide |
|---|---|---|---|---|
| [SMART Health IT launcher](https://docs.smarthealthit.org/) | ✓ | ✓ (simulated) | Tested end to end | [testing](docs/testing.md) |
| [Epic](https://fhir.epic.com/) | ✓ | Configurable | Tested in the sandbox; report documents need DiagnosticReport.Read, care plans aren't supported yet | [epic](docs/ehrs/epic.md) |
| [athenahealth](https://docs.athenahealth.com/api/guides/overview) | Configured | Configured | Sandbox clients registered, not yet tested; appointments likely unsupported | [athena](docs/ehrs/athena.md) |
| [Haste Health](https://haste.health/docs/auth/authentication/smart_on_fhir) | Configurable | Configurable | Untested; `patient/` scope enforcement unconfirmed | [haste](docs/ehrs/haste.md) |
| [Oracle Health (Cerner)](https://docs.oracle.com/en/industries/health/millennium-platform-apis/mfrap/r4_overview.html) | Profile available | Profile available | Untested | [ehrs](docs/ehrs/README.md) |

Names link to each vendor's API docs. "Tested" means signed in and read live data. Gaps for each EHR are listed in its guide.

## 🩺 Chart reads

Every read is an MCP tool and a REST route. [docs/reads.md](docs/reads.md) has a request and response example for each.

| MCP tool | REST route | Returns |
|---|---|---|
| `get_patient` | `GET /v1/patient` | Who is signed in, and their primary care provider |
| `get_care_team` | `GET /v1/care-team` | Practitioners on active care teams, such as specialists |
| `get_practitioner` | `GET /v1/practitioners/{id}` | One of the patient's practitioners: qualifications, specialties, phone |
| `get_active_medications` | `GET /v1/medications` | Current medications |
| `get_allergies` | `GET /v1/allergies` | Current allergies and reactions |
| `get_active_conditions` | `GET /v1/conditions` | Active conditions, problem list first |
| `get_labs` | `GET /v1/labs` | Lab results, newest first |
| `get_diagnostic_reports` | `GET /v1/reports` | Lab, imaging, and pathology reports, with attachments listed |
| `get_report_document` | `GET /v1/reports/{id}/document` | The text of a report attachment (text, HTML, RTF, or PDF) |
| `get_upcoming_appointments` | `GET /v1/appointments` | Appointments from now on |
| `get_past_appointments` | `GET /v1/appointments/past` | Past appointments, with status |
| `get_encounters` | `GET /v1/encounters` | Visits and stays |
| `get_immunizations` | `GET /v1/immunizations` | Completed immunizations |
| `get_procedures` | `GET /v1/procedures` | Completed and in-progress procedures |
| `get_care_plans` | `GET /v1/care-plans` | Active care plans |
| `evaluate_fhirpath` | `POST /v1/fhirpath` | A fallback for anything else: a FHIRPath expression over the patient's data ([docs/fhirpath.md](docs/fhirpath.md)) |

### API reference

Every running gateway serves interactive docs for its REST routes, generated by FastAPI from the code:

| URL | What |
|---|---|
| `/docs` | Swagger UI. **Authorize** with the service key or a grant, then try any route in the browser |
| `/redoc` | The same reference, as a readable page |
| `/openapi.json` | The OpenAPI spec. Import it into Bruno, Postman, or a client generator |

For example, http://127.0.0.1:8080/docs locally. MCP isn't part of the OpenAPI spec: an MCP client lists the tools and their arguments itself (`tools/list`), and [docs/reads.md](docs/reads.md) covers both.

### Errors

| Situation | REST | MCP |
|---|---|---|
| Grant missing, expired, or wrong | `401 {"error": "invalid_grant"}` | HTTP `401` (`invalid_token`) |
| The user must sign in again | `401 {"error": "reconnect_needed", "authorize_url": "..."}` | Tool error `reconnect_needed: ...` |
| Bad argument, such as `days` out of range | `400 {"error": "invalid_window"}` | Tool error with the reason |
| The EHR refused the read (HTTP 403), usually because the app isn't allowed it | `403 {"error": "not_permitted"}` | Tool error `not_permitted: ...` |
| Other EHR error | `502 {"error": "upstream_failed"}` | Tool error `upstream_failed: ...` |
| The user's EHR is disabled (turned off, or its secret is missing) | `503 {"error": "ehr_unavailable"}` | Tool error `ehr_unavailable: ...` |
| Token store failure | `503 {"error": "store_unavailable"}` | Tool error `store_unavailable: ...` |

`authorize_url` is a sign-in link for the user. Show it in your app, not through the agent: tool output ends up in transcripts.

## 📝 Clinical notes

`POST /v1/notes` files a plain-text note on one of the signed-in patient's visits, as a `DocumentReference`. It needs `patient/DocumentReference.write` in the EHR's `scope`, and it's REST only, not an MCP tool. See [docs/notes.md](docs/notes.md).

## ⚙️ Configuration

Settings are environment variables ([`.env.example`](.env.example)). The EHRs users can sign in to are a TOML list: `EHRS_TOML`, else the `EHRS_FILE` file, else `ehrs.toml` (gitignored). One is required unless `PUBLIC_BASE_URL` is on localhost, where the built-in SMART Health IT sandboxes stand in. [`ehrs.example.toml`](ehrs.example.toml) is the template, described in [docs/ehrs](docs/ehrs/README.md).

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SMART_REDIRECT_URI` | yes | | Public URL of `/auth/callback`, registered with every EHR |
| `GATEWAY_SECRET` | no | | 32+ characters. Derives the next three secrets when they're unset |
| `FERNET_KEYS` | unless `GATEWAY_SECRET` | derived | Encrypts stored tokens. Comma-separated Fernet keys |
| `STORE_HMAC_SECRET` | unless `GATEWAY_SECRET` | derived | 16+ characters. Hides user ids in Redis keys and audit logs |
| `GRANT_SECRET` | unless `GATEWAY_SECRET` | derived | 32+ characters. Signs grants and sign-in tickets |
| `SERVICE_API_KEY` | yes | | 16+ characters. Your app backend's key (`X-Service-Key`) |
| `REDIS_URL` | unless local | | Token store. May be unset only when `PUBLIC_BASE_URL` is on localhost; tokens then live in one process and vanish on restart |
| `PUBLIC_BASE_URL` | in production | | Origin used in `authorize_url` links. On localhost (`http://127.0.0.1:8080`), it also lets the gateway run without Redis |
| `APP_RETURN_URLS` | in production | | Comma-separated pages the browser may return to after sign-in, with `?status=connected` or `?status=error&error=<code>`. The first is the default; an app names another as `return_url` on `/auth/start`, matched exactly |
| `EHRS_TOML` | no | | The EHR list's text itself, from your platform's secrets; wins over `EHRS_FILE` |
| `EHRS_FILE` | no | `ehrs.toml` | Path to the EHR list. Named, it must exist. Unset with no `ehrs.toml`, only a local gateway starts, on the built-in sandboxes |
| `EHR_<ID>_CLIENT_SECRET` | per EHR | | An EHR's client secret (id uppercased, `-` as `_`), unless its entry names another variable in `client_secret_env` |
| `GRANT_TTL_SECONDS` | no | `900` | Grant lifetime, 60-3600 |
| `MAX_PAGES` | no | `3` | FHIR search pages per read |
| `FHIRPATH_ENABLED` | no | `true` | `false` removes the FHIRPath fallback |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` adds every request and FHIR search detail. Values and tokens are never logged |

`just secrets` generates `GATEWAY_SECRET` and `SERVICE_API_KEY`. One secret is simpler for a demo, but it can't be rotated in parts: changing it signs every user out and orphans the stored token rows. In production, set `FERNET_KEYS`, `STORE_HMAC_SECRET`, and `GRANT_SECRET` explicitly; each one set wins over `GATEWAY_SECRET`, and Fernet key rotation needs `FERNET_KEYS`. `SERVICE_API_KEY` is never derived, so it rotates on its own.

`GRANT_AUDIENCE`, `SIGNIN_TTL_SECONDS`, `STATE_TTL_SECONDS`, `FHIRPATH_TIMEOUT_SECONDS`, and `LOG_UTC` are described in `.env.example`.

## 🚢 Deploy

Several apps can share one deployment or each run their own: see [docs/integration.md](docs/integration.md).

- **Redis.** Set `REDIS_URL` for any deployment; the gateway won't start without one unless `PUBLIC_BASE_URL` is on localhost. Any Redis 6.2+ or Valkey reachable from the gateway works: ElastiCache or MemoryDB on AWS, Memorystore on GCP (not cluster mode), or a hosted one such as Upstash. Redis holds the encrypted tokens and the per-user refresh lock, so several replicas can run without signing users out. Make it durable (AOF or RDB).
- **Vercel.** The entrypoint is `vercel_app:app`. Set the required variables and a `rediss://` (TLS) `REDIS_URL`. Leave Deployment Protection off: browsers, EHR redirects, and agents call the gateway directly.
- **Secrets on Vercel.** Every secret, including each EHR's `client_secret_env` variable, is a Sensitive environment variable in the project. With the [Vercel CLI](https://vercel.com/docs/cli):

  ```bash
  vercel link                                                                         # once per checkout
  vercel env add ATHENA_CLIENT_SECRET --environment production,preview --sensitive   # prompts for the value
  ```

  The value is prompted for and never lands in shell history. Push or redeploy for a new value to take effect. Until the secret an `ehrs.toml` entry names in `client_secret_env` is set, that EHR is disabled: the gateway still starts, logs a warning, and lists the EHR with `"enabled": false`.
- **The EHR list on Vercel.** `ehrs.toml` isn't in git, so Vercel gets its text as the Sensitive variable `EHRS_TOML`: `vercel env add EHRS_TOML --environment production,preview --sensitive --force --yes < ehrs.toml`, then redeploy. AWS, GCP, and Kubernetes are in [docs/ehrs](docs/ehrs/README.md#configuring-ehrs-on-your-platform).
- **Docker.** Each release publishes an image: `docker pull ghcr.io/livekit-examples/fhir-gateway:<version>`. `docker compose up --build` runs it with Redis; set `EHRS_TOML` in `.env` or uncomment the mount in `docker-compose.yml` for your EHR list. Elsewhere, mount it at `/app/ehrs.toml` or set `EHRS_TOML`. It runs as a non-root user on port 8080, with `/health` as its healthcheck.
- **Proxies.** If your proxy logs requests, strip query strings on `/auth/callback` and `/auth/start`: they carry an authorization code or sign-in ticket.

## 🚧 Limitations

- **FHIR R4 only**, with SMART on FHIR sign-in. Other FHIR versions and backend (system) access aren't supported.
- **EHR coverage varies.** Only the SMART Health IT launcher and the Epic sandbox are tested end to end. Epic care plans aren't supported. athenahealth is configured but untested, and its appointments are likely unsupported. Oracle Health is untested. See [Supported EHRs](#-supported-ehrs) and each EHR's guide.
- **Client secrets only.** EHR clients authenticate with a client secret. Private key (JWT) client authentication isn't supported yet.
- **Mostly read only.** The one write is a plain-text note on a visit (`POST /v1/notes`), and it's REST only, not an MCP tool.
- **Redis outside local testing.** Without `REDIS_URL`, tokens live in memory: one process, gone on restart. The gateway allows that only when `PUBLIC_BASE_URL` is on localhost, and logs a warning at startup.
- **The EHR list is a file.** Changing `ehrs.toml` needs a restart or redeploy. See the [roadmap](ROADMAP.md).

## 📚 Guides

| Guide | Covers |
|---|---|
| [docs/integration.md](docs/integration.md) | Several apps: one gateway per app, or one shared gateway with per-app return pages |
| [docs/reads.md](docs/reads.md) | Every read, with request and response examples |
| `/docs` on a running gateway | Interactive REST reference ([API reference](#api-reference)) |
| [docs/fhirpath.md](docs/fhirpath.md) | The FHIRPath fallback, with example expressions |
| [docs/notes.md](docs/notes.md) | Filing a clinical note, and its errors |
| [docs/ehrs](docs/ehrs/README.md) | Connecting EHRs: `ehrs.toml`, the picker, secrets, and EHR launch for clinician apps |
| [docs/ehrs/epic.md](docs/ehrs/epic.md) | Epic: registering the app, the APIs to select, sandbox testing |
| [docs/ehrs/athena.md](docs/ehrs/athena.md) | athenahealth: registering the app, endpoints, sandbox testing, known gaps |
| [docs/ehrs/haste.md](docs/ehrs/haste.md) | Haste Health: registering the client application, patient sign-in, sandbox testing, known gaps |
| [docs/livekit-agents.md](docs/livekit-agents.md) | Calling the gateway from a LiveKit voice agent |
| [docs/testing.md](docs/testing.md) | Live testing, the token store, and troubleshooting |
| [ROADMAP.md](ROADMAP.md) | Planned work, such as managing EHRs without a config file |

## 🛠️ Development

```bash
just check             # ruff, format check, mypy, pytest (what CI runs)
just fmt               # apply fixes and formatting
uv run pytest -k mcp   # run some tests
```

Tests run offline, with SMART and FHIR mocked. `just --list` shows every recipe.

SMART sign-in, token refresh, the FHIR client, EHR profiles, and log redaction come from aiofhir, in `src/aiofhir` with its tests in `tests/aiofhir`. [`docs/aiofhir`](docs/aiofhir/README.md) shows which gateway module uses each part, how to add an EHR profile, and what its errors become. The modules below, in `src/fhir_gateway`, are the gateway's own.

| Module | Purpose |
|---|---|
| `app.py` | Builds the app: request log, `/health`, the routers, `/mcp` |
| `routes_auth.py` | Sign-in routes: EHR list, SMART sign-in and callback, grants, disconnect |
| `routes_chart.py` | Chart routes under `/v1`: reads, FHIRPath, notes |
| `http_common.py` | What the routers share: app context, grant and service-key checks, errors |
| `api_docs.py` | OpenAPI text: security schemes, models, response tables |
| `mcp_http.py` | The MCP server and its grant check |
| `chart.py` | The reads and their argument checks, shared by REST and MCP |
| `summaries.py` | Trims FHIR resources to what a model needs |
| `fhirpath.py` | The FHIRPath fallback: checks, scrubbing, evaluation |
| `documents.py` | Report attachments as text |
| `notes.py` | Files a clinical note as a DocumentReference |
| `scopes.py` | The SMART scopes sign-in requests by default |
| `ehrs.py`, `config.py` | The EHR list and settings |
| `session.py`, `storage.py` | Token refresh, encrypted storage, locks |
| `grants.py`, `audit.py` | Grants, sign-in tickets, audit lines |
| `errors.py` | Gateway errors with fixed messages, so nothing sensitive leaks |
| `logging_setup.py` | One redacting log handler; `LOG_LEVEL` |
| `main.py` | Uvicorn entrypoint |

## 🤝 Contributing

Bug reports, EHR support and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). Report security issues privately, as [SECURITY.md](SECURITY.md) describes.

## 📄 License

[MIT](LICENSE)
