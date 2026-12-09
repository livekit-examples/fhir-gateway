"""Inspect the gateway's token store without printing any token.

Run with the same env file as the gateway, so it uses the same keys and Redis. The
in-memory store lives inside the gateway process, so this needs REDIS_URL:

    uv run --env-file .env.sandbox python scripts/tokens.py              # every stored user
    uv run --env-file .env.sandbox python scripts/tokens.py --user bob   # mark bob's row
    uv run --env-file .env.sandbox python scripts/tokens.py --expire bob # force a refresh

Users are keyed by an HMAC of the app user id, so a row only shows a user id when you
pass it with --user or --expire. Prints when each row was written, when its access
token expires, and whether it has a refresh token and a patient. Never prints a token
or the patient id.

--expire sets one user's access token to expired. The gateway refreshes it on that
user's next read (REST or MCP), which rewrites the row: run this script again to see
the new expiry and `written` time. For local testing only.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime

from cryptography.fernet import InvalidToken
from redis import Redis
from redis.exceptions import RedisError

from fhir_gateway.config import Settings
from fhir_gateway.storage import blob_key, make_fernet, read_blob, state_key, storage_key


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect the gateway's token store.")
    parser.add_argument("--user", help="app user id to label in the listing")
    parser.add_argument("--expire", metavar="USER", help="expire USER's access token")
    args = parser.parse_args()

    settings = Settings.from_env()
    fernet = make_fernet(settings)

    def key_for(user_id: str) -> str:
        return storage_key(settings.store_hmac_secret.encode(), user_id)

    if settings.redis_url is None:
        raise SystemExit("REDIS_URL is unset: only the gateway can read its in-memory store")
    db = Redis.from_url(settings.redis_url)
    blob_prefix = blob_key("")
    try:
        if args.expire:
            name = blob_prefix + key_for(args.expire)
            raw = db.hget(name, "blob")
            if raw is None:
                raise SystemExit(f"no stored tokens for {args.expire!r}")
            # Edit the stored dict, so fields the gateway adds (such as "ehr") survive.
            data, _ = read_blob(fernet, raw)
            data["expires_at"] = datetime.now(UTC).isoformat()
            db.hset(name, "blob", fernet.encrypt(json.dumps(data).encode()))
            print(f"expired {args.expire!r}: its next read refreshes the access token\n")

        named = {key_for(user): user for user in (args.user, args.expire) if user}
        rows = []
        names = list(db.scan_iter(match=blob_key("*")))
        pipe = db.pipeline(transaction=False)
        for name in names:
            pipe.hgetall(name)
        for name, row in zip(names, pipe.execute(), strict=True):
            key = _text(name).removeprefix(blob_prefix)
            rows.append((key, row[b"blob"], _text(row[b"updated_at"])))
        rows.sort(key=lambda row: row[2], reverse=True)
        pending = sum(1 for _ in db.scan_iter(match=state_key("*")))
    except RedisError as exc:
        raise SystemExit(f"cannot read Redis at REDIS_URL: {type(exc).__name__}") from None

    print(f"{len(rows)} stored user(s), {pending} sign-in(s) in progress")
    now = datetime.now(UTC)
    for key, blob, updated_at in rows:
        label = named.get(key, f"user {key[:12]}…")
        try:
            data, tokens = read_blob(fernet, blob)
        except InvalidToken, ValueError:
            print(f"\n{label}\n  cannot decrypt: written with other FERNET_KEYS")
            continue
        left = int((tokens.expires_at - now).total_seconds())
        expiry = f"in {left // 60}m {left % 60}s" if left > 0 else "EXPIRED, refreshes on next read"
        print(f"\n{label}")
        print(f"  ehr:          {data.get('ehr') or 'default'}")
        print(f"  written:      {_local(datetime.fromisoformat(updated_at))}")
        print(f"  access token: expires {_local(tokens.expires_at)} ({expiry})")
        refresh = "yes" if tokens.refresh_token else "NO, user must sign in again"
        patient = "yes" if tokens.patient else "NO, reads return reconnect_needed"
        print(f"  refresh:      {refresh}")
        print(f"  patient:      {patient}")
        print(f"  scope:        {tokens.scope}")


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _local(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


if __name__ == "__main__":
    main()
