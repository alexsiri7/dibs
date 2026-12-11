"""OAuth 2.1 for the hosted MCP server, signing in with one Google account.

Implements the MCP Authorization spec
(https://modelcontextprotocol.io/specification/draft/basic/authorization):

  - GET  /.well-known/oauth-protected-resource     (RFC 9728)
  - GET  /.well-known/oauth-authorization-server   (RFC 8414)
  - POST /oauth/register                            (RFC 7591)
  - GET  /oauth/authorize  → 302 to Google sign-in
  - GET  /oauth/callback   ← Google redirects back with an auth code
  - POST /oauth/token      → issues HS256 JWT access and refresh tokens

Only the Google account named by ALLOWED_EMAIL (and, when set, ALLOWED_GOOGLE_SUB) gets a
token; with ALLOWED_EMAIL unset nobody does. Client IDs, refresh tokens and sign-in state are
signed JWTs so they survive a redeploy; only authorization codes live in memory for a few minutes.
Access tokens last an hour; refresh tokens renew a sign-in for at most SESSION_MAX_AGE, and
TOKENS_NOT_BEFORE revokes every access and refresh token issued before it.
"""

import dataclasses
import functools
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from dibs.config import (
    ALLOWED_EMAIL,
    ALLOWED_GOOGLE_SUB,
    GOOGLE_CLIENT_ID,
    NotConfiguredError,
    base_url,
    env,
    optional_env,
    secret_key,
    tokens_not_before,
)
from dibs.google_oidc import (
    GOOGLE_AUTHORIZE_URL,
    ForeignIdTokenError,
    GoogleSignInError,
    exchange_google_code,
)
from dibs.oauth_rules import (
    AuthorizationGrant,
    PendingLogin,
    Rejection,
    Session,
    client_redirect_url,
    parse_authorization_request,
    redeem,
    renew,
    unknown_resource,
)
from dibs.oauth_store import PENDING_TTL, OAuthUnavailableError, auth_codes
from dibs.server import mcp

logger = logging.getLogger(__name__)

ACCESS_TOKEN_TTL = 60 * 60
REFRESH_TOKEN_TTL = 60 * 60 * 24 * 30

SCOPE = "mcp"


def _callback_url(base: str) -> str:
    return f"{base}/oauth/callback"


def _resource_url(base: str) -> str:
    return f"{base}/mcp"


Handler = Callable[[Request], Awaitable[Response]]


def _unavailable_as_503(handler: Handler) -> Handler:
    @functools.wraps(handler)
    async def wrapper(request: Request) -> Response:
        try:
            return await handler(request)
        except OAuthUnavailableError as exc:
            if isinstance(exc, NotConfiguredError | GoogleSignInError):
                logger.error("%s unavailable: %s", request.url.path, exc)
            description = exc.description
        return JSONResponse(
            {"error": "server_error", "error_description": description}, status_code=503
        )

    return wrapper


def _account_allowed(sub: str, email: str) -> bool:
    if email.casefold() != env(ALLOWED_EMAIL).casefold():
        return False
    allowed_sub = optional_env(ALLOWED_GOOGLE_SUB)
    return not allowed_sub or sub == allowed_sub


def _create_token(sub: str, email: str, typ: str, ttl: int, **extra: Any) -> str:
    base = base_url()
    now = int(time.time())
    claims = {
        **extra,
        "iss": base,
        "aud": _resource_url(base),
        "sub": sub,
        "email": email,
        "typ": typ,
        "iat": now,
        "exp": now + ttl,
    }
    return jwt.encode(claims, secret_key(), algorithm="HS256")


def create_access_token(sub: str, email: str) -> str:
    return _create_token(sub, email, "access", ACCESS_TOKEN_TTL)


def create_refresh_token(sub: str, email: str, client_id: str, auth_time: int | None = None) -> str:
    """``auth_time`` is when the session's Google sign-in happened; None means now."""
    return _create_token(
        sub,
        email,
        "refresh",
        REFRESH_TOKEN_TTL,
        client_id=client_id,
        auth_time=int(time.time()) if auth_time is None else auth_time,
    )


def _signed_claims(
    token: str, typ: str, issuer: str | None = None, audience: str | None = None
) -> dict[str, Any] | None:
    try:
        claims = jwt.decode(
            token, secret_key(), algorithms=["HS256"], issuer=issuer, audience=audience
        )
    except (jwt.PyJWTError, NotConfiguredError):
        return None
    return claims if claims.get("typ") == typ else None


def _user_claims(token: str, typ: str) -> dict[str, Any] | None:
    base = base_url()
    claims = _signed_claims(token, typ, issuer=base, audience=_resource_url(base))
    if claims is None or not _account_allowed(
        str(claims.get("sub", "")), str(claims.get("email", ""))
    ):
        return None
    if claims.get("iat", 0) < tokens_not_before():
        return None
    return claims


def verify_access_token(token: str) -> dict[str, Any] | None:
    try:
        return _user_claims(token, "access")
    except NotConfiguredError:
        return None


def _token_response(session: Session) -> JSONResponse:
    return JSONResponse(
        {
            "access_token": create_access_token(session.sub, session.email),
            "token_type": "bearer",
            "expires_in": ACCESS_TOKEN_TTL,
            "refresh_token": create_refresh_token(
                session.sub, session.email, session.client_id, session.auth_time
            ),
            "scope": SCOPE,
        },
        headers={"Cache-Control": "no-store"},
    )


