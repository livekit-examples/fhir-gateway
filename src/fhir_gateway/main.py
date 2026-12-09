"""Uvicorn entrypoint. Configuration errors name the variable, never its value."""

from __future__ import annotations

import sys

from fastapi import FastAPI

from fhir_gateway.app import create_app
from fhir_gateway.config import Settings


def create_from_env() -> FastAPI:
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    return create_app(settings)
