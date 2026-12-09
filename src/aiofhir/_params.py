"""Search parameter helpers shared by the client, patient search and log redaction."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

Params = Mapping[str, str | Sequence[str]]

_MODIFIER = re.compile(r"[:.]")


def normalize(params: Params | None) -> dict[str, list[str]]:
    """Every value as a list of strings."""
    if not params:
        return {}
    return {
        key: [value] if isinstance(value, str) else [str(item) for item in value]
        for key, value in params.items()
    }


def base_name(key: str) -> str:
    """A search key without its modifier or chain: `patient:not` and `patient.name` → `patient`."""
    return _MODIFIER.split(key, maxsplit=1)[0]
