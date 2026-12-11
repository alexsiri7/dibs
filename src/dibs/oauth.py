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

import base64
import functools
import hashlib
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from dibs.google_oidc import (
    GOOGLE_AUTHORIZE_URL,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_TOKEN_URL,  # noqa: F401 (re-exported as oauth.GOOGLE_TOKEN_URL)
    exchange_google_code,
)
from dibs.oauth_store import (
    MAX_PENDING,  # noqa: F401 (re-exported as oauth.MAX_PENDING)
    PENDING_TTL,
    OAuthUnavailableError,
    StoreFullError,  # noqa: F401 (re-exported as oauth.StoreFullError)
    _auth_codes,
    _purge_expired,  # noqa: F401 (re-exported as oauth._purge_expired)
    _store,
    _take,
)
from dibs.server import mcp

logger = logging.getLogger(__name__)

SECRET_KEY = "SECRET_KEY"
ALLOWED_EMAIL = "ALLOWED_EMAIL"
ALLOWED_GOOGLE_SUB = "ALLOWED_GOOGLE_SUB"
PUBLIC_BASE_URL = "PUBLIC_BASE_URL"
TOKENS_NOT_BEFORE = "TOKENS_NOT_BEFORE"

ACCESS_TOKEN_TTL = 60 * 60
REFRESH_TOKEN_TTL = 60 * 60 * 24 * 30
SESSION_MAX_AGE = 60 * 60 * 24 * 90
# Anyone can mint HS256-signed client IDs at /oauth/register, so a short key can be cracked offline.
SECRET_KEY_MIN_BYTES = 32

SCOPE = "mcp"


class NotConfiguredError(OAuthUnavailableError):
    """A required environment variable is unset or invalid.

    The message names the variable, so it goes to the server log, never to the client.
    """

    description = "The server is not configured"


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise NotConfiguredError(f"{name} is not set")
    return value


def _secret_key() -> str:
    key = _env(SECRET_KEY)
    if len(key.encode()) < SECRET_KEY_MIN_BYTES:
        raise NotConfiguredError(f"{SECRET_KEY} is shorter than {SECRET_KEY_MIN_BYTES} bytes")
    return key


def _base_url() -> str:
    base = _env(PUBLIC_BASE_URL)
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        raise NotConfiguredError(f"{PUBLIC_BASE_URL} is not an https:// URL with a host")
    return base.rstrip("/")


def _tokens_not_before() -> int:
    value = os.environ.get(TOKENS_NOT_BEFORE)
    if not value:
        return 0
    try:
        return int(value)
    except ValueError:
        raise NotConfiguredError(f"{TOKENS_NOT_BEFORE} is not a Unix timestamp") from None


def config_problems() -> list[str]:
    """What the HTTP server's configuration is missing, or has wrong."""
    required = [ALLOWED_EMAIL, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET]
    checks = [functools.partial(_env, name) for name in required] + [
        _secret_key,
        _base_url,
        _tokens_not_before,
    ]
    problems = []
    for check in checks:
        try:
            check()
        except NotConfiguredError as exc:
            problems.append(str(exc))
    return problems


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
            if isinstance(exc, NotConfiguredError):
                logger.error("%s unavailable: %s", request.url.path, exc)
            description = exc.description
        return JSONResponse(
            {"error": "server_error", "error_description": description}, status_code=503
        )

    return wrapper


def _account_allowed(sub: str, email: str) -> bool:
    if email.casefold() != _env(ALLOWED_EMAIL).casefold():
        return False
    allowed_sub = os.environ.get(ALLOWED_GOOGLE_SUB)
    return not allowed_sub or sub == allowed_sub


def _create_token(sub: str, email: str, typ: str, ttl: int, **extra: Any) -> str:
    base = _base_url()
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
    return jwt.encode(claims, _secret_key(), algorithm="HS256")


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
            token, _secret_key(), algorithms=["HS256"], issuer=issuer, audience=audience
        )
    except (jwt.PyJWTError, NotConfiguredError):
        return None
    return claims if claims.get("typ") == typ else None


def _user_claims(token: str, typ: str) -> dict[str, Any] | None:
    base = _base_url()
    claims = _signed_claims(token, typ, issuer=base, audience=_resource_url(base))
    if claims is None or not _account_allowed(
        str(claims.get("sub", "")), str(claims.get("email", ""))
    ):
        return None
    if claims.get("iat", 0) < _tokens_not_before():
        return None
    return claims


def verify_access_token(token: str) -> dict[str, Any] | None:
    try:
        return _user_claims(token, "access")
    except NotConfiguredError:
        return None


