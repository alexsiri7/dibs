"""OAuth 2.1 authorization-request and token-grant rules, free of HTTP and of secrets."""

import base64
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

SESSION_MAX_AGE = 60 * 60 * 24 * 90


@dataclass(frozen=True)
class Rejection:
    """An RFC 6749 error, answered with a 400."""

    error: str
    description: str


@dataclass(frozen=True)
class PendingLogin:
    """An accepted authorization request, carried through Google sign-in in the signed state."""

    client_id: str
    redirect_uri: str
    code_challenge: str
    client_state: str | None


@dataclass(frozen=True)
class AuthorizationGrant:
    """What an authorization code redeems for, and what redeeming it must prove."""

    sub: str
    email: str
    client_id: str
    redirect_uri: str
    code_challenge: str


@dataclass(frozen=True)
class Session:
    """Who a token response is for; ``auth_time`` None means they signed in just now."""

    sub: str
    email: str
    client_id: str
    auth_time: int | None = None


def _invalid_request(description: str) -> Rejection:
    return Rejection("invalid_request", description)


def _invalid_grant(description: str) -> Rejection:
    return Rejection("invalid_grant", description)


def unknown_resource(params: Mapping[str, Any], resource_url: str) -> bool:
    """Whether the request names an RFC 8707 ``resource`` other than ``resource_url``."""
    resource = params.get("resource")
    return resource is not None and resource != resource_url


def parse_authorization_request(
    params: Mapping[str, str],
    registered_redirect_uris: Callable[[str], list[str]],
    resource_url: str,
) -> PendingLogin | Rejection:
    client_id = params.get("client_id", "")
    redirect_uri = params.get("redirect_uri", "")
    code_challenge = params.get("code_challenge", "")
    if params.get("response_type", "code") != "code":
        return _invalid_request("Only response_type=code is supported")
    if not code_challenge or params.get("code_challenge_method", "S256") != "S256":
        return _invalid_request("PKCE with code_challenge_method=S256 is required")
    if not redirect_uri or redirect_uri not in registered_redirect_uris(client_id):
        return _invalid_request("Unknown client_id or unregistered redirect_uri")
    if unknown_resource(params, resource_url):
        return Rejection("invalid_target", "Unknown resource")
    return PendingLogin(client_id, redirect_uri, code_challenge, params.get("state"))


def client_redirect_url(login: PendingLogin, code: str) -> str:
    redirect_params = {"code": code}
    if login.client_state is not None:
        redirect_params["state"] = login.client_state
    separator = "&" if "?" in login.redirect_uri else "?"
    return f"{login.redirect_uri}{separator}{urlencode(redirect_params)}"


def pkce_s256(verifier: str) -> str:
    """``BASE64URL(SHA256(verifier))`` with no padding (RFC 7636 §4.6)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def redeem(grant: AuthorizationGrant | None, form: Mapping[str, Any]) -> Session | Rejection:
    """Check an authorization_code request against the grant its code was taken for."""
    if grant is None:
        return _invalid_grant("Invalid or expired authorization code")
    if str(form.get("redirect_uri", "")) != grant.redirect_uri:
        return _invalid_grant("redirect_uri mismatch")
    if str(form.get("client_id", "")) != grant.client_id:
        return _invalid_grant("client_id mismatch")
    verifier = str(form.get("code_verifier", ""))
    if not verifier or pkce_s256(verifier) != grant.code_challenge:
        return _invalid_grant("PKCE verification failed")
    return Session(grant.sub, grant.email, grant.client_id)


def renew(
    refresh_claims: Mapping[str, Any] | None, form: Mapping[str, Any], now: float
) -> Session | Rejection:
    """Check a refresh_token request against its token's verified claims (None if invalid)."""
    if refresh_claims is None:
        return _invalid_grant("Invalid or expired refresh_token")
    if str(form.get("client_id", "")) != refresh_claims.get("client_id"):
        return _invalid_grant("client_id mismatch")
    auth_time = refresh_claims.get("auth_time")
    if not isinstance(auth_time, int) or now - auth_time >= SESSION_MAX_AGE:
        return _invalid_grant("Session expired; sign in again")
    return Session(
        refresh_claims["sub"], refresh_claims["email"], refresh_claims["client_id"], auth_time
    )
