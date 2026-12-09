"""In-memory stores for pending logins and authorization codes, with TTL eviction."""

import time
from typing import Any

PENDING_TTL = 60 * 10
MAX_PENDING = 1000


class OAuthUnavailableError(Exception):
    """Base for conditions that make an OAuth endpoint temporarily unavailable."""

    description: str


class StoreFullError(OAuthUnavailableError):
    """Too many logins are in progress."""

    description = "Too many sign-ins in progress; try again shortly"


_pending_logins: dict[str, dict[str, Any]] = {}
_auth_codes: dict[str, dict[str, Any]] = {}


def _purge_expired(store: dict[str, dict[str, Any]]) -> None:
    now = time.time()
    for key in [k for k, v in store.items() if v["expires_at"] <= now]:
        del store[key]


def _store(store: dict[str, dict[str, Any]], key: str, value: dict[str, Any]) -> None:
    _purge_expired(store)
    if len(store) >= MAX_PENDING:
        raise StoreFullError
    store[key] = {**value, "expires_at": time.time() + PENDING_TTL}


def _take(store: dict[str, dict[str, Any]], key: str) -> dict[str, Any] | None:
    _purge_expired(store)
    return store.pop(key, None)
