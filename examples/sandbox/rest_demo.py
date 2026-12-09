"""Play the agent over REST: call each chart read with a grant and print the result.

uv run --env-file .env.sandbox python examples/sandbox/rest_demo.py
"""

from __future__ import annotations

import argparse
import json

import httpx
from signin import GATEWAY, get_grant

READS = [
    "/v1/medications",
    "/v1/conditions",
    "/v1/allergies",
    "/v1/labs?limit=5",
    "/v1/appointments?days=90",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--user-id", default="alice")
    grant = get_grant(parser.parse_args().user_id)
    with httpx.Client(
        base_url=GATEWAY, headers={"Authorization": f"Bearer {grant}"}, timeout=30.0
    ) as client:
        for path in READS:
            response = client.get(path)
            print(f"\n== GET {path} -> {response.status_code}")
            print(json.dumps(response.json(), indent=2))
        rejected = client.get("/v1/conditions", params={"patient": "someone-else"})
        print(f"\n== GET /v1/conditions?patient=someone-else -> {rejected.status_code}")
        print(json.dumps(rejected.json()))


if __name__ == "__main__":
    main()
