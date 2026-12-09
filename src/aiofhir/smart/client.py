"""SMART authorization code flow."""

from __future__ import annotations

import base64
import hmac
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode

import httpx

from aiofhir.capability import fetch_capability_statement, readable_types
from aiofhir.errors import AuthExpired, DiscoveryError, StateMismatch, TokenError
from aiofhir.log import redact_text
from aiofhir.profiles.base import ServerProfile
from aiofhir.smart.assertion import ASSERTION_TYPE, ClientAssertionKey
from aiofhir.smart.discovery import SmartConfiguration, discover
from aiofhir.smart.pkce import challenge_s256, make_state, make_verifier
from aiofhir.smart.scopes import (
    lists_wildcard,
    scopes_from_capabilities,
    system_scopes_from_capabilities,
)
from aiofhir.smart.tokens import TokenSet, fhir_user_from_id_token

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthorizationRequest:
    url: str
    state: str
    code_verifier: str


@dataclass(frozen=True)
class EhrLaunch:
    iss: str
    launch: str


def parse_ehr_launch(query: str) -> EhrLaunch:
    """Read `iss` and `launch` from the query string an EHR opens the app's launch URL with.

    The `iss` is untrusted until `SmartClient.for_ehr_launch` checks it against an allowlist.
    """
    values = parse_qs(query.lstrip("?"))
    iss = (values.get("iss") or [""])[0].strip()
    launch = (values.get("launch") or [""])[0].strip()
    if not iss or not launch:
        raise ValueError("an EHR launch needs both iss and launch")
    return EhrLaunch(iss=iss, launch=launch)


