"""Sign-in routes: the EHR list, SMART sign-in and its callback, grants, and disconnect."""

from __future__ import annotations

import html
import logging
from contextlib import suppress
from datetime import UTC
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Query, Request, Security
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from aiofhir.errors import AuthExpired, DiscoveryError, TokenError
from aiofhir.smart.client import SmartClient
from aiofhir.smart.tokens import TokenSet
from fhir_gateway import api_docs as docs
from fhir_gateway.ehrs import Connection, Ehrs
from fhir_gateway.errors import GrantError, StoreError
from fhir_gateway.grants import bearer, check_user_id, issue_grant, verify_signin_ticket
from fhir_gateway.http_common import (
    FAILURE_STATUS,
    ApiError,
    AppContext,
    audit_event,
    context,
    error_response,
    json_object,
    reconnect_response,
    require_grant,
    require_service,
    service_key_ok,
)

# The name these lines had before the routes left app.py; log filters and tests use it.
logger = logging.getLogger("fhir_gateway.app")

router = APIRouter()


async def _user_body(request: Request) -> docs.UserBody:
    """`{"user_id": ...}`. A bad user id is 400 `invalid_user`."""
    try:
        return docs.UserBody.model_validate(await json_object(request))
    except ValidationError:
        raise ApiError(400, "invalid_user") from None


async def _disconnect_user(
    request: Request,
    _service_key: object = Security(docs.SERVICE_KEY),
    _grant: object = Security(docs.GRANT),
) -> str:
    """Whom /auth/disconnect is for: the grant's user, or with the service key, the body's.

    A bearer token is always checked as a grant, even when the service key is sent too.
    """
    if bearer(request.headers.get("authorization")) is not None:
        return (await require_grant(request)).user_id
    await require_service(request)
    return (await _user_body(request)).user_id


@router.get(
    "/ehrs",
    tags=["Sign-in"],
    summary="List the EHRs",
    description=(
        "The EHRs a user can sign in to, for an app's own picker: each one's `id`, display "
        "`name`, whether it's `enabled`, and the `scope` sign-in requests, plus the "
        "`default` id. Pass an id as `ehr` on `/auth/start`. No URLs or client ids, so it "
        "needs no credentials."
    ),
    responses={200: {"model": docs.EhrList, "description": "The configured EHRs."}},
)
async def ehr_list(request: Request) -> JSONResponse:
    ehrs = context(request).ehrs
    return JSONResponse({"default": ehrs.default, "ehrs": ehrs.listing()})


