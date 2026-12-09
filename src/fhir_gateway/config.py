"""Process configuration. Every value comes from the environment."""

from __future__ import annotations

import base64
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from aiofhir.profiles import CernerProfile, EpicProfile, ServerProfile

# An EHR's `profile` setting, and the vendor profile it builds.
PROFILES: dict[str, type[ServerProfile]] = {
    "generic": ServerProfile,
    "epic": EpicProfile,
    "cerner": CernerProfile,
}
# EHRS_TOML (the file's text, from a platform secret) wins; else EHRS_FILE, else this
# file in the working directory; else SANDBOX_EHRS. The repo has only ehrs.example.toml.
_EHRS_FILE = "ehrs.toml"
# Used when no EHR list is configured, so the gateway runs with no setup. A configured
# list replaces them; ehrs.example.toml has them to copy. Ids are stored with users'
# tokens, so they don't change.
SANDBOX_EHRS = """
# The public SMART Health IT launcher. It accepts any client id and redirect URI.
# Its URL encodes the launch options; https://launch.smarthealthit.org builds others.

# Shows patient login and the approval screen. The login lists only these patients:
#   Herschel Greenfelder  c86c400e-ff88-a1e3-2e23-caa4d8311f47
#   Reyna Ziemann         76d2fa2d-66a6-4823-8dab-52cd70822844
[smarthealthit]
name = "SMART Health IT launcher"
fhir_base_url = "https://launch.smarthealthit.org/v/r4/sim/WzMsIjc2ZDJmYTJkLTY2YTYtNDgyMy04ZGFiLTUyY2Q3MDgyMjg0NCxjODZjNDAwZS1mZjg4LWExZTMtMmUyMy1jYWE0ZDgzMTFmNDciLCIiLCJBVVRPIiwwLDAsMCwiIiwiIiwiIiwiIiwiIiwiIiwiIiwwLDEsIiJd/fhir"
client_id = "fhir-gateway-sandbox"

# Preselects one synthetic patient and skips both screens, so sign-in needs no browser.
[smarthealthit-auto]
name = "SMART Health IT launcher (one test patient, no sign-in screens)"
fhir_base_url = "https://launch.smarthealthit.org/v/r4/sim/WzMsIjdlNDQ1MzNjLWQ5OTYtNDQ3Mi1hMWQzLWM3M2E2MjdmMmFmNyIsIiIsIkFVVE8iLDEsMSwwLCIiLCIiLCIiLCIiLCIiLCIiLCIiLDAsMSwiIl0/fhir"
client_id = "fhir-gateway-sandbox"

# The launcher's simulated Provider EHR Launch, for testing a clinician app without an
# EHR. Only used when an app forwards a launch from this exact iss; never in the picker.
[smarthealthit-ehr-launch]
name = "SMART Health IT launcher (EHR launch)"
fhir_base_url = "https://launch.smarthealthit.org/v/r4/fhir"
client_id = "fhir-gateway-clinician"
launch = "ehr"
"""
_EHR_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_EHR_KEYS = frozenset(
    {
        "name",
        "fhir_base_url",
        "client_id",
        "client_secret_env",
        "profile",
        "scope",
        "fhir_version",
        "launch",
        "enabled",
    }
)
_FHIR_VERSIONS = frozenset({"r4", "r5"})
_LAUNCHES = frozenset({"standalone", "ehr"})
# HKDF info labels for the secrets GATEWAY_SECRET stands in for. Changing one changes
# that secret, which signs everyone out.
_FERNET_LABEL = "fhir-gateway/v1/fernet"
_STORE_HMAC_LABEL = "fhir-gateway/v1/store-hmac"
_GRANT_LABEL = "fhir-gateway/v1/grant"


@dataclass(frozen=True)
class Ehr:
    """One EHR a user can sign in to."""

    id: str
    name: str
    fhir_base_url: str
    client_id: str
    client_secret: str | None = None
    profile: str = "generic"
    scope: str | None = None
    fhir_version: str = "r4"
    # standalone: the user signs in from the app. ehr: the EHR opens the app with a launch.
    launch: str = "standalone"
    # Off by `enabled = false`, or because its secret's variable is unset. A disabled EHR
    # can't be signed in to, and its users' reads return ehr_unavailable; tokens are kept.
    enabled: bool = True
    # Why it's disabled, for the startup log only (never in an API response).
    disabled_reason: str | None = None


