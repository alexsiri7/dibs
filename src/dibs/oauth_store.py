"""In-memory store for authorization codes, with TTL eviction."""

import time

from dibs.oauth_rules import AuthorizationGrant

PENDING_TTL = 60 * 10
MAX_PENDING = 1000


class OAuthUnavailableError(Exception):
    """Base for conditions that make an OAuth endpoint temporarily unavailable."""

    description: str


class StoreFullError(OAuthUnavailableError):
    """Too many authorization codes are outstanding."""

    description = "Too many sign-ins in progress; try again shortly"


class ExpiringStore[T]:
    """Values each taken at most once, within ``ttl`` seconds, with at most ``capacity`` held."""

    def __init__(self, ttl: float, capacity: int) -> None:
        self.ttl = ttl
        self.capacity = capacity
        self._entries: dict[str, tuple[float, T]] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def _purge_expired(self) -> None:
        now = time.time()
        for key in [k for k, (expires_at, _) in self._entries.items() if expires_at <= now]:
            del self._entries[key]

    def put(self, key: str, value: T) -> None:
        self._purge_expired()
        if len(self._entries) >= self.capacity:
            raise StoreFullError
        self._entries[key] = (time.time() + self.ttl, value)

    def take(self, key: str) -> T | None:
        self._purge_expired()
        entry = self._entries.pop(key, None)
        return None if entry is None else entry[1]

    def clear(self) -> None:
        self._entries.clear()


auth_codes: ExpiringStore[AuthorizationGrant] = ExpiringStore(PENDING_TTL, MAX_PENDING)
