"""Async FHIR R4 and SMART on FHIR client."""

import logging

from aiofhir.client import Created, FhirClient
from aiofhir.errors import AuthExpired, TokenPersistError
from aiofhir.log import apply_env_level
from aiofhir.record import PatientRecord

# Applications decide where logs go. AIOFHIR_LOG_LEVEL opts in to aiofhir's own
# level (and a fallback handler while the app has none); unset, nothing changes.
logging.getLogger("aiofhir").addHandler(logging.NullHandler())
apply_env_level()

# Vendored from aiofhir 0.5.0; there is no aiofhir distribution to read a version from.
__version__ = "0.5.0"

__all__ = [
    "AuthExpired",
    "Created",
    "FhirClient",
    "PatientRecord",
    "TokenPersistError",
    "__version__",
]
