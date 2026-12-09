"""Play the app backend: sign a user in to the EHR and mint a gateway grant.

Run on its own to print a grant:

    uv run --env-file .env.sandbox python examples/sandbox/signin.py --user-id alice

When the gateway has several EHRs, sign-in opens its picker page in a
browser. Set DEMO_EHR to an id from GET /ehrs to skip the picker.
"""

from __future__ import annotations

import argparse
import os
import time
import webbrowser
from urllib.parse import urlsplit

import httpx

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080").rstrip("/")
EHR = os.environ.get("DEMO_EHR") or None


def get_grant(user_id: str, *, wait_seconds: int = 300) -> str:
    """Return a grant for `user_id`, signing them in first if the gateway has no tokens."""
    minted = mint(user_id)
    grant = _grant(minted)
    if grant is not None:
        return grant
    if EHR is None and _ehr_count() > 1:
        # The ticket link from reconnect_needed opens the gateway's EHR picker.
        url = str(minted.json()["authorize_url"])
        sign_in_url = url if url.startswith("http") else GATEWAY + url
        print(f"Open this URL to pick an EHR and sign in:\n  {sign_in_url}")
    else:
        sign_in_url = start_sign_in(user_id) if EHR is None else start_sign_in(user_id, ehr=EHR)
        if finish_without_browser(sign_in_url):
            grant = _grant(mint(user_id))
            if grant is not None:
                return grant
        print(f"Open this URL to sign in to the EHR:\n  {sign_in_url}")
    webbrowser.open(sign_in_url)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        time.sleep(2)
        grant = _grant(mint(user_id))
        if grant is not None:
            return grant
    raise SystemExit("sign-in did not finish in time")


def _headers() -> dict[str, str]:
    return {"X-Service-Key": os.environ["SERVICE_API_KEY"]}


def mint(user_id: str) -> httpx.Response:
    """POST /grants: a `grant`, or reconnect_needed with an `authorize_url`."""
    return httpx.post(
        f"{GATEWAY}/grants", headers=_headers(), json={"user_id": user_id}, timeout=10.0
    )


def _grant(response: httpx.Response) -> str | None:
    """The minted grant. None means the user has not signed in yet (reconnect_needed)."""
    if response.status_code == 401 and response.json().get("error") == "reconnect_needed":
        return None
    response.raise_for_status()
    return str(response.json()["grant"])


def _ehr_count() -> int:
    response = httpx.get(f"{GATEWAY}/ehrs", timeout=10.0)
    response.raise_for_status()
    return len(response.json()["ehrs"])


def start_sign_in(user_id: str, **params: str) -> str:
    """GET /auth/start with the service key. The gateway answers with a redirect to the EHR."""
    response = httpx.get(
        f"{GATEWAY}/auth/start",
        headers=_headers(),
        params={"user_id": user_id, **params},
        timeout=10.0,
    )
    if response.status_code != 302:
        raise SystemExit(f"/auth/start failed: {response.status_code} {response.text}")
    return response.headers["location"]


def finish_without_browser(sign_in_url: str) -> bool:
    """Follow plain redirects up to the gateway's /auth/callback and report its outcome.

    The sandbox sim URL skips its screens and lands there. A real EHR stops at an
    HTML login page, and the caller falls back to a browser. Stopping at the callback
    keeps us from loading the app return page, which may not be running.
    """
    url = sign_in_url
    with httpx.Client(timeout=20.0) as http:
        for _ in range(10):
            response = http.get(url)
            if urlsplit(url).path == "/auth/callback":
                location = response.headers.get("location", "")
                return response.status_code == 200 or "status=connected" in location
            if not response.is_redirect:
                return False
            url = str(response.next_request.url) if response.next_request else ""
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--user-id", default="alice")
    print(get_grant(parser.parse_args().user_id))


if __name__ == "__main__":
    main()