@dataclass(frozen=True)
class Settings:
    ehrs: tuple[Ehr, ...]
    default_ehr: str
    smart_redirect_uri: str
    fernet_keys: tuple[str, ...]
    grant_secret: str
    grant_audience: str
    grant_ttl_seconds: int
    signin_ttl_seconds: int
    service_api_key: str
    store_hmac_secret: str
    redis_url: str | None
    state_ttl_seconds: int
    public_base_url: str | None
    log_level: str
    max_pages: int
    fhirpath_enabled: bool = True
    fhirpath_timeout_seconds: int = 2
    # Pages the browser may return to after sign-in. The first is the default; an app
    # names another as `return_url` on /auth/start.
    app_return_urls: tuple[str, ...] = ()

    @property
    def app_return_url(self) -> str | None:
        """Where the browser returns when /auth/start names no `return_url`."""
        return self.app_return_urls[0] if self.app_return_urls else None

    def allowed_return_url(self, url: str) -> str | None:
        """`url` if it is on app_return_urls, else None."""
        url = url.rstrip("/")
        return url if url in self.app_return_urls else None

    @classmethod
    def from_env(cls) -> Settings:
        # GATEWAY_SECRET derives FERNET_KEYS, STORE_HMAC_SECRET, and GRANT_SECRET when they
        # are unset. SERVICE_API_KEY is never derived: the app backend holds it.
        master = _optional_secret("GATEWAY_SECRET", 32)
        fernet = (
            _optional("FERNET_KEYS") or _derive(master, _FERNET_LABEL) or _required("FERNET_KEYS")
        )
        keys = tuple(part.strip() for part in fernet.split(",") if part.strip())
        if not keys:
            raise ValueError("FERNET_KEYS must contain at least one Fernet key")
        public_base_url = _optional_url("PUBLIC_BASE_URL")
        ehrs, default_ehr = _ehrs(_is_local(public_base_url))
        return cls(
            ehrs=ehrs,
            default_ehr=default_ehr,
            smart_redirect_uri=_http_url("SMART_REDIRECT_URI"),
            fernet_keys=keys,
            grant_secret=_secret("GRANT_SECRET", 32, _derive(master, _GRANT_LABEL)),
            grant_audience=_optional("GRANT_AUDIENCE") or "fhir-gateway",
            grant_ttl_seconds=_int("GRANT_TTL_SECONDS", 900, minimum=60, maximum=3600),
            signin_ttl_seconds=_int("SIGNIN_TTL_SECONDS", 600, minimum=60, maximum=3600),
            service_api_key=_secret("SERVICE_API_KEY", 16),
            store_hmac_secret=_secret("STORE_HMAC_SECRET", 16, _derive(master, _STORE_HMAC_LABEL)),
            redis_url=_redis_url(public_base_url),
            state_ttl_seconds=_int("STATE_TTL_SECONDS", 600, minimum=60, maximum=3600),
            public_base_url=public_base_url,
            log_level=(_optional("LOG_LEVEL") or "INFO").upper(),
            max_pages=_int("MAX_PAGES", 3, minimum=1, maximum=10),
            fhirpath_enabled=(_optional("FHIRPATH_ENABLED") or "true").lower()
            not in {"false", "0", "no", "off"},
            fhirpath_timeout_seconds=_int("FHIRPATH_TIMEOUT_SECONDS", 2, minimum=1, maximum=10),
            app_return_urls=_return_urls(),
        )


def load_ehrs(path: Path) -> tuple[tuple[Ehr, ...], str]:
    """The EHRs in a TOML file, and the default one's id.

    The file has an optional top-level `default` id and one table per EHR, named by its id.
    Client secrets are never in the file: they come from environment variables.
    """
    try:
        text = path.read_text()
    except OSError as exc:
        raise ValueError(
            f"{path} cannot be read: set EHRS_FILE to an EHR list (see ehrs.example.toml), "
            "or set EHRS_TOML to its text"
        ) from exc
    return parse_ehrs(text, str(path))


