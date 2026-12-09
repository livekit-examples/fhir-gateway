# Sandbox demo

Scripts that call the gateway the way an app backend and an agent would, against the public [SMART Health IT launcher](https://launch.smarthealthit.org).

```bash
just dev     # terminal 1: the gateway on http://127.0.0.1:8080
just demo-rest   # terminal 2: every chart read over REST
just demo-mcp    # terminal 2: every chart read over MCP
```

| File | Plays | Does |
|---|---|---|
| [`sandbox.env`](sandbox.env) | | Template that the first `just dev` copies to `.env.sandbox` (gitignored), adding fresh secrets. Its `DEMO_EHR` picks the built-in launcher entry that preselects one synthetic patient and skips the launcher's screens. |
| [`signin.py`](signin.py) | App backend | Asks `POST /grants` for a grant. On `reconnect_needed`, it starts sign-in with `GET /auth/start` and completes it, opening a browser if the EHR shows a login page. Then it mints the grant. |
| [`rest_demo.py`](rest_demo.py) | Agent | Calls a few `/v1/...` routes with the grant, then shows a caller-supplied `patient` being rejected. |
| [`mcp_demo.py`](mcp_demo.py) | Agent | Lists the `/mcp` tools with a FastMCP client and calls five of them (medications, conditions, allergies, labs, appointments) with the grant. |
| [`ehr_launch.py`](ehr_launch.py) | EHR and clinician app | `ehr_launch.py auto` plays a Provider EHR Launch from the launcher and the app that receives it, then calls a few reads. `ehr_launch.py serve` runs that app at `http://127.0.0.1:8090/launch` for the launcher's own UI. Run either with `uv run --env-file .env.sandbox python examples/sandbox/ehr_launch.py <mode>`. |

The launcher has no appointments, so that read returns an empty list.

[docs/testing.md](../../docs/testing.md) covers the launcher's screens, the EHR picker, EHR launch, testing by hand, the token store, and troubleshooting.
