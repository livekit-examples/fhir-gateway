"""Server profiles."""

from aiofhir.profiles.base import ServerProfile
from aiofhir.profiles.cerner import CernerProfile
from aiofhir.profiles.epic import EpicProfile

# The generic profile is ServerProfile itself; the name stays for existing code.
GenericProfile = ServerProfile

__all__ = ["CernerProfile", "EpicProfile", "GenericProfile", "ServerProfile"]
