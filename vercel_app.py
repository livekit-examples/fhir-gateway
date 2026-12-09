"""Vercel entrypoint. Vercel imports this module-level `app` ([tool.vercel] in pyproject.toml).

It lives at the repo root because Vercel resolves the entrypoint as a file path from
the root and does not look inside src/. src/ goes on sys.path so the import works
whether or not Vercel installed the package.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from fhir_gateway.main import create_from_env  # noqa: E402

app = create_from_env()