class SmartClient:
    """Discovers a SMART server and performs the authorization-code flow."""

    def __init__(
        self,
        fhir_base_url: str,
        client_id: str,
        redirect_uri: str = "",
        scope: str | None = None,
        client_secret: str | None = None,
        profile: ServerProfile | None = None,
        clock: Callable[[], datetime] | None = None,
        private_key: ClientAssertionKey | None = None,
        timeout: float = 10.0,
        extra_scopes: Sequence[str] = (),
    ) -> None:
        self.base = fhir_base_url.rstrip("/")
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.scope = scope
        # The app's own additions to the scope (for example scopes its registration
        # needs that the server does not advertise). Appended, never derived.
        self.extra_scopes = tuple(part for item in extra_scopes for part in item.split())
        self.client_secret = client_secret
        self.profile = profile or ServerProfile()
        self._clock = clock or (lambda: datetime.now(UTC))
        self.private_key = private_key
        self.ehr_launch = False
        self._timeout = timeout
        # The CapabilityStatement's readable types, read once per client when needed.
        self._readable_types: tuple[str, ...] | None = None

    @classmethod
    def for_ehr_launch(
        cls,
        iss: str,
        *,
        allowed_issuers: Iterable[str],
        client_id: str,
        redirect_uri: str,
        scope: str | None = None,
        client_secret: str | None = None,
        profile: ServerProfile | None = None,
        private_key: ClientAssertionKey | None = None,
        extra_scopes: Sequence[str] = (),
    ) -> SmartClient:
        """A client for an EHR launch, discovering from `iss`.

        `iss` comes from the launch URL, so anyone can choose it. Only an issuer in
        `allowed_issuers` is accepted; otherwise the app would send its credentials
        and the code to a token endpoint the sender picked.
        """
        base = iss.strip().rstrip("/")
        allowed = {issuer.strip().rstrip("/") for issuer in allowed_issuers}
        if not base or base not in allowed:
            raise ValueError("iss is not an allowed issuer")
        client = cls(
            base,
            client_id,
            redirect_uri,
            scope=scope,
            client_secret=client_secret,
            profile=profile,
            private_key=private_key,
            extra_scopes=extra_scopes,
        )
        client.ehr_launch = True
        return client

    async def authorization_request(self, launch: str | None = None) -> AuthorizationRequest:
        self._require_redirect_uri()
        if self.ehr_launch and not launch:
            raise ValueError("an EHR launch needs the launch value from the launch URL")
        if launch and not self.ehr_launch:
            raise ValueError("use SmartClient.for_ehr_launch for an EHR launch")
        async with self._http() as http:
            configuration = await self._configuration(http)
            if configuration.authorization_endpoint is None:
                raise DiscoveryError("the server lists no authorization_endpoint")
            if "S256" not in configuration.code_challenge_methods_supported:
                raise DiscoveryError("SMART configuration does not support S256 PKCE")
            scope = await self._scope(configuration, http)
        logger.info("preparing authorization request for %s", self.client_id)
        logger.debug("authorization scope %s", scope)
        state = make_state()
        verifier = make_verifier()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "scope": scope,
                "state": state,
                "aud": self.base,
                "code_challenge": challenge_s256(verifier),
                "code_challenge_method": "S256",
                **({"launch": launch} if launch else {}),
            }
        )
        return AuthorizationRequest(
            url=f"{configuration.authorization_endpoint}?{query}",
            state=state,
            code_verifier=verifier,
        )

    async def exchange_code(self, code: str, verifier: str) -> TokenSet:
        self._require_redirect_uri()
        async with self._http() as http:
            configuration = await self._configuration(http)
            logger.info("exchanging authorization code for %s", self.client_id)
            body = await self._token_request(
                configuration,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": verifier,
                },
                http,
            )
            # The response's scope is what was granted. Only a server that omits it
            # needs the requested scope worked out again, which can read /metadata.
            granted = body.get("scope")
            if isinstance(granted, str) and granted:
                scope = granted
            else:
                scope = await self._scope(configuration, http)
        return self._token_set(body, scope)

    async def exchange_refresh(
        self,
        refresh_token: str,
        scope: str,
        previous: TokenSet | None = None,
    ) -> TokenSet:
        """Refresh an access token.

        Refresh responses often omit the launch context, so `patient`, `encounter`,
        `need_patient_banner`, `id_token` and `fhir_user` carry over from `previous`.
        A refresh that names a different patient is refused.
        """
        logger.info("refreshing access token for %s", self.client_id)
        async with self._http() as http:
            configuration = await self._configuration(http)
            body = await self._token_request(
                configuration,
                {"grant_type": "refresh_token", "refresh_token": refresh_token},
                http,
            )
        refreshed = self._token_set(body, scope, refresh_token, require_patient=False)
        if previous is None:
            return refreshed
        return _carry_context(previous, refreshed)

    async def client_credentials(self, scope: str | None = None) -> TokenSet:
        """SMART Backend Services: a token for this client itself, with no patient or user.

        Needs a confidential client (`private_key` or `client_secret`). The scope
        defaults to the system read scopes the server advertises; pass `scope=`
        for anything else, such as writes for seeding.
        """
        if self.private_key is None and not self.client_secret:
            raise TokenError("client_credentials needs a confidential client")
        async with self._http() as http:
            configuration = await self._configuration(http)
            requested = scope
            if requested is None:
                resources = await self._resource_types(configuration, http, system=True)
                requested = system_scopes_from_capabilities(configuration, resources)
            logger.info("requesting a client_credentials token for %s", self.client_id)
            body = await self._token_request(
                configuration, {"grant_type": "client_credentials", "scope": requested}, http
            )
        return self._token_set(body, requested, require_patient=False)

    async def requested_scope(self) -> str:
        """The scope sign-in asks for: derived from the server, or `scope=`, plus `extra_scopes`."""
        async with self._http() as http:
            return await self._scope(await self._configuration(http), http)

    def _require_redirect_uri(self) -> None:
        if not self.redirect_uri:
            raise ValueError("redirect_uri is required for sign-in")

    def _http(self) -> httpx.AsyncClient:
        """One connection for the discovery, metadata and token requests of a call."""
        return httpx.AsyncClient(timeout=self._timeout)

    async def revoke(
        self,
        token: str,
        token_type_hint: Literal["access_token", "refresh_token"] | None = None,
    ) -> None:
        """Revoke a token at the server's `revocation_endpoint` (RFC 7009).

        Uses the same client authentication as the token endpoint. A server whose
        SMART configuration lists no `revocation_endpoint` raises `DiscoveryError`;
        a refusal raises `TokenError`. Revoking a token the server does not know
        succeeds, as RFC 7009 says. The token is never logged.
        """
        async with self._http() as http:
            configuration = await self._configuration(http)
            endpoint = configuration.revocation_endpoint
            if endpoint is None:
                raise DiscoveryError("the server lists no revocation_endpoint")
            data, headers = self._client_auth(configuration)
            data["token"] = token
            if token_type_hint is not None:
                data["token_type_hint"] = token_type_hint
            logger.info("revoking a %s for %s", token_type_hint or "token", self.client_id)
            try:
                response = await http.post(endpoint, data=data, headers=headers)
            except httpx.HTTPError as exc:
                raise TokenError("revocation request failed") from exc
        logger.debug("revocation endpoint status=%s", response.status_code)
        if response.status_code != 200:
            try:
                body = response.json()
            except ValueError:
                body = None
            detail = _oauth_error(body)
            suffix = f": {detail}" if detail else ""
            raise TokenError(f"Revocation failed ({response.status_code}){suffix}")

    async def _scope(self, configuration: SmartConfiguration, http: httpx.AsyncClient) -> str:
        if self.scope is not None:
            scope = self.scope
        else:
            resources = await self._resource_types(configuration, http)
            scope = scopes_from_capabilities(
                configuration, ehr_launch=self.ehr_launch, resources=resources
            )
        parts = scope.split()
        parts += [extra for extra in dict.fromkeys(self.extra_scopes) if extra not in parts]
        return " ".join(parts)

    async def _resource_types(
        self, configuration: SmartConfiguration, http: httpx.AsyncClient, *, system: bool = False
    ) -> tuple[str, ...]:
        """The CapabilityStatement's readable types, fetched only when no wildcard is allowed."""
        if lists_wildcard(configuration, system=system):
            return ()
        if self._readable_types is None:
            statement = await fetch_capability_statement(self.base, http)
            self._readable_types = readable_types(statement)
        return self._readable_types

    async def _configuration(self, http: httpx.AsyncClient) -> SmartConfiguration:
        return await discover(self.base, self.profile, http)

    async def _token_request(
        self,
        configuration: SmartConfiguration,
        fields: Mapping[str, str],
        http: httpx.AsyncClient,
    ) -> dict[str, Any]:
        data, headers = self._client_auth(configuration)
        data.update(fields)
        try:
            response = await http.post(configuration.token_endpoint, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise TokenError("token request failed") from exc
        grant = fields["grant_type"]
        logger.debug("token endpoint status=%s grant=%s", response.status_code, grant)
        return _token_body(response)

    def _client_auth(
        self, configuration: SmartConfiguration
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Form fields and headers that authenticate this client, as the server allows.

        A private key signs an assertion whose audience is the token endpoint, for
        the revocation endpoint too, as SMART's asymmetric client authentication
        defines it. Each request carries one credential (RFC 6749 section 2.3): with
        HTTP Basic, the client_id is in the header only, because Okta-based servers
        such as athenahealth reject a second one in the body.
        """
        data = {"client_id": self.client_id}
        headers: dict[str, str] = {}
        if self.private_key is not None:
            if not _supports(configuration, "private_key_jwt"):
                raise TokenError("the server does not list private_key_jwt")
            data["client_assertion_type"] = ASSERTION_TYPE
            data["client_assertion"] = self.private_key.sign(
                self.client_id, configuration.token_endpoint, self._clock()
            )
        elif self.client_secret and _supports(configuration, "client_secret_basic"):
            del data["client_id"]
            headers["Authorization"] = _basic(self.client_id, self.client_secret)
        elif self.client_secret and _supports(configuration, "client_secret_post"):
            data["client_secret"] = self.client_secret
        return data, headers

    def _token_set(
        self,
        body: Mapping[str, Any],
        requested_scope: str,
        refresh_token: str | None = None,
        *,
        require_patient: bool = True,
    ) -> TokenSet:
        patient = body.get("patient")
        wants_patient = "launch/patient" in requested_scope.split()
        if require_patient and wants_patient and not isinstance(patient, str):
            raise TokenError("Token response did not include a patient")
        seconds = _expires_in(body.get("expires_in"))
        raw_id_token = body.get("id_token")
        id_token = raw_id_token if isinstance(raw_id_token, str) else None
        banner = body.get("need_patient_banner")
        raw_scope = body.get("scope")
        scope = raw_scope if isinstance(raw_scope, str) else requested_scope
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise TokenError("Token response did not include an access token")
        logger.debug("token response includes_patient=%s", isinstance(patient, str))
        raw_refresh = body.get("refresh_token")
        encounter = body.get("encounter")
        return TokenSet(
            access_token=access,
            refresh_token=raw_refresh if isinstance(raw_refresh, str) else refresh_token,
            expires_at=self._clock() + timedelta(seconds=seconds),
            scope=scope,
            patient=patient if isinstance(patient, str) else None,
            encounter=encounter if isinstance(encounter, str) else None,
            need_patient_banner=banner if isinstance(banner, bool) else None,
            id_token=id_token,
            fhir_user=fhir_user_from_id_token(id_token),
        )


# Used when the token response has no usable `expires_in`. Short, so an unknown
# lifetime refreshes early instead of being treated as already expired.
_DEFAULT_EXPIRES_IN = 300


def _expires_in(value: object) -> int:
    if isinstance(value, bool):
        return _DEFAULT_EXPIRES_IN
    if isinstance(value, int | float):
        seconds = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        seconds = int(value.strip())
    else:
        return _DEFAULT_EXPIRES_IN
    return seconds if seconds > 0 else _DEFAULT_EXPIRES_IN


def _carry_context(previous: TokenSet, refreshed: TokenSet) -> TokenSet:
    if (
        previous.patient is not None
        and refreshed.patient is not None
        and refreshed.patient != previous.patient
    ):
        raise AuthExpired()
    return replace(
        refreshed,
        patient=refreshed.patient or previous.patient,
        encounter=refreshed.encounter or previous.encounter,
        need_patient_banner=(
            refreshed.need_patient_banner
            if refreshed.need_patient_banner is not None
            else previous.need_patient_banner
        ),
        id_token=refreshed.id_token or previous.id_token,
        fhir_user=refreshed.fhir_user or previous.fhir_user,
    )


def verify_state(*, expected: str, received: str) -> None:
    """Compare OAuth state values without short-circuiting on the first difference."""
    if not expected or not received:
        raise StateMismatch("State mismatch")
    try:
        matches = hmac.compare_digest(expected, received)
    except TypeError, ValueError:
        matches = False
    if not matches:
        raise StateMismatch("State mismatch")


def _supports(configuration: SmartConfiguration, method: str) -> bool:
    return method in configuration.token_endpoint_auth_methods_supported


def _basic(client_id: str, client_secret: str) -> str:
    raw = f"{client_id}:{client_secret}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


# An OAuth error_description is free text from the server; keep log lines short.
_MAX_ERROR_TEXT = 200


def _token_body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = _oauth_error(body)
    if detail:
        logger.info("token endpoint refused the request (%s): %s", response.status_code, detail)
    if isinstance(body, dict) and body.get("error") == "invalid_grant":
        raise AuthExpired()
    if response.status_code >= 400 or not isinstance(body, dict):
        suffix = f" ({response.status_code}): {detail}" if detail else ""
        raise TokenError(f"Token request failed{suffix}")
    return body


def _oauth_error(body: object) -> str:
    """The OAuth `error` and `error_description`, redacted: servers may echo ids or names."""
    if not isinstance(body, dict):
        return ""
    parts = [
        value[:_MAX_ERROR_TEXT]
        for value in (body.get("error"), body.get("error_description"))
        if isinstance(value, str) and value
    ]
    return redact_text(": ".join(parts))
