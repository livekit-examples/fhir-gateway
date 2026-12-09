from __future__ import annotations

import pytest

from aiofhir.smart.discovery import clear_discovery_cache


@pytest.fixture(autouse=True)
def _clear_smart_discovery() -> object:
    clear_discovery_cache()
    yield
    clear_discovery_cache()