def _return_urls() -> tuple[str, ...]:
    if _optional("APP_RETURN_URL") is not None:
        # Fail rather than ignore it: sign-in would end without a page to return to.
        raise ValueError(
            "APP_RETURN_URL is no longer read: put that page first in APP_RETURN_URLS, "
            "then remove APP_RETURN_URL"
        )
    return _url_list("APP_RETURN_URLS")


def _ehrs(local: bool) -> tuple[tuple[Ehr, ...], str]:
    if _optional("EHRS_TOML_BASE64") is not None:
        # Fail rather than ignore it: the gateway would start with the wrong EHRs.
        raise ValueError(
            "EHRS_TOML_BASE64 is no longer read: set EHRS_TOML to the EHR list's text "
            "(not base64), then remove EHRS_TOML_BASE64"
        )
    text = _optional("EHRS_TOML")
    if text is not None:
        return parse_ehrs(text, "EHRS_TOML")
    named = _optional("EHRS_FILE")
    path = Path(named or _EHRS_FILE)
    # A file EHRS_FILE names must exist; only a local gateway falls back to the sandboxes.
    if named is None and not path.exists():
        if not local:
            raise ValueError(
                "EHRS_TOML or EHRS_FILE is required: set it to your EHR list (see "
                "ehrs.example.toml). For local testing only, set PUBLIC_BASE_URL to "
                "http://127.0.0.1:8080 to use the built-in SMART Health IT sandboxes instead"
            )
        return parse_ehrs(SANDBOX_EHRS, "built-in sandboxes")
    return load_ehrs(path)


def parse_ehrs(text: str, path: str) -> tuple[tuple[Ehr, ...], str]:
    """`path` names the source in errors: a file, or EHRS_TOML.

    Without `default`, the first standalone EHR (or the first EHR, if none) is it.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path} is not valid TOML: {exc}") from exc
    default = data.pop("default", None)
    ehrs = tuple(_file_ehr(Path(path).name, key, value) for key, value in data.items())
    if not ehrs:
        raise ValueError(f"{path} must define at least one EHR")
    standalone = [ehr.id for ehr in ehrs if ehr.launch == "standalone"]
    if default is None:
        default = (standalone or [ehrs[0].id])[0]
    if not isinstance(default, str) or default not in {ehr.id for ehr in ehrs}:
        raise ValueError(f"{path}: default must be the id of one of its EHRs")
    if standalone and default not in standalone:
        raise ValueError(f'{path}: default must be an EHR with launch = "standalone"')
    return ehrs, default


def _file_ehr(file: str, key: str, value: object) -> Ehr:
    where = f"{file} [{key}]"
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a table; `default` is the only top-level setting")
    if not _EHR_ID.match(key):
        raise ValueError(f"{where}: ids are lowercase letters, digits, - and _")
    unknown = sorted(set(value) - _EHR_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown setting {', '.join(unknown)}")

    def text(name: str, *, required: bool) -> str | None:
        field = value.get(name)
        if field is None and not required:
            return None
        if not isinstance(field, str) or not field.strip():
            raise ValueError(f"{where}: {name} must be a non-empty string")
        return field.strip()

    base_url = str(text("fhir_base_url", required=True)).rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise ValueError(f"{where}: fhir_base_url must be an http or https URL")
    profile = (text("profile", required=False) or "generic").lower()
    if profile not in PROFILES:
        raise ValueError(f"{where}: profile must be one of: {', '.join(sorted(PROFILES))}")
    fhir_version = (text("fhir_version", required=False) or "r4").lower()
    if fhir_version not in _FHIR_VERSIONS:
        raise ValueError(
            f"{where}: fhir_version must be one of: {', '.join(sorted(_FHIR_VERSIONS))}"
        )
    scope = value.get("scope")
    if scope is not None:
        if (
            not isinstance(scope, list)
            or not scope
            or not all(isinstance(item, str) and item.strip() for item in scope)
        ):
            raise ValueError(f"{where}: scope must be a non-empty list of scope strings")
        scope = " ".join(item.strip() for item in scope)
    launch = (text("launch", required=False) or "standalone").lower()
    if launch not in _LAUNCHES:
        raise ValueError(f"{where}: launch must be one of: {', '.join(sorted(_LAUNCHES))}")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{where}: enabled must be true or false")
    reason = None if enabled else "enabled = false"
    secret_env = text("client_secret_env", required=False)
    if secret_env is None:
        # Optional: set, it makes a confidential client; unset, a public one.
        secret = _optional(f"EHR_{key.upper().replace('-', '_')}_CLIENT_SECRET")
    else:
        # Required: an EHR that names its variable is disabled until it's set.
        secret = _optional(secret_env)
        if secret is None and enabled:
            # Start without this EHR rather than not at all; the startup log says why.
            enabled, reason = False, f"{secret_env} is unset"
    return Ehr(
        id=key,
        name=text("name", required=False) or key,
        fhir_base_url=base_url,
        client_id=str(text("client_id", required=True)),
        client_secret=secret,
        profile=profile,
        scope=scope,
        fhir_version=fhir_version,
        launch=launch,
        enabled=enabled,
        disabled_reason=reason,
    )


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_local(public_base_url: str | None) -> bool:
    """A gateway is local when PUBLIC_BASE_URL is on localhost; unset, it can't tell."""
    return public_base_url is not None and urlsplit(public_base_url).hostname in _LOOPBACK