def _pkce_s256(verifier: str) -> str:
    """``BASE64URL(SHA256(verifier))`` with no padding (RFC 7636 §4.6)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _token_response(
    sub: str, email: str, client_id: str, auth_time: int | None = None
) -> JSONResponse:
    return JSONResponse(
        {
            "access_token": create_access_token(sub, email),
            "token_type": "bearer",
            "expires_in": ACCESS_TOKEN_TTL,
            "refresh_token": create_refresh_token(sub, email, client_id, auth_time),
            "scope": SCOPE,
        },
        headers={"Cache-Control": "no-store"},
    )


def _token_error(error: str, description: str) -> JSONResponse:
    """RFC 6749 §5.2 error response."""
    return JSONResponse({"error": error, "error_description": description}, status_code=400)


def _bad_request(description: str) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_request", "error_description": description}, status_code=400
    )


def _unknown_resource(params: Mapping[str, Any], base: str) -> bool:
    """Whether the request names an RFC 8707 ``resource`` other than this server's /mcp."""
    resource = params.get("resource")
    return resource is not None and resource != _resource_url(base)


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


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
@_unavailable_as_503
async def protected_resource_metadata(_request: Request) -> Response:
    base = _base_url()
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
    base = _base_url()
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
        _secret_key(),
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
    _secret_key()
    google_client_id = _env(GOOGLE_CLIENT_ID)
    base = _base_url()

    params = request.query_params
    client_id = params.get("client_id", "")
    redirect_uri = params.get("redirect_uri", "")
    code_challenge = params.get("code_challenge", "")
    if params.get("response_type", "code") != "code":
        return _bad_request("Only response_type=code is supported")
    if not code_challenge or params.get("code_challenge_method", "S256") != "S256":
        return _bad_request("PKCE with code_challenge_method=S256 is required")
    if not redirect_uri or redirect_uri not in _registered_redirect_uris(client_id):
        return _bad_request("Unknown client_id or unregistered redirect_uri")
    if _unknown_resource(params, base):
        return _token_error("invalid_target", "Unknown resource")

    # Signed rather than stored, so a flood of sign-ins has no server-side store to fill.
    login_state = jwt.encode(
        {
            "typ": "login",
            "client_state": params.get("state"),
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "client_id": client_id,
            "exp": int(time.time()) + PENDING_TTL,
        },
        _secret_key(),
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
    base = _base_url()
    params = request.query_params
    if params.get("error"):
        return _bad_request(f"Google sign-in failed: {params['error']}")
    code, state = params.get("code"), params.get("state")
    if not code or not state:
        return _bad_request("code and state are required")
    login = _signed_claims(state, "login")
    if login is None:
        return _bad_request("Invalid or expired login")

    user = await exchange_google_code(code, _callback_url(base))
    if user is None:
        return JSONResponse(
            {
                "error": "access_denied",
                "error_description": "This Google account is not allowed to use Dibs",
            },
            status_code=403,
        )

    auth_code = secrets.token_urlsafe(32)
    _store(
        _auth_codes,
        auth_code,
        {
            **user,
            "code_challenge": login["code_challenge"],
            "redirect_uri": login["redirect_uri"],
            "client_id": login["client_id"],
        },
    )
    redirect_params = {"code": auth_code}
    if login["client_state"] is not None:
        redirect_params["state"] = login["client_state"]
    separator = "&" if "?" in login["redirect_uri"] else "?"
    return RedirectResponse(
        f"{login['redirect_uri']}{separator}{urlencode(redirect_params)}", status_code=302
    )


@mcp.custom_route("/oauth/token", methods=["POST"])
@_unavailable_as_503
async def token(request: Request) -> Response:
    _secret_key()
    base = _base_url()
    form = await request.form()
    grant_type = str(form.get("grant_type", ""))
    if _unknown_resource(form, base):
        return _token_error("invalid_target", "Unknown resource")

    if grant_type == "refresh_token":
        claims = _user_claims(str(form.get("refresh_token", "")), "refresh")
        if claims is None:
            return _token_error("invalid_grant", "Invalid or expired refresh_token")
        if str(form.get("client_id", "")) != claims.get("client_id"):
            return _token_error("invalid_grant", "client_id mismatch")
        auth_time = claims.get("auth_time")
        if not isinstance(auth_time, int) or time.time() - auth_time >= SESSION_MAX_AGE:
            return _token_error("invalid_grant", "Session expired; sign in again")
        return _token_response(claims["sub"], claims["email"], claims["client_id"], auth_time)

    if grant_type != "authorization_code":
        return _token_error("unsupported_grant_type", f"Unsupported grant_type: {grant_type}")

    grant = _take(_auth_codes, str(form.get("code", "")))
    if grant is None:
        return _token_error("invalid_grant", "Invalid or expired authorization code")
    if str(form.get("redirect_uri", "")) != grant["redirect_uri"]:
        return _token_error("invalid_grant", "redirect_uri mismatch")
    if str(form.get("client_id", "")) != grant["client_id"]:
        return _token_error("invalid_grant", "client_id mismatch")
    verifier = str(form.get("code_verifier", ""))
    if not verifier or _pkce_s256(verifier) != grant["code_challenge"]:
        return _token_error("invalid_grant", "PKCE verification failed")
    return _token_response(grant["sub"], grant["email"], grant["client_id"])