@router.get(
    "/auth/start",
    tags=["Sign-in"],
    summary="Start SMART sign-in",
    description=(
        "Redirects to the authorize URL of the EHR named by `ehr` (from `GET /ehrs`) for "
        "`user_id`. Call it with the service key from the app backend and send the browser "
        "to the `Location`, or open an `authorize_url` from a `reconnect_needed` response, "
        "which carries a `ticket` instead of the key. Without `ehr`, a ticket link shows a "
        "page to pick one when more than one is configured; otherwise the default EHR is used. "
        "For an EHR launch, your launch URL forwards the `iss` and `launch` it received, "
        'with the service key; `iss` must match an ehrs.toml entry with `launch = "ehr"`. '
        "`return_url` picks the page the browser returns to after sign-in: "
        "one of `APP_RETURN_URLS`, exactly. Without it, the first of "
        "`APP_RETURN_URLS` is used."
    ),
    dependencies=[Security(docs.SERVICE_KEY)],
    status_code=302,
    responses={
        200: {
            "content": {"text/html": {}},
            "description": "EHR picker page (ticket link without `ehr`).",
        },
        302: {"description": "Redirect to the EHR's authorize URL."},
        400: {
            "model": docs.ErrorResponse,
            "description": "`invalid_user`: bad `user_id`. `invalid_ehr`: unknown `ehr`. "
            "`invalid_launch`: `iss` without `launch` (or the reverse), or with a ticket "
            "or `ehr`. `invalid_iss`: `iss` is not an EHR-launch entry in ehrs.toml. "
            "`ehr_unavailable`: that EHR is disabled. `invalid_return_url`: `return_url` "
            "is not on `APP_RETURN_URLS`.",
        },
        401: {
            "model": docs.ErrorResponse,
            "description": "`unauthorized`: no service key or ticket. "
            "`invalid_signin`: the ticket is bad, expired, or for another user.",
        },
        502: {
            "model": docs.ErrorResponse,
            "description": "`upstream_failed`: SMART discovery failed.",
        },
        503: {"model": docs.ErrorResponse, "description": "`store_unavailable`."},
    },
)
async def start(
    request: Request,
    user_id: str | None = Query(
        default=None, description="Your app's id for the user. Optional with a ticket."
    ),
    ticket: str | None = Query(
        default=None, description="Sign-in ticket from a `reconnect_needed` authorize_url."
    ),
    ehr: str | None = Query(default=None, description="EHR id from `GET /ehrs`."),
    iss: str | None = Query(
        default=None,
        description="EHR launch: the `iss` your launch URL received. Service key only.",
    ),
    launch: str | None = Query(
        default=None,
        description="EHR launch: the `launch` your launch URL received. Service key only.",
    ),
    return_url: str | None = Query(
        default=None,
        description="Page to return to after sign-in: one of `APP_RETURN_URLS`.",
    ),
) -> Response:
    ctx = context(request)
    ehr_launch = iss is not None or launch is not None
    if ehr_launch and (not iss or not launch or ticket or ehr):
        # A launch is forwarded by the app backend as it arrived: both values, no ticket.
        return error_response(400, "invalid_launch")
    if ticket:
        try:
            bound = verify_signin_ticket(ticket, ctx.settings)
        except GrantError:
            return error_response(401, "invalid_signin")
        if user_id is not None and user_id != bound:
            return error_response(401, "invalid_signin")
        user_id = bound
    elif not service_key_ok(request, ctx.settings):
        return error_response(401, "unauthorized")
    try:
        checked = check_user_id(user_id)
    except ValueError:
        return error_response(400, "invalid_user")
    allowed_return = None
    if return_url is not None:
        allowed_return = ctx.settings.allowed_return_url(return_url)
        if allowed_return is None:
            return error_response(400, "invalid_return_url")
    if ehr_launch:
        chosen = ctx.ehrs.by_issuer(str(iss))
        if chosen is None:
            logger.warning("EHR launch from an issuer that is not configured")
            audit_event(ctx, "sign_in", checked, "invalid_iss")
            return error_response(400, "invalid_iss")
    else:
        if not ehr and ticket and len(ctx.ehrs) > 1:
            return _picker(ctx.ehrs, checked, ticket, allowed_return)
        chosen = ctx.ehrs.standalone(ehr)
        if chosen is None:
            return error_response(400, "invalid_ehr")
    if not chosen.ehr.enabled:
        audit_event(ctx, "sign_in", checked, "ehr_unavailable")
        return error_response(400, "ehr_unavailable")
    try:
        pending = await chosen.smart.authorization_request(launch=launch)
    except DiscoveryError, TokenError:
        logger.warning("SMART discovery failed")
        return error_response(502, "upstream_failed")
    try:
        await ctx.backend.states.put_signin(
            pending.state,
            checked,
            pending.code_verifier,
            ctx.settings.state_ttl_seconds,
            ehr=chosen.ehr.id,
            return_url=allowed_return,
        )
    except StoreError:
        return error_response(503, "store_unavailable")
    audit_event(ctx, "sign_in", checked, "redirected")
    return RedirectResponse(pending.url, status_code=302)


