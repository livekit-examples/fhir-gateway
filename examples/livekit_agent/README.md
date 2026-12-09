# Chart agent sample

A LiveKit Agents worker that calls the FHIR gateway with a grant. LiveKit is not installed with the gateway. See [docs/livekit-agents.md](../../docs/livekit-agents.md) for the flow, the API names, and the security notes.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Start the gateway from the repo root (`just dev`). Then sign the user in to the EHR once. Ask the gateway for the EHR sign-in URL, and open it in a browser:

```bash
set -a; source .env; set +a   # GATEWAY_URL and SERVICE_API_KEY
curl -s -o /dev/null -w '%{redirect_url}\n' \
  -H "X-Service-Key: $SERVICE_API_KEY" \
  "$GATEWAY_URL/auth/start?user_id=alice"
```

After the EHR redirects back to `/auth/callback`, run the worker and mint a join token:

```bash
python agent.py dev   # or `just agent` from the repo root
python join_token.py --user-id alice --room chart-room
```

`join_token.py` prints a LiveKit JWT. Join that room with it. The worker reads the grant from `ctx.job.metadata`.

`requirements.txt` pins `livekit-agents~=1.8`, the line the Agents MCP docs name. Model ids default to the voice AI quickstart as of 2026-11-29.

The sample has five function tools over REST (conditions, medications, labs, appointments, allergies), so it can refresh a grant without rebuilding anything. The gateway serves every read at `/mcp` as well; attaching it with `mcp.MCPServerHTTP` and a per-session `Authorization` header is in the walkthrough. Add the `[mcp]` extra for that path.
