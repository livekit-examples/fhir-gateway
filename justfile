import? 'local.just'

# List recipes.
default:
    @just --list

# Install dependencies from the lockfile, including dev tools.
sync:
    uv sync --locked --all-groups

# Run the gateway locally on http://127.0.0.1:8080 with DEBUG logs (LOG_LEVEL=INFO just dev for less). Uses ./ehrs.toml if present, else the SMART Health IT sandboxes. Writes the env file, with fresh secrets, if it's missing.
dev env=".env.sandbox":
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -f "{{env}}" ]; then
        umask 077
        { cat examples/sandbox/sandbox.env; echo; just secrets; } > "{{env}}"
        echo "wrote {{env}}"
    fi
    LOG_LEVEL="${LOG_LEVEL:-DEBUG}" uv run --env-file "{{env}}" uvicorn fhir_gateway.main:create_from_env --factory --host 127.0.0.1 --port 8080 --no-access-log

# Call every chart read over REST. e.g. `just demo-rest bob`.
demo-rest user="alice" env=".env.sandbox":
    uv run --env-file {{env}} python examples/sandbox/rest_demo.py --user-id {{user}}

# Call every chart read over MCP. e.g. `just demo-mcp bob`.
demo-mcp user="alice" env=".env.sandbox":
    uv run --env-file {{env}} python examples/sandbox/mcp_demo.py --user-id {{user}}

# Run the example LiveKit voice agent in dev mode. Needs examples/livekit_agent/.env with LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET (see its README).
[working-directory: 'examples/livekit_agent']
agent:
    @test -f .env || (echo "Copy examples/livekit_agent/.env.example to .env and set LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET" && exit 1)
    uv run --no-project --with-requirements requirements.txt python agent.py dev

# Lint, format check, type check, and tests (what CI runs).
check:
    uv run ruff check .
    uv run ruff format --check .
    uv run mypy
    uv run pytest

# Apply ruff fixes and formatting.
fmt:
    uv run ruff check --fix .
    uv run ruff format .

# Print fresh values for GATEWAY_SECRET and SERVICE_API_KEY.
secrets:
    @uv run python -c "import secrets; [print(f'{n}=' + secrets.token_urlsafe(32)) for n in ('GATEWAY_SECRET', 'SERVICE_API_KEY')]"