def _redis_url(public_base_url: str | None) -> str | None:
    """Unset means the in-memory store, which only a local gateway may use.

    A deployed gateway runs several processes that come and go, and a sign-in or a
    token kept in one process's memory is lost to the others. A gateway is local when
    PUBLIC_BASE_URL is on localhost; unset, it can't tell, so it asks for Redis.
    """
    value = _optional("REDIS_URL")
    on_vercel = bool(_optional("VERCEL"))
    if value is None:
        if on_vercel or not _is_local(public_base_url):
            raise ValueError(
                "REDIS_URL is required. For local testing only, set PUBLIC_BASE_URL to "
                "http://127.0.0.1:8080 to keep tokens in memory instead"
            )
        return None
    if not value.startswith(("redis://", "rediss://")):
        raise ValueError("REDIS_URL must be a redis:// or rediss:// URL")
    if on_vercel and not value.startswith("rediss://"):
        raise ValueError("REDIS_URL must use rediss:// (TLS) on Vercel")
    return value


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _optional(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _derive(master: str | None, label: str) -> str | None:
    """32 bytes from GATEWAY_SECRET by HKDF-SHA256, base64url-encoded: a valid Fernet key.

    None when GATEWAY_SECRET is unset.
    """
    if master is None:
        return None
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label.encode())
    return base64.urlsafe_b64encode(hkdf.derive(master.encode())).decode()


def _secret(name: str, minimum: int, derived: str | None = None) -> str:
    """`derived` stands in when the variable is unset."""
    if derived is not None and _optional(name) is None:
        return derived
    value = _required(name)
    if len(value) < minimum:
        raise ValueError(f"{name} must be at least {minimum} characters")
    return value


def _optional_secret(name: str, minimum: int) -> str | None:
    value = _optional(name)
    if value is not None and len(value) < minimum:
        raise ValueError(f"{name} must be at least {minimum} characters")
    return value


def _int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = _optional(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _http_url(name: str) -> str:
    value = _required(name).rstrip("/")
    if not value.startswith(("https://", "http://")):
        raise ValueError(f"{name} must be an http or https URL")
    return value


def _url_list(name: str) -> tuple[str, ...]:
    urls = tuple(part.strip().rstrip("/") for part in (_optional(name) or "").split(","))
    urls = tuple(url for url in urls if url)
    if not all(url.startswith(("https://", "http://")) for url in urls):
        raise ValueError(f"{name} must be comma-separated http or https URLs")
    return urls


def _optional_url(name: str) -> str | None:
    value = _optional(name)
    if value is None:
        return None
    value = value.rstrip("/")
    if not value.startswith(("https://", "http://")):
        raise ValueError(f"{name} must be an http or https URL")
    return value
