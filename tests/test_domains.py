import asyncio

import httpx
import respx
from conftest import BOOTSTRAP, mock_rdap_bootstrap

from dibs import checks
from dibs.checks import IANA_RDAP_BOOTSTRAP, check_names, rdap_domain_check
from dibs.models import CheckResult, CheckStatus, DomainStatus, Verdict

CLEAR = CheckResult(status=CheckStatus.CLEAR)


def fixed(result):
    async def check(name: str):
        return result

    return check


def domain_requests(respx_mock: respx.MockRouter) -> list[str]:
    return [str(c.request.url) for c in respx_mock.calls if "/domain/" in c.request.url.path]


async def test_default_endings(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    results = await rdap_domain_check("Dibs")

    assert [d.domain for d in results] == ["dibs.com", "dibs.co.uk", "dibs.ai", "dibs.io"]
    assert all(d.status is DomainStatus.AVAILABLE for d in results)
    assert set(domain_requests(respx_mock)) == {
        "https://rdap.verisign.com/com/v1/domain/dibs.com",
        "https://rdap.nominet.uk/uk/domain/dibs.co.uk",
        "https://rdap.nic.ai/domain/dibs.ai",
        "https://rdap.nic.io/domain/dibs.io",
    }


async def test_custom_endings(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    results = await rdap_domain_check("Dibs", endings=(".com", ".dev"))

    assert [d.domain for d in results] == ["dibs.com", "dibs.dev"]


async def test_label_drops_spaces_and_punctuation(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    results = await rdap_domain_check("Blue Fern & Co.", endings=(".com",))

    assert [d.domain for d in results] == ["bluefernco.com"]


async def test_registered_domain_is_taken_but_not_a_conflict(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get("https://rdap.verisign.com/com/v1/domain/dibs.com").respond(
        json={"objectClassName": "domain", "ldhName": "DIBS.COM"}
    )
    respx_mock.get(url__regex=r"/domain/").respond(404)

    [r] = await check_names(["Dibs"], company_check=fixed(CLEAR), trademark_check=fixed(CLEAR))

    com = r.domains[0]
    assert com.domain == "dibs.com"
    assert com.status is DomainStatus.TAKEN
    assert com.evidence.link == "https://rdap.verisign.com/com/v1/domain/dibs.com"
    assert r.verdict is Verdict.CLEAR


async def test_lookup_fails(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get("https://rdap.nic.ai/domain/dibs.ai").mock(side_effect=httpx.ConnectTimeout)
    respx_mock.get("https://rdap.nic.io/domain/dibs.io").respond(503)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    results = {d.domain: d for d in await rdap_domain_check("Dibs")}

    for domain in ("dibs.ai", "dibs.io"):
        assert results[domain].status is DomainStatus.CHECK_MANUALLY
        assert results[domain].evidence.link.endswith("lookup?name=" + domain)
    assert results["dibs.com"].status is DomainStatus.AVAILABLE


async def test_ending_without_rdap_service_needs_manual_check(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    [result] = await rdap_domain_check("Dibs", endings=(".xyz",))

    assert result.status is DomainStatus.CHECK_MANUALLY
    assert "no RDAP service" in result.evidence.found


async def test_bootstrap_unavailable_means_check_manually(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(500)

    results = await rdap_domain_check("Dibs")

    assert len(results) == 4
    assert all(d.status is DomainStatus.CHECK_MANUALLY for d in results)


async def test_bootstrap_malformed_means_check_manually(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(200, json={"unexpected": "shape"})

    results = await rdap_domain_check("Dibs")

    assert len(results) == 4
    assert all(d.status is DomainStatus.CHECK_MANUALLY for d in results)


async def test_batch_fetches_the_bootstrap_once(respx_mock: respx.MockRouter) -> None:
    async def slow_bootstrap(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        return httpx.Response(200, json=BOOTSTRAP)

    bootstrap = respx_mock.get(IANA_RDAP_BOOTSTRAP).mock(side_effect=slow_bootstrap)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    reports = await check_names(
        ["Messier", "Onoma", "Dibs"], company_check=fixed(CLEAR), trademark_check=fixed(CLEAR)
    )

    assert bootstrap.call_count == 1
    assert all(d.status is DomainStatus.AVAILABLE for r in reports for d in r.domains)


async def test_failed_bootstrap_fetch_is_retried(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).mock(
        side_effect=[httpx.Response(500), httpx.Response(200, json=BOOTSTRAP)]
    )
    respx_mock.get(url__regex=r"/domain/").respond(404)

    first = await rdap_domain_check("Dibs")
    second = await rdap_domain_check("Dibs")

    assert all(d.status is DomainStatus.CHECK_MANUALLY for d in first)
    assert all(d.status is DomainStatus.AVAILABLE for d in second)


async def test_bootstrap_is_fetched_again_once_stale(respx_mock: respx.MockRouter) -> None:
    bootstrap = respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(json=BOOTSTRAP)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    await rdap_domain_check("Dibs")
    fetched_at, services = checks._rdap_services_cache
    checks._rdap_services_cache = (fetched_at - checks._RDAP_BOOTSTRAP_TTL - 1, services)
    await rdap_domain_check("Dibs")

    assert bootstrap.call_count == 2


async def test_only_reads(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    await rdap_domain_check("Dibs")

    assert respx_mock.calls
    assert {c.request.method for c in respx_mock.calls} == {"GET"}


async def test_non_ascii_name_is_queried_as_punycode(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    [result] = await rdap_domain_check("Café", endings=(".com",))

    assert result.domain == "café.com"
    assert result.status is DomainStatus.AVAILABLE
    assert domain_requests(respx_mock) == [
        "https://rdap.verisign.com/com/v1/domain/xn--caf-dma.com"
    ]


async def test_non_ascii_taken_domain_is_shown_as_typed(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(200, json={})

    [result] = await rdap_domain_check("Café", endings=(".com",))

    assert result.domain == "café.com"
    assert result.status is DomainStatus.TAKEN
    assert "café.com" in result.evidence.found
    assert result.evidence.link == "https://rdap.verisign.com/com/v1/domain/xn--caf-dma.com"


async def test_punctuation_only_name_needs_manual_check(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    results = await rdap_domain_check("&!")

    assert len(results) == 4
    assert all(d.status is DomainStatus.CHECK_MANUALLY for d in results)
    assert domain_requests(respx_mock) == []


async def test_malformed_ending_is_not_looked_up(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get(url__regex=r"/domain/").respond(404)

    [result] = await rdap_domain_check("Dibs", endings=("x/../../help?.com",))

    assert result.status is DomainStatus.CHECK_MANUALLY
    assert domain_requests(respx_mock) == []


async def test_redirects_are_not_followed(respx_mock: respx.MockRouter) -> None:
    mock_rdap_bootstrap(respx_mock)
    respx_mock.get("https://rdap.verisign.com/com/v1/domain/dibs.com").respond(
        302, headers={"Location": "http://evil.example/domain/dibs.com"}
    )
    evil = respx_mock.get("http://evil.example/domain/dibs.com").respond(404)

    [result] = await rdap_domain_check("Dibs", endings=(".com",))

    assert result.status is DomainStatus.CHECK_MANUALLY
    assert not evil.called


async def test_only_https_rdap_servers_are_used(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(IANA_RDAP_BOOTSTRAP).respond(
        json={
            "services": [
                [["com"], ["http://plain.example/", "https://rdap.verisign.com/com/v1/"]],
                [["kg"], ["http://rdap.cctld.kg/"]],
            ]
        }
    )
    respx_mock.get(url__regex=r"/domain/").respond(404)

    com, kg = await rdap_domain_check("Dibs", endings=(".com", ".kg"))

    assert com.status is DomainStatus.AVAILABLE
    assert kg.status is DomainStatus.CHECK_MANUALLY
    assert "no RDAP service" in kg.evidence.found
    assert domain_requests(respx_mock) == ["https://rdap.verisign.com/com/v1/domain/dibs.com"]
