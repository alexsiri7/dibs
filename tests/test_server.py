import pytest
import respx
from conftest import mock_rdap_bootstrap
from mcp.shared.memory import create_connected_server_and_client_session

from dibs import server
from dibs.checks import COMPANIES_HOUSE_API, COMPANIES_HOUSE_API_KEY


def mock_rdap(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)


async def call_check_names(arguments: dict) -> list[dict]:
    async with create_connected_server_and_client_session(server.mcp) as session:
        result = await session.call_tool("check_names", arguments)
    assert not result.isError
    return result.structuredContent["result"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"names": ["N"] * (server.MAX_NAMES + 1)},
        {"names": ["x" * (server.MAX_NAME_LENGTH + 1)]},
        {"names": ["Dibs"], "endings": [".com"] * (server.MAX_ENDINGS + 1)},
        {"names": ["Dibs"], "endings": ["." + "x" * server.MAX_ENDING_LENGTH]},
        {"names": ["Dibs"], "suffixes": ["Labs"] * (server.MAX_SUFFIXES + 1)},
        {"names": ["Dibs"], "suffixes": ["x" * (server.MAX_SUFFIX_LENGTH + 1)]},
    ],
)
async def test_oversized_input_is_refused_before_anything_is_sent(
    arguments: dict, respx_mock: respx.MockRouter
) -> None:
    mock_rdap(respx_mock)

    async with create_connected_server_and_client_session(server.mcp) as session:
        result = await session.call_tool("check_names", arguments)

    assert result.isError
    assert not respx_mock.calls


async def test_largest_batch_is_checked(respx_mock: respx.MockRouter) -> None:
    mock_rdap(respx_mock)
    names = [f"Name {i}" for i in range(server.MAX_NAMES)]

    reports = await call_check_names({"names": names})

    assert [r["name"] for r in reports] == names


async def test_exposes_one_read_only_tool() -> None:
    async with create_connected_server_and_client_session(server.mcp) as session:
        tools = (await session.list_tools()).tools

    assert [t.name for t in tools] == ["check_names"]
    assert tools[0].annotations.readOnlyHint is True


async def test_check_from_claude(respx_mock: respx.MockRouter) -> None:
    mock_rdap(respx_mock)

    reports = await call_check_names({"names": ["Messier", "Onoma"]})

    assert [r["name"] for r in reports] == ["Messier", "Onoma"]
    for report in reports:
        assert report["verdict"] in {"clear", "check manually", "conflict"}
        for check in (report["companies_house"], report["trademark"]):
            assert {"found", "link"} <= check["evidence"].keys()
    assert [d["domain"] for d in reports[0]["domains"]] == [
        "messier.com",
        "messier.co.uk",
        "messier.ai",
        "messier.io",
    ]
    assert len(reports[1]["domains"]) == 4


async def test_custom_endings_from_the_client(respx_mock: respx.MockRouter) -> None:
    mock_rdap(respx_mock)

    [report] = await call_check_names({"names": ["Dibs"], "endings": [".com", ".dev"]})

    assert [d["domain"] for d in report["domains"]] == ["dibs.com", "dibs.dev"]


async def test_empty_endings_means_no_domain_checks(respx_mock: respx.MockRouter) -> None:
    mock_rdap(respx_mock)

    [report] = await call_check_names({"names": ["Dibs"], "endings": []})

    assert report["domains"] == []


def mock_dibs_taken(respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMPANIES_HOUSE_API_KEY, "test-key")
    mock_rdap(respx_mock)
    taken = {"items": [{"title": "DIBS LTD", "company_number": "12345678"}]}
    respx_mock.get(COMPANIES_HOUSE_API + "/search/companies", params={"q": "dibs"}).respond(
        json=taken
    )
    respx_mock.get(COMPANIES_HOUSE_API + "/search/companies").respond(json={"items": []})


async def test_custom_suffixes_from_the_client(
    respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_dibs_taken(respx_mock, monkeypatch)

    [report] = await call_check_names({"names": ["Dibs"], "endings": [], "suffixes": ["Ventures"]})

    assert report["verdict"] == "conflict"
    assert [v["name"] for v in report["variants"]] == ["Dibs Ventures"]
    assert report["variants"][0]["companies_house"]["status"] == "clear"
    assert report["variants"][0]["variants"] == []


async def test_empty_suffixes_means_no_variants(
    respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_dibs_taken(respx_mock, monkeypatch)

    [report] = await call_check_names({"names": ["Dibs"], "endings": [], "suffixes": []})

    assert report["verdict"] == "conflict"
    assert report["variants"] == []
