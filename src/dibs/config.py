"""The HTTP server's OAuth configuration, read from environment variables."""

import functools
import os
from urllib.parse import urlsplit

from dibs.oauth_store import OAuthUnavailableError

SECRET_KEY = "SECRET_KEY"
ALLOWED_EMAIL = "ALLOWED_EMAIL"
ALLOWED_GOOGLE_SUB = "ALLOWED_GOOGLE_SUB"
GOOGLE_CLIENT_ID = "GOOGLE_CLIENT_ID"
GOOGLE_CLIENT_SECRET = "GOOGLE_CLIENT_SECRET"
PUBLIC_BASE_URL = "PUBLIC_BASE_URL"
TOKENS_NOT_BEFORE = "TOKENS_NOT_BEFORE"

# Anyone can mint HS256-signed client IDs at /oauth/register, so a short key can be cracked offline.
SECRET_KEY_MIN_BYTES = 32


class NotConfiguredError(OAuthUnavailableError):
    """A required environment variable is unset or invalid.

    The message names the variable, so it goes to the server log, never to the client.
    """

    description = "The server is not configured"


def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise NotConfiguredError(f"{name} is not set")
    return value


def optional_env(name: str) -> str | None:
    return os.environ.get(name) or None


def secret_key() -> str:
    key = env(SECRET_KEY)
    if len(key.encode()) < SECRET_KEY_MIN_BYTES:
        raise NotConfiguredError(f"{SECRET_KEY} is shorter than {SECRET_KEY_MIN_BYTES} bytes")
    return key


def public_base_url() -> str:
    """PUBLIC_BASE_URL as set, unvalidated; empty when unset."""
    return os.environ.get(PUBLIC_BASE_URL, "").rstrip("/")


def base_url() -> str:
    base = public_base_url()
    if not base:
        raise NotConfiguredError(f"{PUBLIC_BASE_URL} is not set")
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        raise NotConfiguredError(f"{PUBLIC_BASE_URL} is not an https:// URL with a host")
    return base


def tokens_not_before() -> int:
    value = optional_env(TOKENS_NOT_BEFORE)
    if value is None:
        return 0
    try:
        return int(value)
    except ValueError:
        raise NotConfiguredError(f"{TOKENS_NOT_BEFORE} is not a Unix timestamp") from None


def config_problems() -> list[str]:
    """What the HTTP server's configuration is missing, or has wrong."""
    required = [ALLOWED_EMAIL, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET]
    checks = [functools.partial(env, name) for name in required] + [
        secret_key,
        base_url,
        tokens_not_before,
    ]
    problems = []
    for check in checks:
        try:
            check()
        except NotConfiguredError as exc:
            problems.append(str(exc))
    return problems
