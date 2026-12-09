# syntax=docker/dockerfile:1

FROM python:3.14-slim-bookworm AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.14-slim-bookworm AS runtime

RUN useradd --create-home --uid 10001 --user-group gateway

WORKDIR /app
COPY --from=build --chown=gateway:gateway /app/.venv /app/.venv
# No EHR list in the image: mount one at /app/ehrs.toml or set EHRS_TOML. Without
# either, the gateway runs the built-in SMART Health IT sandboxes.

USER gateway
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)"]

# Access logs are off: /auth/callback and /auth/start put a code or a sign-in ticket in the query string.
CMD ["uvicorn", "fhir_gateway.main:create_from_env", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