@router.get(
    "/auth/callback",
    tags=["Sign-in"],
    summary="SMART redirect target",
    description=(
        "The EHR redirects the browser here (`SMART_REDIRECT_URI`). The gateway exchanges "
        "the code and stores the tokens encrypted under the user id. It never shows the "
        "browser a grant, a token, or the patient id: it redirects to the `return_url` "
        "from `/auth/start`, else the first of `APP_RETURN_URLS`, with `status=connected`, or "
        "`status=error&error=<code>`; with neither, it answers with the same outcome as "
        "JSON. Not called directly."
    ),
    responses={
        200: {"model": docs.SignInStatus, "description": "Signed in (no `APP_RETURN_URLS`)."},
        303: {
            "description": "Redirect to `return_url` or the first of `APP_RETURN_URLS`, "
            "with `status` (and `error`)."
        },
        400: {
            "model": docs.ErrorResponse,
            "description": "`authorization_denied`, `invalid_callback` (unknown or reused "
            "state), `token_exchange_failed`, or `patient_unbound` (the EHR returned no "
            "patient).",
        },
        503: {"model": docs.ErrorResponse, "description": "`store_unavailable`."},
    },
)
async def callback(
    request: Request,
    code: str | None = Query(default=None, description="Authorization code from the EHR."),
    state: str | None = Query(default=None, description="State from /auth/start."),
    error: str | None = Query(default=None, description="Set by the EHR when sign-in failed."),
    error_description: str | None = Query(
        default=None, description="The EHR's reason, when sign-in failed."
    ),
) -> Response:
    ctx = context(request)
    if error:
        # The EHR refused before issuing a code. Its own words are the only clue to why,
        # so log them; %r escapes any control characters in this untrusted text.
        saved = None
        if state:
            with suppress(StoreError):
                saved = await ctx.backend.states.pop_signin(state)
        logger.warning(
            "ehr %s denied sign-in: %r: %r",
            saved[2] if saved else "unknown",
            error[:100],
            (error_description or "")[:300],
        )
        if saved:
            audit_event(ctx, "sign_in", saved[0], "authorization_denied")
        return _signin_result(ctx, "authorization_denied", saved[3] if saved else None)
    if not code or not state:
        return _signin_result(ctx, "invalid_callback")
    try:
        saved = await ctx.backend.states.pop_signin(state)
    except StoreError:
        return _signin_result(ctx, "store_unavailable")
    if saved is None:
        return _signin_result(ctx, "invalid_callback")
    # pop_signin returns None unless this exact state was stored and is unexpired.
    user_id, verifier, ehr_id, return_url = saved
    chosen = ctx.ehrs.find(ehr_id)
    if chosen is None:
        return _signin_result(ctx, "invalid_callback", return_url)
    if not chosen.ehr.enabled:
        # Disabled between /auth/start and the callback (a redeploy without its secret).
        return _signin_result(ctx, "ehr_unavailable", return_url)
    try:
        tokens = await chosen.smart.exchange_code(code, verifier)
    except (AuthExpired, TokenError, DiscoveryError) as exc:
        # aiofhir redacts these messages; they name the cause, such as the token
        # endpoint's error code or a token that came back without a patient.
        logger.warning("authorization code exchange failed: %s", exc)
        audit_event(ctx, "sign_in", user_id, "token_exchange_failed")
        return _signin_result(ctx, "token_exchange_failed", return_url)
    try:
        await _replace_tokens(ctx, user_id, tokens, chosen)
    except StoreError:
        return _signin_result(ctx, "store_unavailable", return_url)
    if not tokens.patient or not tokens.patient.strip():
        audit_event(ctx, "sign_in", user_id, "patient_unbound")
        return _signin_result(ctx, "patient_unbound", return_url)
    audit_event(ctx, "sign_in", user_id, "signed_in", provider=tokens.fhir_user)
    return _signin_result(ctx, None, return_url)


