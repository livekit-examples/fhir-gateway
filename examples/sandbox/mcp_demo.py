"""Play the agent over MCP: list the gateway's tools and call five of them with a grant.

uv run --env-file .env.sandbox python examples/sandbox/mcp_demo.py
"""

from __future__ import annotations

import argparse
import asyncio
import json

from fastmcp import Client
from signin import GATEWAY, get_grant

CALLS: list[tuple[str, dict[str, object]]] = [
    ("get_active_medications", {}),
    ("get_active_conditions", {}),
    ("get_allergies", {}),
    ("get_labs", {"limit": 5}),
    ("get_upcoming_appointments", {"days": 90}),
]


async def run(grant: str) -> None:
    async with Client(f"{GATEWAY}/mcp", auth=grant) as client:
        tools = await client.list_tools()
        print("Tools:", ", ".join(tool.name for tool in tools))
        for name, arguments in CALLS:
            result = await client.call_tool(name, arguments, raise_on_error=False)
            print(f"\n== {name}({arguments}){' -> error' if result.is_error else ''}")
            if result.structured_content is not None:
                print(json.dumps(result.structured_content, indent=2))
            else:
                print(result.content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--user-id", default="alice")
    asyncio.run(run(get_grant(parser.parse_args().user_id)))


if __name__ == "__main__":
    main()
