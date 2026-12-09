"""Async FHIR R4 client: read, search and create."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from aiofhir._params import Params, normalize
from aiofhir.errors import AuthExpired, FhirError
from aiofhir.log import redact_params, redact_url
from aiofhir.profiles.base import ServerProfile

Json = dict[str, Any]
Sleep = Callable[[float], Awaitable[None]]
Uniform = Callable[[float, float], float]
_RETRYABLE = frozenset({429, 502, 503, 504})
_MAX_RETRY_WAIT = 30.0
_MAX_RETRIES = 2
_OUTSIDE_BASE = "ignored next link outside the FHIR base (cross-origin or another path)"
_RESOURCE_TYPE = re.compile(r"^[A-Z][A-Za-z]{1,63}$")
_RESOURCE_ID = re.compile(r"^[A-Za-z0-9\-.]{1,64}$")
# Longer GET URLs are sent as POST [type]/_search; many servers and proxies cap URLs.
_MAX_GET_URL = 2000
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RequestEvent:
    """One attempt at a FHIR request, as a hook sees it.

    `url` and `params` are redacted the same way as the debug logs: resource ids
    in paths and person-identifying search values are replaced. No token is included.
    """

    method: str
    url: str
    params: dict[str, list[str]]
    status: int | None
    attempt: int
    elapsed_ms: float
    error: str | None = None


RequestHook = Callable[[RequestEvent], Awaitable[None] | None]


class TokenProvider(Protocol):
    async def get(self) -> str: ...

    async def refresh(self, stale: str | None = None) -> str: ...


@dataclass(frozen=True)
class SearchResult:
    resources: tuple[Json, ...]
    warnings: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class Created:
    """A created resource: its id (from the returned resource or the Location header),
    the Location header, and the resource when the server returned one."""

    id: str | None
    location: str | None
    resource: Json | None


class FhirClient:
    """Reads, searches and creates on one FHIR base, with retries and a concurrency cap."""

    def __init__(
        self,
        fhir_base_url: str,
        provider: TokenProvider,
        profile: ServerProfile | None = None,
        max_concurrency: int = 4,
        timeout: float = 10.0,
        sleep: Sleep = asyncio.sleep,
        uniform: Uniform = random.uniform,
        on_request: RequestHook | None = None,
    ) -> None:
        self._base = fhir_base_url.rstrip("/")
        self._provider = provider
        self.profile = profile or ServerProfile()
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._timeout = timeout
        self._sleep = sleep
        self._uniform = uniform
        self._http: httpx.AsyncClient | None = None
        self._on_request = on_request
        self._capabilities: Json | None = None

    async def __aenter__(self) -> FhirClient:
        if self._http is not None:
            raise RuntimeError("FhirClient is already open")
        self._http = httpx.AsyncClient(timeout=self._timeout)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def read(self, resource_type: str, resource_id: str) -> Json:
        _check_resource_type(resource_type)
        _check_ids("not a valid FHIR resource id", resource_id)
        return _json_object(await self._send("GET", f"{self._base}/{resource_type}/{resource_id}"))

    async def vread(self, resource_type: str, resource_id: str, version_id: str) -> Json:
        _check_resource_type(resource_type)
        _check_ids("not a valid FHIR resource or version id", resource_id, version_id)
        url = f"{self._base}/{resource_type}/{resource_id}/_history/{version_id}"
        return _json_object(await self._send("GET", url))

    async def create(self, resource: Json) -> Created:
        """POST `resource` to `[base]/[resourceType]`.

        Sent once: a timeout, a dropped connection or an error status may mean the
        server already saved it, so only a 401 (refused before processing) is resent,
        after one token refresh. The body is never logged or passed to `on_request`.
        """
        resource_type = resource.get("resourceType")
        if not isinstance(resource_type, str):
            raise ValueError("not a valid FHIR resource type")
        _check_resource_type(resource_type)
        url = f"{self._base}/{resource_type}"
        response = await self._send("POST", url, body=json.dumps(resource).encode())
        location = response.headers.get("Location")
        returned = _optional_object(response)
        created_id = returned.get("id") if returned is not None else None
        if not isinstance(created_id, str):
            created_id = _id_from_location(location, resource_type)
        return Created(id=created_id, location=location, resource=returned)

    async def capabilities(self) -> Json:
        """The server's CapabilityStatement (`/metadata`), fetched once per client."""
        if self._capabilities is None:
            self._capabilities = _json_object(await self._send("GET", f"{self._base}/metadata"))
        return self._capabilities

    async def search(
        self,
        resource_type: str,
        params: Params | None = None,
        max_pages: int = 10,
    ) -> SearchResult:
        resources: list[Json] = []
        warnings: list[str] = []
        truncated = False
        async for page in self._pages(resource_type, params, max_pages):
            resources.extend(page.resources)
            warnings.extend(page.warnings)
            truncated = page.truncated
        return SearchResult(tuple(resources), tuple(warnings), truncated)

    async def iter_search(
        self,
        resource_type: str,
        params: Params | None = None,
        max_pages: int = 10,
    ) -> AsyncIterator[Json]:
        async for page in self._pages(resource_type, params, max_pages):
            for resource in page.resources:
                yield resource

    async def _pages(
        self,
        resource_type: str,
        params: Params | None,
        max_pages: int,
    ) -> AsyncIterator[SearchResult]:
        _check_resource_type(resource_type)
        adapted = self.profile.adapt_search(resource_type, normalize(params))
        first = f"{self._base}/{resource_type}"
        url: str | None = first
        query: dict[str, list[str]] | None = adapted or None
        pages = 0
        by_link = False
        use_post = query is not None and len(str(httpx.URL(first, params=query))) > _MAX_GET_URL
        seen: set[tuple[object, object]] = set()
        while url is not None and pages < max_pages:
            if use_post and not by_link:
                search_url = f"{self._base}/{resource_type}/_search"
                response = await self._send("POST", search_url, form=query or {})
            else:
                response = await self._send("GET", url, params=query)
            body = _json_body(response)
            resources, warnings = _bundle_entries(body)
            resources, repeated = _unseen(resources, seen)
            if repeated:
                # Offset paging over changing data can return a record twice.
                warnings = [*warnings, f"dropped {repeated} resources repeated across pages"]
            pages += 1
            # The next page: a `next` link, or (servers without links) parameters
            # from the profile. None stops.
            step: tuple[str, dict[str, list[str]] | None] | None = None
            nxt = _next_link(body, url)
            if nxt is None:
                following = None if by_link else self.profile.next_page(query or {}, len(resources))
                if following is not None:
                    step = (url, following)
            elif _within_base(self._base, nxt):
                step = (nxt, None)
            else:
                logger.debug("ignoring next link outside the FHIR base")
                warnings = [*warnings, _OUTSIDE_BASE]
            truncated = step is not None and pages >= max_pages
            if truncated:
                logger.debug("stopping after %s pages", max_pages)
            if step is None or truncated:
                url = None
            else:
                url, query = step
                by_link = by_link or query is None
            yield SearchResult(tuple(resources), tuple(warnings), truncated)

    async def _send(
        self,
        method: str,
        url: str,
        params: dict[str, list[str]] | None = None,
        form: dict[str, list[str]] | None = None,
        body: bytes | None = None,
    ) -> httpx.Response:
        if self._http is None:
            raise FhirError(0, "client is not open")
        retries = 0
        refreshed = False
        attempt = 0
        safe_url = redact_url(url)
        safe_params = redact_params(params if form is None else form)
        # Reads and searches change nothing, so a dropped connection, a timeout or a
        # retryable status can be retried. A create may already have been saved.
        retryable = method == "GET" or (method == "POST" and url.endswith("/_search"))
        while True:
            attempt += 1
            token = await self._provider.get()
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/fhir+json"}
            if body is not None:
                headers["Content-Type"] = "application/fhir+json"
            logger.debug("%s %s params=%s", method, safe_url, safe_params)
            started = time.monotonic()
            try:
                async with self._semaphore:
                    response = await asyncio.wait_for(
                        self._http.request(
                            method, url, params=params, data=form, content=body, headers=headers
                        ),
                        self._timeout,
                    )
            except (TimeoutError, httpx.HTTPError) as exc:
                timed_out = isinstance(exc, TimeoutError | httpx.TimeoutException)
                logger.debug("%s %s %s", method, safe_url, "timed out" if timed_out else "failed")
                error = "timeout" if timed_out else "request failed"
                await self._emit(method, safe_url, safe_params, None, attempt, started, error)
                # Dropped connections and timeouts are worth retrying; other errors are not.
                transient = timed_out or isinstance(exc, httpx.TransportError)
                if transient and retryable and retries < _MAX_RETRIES:
                    cause = "a timeout" if timed_out else type(exc).__name__
                    logger.info("retrying %s %s after %s", method, safe_url, cause)
                    await self._sleep(self._delay(None, retries))
                    retries += 1
                    continue
                raise FhirError(0, "request timed out" if timed_out else "request failed") from exc
            logger.debug("%s %s status=%s", method, safe_url, response.status_code)
            await self._emit(method, safe_url, safe_params, response.status_code, attempt, started)
            if response.status_code == 401:
                if not refreshed:
                    logger.info("received 401; refreshing the access token")
                    refreshed = True
                    await self._provider.refresh(token)
                    continue
                raise AuthExpired()
            if retryable and response.status_code in _RETRYABLE and retries < _MAX_RETRIES:
                logger.info(
                    "retrying %s %s after status %s", method, safe_url, response.status_code
                )
                await self._sleep(self._delay(response, retries))
                retries += 1
                continue
            if response.status_code >= 400:
                text, outcome = _error_details(response)
                raise FhirError(response.status_code, text, outcome=outcome)
            return response

    async def _emit(
        self,
        method: str,
        url: str,
        params: dict[str, list[str]],
        status: int | None,
        attempt: int,
        started: float,
        error: str | None = None,
    ) -> None:
        if self._on_request is None:
            return
        elapsed = (time.monotonic() - started) * 1000.0
        result = self._on_request(
            RequestEvent(method, url, params, status, attempt, elapsed, error)
        )
        if inspect.isawaitable(result):
            await result

    def _delay(self, response: httpx.Response | None, attempt: int) -> float:
        header = response.headers.get("Retry-After") if response is not None else None
        if header is not None and header.strip().isdigit():
            return min(float(header), _MAX_RETRY_WAIT)
        jitter = float(self._uniform(0.5, 1.0))
        backoff = 0.5 * (2.0**attempt) * jitter
        return min(_MAX_RETRY_WAIT, backoff)


