"""Chart agent. Reads a gateway grant from job metadata and calls the REST routes.

LiveKit is not a dependency of the gateway. Run this file from this directory
after installing requirements.txt. API names follow docs.livekit.io as of
2026-11-29: AgentServer, rtc_session, AgentSession, function_tool, and
agents.cli.run_app. Model ids default to the voice AI quickstart.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx
from dotenv import load_dotenv
from livekit import agents
from livekit.agents import Agent, AgentServer, AgentSession, RunContext, function_tool, inference

load_dotenv()

logger = logging.getLogger("chart-agent")
AGENT_NAME = "chart-agent"
_GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080").rstrip("/")

# Voice quickstart model ids (docs.livekit.io/agents/start/voice-ai), overridable.
_STT = os.environ.get("LIVEKIT_STT_MODEL", "assemblyai/assemblyai-stt-3-7-realtime-agent")
_LLM = os.environ.get("LIVEKIT_LLM_MODEL", "google/gemma-4-31b-it")
_TTS = os.environ.get("LIVEKIT_TTS_MODEL", "fishaudio/s2.1-pro")
_VOICE = os.environ.get("LIVEKIT_TTS_VOICE", "fa4c9eb3dccc4806b382b40d61c6b10a")

_INSTRUCTIONS = (
    "You help the user understand their chart. "
    "Use the tools for clinical facts. Do not invent any. "
    "If a tool says the record must be reconnected or the session grant expired, "
    "tell the user that in one sentence and stop. Do not read tokens or URLs aloud. "
    "Your replies are spoken: use short, plain sentences, with no markdown, lists, "
    "or headings. Summarize long results and offer to go into detail."
)


class ChartAgent(Agent):
    def __init__(self, grant: str, user_id: str) -> None:
        super().__init__(instructions=_INSTRUCTIONS)
        self._grant = grant
        self._user_id = user_id
        self._refreshed = False
        # One connection pool per agent; entrypoint closes it when the job shuts down.
        self._http = httpx.AsyncClient(base_url=_GATEWAY, timeout=20.0)

    async def aclose(self) -> None:
        await self._http.aclose()

    @function_tool()
    async def conditions(self, context: RunContext) -> str:
        """List the patient's active problems, in words a person can follow."""
        del context
        return await self._read("/v1/conditions", "name")

    @function_tool()
    async def medications(self, context: RunContext) -> str:
        """List the patient's active medications and how they are taken."""
        del context
        return await self._read("/v1/medications", "name", extras=("dosage",))

    @function_tool()
    async def recent_labs(self, context: RunContext) -> str:
        """List recent lab results as name, value, and unit."""
        del context
        return await self._read("/v1/labs", "name", extras=("value", "unit"))

    @function_tool()
    async def upcoming_appointments(self, context: RunContext, days: int = 30) -> str:
        """List the patient's upcoming appointments, soonest first.

        Args:
            days: How many days ahead to look, from 1 to 365. Defaults to 30.
        """
        del context
        return await self._read(
            f"/v1/appointments?days={days}", "start", extras=("service", "location"), sep=", "
        )

    @function_tool()
    async def allergies(self, context: RunContext) -> str:
        """List the patient's active allergies."""
        del context
        return await self._read("/v1/allergies", "substance")

    async def _read(
        self, path: str, field: str, *, extras: tuple[str, ...] = (), sep: str = " "
    ) -> str:
        body, status = await self._get(path)
        if status == 401 and body.get("error") == "reconnect_needed":
            logger.info("gateway asked for SMART reconnect")
            return (
                "The health record is not connected. "
                "Tell the user to reconnect it in the app. Do not invent results."
            )
        if status == 401 and body.get("error") == "invalid_grant" and not self._refreshed:
            if await self._refresh_grant():
                self._refreshed = True
                return await self._read(path, field, extras=extras, sep=sep)
        if status == 401:
            return (
                "The session grant expired. "
                "Tell the user to start a new session. Do not invent results."
            )
        if status != 200:
            logger.info("gateway read failed status=%s", status)
            return "The chart could not be read. Tell the user to try again shortly."
        return _speak(body.get("items"), field, extras, sep)

    async def _get(self, path: str) -> tuple[dict[str, Any], int]:
        response = await self._http.get(path, headers={"Authorization": f"Bearer {self._grant}"})
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return payload, response.status_code

    async def _refresh_grant(self) -> bool:
        """Ask the app backend for a new grant. This process does not have the service key.

        A visit shorter than GRANT_TTL_SECONDS does not need this. Refreshing
        costs a round trip and a worker credential. Leaving the TTL long enough
        for every visit makes a leaked grant useful for longer.
        """
        url = os.environ.get("APP_GRANT_URL")
        agent_token = os.environ.get("APP_AGENT_TOKEN")
        if not url or not agent_token or not self._user_id:
            return False
        response = await self._http.post(
            url,
            headers={"Authorization": f"Bearer {agent_token}"},
            json={"user_id": self._user_id},
            timeout=10.0,
        )
        if response.status_code != 200:
            logger.info("app backend refused a grant refresh status=%s", response.status_code)
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        grant = body.get("grant") if isinstance(body, dict) else None
        if not isinstance(grant, str) or not grant:
            return False
        self._grant = grant
        logger.info("replaced the session grant")
        return True


def _speak(items: object, field: str, extras: tuple[str, ...], sep: str) -> str:
    """One phrase per item: `field`, then any non-empty `extras` in parentheses."""
    if not isinstance(items, list) or not items:
        return "Nothing was returned."
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get(field)
        if not isinstance(name, str) or not name:
            continue
        details = [str(item[key]) for key in extras if isinstance(item.get(key), str) and item[key]]
        if details:
            parts.append(f"{name} ({sep.join(details)})")
        else:
            parts.append(name)
    return ", ".join(parts) if parts else "Nothing was returned."


def _grant_from_job(ctx: agents.JobContext) -> tuple[str, str] | None:
    raw = ctx.job.metadata or ""
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        logger.info("job metadata was not JSON")
        return None
    if not isinstance(payload, dict):
        return None
    grant = payload.get("grant")
    user_id = payload.get("user_id")
    if not isinstance(grant, str) or not grant:
        return None
    return grant, user_id if isinstance(user_id, str) else ""


server = AgentServer()


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: agents.JobContext) -> None:
    # Room name is not PHI. The grant and the user id are not log fields.
    ctx.log_context_fields = {"room_name": ctx.room.name}
    found = _grant_from_job(ctx)
    if found is None:
        # Attributes are synced to everyone in the room. Prefer job metadata.
        await ctx.connect()
        participant = await ctx.wait_for_participant()
        grant = participant.attributes.get("fhir_grant")
        user_id = participant.attributes.get("fhir_user", "")
        if not grant:
            logger.info("no gateway grant on the job or the participant")
            return
        found = (grant, user_id)
    grant, user_id = found
    session = AgentSession(
        stt=inference.STT(model=_STT),
        llm=inference.LLM(model=_LLM),
        tts=inference.TTS(model=_TTS, voice=_VOICE),
    )
    agent = ChartAgent(grant, user_id)
    ctx.add_shutdown_callback(agent.aclose)
    await session.start(room=ctx.room, agent=agent)
    await session.generate_reply(
        instructions=(
            "Greet the user and offer to look at their chart. Do not invent clinical facts."
        )
    )


if __name__ == "__main__":
    agents.cli.run_app(server)
