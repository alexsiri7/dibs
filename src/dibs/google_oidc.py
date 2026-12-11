"""Exchanging a Google OIDC authorization code for the signed-in account."""

import logging

import httpx
import jwt

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_CLIENT_ID = "GOOGLE_CLIENT_ID"
GOOGLE_CLIENT_SECRET = "GOOGLE_CLIENT_SECRET"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")

logger = logging.getLogger(__name__)


async def exchange_google_code(code: str, redirect_uri: str) -> dict[str, str] | None:
    """Exchange a Google auth code; return ``{"sub", "email"}`` only for the allowed account."""
    # Imported here, not at module level, to avoid a circular import with dibs.oauth.
    from dibs.oauth import _account_allowed, _env

    data = {
        "code": code,
        "client_id": _env(GOOGLE_CLIENT_ID),
        "client_secret": _env(GOOGLE_CLIENT_SECRET),
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(GOOGLE_TOKEN_URL, data=data)
        if response.status_code != 200:
            logger.warning("Google token exchange returned %s", response.status_code)
            return None
        id_token = response.json().get("id_token")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("Google token exchange failed: %s", type(exc).__name__)
        return None
    if not id_token:
        logger.warning("Google token response has no id_token")
        return None
    try:
        # Unverified is safe only because this came straight from Google's token endpoint over
        # TLS (OIDC Core §3.1.3.7). Never accept an id_token from the client.
        claims = jwt.decode(
            id_token,
            options={"verify_signature": False, "verify_aud": True, "verify_iss": True},
            audience=data["client_id"],
            issuer=GOOGLE_ISSUERS,
        )
    except jwt.PyJWTError:
        logger.warning("Google id_token could not be decoded or was not issued for this client")
        return None
    sub, email = claims.get("sub"), claims.get("email")
    if not sub or not email:
        logger.warning("Google id_token lacks sub or email")
        return None
    if claims.get("email_verified") is not True or not _account_allowed(str(sub), str(email)):
        logger.warning("Refused sign-in for an account at %s", str(email).rpartition("@")[2])
        return None
    return {"sub": str(sub), "email": str(email)}