@router.post(
    "/grants",
    tags=["Grants"],
    summary="Mint an agent grant",
    description=(
        "Returns a short-lived grant for a user who has signed in. Call it from the app "
        "backend when an agent session starts and give the grant to the agent. The EHR is "
        "not contacted, so a revoked EHR link surfaces on the first read as "
        "`reconnect_needed`. `scope` is what the EHR granted at sign-in, so an app can hide "
        "reads it wasn't allowed; an EHR can still refuse a granted read (`not_permitted`)."
    ),
    dependencies=[Depends(require_service)],
    openapi_extra=docs.json_body(docs.UserBody),
    responses={
        200: {"model": docs.GrantResponse, "description": "Grant minted."},
        400: {"model": docs.ErrorResponse, "description": "`invalid_body` or `invalid_user`."},
        401: {
            "model": docs.ErrorResponse | docs.ReconnectResponse,
            "description": "`unauthorized`: missing or wrong service key. "
            "`reconnect_needed`: the user has not signed in (or has no patient).",
        },
        503: {"model": docs.ErrorResponse, "description": "`store_unavailable`."},
    },
)
async def grants(
    request: Request, body: Annotated[docs.UserBody, Depends(_user_body)]
) -> JSONResponse:
    ctx = context(request)
    user_id = body.user_id
    try:
        tokens = await ctx.backend.tokens.load(user_id)
    except StoreError:
        audit_event(ctx, "grant", user_id, "store_unavailable")
        return error_response(503, "store_unavailable")
    if tokens is None or not tokens.patient or not tokens.patient.strip():
        return reconnect_response(ctx, user_id, "grant")
    grant, expires = issue_grant(ctx.settings, user_id)
    audit_event(ctx, "grant", user_id, "issued")
    return JSONResponse(
        {
            "grant": grant,
            "expires_at": expires.astimezone(UTC).isoformat(),
            "scope": tokens.scope.split(),
        }
    )


@router.post(
    "/auth/disconnect",
    tags=["Sign-in"],
    summary="Disconnect the EHR",
    description=(
        "Revokes the user's refresh token at the EHR when it has a revocation endpoint, then "
        "deletes the stored tokens either way. With a grant, disconnects the grant's user and "
        'needs no body. With the service key, send `{"user_id": ...}`.'
    ),
    status_code=204,
    openapi_extra={
        "requestBody": {**docs.json_body(docs.UserBody)["requestBody"], "required": False}
    },
    responses={
        204: {"description": "Disconnected."},
        400: {"model": docs.ErrorResponse, "description": "`invalid_body` or `invalid_user`."},
        401: {
            "model": docs.ErrorResponse,
            "description": "`unauthorized` or `invalid_grant`.",
        },
        503: {"model": docs.ErrorResponse, "description": "`store_unavailable`."},
    },
)
async def disconnect(
    request: Request, user_id: Annotated[str, Depends(_disconnect_user)]
) -> Response:
    ctx = context(request)
    try:
        await _disconnect(ctx, user_id)
    except StoreError:
        audit_event(ctx, "disconnect", user_id, "store_unavailable")
        return error_response(503, "store_unavailable")
    audit_event(ctx, "disconnect", user_id, "deleted")
    return Response(status_code=204)


async def _replace_tokens(ctx: AppContext, user_id: str, tokens: TokenSet, ehr: Connection) -> None:
    """Store the new tokens, revoking the previous refresh token at its own EHR."""
    store = ctx.backend.tokens
    async with ctx.backend.locks.lock(store.storage_key(user_id)):
        await _revoke_stored(ctx, user_id, keep=tokens.refresh_token)
        await store.save(user_id, tokens, ehr.ehr.id)


async def _disconnect(ctx: AppContext, user_id: str) -> None:
    store = ctx.backend.tokens
    async with ctx.backend.locks.lock(store.storage_key(user_id)):
        await _revoke_stored(ctx, user_id, keep=None)
        await store.delete(user_id)


async def _revoke_stored(ctx: AppContext, user_id: str, *, keep: str | None) -> None:
    """Revoke the user's stored refresh token at the EHR it came from, unless it is `keep`."""
    found = await ctx.backend.tokens.load_with_ehr(user_id)
    if found is None:
        return
    previous, ehr_id = found
    if not previous.refresh_token or previous.refresh_token == keep:
        return
    owner = ctx.ehrs.find(ehr_id)
    if owner is None or not owner.ehr.enabled:
        logger.info("stored tokens belong to an EHR that is not configured or enabled; not revoked")
        return
    await _revoke_best_effort(owner.smart, previous.refresh_token)


