from base64 import b64encode

import httpx
import pytest
import respx

from dibs.checks import COMPANIES_HOUSE_API, COMPANIES_HOUSE_API_KEY, companies_house_check
from dibs.models import CheckStatus

SEARCH = COMPANIES_HOUSE_API + "/search/companies"
SITE = "https://find-and-update.company-information.service.gov.uk"


@pytest.fixture
def api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMPANIES_HOUSE_API_KEY, "test-key")


def company(title: str, number: str = "12345678", status: str = "active") -> dict:
    return {"title": title, "company_number": number, "company_status": status}


def mock_search(respx_mock: respx.MockRouter, *companies: dict) -> respx.Route:
    return respx_mock.get(SEARCH).respond(json={"items": list(companies)})


@pytest.mark.usefixtures("api_key")
async def test_web_ending_ignored(respx_mock: respx.MockRouter) -> None:
    mock_search(respx_mock, company("INTERSTELLAR AI LTD"))

    result = await companies_house_check("interstellarai.net")

    assert result.status is CheckStatus.CONFLICT
    assert "INTERSTELLAR AI LTD" in result.evidence.found
    assert "12345678" in result.evidence.found
    assert result.evidence.link == SITE + "/company/12345678"


@pytest.mark.usefixtures("api_key")
async def test_no_results(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(SEARCH).respond(json={"total_results": 0})

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CLEAR


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(401),
        httpx.Response(200, json={"items": [{"title": "BLUE FERN LTD"}]}),
        httpx.Response(200, text="not json"),
        httpx.ConnectTimeout("timed out"),
    ],
)
async def test_search_fails(respx_mock: respx.MockRouter, response) -> None:
    route = respx_mock.get(SEARCH)
    if isinstance(response, Exception):
        route.mock(side_effect=response)
    else:
        route.mock(return_value=response)

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CHECK_MANUALLY
    assert result.evidence.link == SITE + "/search/companies?q=Blue+Fern"


@respx.mock(assert_all_mocked=True)
async def test_without_api_key_means_check_manually() -> None:
    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CHECK_MANUALLY
    assert COMPANIES_HOUSE_API_KEY not in result.evidence.found
    assert not respx.calls


@pytest.mark.usefixtures("api_key")
async def test_nothing_left_after_normalisation(respx_mock: respx.MockRouter) -> None:
    route = mock_search(respx_mock, company("BLUE FERN LTD"))

    result = await companies_house_check("Ltd")

    assert result.status is CheckStatus.CHECK_MANUALLY
    assert not route.calls


@pytest.mark.usefixtures("api_key")
async def test_only_reads_with_key_as_username(respx_mock: respx.MockRouter) -> None:
    route = mock_search(respx_mock)

    await companies_house_check("Blue Fern Ltd")

    [call] = route.calls
    assert call.request.method == "GET"
    assert call.request.url.params["q"] == "blue fern"
    assert call.request.headers["authorization"] == "Basic " + b64encode(b"test-key:").decode()


@pytest.mark.usefixtures("api_key")
async def test_missing_status_is_treated_as_live(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(SEARCH).respond(
        json={"items": [{"title": "BLUE FERN LTD", "company_number": "12345678"}]}
    )

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CONFLICT
    assert "status: unknown" in result.evidence.found


@pytest.mark.usefixtures("api_key")
async def test_special_characters_are_encoded_in_the_manual_check_link(
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.get(SEARCH).respond(503)

    result = await companies_house_check("Fern & Co")

    assert result.status is CheckStatus.CHECK_MANUALLY
    assert result.evidence.link == SITE + "/search/companies?q=Fern+%26+Co"


def page(total: int, *companies: dict) -> dict:
    return {"total_results": total, "items": list(companies)}


def unrelated(count: int, start: int = 0) -> list[dict]:
    return [company(f"OAK {i} LTD", str(i)) for i in range(start, start + count)]


@pytest.mark.usefixtures("api_key")
async def test_reads_every_page(respx_mock: respx.MockRouter) -> None:
    pages = {
        "0": page(250, *unrelated(100)),
        "100": {"items": unrelated(100, 100)},
        "200": {"items": [*unrelated(49, 200), company("BLUE FERN LTD", "22222222")]},
    }
    route = respx_mock.get(SEARCH).mock(
        side_effect=lambda request: httpx.Response(
            200, json=pages[request.url.params["start_index"]]
        )
    )

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CONFLICT
    assert result.evidence.link == SITE + "/company/22222222"
    assert [call.request.url.params["start_index"] for call in route.calls] == ["0", "100", "200"]


@pytest.mark.usefixtures("api_key")
async def test_too_many_matches_to_read_means_check_manually(
    respx_mock: respx.MockRouter,
) -> None:
    route = respx_mock.get(SEARCH).respond(json=page(10000, *unrelated(100)))

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CHECK_MANUALLY
    assert result.evidence.link == SITE + "/search/companies?q=Blue+Fern"
    assert len(route.calls) == 1


@pytest.mark.usefixtures("api_key")
async def test_too_many_matches_still_reports_a_match_it_read(
    respx_mock: respx.MockRouter,
) -> None:
    respx_mock.get(SEARCH).respond(
        json=page(10000, *unrelated(99), company("BLUE FERN STUDIO LTD"))
    )

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.POSSIBLE_CONFLICT


@pytest.mark.usefixtures("api_key")
@pytest.mark.parametrize("second_page", [httpx.Response(503), httpx.Response(200, json=page(150))])
async def test_an_unread_later_page_means_check_manually(
    respx_mock: respx.MockRouter, second_page: httpx.Response
) -> None:
    respx_mock.get(SEARCH, params={"start_index": "0"}).respond(json=page(150, *unrelated(100)))
    respx_mock.get(SEARCH, params={"start_index": "100"}).mock(return_value=second_page)

    result = await companies_house_check("Blue Fern")

    assert result.status is CheckStatus.CHECK_MANUALLY