def _json_body(response: httpx.Response) -> object:
    """The parsed body. A body that is not JSON (an HTML error page from a proxy,
    a captive portal, a truncated response) raises FhirError instead of a raw
    JSONDecodeError."""
    try:
        return response.json()
    except ValueError as exc:  # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
        raise FhirError(response.status_code, "response was not JSON") from exc


def _json_object(response: httpx.Response) -> Json:
    body = _json_body(response)
    if not isinstance(body, dict):
        raise FhirError(response.status_code, "response was not a JSON object")
    return body


def _optional_object(response: httpx.Response) -> Json | None:
    """The body when it is a JSON object; None for an empty or non-JSON body."""
    if not response.content:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _id_from_location(location: str | None, resource_type: str) -> str | None:
    """The id in a create's Location (`[base]/[type]/[id]/_history/[vid]`), when the
    Location names `resource_type`."""
    if not location:
        return None
    segments = urlsplit(location).path.rstrip("/").split("/")
    if len(segments) >= 4 and segments[-2] == "_history":
        segments = segments[:-2]
    if len(segments) < 2 or segments[-2] != resource_type:
        return None
    candidate = segments[-1]
    return candidate if _RESOURCE_ID.match(candidate) and candidate not in {".", ".."} else None


def _bundle_entries(body: object) -> tuple[list[Json], list[str]]:
    if not isinstance(body, dict):
        return [], []
    if body.get("resourceType") == "OperationOutcome":
        return [], _outcome_messages(body)
    resources: list[Json] = []
    warnings: list[str] = []
    for entry in body.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        resource = entry.get("resource")
        if not isinstance(resource, dict):
            continue
        if resource.get("resourceType") == "OperationOutcome":
            warnings.extend(_outcome_messages(resource))
        else:
            resources.append(resource)
    return resources, warnings


