# Using the gateway from a LiveKit agent

The gateway is not a LiveKit plugin. The app backend mints a short-lived gateway grant and puts it on the agent's dispatch. The agent calls the gateway with that grant, over REST or MCP. A FHIR token never enters LiveKit.

A runnable agent and token script are in [`examples/livekit_agent`](../examples/livekit_agent), with their own `requirements.txt`. Checked against [docs.livekit.io](https://docs.livekit.io/agents/) on 2026-11-29 (`livekit-agents~=1.8`: `AgentServer`, `@server.rtc_session`, `AgentSession`).

## Flow

```mermaid
sequenceDiagram
    participant User
    participant App as App backend
    participant GW as FHIR gateway
    participant EHR as EHR
    participant LK as LiveKit
    participant Agent as Agent worker

    App->>GW: GET /auth/start (X-Service-Key, user id)
    GW-->>App: 302 to the EHR
    App-->>User: send the browser to that Location
    User->>EHR: sign in
    EHR->>GW: GET /auth/callback?code&state
    App->>GW: POST /grants {user_id}
    GW-->>App: short-lived grant
    App->>LK: dispatch with metadata {"grant", "user_id"}
    LK->>Agent: job, ctx.job.metadata holds the grant
    Agent->>GW: GET /v1/conditions (or an MCP tool), Bearer grant
    GW->>EHR: FHIR search with the stored token
    GW-->>Agent: trimmed summary
```

## Attaching the grant

Put the grant in **job metadata** on an explicit dispatch: `api.LiveKitAPI().agent_dispatch.create_dispatch(api.CreateAgentDispatchRequest(agent_name=..., room=..., metadata=...))`, or `RoomAgentDispatch(metadata=...)` inside `RoomConfiguration` on the participant token ([agent dispatch](https://docs.livekit.io/agents/server/agent-dispatch.md)). `RoomConfiguration` applies only when the room is created. `join_token.py` shows the token form.

The worker reads `json.loads(ctx.job.metadata)["grant"]`. Participant attributes (`AccessToken.with_attributes`) also work, but they are synced to everyone in the room, so use them only as a fallback. The sample does exactly that.

## Calling the gateway

Two ways, both with `Authorization: Bearer <grant>`:

- **MCP** gives the agent every read as a tool, with descriptions, in one step. Best when you want the whole chart.
- **REST** lets you write a few focused function tools yourself, and swap in a new grant without rebuilding anything. The sample does this for conditions, medications, labs, appointments, and allergies.

Every route and tool is in [reads.md](reads.md).

**MCP**: attach `/mcp` with `MCPToolset` and `MCPServerHTTP` ([MCP tools](https://docs.livekit.io/agents/logic/tools/mcp.md); install `livekit-agents[mcp]~=1.8`). Build it inside the entrypoint so the header is this session's grant:

```python
from livekit.agents import Agent, mcp

tools = [
    mcp.MCPToolset(
        id="fhir-gateway",
        mcp_server=mcp.MCPServerHTTP(
            "https://gateway.example/mcp",
            transport_type="streamable_http",
            headers={"Authorization": f"Bearer {grant}"},
        ),
    )
]
agent = Agent(instructions="...", tools=tools)
```

`headers` is fixed at construction. After a grant refresh, build a new `MCPServerHTTP`.

**REST**, as a function tool:

```python
import httpx
from livekit.agents import RunContext, function_tool


@function_tool()
async def get_recent_labs(context: RunContext, limit: int = 5) -> str:
    """The patient's most recent lab results."""
    async with httpx.AsyncClient(timeout=10) as http:
        r = await http.get(
            f"{GATEWAY_URL}/v1/labs",
            params={"limit": limit},
            headers={"Authorization": f"Bearer {grant}"},
        )
    if r.status_code == 401 and r.json().get("error") == "reconnect_needed":
        return "The health record needs to be reconnected in the app."
    items = r.json()["items"]
    return "; ".join(f"{i['name']} {i.get('value', '')} {i.get('unit', '')}" for i in items)
```

## Errors

- **`reconnect_needed`** (REST `401` body, or MCP tool error text): the FHIR link is gone. A new grant will not fix it; the user has to sign in again. Don't return `authorize_url` from a tool, because it carries a sign-in ticket and tool output lands in transcripts. Show the link in the app UI.
- **Grant rejected** (REST `401 invalid_grant`; MCP `401 invalid_token`): the grant expired or is wrong. The FHIR link may be fine. Either keep visits shorter than `GRANT_TTL_SECONDS` (default 900, max 3600), or have the worker ask an endpoint you own (`APP_GRANT_URL`, with `APP_AGENT_TOKEN`) to call `POST /grants`. The worker never holds `SERVICE_API_KEY`. Retry once.
- **`503 store_unavailable`**: a store failure, not a sign-out. Don't send the user through SMART again.

## Security

- Dispatch metadata carries the grant and an opaque user id only. Never a FHIR token, patient id, or the service key.
- Keep `GRANT_TTL_SECONDS` short. A leaked grant is usable until it expires.
- Don't put the grant, authorize URL, or tool results in `ctx.log_context_fields`.
- Use opaque ids for `with_identity` and room names; they appear in LiveKit logs.

## Local testing

1. Configure and start the gateway (`just dev`). If the SMART sandbox needs a public HTTPS callback, point `SMART_REDIRECT_URI` and `PUBLIC_BASE_URL` at a tunnel to port 8080. A public `PUBLIC_BASE_URL` needs `REDIS_URL` too, for example a local `docker run -p 6379:6379 redis:7-alpine`.
2. Sign the user in once, then confirm `POST /grants` for that user returns a grant.
3. In `examples/livekit_agent`: `pip install -r requirements.txt`, copy `.env.example` to `.env`, set `GATEWAY_URL`, `SERVICE_API_KEY`, and the `LIVEKIT_*` values.
4. `python agent.py dev`, then `python join_token.py --user-id alice --room chart-room`, and join the room with the printed token.
