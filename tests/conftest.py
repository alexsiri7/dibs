import asyncio
from collections.abc import Iterator

import pytest
import respx

from dibs import checks, oauth_store
from dibs.checks import COMPANIES_HOUSE_API_KEY, IANA_RDAP_BOOTSTRAP

BOOTSTRAP = {
    "services": [
        [["com"], ["https://rdap.verisign.com/com/v1/"]],
        [["uk"], ["https://rdap.nominet.uk/uk/"]],
        [["ai"], ["https://rdap.nic.ai/"]],
        [["io"], ["https://rdap.nic.io/"]],
        [["dev"], ["https://pubapi.registry.google/rdap/"]],
    ]
}


@pytest.fixture(autouse=True)
def no_companies_house_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key in the developer's environment must not send tests to the live register."""
    monkeypatch.delenv(COMPANIES_HOUSE_API_KEY, raising=False)


@pytest.fixture(autouse=True)
def empty_oauth_stores() -> Iterator[None]:
    """Authorization codes live in a module global; no test inherits another's."""
    oauth_store._auth_codes.clear()
    yield
    oauth_store._auth_codes.clear()


@pytest.fixture(autouse=True)
def fresh_rdap_bootstrap_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """The RDAP bootstrap is cached in a module global, and its lock binds to one event loop."""
    monkeypatch.setattr(checks, "_rdap_services_cache", None)
    monkeypatch.setattr(checks, "_rdap_services_lock", asyncio.Lock())


def mock_rdap_bootstrap(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(json=BOOTSTRAP)