def _outcome_messages(resource: Json) -> list[str]:
    messages: list[str] = []
    for issue in resource.get("issue") or []:
        if not isinstance(issue, dict):
            continue
        diagnostics = issue.get("diagnostics")
        if isinstance(diagnostics, str) and diagnostics:
            messages.append(diagnostics)
            continue
        details = issue.get("details")
        text = details.get("text") if isinstance(details, dict) else None
        if isinstance(text, str) and text:
            messages.append(text)
    return messages or ["OperationOutcome"]


def _next_link(body: object, current: str) -> str | None:
    if not isinstance(body, dict):
        return None
    for link in body.get("link") or []:
        if not isinstance(link, dict) or link.get("relation") != "next":
            continue
        target = link.get("url")
        if isinstance(target, str) and target:
            return urljoin(current, target)
    return None


def _check_ids(message: str, *values: str) -> None:
    for value in values:
        if not _RESOURCE_ID.match(value) or value in {".", ".."}:
            raise ValueError(message)


def _check_resource_type(resource_type: str) -> None:
    if not _RESOURCE_TYPE.match(resource_type):
        raise ValueError("not a valid FHIR resource type")


def _unseen(resources: list[Json], seen: set[tuple[object, object]]) -> tuple[list[Json], int]:
    kept: list[Json] = []
    for resource in resources:
        key = (resource.get("resourceType"), resource.get("id"))
        if key[1] is not None and key in seen:
            continue
        seen.add(key)
        kept.append(resource)
    return kept, len(resources) - len(kept)


def _within_base(base: str, url: str) -> bool:
    """Same scheme and host, and a path under the FHIR base.

    Multi-tenant servers share one host across tenants (`/{tenant}/fhir/...`),
    so the origin alone is not enough.
    Dot segments are rejected so `base/../other` cannot climb out, including
    percent-encoded ones (`%2e%2e`, `..%2f`), which many servers decode.
    """
    left, right = urlsplit(base), urlsplit(url)
    if (left.scheme, left.netloc.lower()) != (right.scheme, right.netloc.lower()):
        return False
    segments = unquote(right.path).split("/")
    if ".." in segments or "." in segments:
        return False
    prefix = left.path.rstrip("/")
    return right.path == prefix or right.path.startswith(prefix + "/")


def _error_details(response: httpx.Response) -> tuple[str, Json | None]:
    """The error text (redacted later by FhirError) and the raw OperationOutcome, if any."""
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase, None
    if isinstance(body, dict) and body.get("resourceType") == "OperationOutcome":
        return "; ".join(_outcome_messages(body)), body
    return response.reason_phrase, None
