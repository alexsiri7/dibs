from collections.abc import Iterator

import pytest
import respx

from dibs import oauth_store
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
    """Pending logins and authorization codes live in module globals; no test inherits another's."""
    oauth_store._pending_logins.clear()
    oauth_store._auth_codes.clear()
    yield
    oauth_store._pending_logins.clear()
    oauth_store._auth_codes.clear()


def mock_rdap_bootstrap(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(json=BOOTSTRAP)