async def _revoke_best_effort(smart: SmartClient, refresh_token: str) -> None:
    """Revoke at the server. A missing revocation_endpoint or a refusal must not keep the row."""
    try:
        await smart.revoke(refresh_token, token_type_hint="refresh_token")
    except DiscoveryError:
        # Normal for servers that don't support revocation (the SMART sandbox).
        logger.info("EHR has no revocation endpoint; deleting stored tokens")
    except Exception:
        logger.warning("remote revocation failed; stored tokens will still be deleted")


def _picker(ehrs: Ehrs, user_id: str, ticket: str, return_url: str | None) -> HTMLResponse:
    """A page to pick the EHR, which submits back to /auth/start with the same ticket.

    The ticket is in the URL and the form, so the page is never cached and sends no
    Referer, and its content policy allows only its own inline style. It sets no
    form-action: Chrome applies that to the redirect after the submit, and /auth/start
    redirects to the EHR's sign-in page on another origin.
    """
    options = "".join(
        f'<option value="{html.escape(str(item["id"]))}"'
        f"{' selected' if item['id'] == ehrs.default else ''}>"
        f"{html.escape(str(item['name']))}</option>"
        for item in ehrs.listing()
        if item["enabled"]
    )
    return_field = (
        f'\n    <input type="hidden" name="return_url" value="{html.escape(return_url)}">'
        if return_url
        else ""
    )
    page = _PICKER_PAGE.format(
        user_id=html.escape(user_id),
        ticket=html.escape(ticket),
        return_field=return_field,
        options=options,
    )
    return HTMLResponse(
        page,
        headers={
            "cache-control": "no-store",
            "referrer-policy": "no-referrer",
            "content-security-policy": (
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
            ),
        },
    )


_PICKER_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Choose your health record</title>
<style>
  body {{ font: 16px/1.5 system-ui, sans-serif; margin: 0; background: #f6f7f9; color: #1b1d21; }}
  main {{ max-width: 420px; margin: 12vh auto; padding: 32px 24px; background: #fff;
         border-radius: 12px; box-shadow: 0 1px 3px rgba(0, 0, 0, .1); }}
  h1 {{ font-size: 20px; margin: 0 0 8px; }}
  p {{ margin: 0 0 20px; color: #5b616e; }}
  label {{ display: block; font-weight: 600; margin-bottom: 6px; }}
  select, button {{ width: 100%; font: inherit; padding: 10px 12px; border-radius: 8px; }}
  select {{ border: 1px solid #c9ced6; background: #fff; margin-bottom: 16px; }}
  button {{ border: 0; background: #1f5fd1; color: #fff; font-weight: 600; cursor: pointer; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #15171b; color: #e8eaed; }}
    main {{ background: #1f2228; box-shadow: none; }}
    p {{ color: #a3a9b4; }}
    select {{ background: #15171b; color: inherit; border-color: #3a3f48; }}
  }}
</style>
</head>
<body>
<main>
  <h1>Choose your health record</h1>
  <p>Pick the health system to sign in to. You'll continue on its sign-in page.</p>
  <form method="get" action="start">
    <input type="hidden" name="user_id" value="{user_id}">
    <input type="hidden" name="ticket" value="{ticket}">{return_field}
    <label for="ehr">Health system</label>
    <select id="ehr" name="ehr">{options}</select>
    <button type="submit">Continue</button>
  </form>
</main>
</body>
</html>
"""


def _signin_result(ctx: AppContext, error: str | None, return_url: str | None = None) -> Response:
    """End of the browser sign-in. Never carries a grant, a token, or the patient id.

    Redirect to `return_url` (chosen at /auth/start, already allowlisted), else to
    the first of APP_RETURN_URLS, with `status=connected`, or `status=error` and `error=<code>`.
    With neither, answer with the same outcome as JSON.
    """
    return_url = return_url or ctx.settings.app_return_url
    if return_url is None:
        if error is None:
            return JSONResponse({"status": "connected"})
        return error_response(FAILURE_STATUS.get(error, 400), error)
    outcome = {"status": "connected"} if error is None else {"status": "error", "error": error}
    parts = urlsplit(return_url)
    query = urlencode([*parse_qsl(parts.query, keep_blank_values=True), *outcome.items()])
    return RedirectResponse(urlunsplit(parts._replace(query=query)), status_code=303)
