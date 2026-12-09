"""App-backend snippet: mint a gateway grant and a LiveKit join token.

The grant is placed on RoomAgentDispatch.metadata. LiveKit applies
RoomConfiguration only when the room is created. This process holds the
gateway service API key. The agent worker must not.

Usage:
    python join_token.py --user-id alice --room chart-room
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import timedelta

import httpx
from dotenv import load_dotenv
from livekit import api

load_dotenv()

AGENT_NAME = "chart-agent"


def mint_gateway_grant(user_id: str) -> str:
    """Call POST /grants. The caller must already have finished SMART sign-in."""
    gateway = os.environ["GATEWAY_URL"].rstrip("/")
    response = httpx.post(
        f"{gateway}/grants",
        headers={"X-Service-Key": os.environ["SERVICE_API_KEY"]},
        json={"user_id": user_id},
        timeout=10.0,
    )
    # reconnect_needed is a 401, so check it before raise_for_status.
    if response.status_code == 401 and response.json().get("error") == "reconnect_needed":
        raise SystemExit("that user has no FHIR link; finish SMART sign-in first")
    response.raise_for_status()
    body = response.json()
    grant = body.get("grant")
    if not isinstance(grant, str) or not grant:
        raise SystemExit("gateway did not return a grant")
    return grant


def issue_join_token(user_id: str, room: str, grant: str) -> str:
    """Participant token that dispatches chart-agent with the grant in job metadata.

    with_ttl is the LiveKit JWT lifetime, not the gateway grant lifetime.
    A short join token matches the token docs for self-hosted servers.
    """
    metadata = json.dumps({"grant": grant, "user_id": user_id})
    return (
        api.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
        .with_identity(user_id)
        .with_ttl(timedelta(minutes=10))
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .with_room_config(
            api.RoomConfiguration(
                agents=[
                    api.RoomAgentDispatch(agent_name=AGENT_NAME, metadata=metadata),
                ]
            )
        )
        .to_jwt()
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Mint a LiveKit token carrying a gateway grant")
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--room", required=True)
    args = parser.parse_args()
    missing = [
        name
        for name in ("GATEWAY_URL", "SERVICE_API_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
        if not os.environ.get(name)
    ]
    if missing:
        raise SystemExit("missing environment variables: " + ", ".join(missing))
    grant = mint_gateway_grant(args.user_id)
    jwt = issue_join_token(args.user_id, args.room, grant)
    # stdout is the token the client joins with. Do not also log it.
    print(jwt)


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(f"gateway request failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from exc
