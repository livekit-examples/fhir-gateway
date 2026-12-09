"""Importing aiofhir must not pull in optional extras."""

from __future__ import annotations

import subprocess
import sys


def test_import_aiofhir_loads_no_optional_extras() -> None:
    script = """
import sys
import aiofhir

def loaded(name: str) -> list[str]:
    return [mod for mod in sys.modules if mod == name or mod.startswith(name + ".")]

assert loaded("jwt") == []
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_version_names_the_vendored_release() -> None:
    import aiofhir

    assert aiofhir.__version__ == "0.5.0"