def _rejected(rejection: Rejection) -> JSONResponse:
    """RFC 6749 §5.2 error response."""
    return JSONResponse(
        {"error": rejection.error, "error_description": rejection.description}, status_code=400
    )


def _bad_request(description: str) -> JSONResponse:
    return _rejected(Rejection("invalid_request", description))


def _access_denied() -> JSONResponse:
    return JSONResponse(
        {
            "error": "access_denied",
            "error_description": "This Google account is not allowed to use Dibs",
        },
        status_code=403,
    )


def _allowed_redirect_uri(uri: Any) -> bool:
    """Any https:// URI, or plain http:// only to this machine's loopback host."""
    if not isinstance(uri, str):
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")


def _registered_redirect_uris(client_id: str) -> list[str]:
    claims = _signed_claims(client_id, "client")
    return claims.get("redirect_uris", []) if claims else []


def _pending_login(state: str) -> PendingLogin | None:
    claims = _signed_claims(state, "login")
    if claims is None:
        return None
    return PendingLogin(
        client_id=claims["client_id"],
        redirect_uri=claims["redirect_uri"],
        code_challenge=claims["code_challenge"],
        client_state=claims["client_state"],
    )


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
@_unavailable_as_503
async def protected_resource_metadata(_request: Request) -> Response:
    base = base_url()
    return JSONResponse(
        {
            "resource": _resource_url(base),
            "authorization_servers": [base],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
        }
    )


@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
@_unavailable_as_503
async def authorization_server_metadata(_request: Request) -> Response:
    base = base_url()
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [SCOPE],
        }
    )


@mcp.custom_route("/oauth/register", methods=["POST"])
@_unavailable_as_503
async def register(request: Request) -> Response:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or not all(_allowed_redirect_uri(uri) for uri in redirect_uris)
    ):
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    client_id = jwt.encode(
        {"typ": "client", "redirect_uris": redirect_uris, "iat": int(time.time())},
        secret_key(),
        algorithm="HS256",
    )
    # The rest of the requested metadata is replaced (RFC 7591 §3.2.1) by what this server
    # actually supports, rather than echoed back.
    return JSONResponse(
        {
            "client_id": client_id,
            # Issued for compatibility with how Claude.ai registers, but never stored or checked:
            # PKCE, redirect_uri binding and ALLOWED_EMAIL are what protect the flow.
            "client_secret": secrets.token_urlsafe(32),
            "redirect_uris": redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
        },
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@mcp.custom_route("/oauth/authorize", methods=["GET"])
@_unavailable_as_503
async def authorize(request: Request) -> Response:
    secret_key()
    google_client_id = env(GOOGLE_CLIENT_ID)
    base = base_url()

    login = parse_authorization_request(
        request.query_params, _registered_redirect_uris, _resource_url(base)
    )
    if isinstance(login, Rejection):
        return _rejected(login)

    # Signed rather than stored, so a flood of sign-ins has no server-side store to fill.
    login_state = jwt.encode(
        {"typ": "login", **dataclasses.asdict(login), "exp": int(time.time()) + PENDING_TTL},
        secret_key(),
        algorithm="HS256",
    )
    google_params = {
        "client_id": google_client_id,
        "redirect_uri": _callback_url(base),
        "response_type": "code",
        "scope": "openid email",
        "state": login_state,
        "prompt": "select_account",
    }
    return RedirectResponse(f"{GOOGLE_AUTHORIZE_URL}?{urlencode(google_params)}", status_code=302)


@mcp.custom_route("/oauth/callback", methods=["GET"])
@_unavailable_as_503
async def callback(request: Request) -> Response:
    base = base_url()
    params = request.query_params
    if params.get("error"):
        return _bad_request(f"Google sign-in failed: {params['error']}")
    code, state = params.get("code"), params.get("state")
    if not code or not state:
        return _bad_request("code and state are required")
    login = _pending_login(state)
    if login is None:
        return _bad_request("Invalid or expired login")

    try:
        user = await exchange_google_code(code, _callback_url(base))
    except ForeignIdTokenError:
        logger.warning("Google id_token was not issued for this client")
        return _access_denied()
    if not user.email_verified or not _account_allowed(user.sub, user.email):
        logger.warning("Refused sign-in for an account at %s", user.email.rpartition("@")[2])
        return _access_denied()

    auth_code = secrets.token_urlsafe(32)
    auth_codes.put(
        auth_code,
        AuthorizationGrant(
            sub=user.sub,
            email=user.email,
            client_id=login.client_id,
            redirect_uri=login.redirect_uri,
            code_challenge=login.code_challenge,
        ),
    )
    return RedirectResponse(client_redirect_url(login, auth_code), status_code=302)


@mcp.custom_route("/oauth/token", methods=["POST"])
@_unavailable_as_503
async def token(request: Request) -> Response:
    secret_key()
    base = base_url()
    form = await request.form()
    grant_type = str(form.get("grant_type", ""))
    if unknown_resource(form, _resource_url(base)):
        return _rejected(Rejection("invalid_target", "Unknown resource"))

    if grant_type == "refresh_token":
        refresh_claims = _user_claims(str(form.get("refresh_token", "")), "refresh")
        session = renew(refresh_claims, form, time.time())
    elif grant_type == "authorization_code":
        session = redeem(auth_codes.take(str(form.get("code", ""))), form)
    else:
        return _rejected(
            Rejection("unsupported_grant_type", f"Unsupported grant_type: {grant_type}")
        )
    if isinstance(session, Rejection):
        return _rejected(session)
    return _token_response(session)
