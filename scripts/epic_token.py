"""Print an Epic backend (client credentials) access token, for Bruno, Postman, or curl.

Not used by the gateway. A backend token belongs to the app, not a patient. See
docs/ehrs/epic.md, "Backend client for API testing".

    uv run --env-file .env.sandbox python scripts/epic_token.py            # prints the token
    uv run --env-file .env.sandbox python scripts/epic_token.py | pbcopy   # details go to stderr

Create the key pair once with the openssl command in docs/ehrs/epic.md, and upload
the .crt to the app.

Reads EPIC_BACKEND_CLIENT_ID and EPIC_BACKEND_PRIVATE_KEY (a PEM file path) from the
env file. Optional: EPIC_BACKEND_FHIR_BASE_URL (default: Epic's sandbox) and
EPIC_BACKEND_KEY_ID (default: the key's RFC 7638 thumbprint).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from jwt.algorithms import RSAAlgorithm

from aiofhir.errors import AiofhirError
from aiofhir.smart.assertion import ClientAssertionKey
from aiofhir.smart.client import SmartClient

SANDBOX = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--scope", help="space-delimited scope; default: system reads the server advertises"
    )
    args = parser.parse_args()

    client_id = _env("EPIC_BACKEND_CLIENT_ID")
    key_path = Path(_env("EPIC_BACKEND_PRIVATE_KEY")).expanduser()
    try:
        pem = key_path.read_bytes()
    except OSError:
        raise SystemExit(f"cannot read EPIC_BACKEND_PRIVATE_KEY: {key_path}") from None
    key = ClientAssertionKey(
        private_key_pem=pem,
        key_id=os.environ.get("EPIC_BACKEND_KEY_ID") or _thumbprint(pem),
        algorithm="RS384",
    )
    base = os.environ.get("EPIC_BACKEND_FHIR_BASE_URL") or SANDBOX
    smart = SmartClient(base, client_id, "", private_key=key)
    try:
        tokens = asyncio.run(smart.client_credentials(scope=args.scope))
    except AiofhirError as exc:
        # aiofhir redacts its messages; they name the cause, such as invalid_client.
        raise SystemExit(f"token request failed: {exc}") from None
    expires = tokens.expires_at.astimezone()
    print(f"expires {expires:%H:%M:%S}, scope: {tokens.scope}", file=sys.stderr)
    print(tokens.access_token)


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is not set; add it to the env file")
    return value


def _thumbprint(pem: bytes) -> str:
    """The RFC 7638 thumbprint of the key: the kid a JWK Set would give it."""
    private = load_pem_private_key(pem, password=None)
    if not isinstance(private, rsa.RSAPrivateKey):
        raise SystemExit("EPIC_BACKEND_PRIVATE_KEY must be an RSA key (Epic signs with RS384)")
    jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    canonical = json.dumps({k: jwk[k] for k in ("e", "kty", "n")}, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


if __name__ == "__main__":
    main()
