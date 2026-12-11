"""Exchanging a Google OIDC authorization code for the signed-in account."""

from dataclasses import dataclass

import httpx
import jwt

from dibs.config import GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, env
from dibs.oauth_store import OAuthUnavailableError

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")


class GoogleSignInError(OAuthUnavailableError):
    """Google's token endpoint failed or answered with something unusable.

    The message says what went wrong, so it goes to the server log, never to the client.
    """

    description = "Google sign-in could not be completed; try again shortly"


class ForeignIdTokenError(Exception):
    """Google's id_token was issued to another client or by another issuer."""


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str
    email_verified: bool


async def exchange_google_code(code: str, redirect_uri: str) -> GoogleIdentity:
    """Exchange a Google auth code for the account that signed in.

    Raises GoogleSignInError when Google can't be reached or answers unusably, and
    ForeignIdTokenError when the id_token isn't meant for this client.
    """
    data = {
        "code": code,
        "client_id": env(GOOGLE_CLIENT_ID),
        "client_secret": env(GOOGLE_CLIENT_SECRET),
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(GOOGLE_TOKEN_URL, data=data)
        if response.status_code != 200:
            raise GoogleSignInError(f"Google token exchange returned {response.status_code}")
        id_token = response.json().get("id_token")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise GoogleSignInError(f"Google token exchange failed: {type(exc).__name__}") from None
    if not id_token:
        raise GoogleSignInError("Google token response has no id_token")
    try:
        # Unverified is safe only because this came straight from Google's token endpoint over
        # TLS (OIDC Core §3.1.3.7). Never accept an id_token from the client.
        claims = jwt.decode(
            id_token,
            options={"verify_signature": False, "verify_aud": True, "verify_iss": True},
            audience=data["client_id"],
            issuer=GOOGLE_ISSUERS,
        )
    except (jwt.InvalidAudienceError, jwt.InvalidIssuerError):
        raise ForeignIdTokenError from None
    except jwt.PyJWTError:
        raise GoogleSignInError("Google id_token could not be decoded") from None
    sub, email = claims.get("sub"), claims.get("email")
    if not sub or not email:
        raise GoogleSignInError("Google id_token lacks sub or email")
    return GoogleIdentity(str(sub), str(email), claims.get("email_verified") is True)
