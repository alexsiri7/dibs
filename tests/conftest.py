import pytest
import respx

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


def mock_rdap_bootstrap(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(json=BOOTSTRAP)
