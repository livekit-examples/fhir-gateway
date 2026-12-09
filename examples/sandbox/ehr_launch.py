"""Play a clinician app that an EHR opens with a launch, against the SMART Health IT launcher.

The launcher stands in for Epic: it simulates a Provider EHR Launch, so the app's
launch URL receives a real `iss` and `launch`. Needs the built-in
`smarthealthit-ehr-launch` entry (or a copy of it in your ehrs.toml).

    uv run --env-file .env.sandbox python examples/sandbox/ehr_launch.py auto
        # plays the EHR and the app, no browser
    uv run --env-file .env.sandbox python examples/sandbox/ehr_launch.py serve
        # an app at http://127.0.0.1:8090/launch for the launcher's UI

`serve` is also the shape of the handler a real app needs: receive `iss` and
`launch`, start a session, forward both to /auth/start with the service key, and
send the browser to the Location the gateway returns.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
from signin import GATEWAY, finish_without_browser, mint, start_sign_in

ISS = "https://launch.smarthealthit.org/v/r4/fhir"
# A synthetic patient and clinician on the launcher's server.
PATIENT = "7e44533c-d996-4472-a1d3-c73a627f2af7"
PROVIDER = "5043464"
APP = "http://127.0.0.1:8090"
READS = ["/v1/patient", "/v1/conditions", "/v1/medications", "/v1/encounters?limit=3"]


def reads(session: str) -> list[tuple[str, int, object]]:
    """Mint a grant for the session and call a few reads, as the agent would."""
    minted = mint(session)
    if minted.status_code != 200:
        return [("POST /grants", minted.status_code, minted.json())]
    headers = {"Authorization": f"Bearer {minted.json()['grant']}"}
    with httpx.Client(base_url=GATEWAY, headers=headers, timeout=30.0) as client:
        return [(path, (r := client.get(path)).status_code, r.json()) for path in READS]


def launch_code(patient: str, provider: str) -> str:
    """The launcher's launch value: a Provider EHR Launch that skips its login and
    approval screens for this patient and clinician."""
    options = [0, patient, provider, "AUTO", 1, 1, 0, "", "", "", "", "", "", "", 0, 1, ""]
    raw = json.dumps(options, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def auto(patient: str, provider: str) -> None:
    session = f"launch-{secrets.token_hex(4)}"
    print(f"EHR opens the app: iss={ISS} launch=<{patient[:8]}…, clinician {provider}>")
    location = start_sign_in(session, iss=ISS, launch=launch_code(patient, provider))
    print("app forwarded the launch; gateway redirected to the launcher's authorize page")
    if not finish_without_browser(location):
        raise SystemExit("sign-in did not finish; is the redirect URI the local gateway?")
    print(f"signed in as session {session}")
    for path, status, body in reads(session):
        print(f"\n== GET {path} -> {status}")
        print(json.dumps(body, indent=2)[:1200])


# serve: the launcher opens the app in a frame, where cookies are usually blocked, so
# this demo shows the latest launch instead. A real app keeps its own session.
_latest: dict[str, str] = {}


class _App(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if parts.path == "/launch":
            if not query.get("iss") or not query.get("launch"):
                self._page(400, "<p>Open this from the launcher: it sends iss and launch.</p>")
                return
            session = f"launch-{secrets.token_hex(4)}"
            _latest["session"] = session
            self.send_response(302)
            # Forward the launch to the gateway; send the browser where it says.
            location = start_sign_in(session, iss=query["iss"], launch=query["launch"])
            self.send_header("Location", location)
            self.end_headers()
        elif parts.path == "/done":
            session = _latest.get("session")
            if query.get("status") != "connected" or session is None:
                self._page(400, f"<p>Sign-in failed: {html.escape(query.get('error', '?'))}</p>")
                return
            rows = "".join(
                f"<h3>GET {html.escape(path)} &rarr; {status}</h3>"
                f"<pre>{html.escape(json.dumps(body, indent=2)[:2000])}</pre>"
                for path, status, body in reads(session)
            )
            self._page(200, f"<p>Session <code>{session}</code> is connected.</p>{rows}")
        else:
            self._page(404, "<p>Not found.</p>")

    def _page(self, status: int, body: str) -> None:
        page = f"<!doctype html><meta charset=utf-8><title>EHR launch demo</title>{body}"
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode())

    def log_message(self, format: str, *args: object) -> None:
        # Paths carry the launch value; keep them out of the terminal.
        pass


def serve() -> None:
    first = os.environ.get("APP_RETURN_URLS", "").split(",")[0].strip().rstrip("/")
    if first != f"{APP}/done":
        print(f"Set APP_RETURN_URLS={APP}/done in the env file so sign-in returns to this app.")
    print(f"App launch URL: {APP}/launch")
    print("Open https://launch.smarthealthit.org, choose Provider EHR Launch (R4), pick a")
    print(f"clinician and a patient, set App Launch URL to {APP}/launch, and click Launch.")
    ThreadingHTTPServer(("127.0.0.1", 8090), _App).serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    one = sub.add_parser("auto", help="play the EHR and the app, no browser")
    one.add_argument("--patient", default=PATIENT)
    one.add_argument("--provider", default=PROVIDER)
    sub.add_parser("serve", help=f"run an app at {APP}/launch for the launcher's UI")
    args = parser.parse_args()
    if args.mode == "auto":
        auto(args.patient, args.provider)
    else:
        serve()


if __name__ == "__main__":
    main()
