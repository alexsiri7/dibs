"""Runs the Companies House, domain and trademark checks for a batch of candidate names.

Each check is pluggable. Companies House is searched through its public data API, with the
API key taken from the COMPANIES_HOUSE_API_KEY environment variable. Domains are looked up over
RDAP. The trademark default is manual for good: the UK IPO register has no public API and its
search blocks automated clients.
"""

import asyncio
import logging
import os
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from urllib.parse import quote, quote_plus

import httpx
import idna
from pydantic import BaseModel, ValidationError

from dibs.models import CheckResult, CheckStatus, DomainResult, DomainStatus, Evidence, NameReport

CompanyCheck = Callable[[str], Awaitable[CheckResult]]
DomainCheck = Callable[[str], Awaitable[list[DomainResult]]]
TrademarkCheck = Callable[[str], Awaitable[CheckResult]]

DEFAULT_DOMAIN_ENDINGS = (".com", ".co.uk", ".ai", ".io")
DEFAULT_SUFFIXES = ("Labs", "Studio")
IANA_RDAP_BOOTSTRAP = "https://data.iana.org/rdap/dns.json"
IPO_TRADEMARK_SEARCH = "https://trademarks.ipo.gov.uk/ipo-tmtext"
COMPANIES_HOUSE_API = "https://api.company-information.service.gov.uk"
COMPANIES_HOUSE_SITE = "https://find-and-update.company-information.service.gov.uk"
COMPANIES_HOUSE_API_KEY = "COMPANIES_HOUSE_API_KEY"
# Paces outbound requests so one batch can't burn the Companies House quota or trip RDAP rate
# limits.
_MAX_CONCURRENT_CHECKS = 4

logger = logging.getLogger(__name__)


class _Company(BaseModel):
    title: str
    company_number: str
    company_status: str = "unknown"


class _CompanySearch(BaseModel):
    items: list[_Company] = []
    total_results: int | None = None


# Schedule 3 para 4 to SI 2015/17: symbols that count as the same as these words.
_SYMBOL_WORDS = {
    "&": "and",
    "+": "plus",
    "@": "at",
    "£": "pound",
    "€": "euro",
    "$": "dollar",
    "¥": "yen",
    "%": "percent",
}
# Schedule 2 to SI 2015/17: company-type endings, disregarded at the end (Schedule 3 para 3).
_COMPANY_TYPES = tuple(
    tuple(ending.split())
    for ending in (
        "limited", "ltd", "cyfyngedig", "cyf", "unlimited", "anghyfyngedig",
        "public limited company", "plc", "cwmni cyfyngedig cyhoeddus", "ccc",
        "community interest company", "cic", "cwmni buddiant cymunedol", "cbc",
        "community interest public limited company", "community interest plc",
        "cwmni buddiant cymunedol cyhoeddus cyfyngedig", "cwmni buddiant cymunedol ccc",
        "right to enfranchisement", "rte", "hawl i ryddfreiniad", "right to manage", "rtm",
        "cwmni rtm cyfyngedig", "uk economic interest grouping", "ukeig",
        "investment company with variable capital", "cwmni buddsoddi a chyfalaf newidiol",
        "limited partnership", "partneriaeth cyfyngedig", "limited liability partnership",
        "partneriaeth atebolrwydd cyfyngedig", "open ended investment company",
        "cwmni buddsoddiad penagored", "charitable incorporated organisation",
        "sefydliad elusennol corfforedig", "industrial and provident society",
        "co operative society", "protected cell company", "pcc limited", "pcc ltd",
        "cwmni unedau gwarchodedig", "cug cyfyngedig", "cug cyf", "community benefit society",
        "lp", "pc", "llp", "pac", "cio", "sec",
    )
)  # fmt: skip
# Schedule 3 para 5 to SI 2015/17: disregarded at the end, alone or in any combination.
_ENDINGS = tuple(
    tuple(ending.split())
    for ending in (
        "and co", "and company", "biz", "co", "co uk", "com", "company", "eu", "gb",
        "great britain", "net", "ni", "northern ireland", "org", "org uk", "uk",
        "united kingdom", "wales", "and cwmni", "ar cwmni", "cwmni", "cym", "cymru", "du", "pf",
        "prydain fawr", "y deyrnas unedig",
    )
)  # fmt: skip
# Schedule 3 para 4 to SI 2015/17: words that count as the same as these digits.
_SAME_WORDS = {
    "zero": "0", "o": "0", "one": "1", "two": "2", "to": "2", "too": "2", "three": "3",
    "four": "4", "for": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}  # fmt: skip


def _strip_ending(
    words: tuple[str, ...], endings: tuple[tuple[str, ...], ...]
) -> tuple[tuple[str, ...], bool]:
    """The words without the longest of the endings they end with, and whether one was."""
    for ending in sorted(endings, key=len, reverse=True):
        if words[len(words) - len(ending) :] == ending:
            return words[: len(words) - len(ending)], True
    return words, False


def _name_words(name: str) -> tuple[str, ...]:
    """The words Companies House compares, following its "same as" rules (Schedule 3 to
    SI 2015/17): case, accents, punctuation, a company-type ending, endings such as "& Co", "UK"
    and ".com", and a leading "The" or "www" are ignored, and "&" reads as "and".

    Approximations: accent folding stands in for the paragraph 2 character table, symbols are
    read as words even when not separated by spaces, and a leading "@" is not dropped.
    """
    text = unicodedata.normalize("NFD", name).casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    for symbol, word in _SYMBOL_WORDS.items():
        text = text.replace(symbol, f" {word} ")
    text = re.sub(r"['’]", "", text)
    text = re.sub(r"\bper\s+cent(?:um)?\b|\bpercentum\b", "percent", text)
    words, _ = _strip_ending(tuple(re.findall(r"[^\W_]+", text)), _COMPANY_TYPES)
    stripped = True
    while stripped and words:
        words, stripped = _strip_ending(words, _ENDINGS)
    while words[:1] in (("the",), ("www",)):
        words = words[1:]
    return words


def _comparable(words: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(_SAME_WORDS.get(word, word) for word in words)


def _same_as_key(words: tuple[str, ...]) -> str:
    """Schedule 3 paras 7, 8 and 10: a trailing "s", anything past 60 characters and spaces
    are ignored. Applied to the whole name, so a plural mid-name still counts for near matches."""
    return " ".join(_comparable(words)).removesuffix("s")[:60].replace(" ", "")


def _contains_words(longer: tuple[str, ...], shorter: tuple[str, ...]) -> bool:
    n = len(shorter)
    return any(longer[i : i + n] == shorter for i in range(len(longer) - n + 1))


def _manual_company_check(name: str, why: str) -> CheckResult:
    return CheckResult(
        status=CheckStatus.CHECK_MANUALLY,
        evidence=Evidence(
            found=why, link=COMPANIES_HOUSE_SITE + "/search/companies?q=" + quote_plus(name)
        ),
    )


def _company_finding(status: CheckStatus, company: _Company) -> CheckResult:
    return CheckResult(
        status=status,
        evidence=Evidence(
            found=f"{company.title} ({company.company_number}), status: {company.company_status}",
            link=COMPANIES_HOUSE_SITE + "/company/" + quote(company.company_number),
        ),
    )


_SEARCH_PAGE_SIZE = 100
# Companies House refuses pages past a few hundred results, so larger searches can't be read whole.
_MAX_SEARCH_RESULTS = 400


async def _search_companies(client: httpx.AsyncClient, query: str) -> tuple[list[_Company], int]:
    """Pages through the search; returns the companies read and how many the search found."""
    companies: list[_Company] = []
    total: int | None = None
    while True:
        response = await client.get(
            COMPANIES_HOUSE_API + "/search/companies",
            params={"q": query, "items_per_page": _SEARCH_PAGE_SIZE, "start_index": len(companies)},
        )
        response.raise_for_status()
        page = _CompanySearch.model_validate_json(response.content)
        companies += page.items
        if page.total_results is not None:
            total = page.total_results
        if total is None:
            if len(page.items) < _SEARCH_PAGE_SIZE:
                return companies, len(companies)
        elif len(companies) >= total or not page.items or total > _MAX_SEARCH_RESULTS:
            return companies, total


async def companies_house_check(name: str) -> CheckResult:
    api_key = os.environ.get(COMPANIES_HOUSE_API_KEY)
    if not api_key:
        logger.warning("Companies House not searched: %s is not set", COMPANIES_HOUSE_API_KEY)
        return _manual_company_check(
            name, "Companies House not searched: the server has no API key for it"
        )
    candidate = _name_words(name)
    if not candidate:
        return _manual_company_check(name, "Nothing left to compare once endings are ignored")
    async with httpx.AsyncClient(auth=httpx.BasicAuth(api_key, "")) as client:
        try:
            companies, total = await _search_companies(client, " ".join(candidate))
        except httpx.HTTPStatusError as e:
            why = f"Companies House search failed (HTTP {e.response.status_code})"
            return _manual_company_check(name, why)
        except (httpx.HTTPError, ValidationError) as e:
            return _manual_company_check(
                name, f"Companies House search failed ({type(e).__name__})"
            )

    live = [
        (company, words)
        for company in companies
        if company.company_status != "dissolved" and (words := _name_words(company.title))
    ]
    key = _same_as_key(candidate)
    for company, words in live:
        if _same_as_key(words) == key:
            return _company_finding(CheckStatus.CONFLICT, company)
    near = _comparable(candidate)
    for company, words in live:
        words = _comparable(words)
        if _contains_words(words, near) or _contains_words(near, words):
            return _company_finding(CheckStatus.POSSIBLE_CONFLICT, company)
    if len(companies) < total:
        return _manual_company_check(
            name,
            f"Companies House found {total:,} possible matches and only {len(companies)} could "
            "be read; none of those is the same name or a near match",
        )
    return CheckResult(status=CheckStatus.CLEAR)


def _manual_domain_lookup(domain: str, why: str) -> DomainResult:
    return DomainResult(
        domain=domain,
        status=DomainStatus.CHECK_MANUALLY,
        evidence=Evidence(
            found=f"{domain}: {why}",
            link="https://lookup.icann.org/en/lookup?name=" + quote(domain),
        ),
    )


def _rdap_server(services: dict[str, str], domain: str) -> str | None:
    """Longest matching ending wins, as RFC 9224 asks."""
    labels = domain.split(".")
    for i in range(1, len(labels)):
        if server := services.get(".".join(labels[i:])):
            return server
    return None


def _https_server(servers: list[str]) -> str | None:
    """RDAP queries carry the candidate name, so they only go to servers reached over HTTPS."""
    return next((s for s in servers if isinstance(s, str) and s.startswith("https://")), None)


# The IANA bootstrap file changes rarely; fetching it once an hour, not once per name, keeps a
# batch from hammering IANA. A failed fetch is not cached, so the next name retries.
_RDAP_BOOTSTRAP_TTL = 60 * 60
_rdap_services_cache: tuple[float, dict[str, str]] | None = None
_rdap_services_lock = asyncio.Lock()


async def _rdap_services(client: httpx.AsyncClient) -> dict[str, str]:
    """The HTTPS RDAP server for each ending in the IANA bootstrap file."""
    global _rdap_services_cache
    async with _rdap_services_lock:
        cache = _rdap_services_cache
        if cache is None or time.monotonic() - cache[0] > _RDAP_BOOTSTRAP_TTL:
            response = await client.get(IANA_RDAP_BOOTSTRAP)
            response.raise_for_status()
            services = {
                tld.lower(): server
                for tlds, servers in response.json()["services"]
                if (server := _https_server(servers))
                for tld in tlds
            }
            cache = _rdap_services_cache = (time.monotonic(), services)
        return cache[1]


async def _lookup_domain(
    client: httpx.AsyncClient, server: str, domain: str, ascii_domain: str
) -> DomainResult:
    url = server.rstrip("/") + "/domain/" + ascii_domain
    try:
        response = await client.get(url)
    except httpx.HTTPError as e:
        return _manual_domain_lookup(domain, f"RDAP lookup failed ({type(e).__name__})")
    if response.status_code == 404:
        return DomainResult(domain=domain, status=DomainStatus.AVAILABLE)
    if response.status_code == 200:
        return DomainResult(
            domain=domain,
            status=DomainStatus.TAKEN,
            evidence=Evidence(found=f"{domain} is registered", link=url),
        )
    return _manual_domain_lookup(domain, f"RDAP lookup failed (HTTP {response.status_code})")


async def rdap_domain_check(
    name: str, endings: Sequence[str] = DEFAULT_DOMAIN_ENDINGS
) -> list[DomainResult]:
    label = re.sub(r"[\W_]", "", unicodedata.normalize("NFC", name).lower())
    domains = [label + ending for ending in endings]
    # Redirects are not followed: a 404 only means "available" when it comes straight from the
    # server the IANA bootstrap names, and the name must not be sent anywhere else.
    async with httpx.AsyncClient() as client:
        try:
            services = await _rdap_services(client)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            why = f"RDAP bootstrap registry unavailable ({type(e).__name__})"
            return [_manual_domain_lookup(domain, why) for domain in domains]

        async def lookup(domain: str) -> DomainResult:
            try:
                ascii_domain = idna.encode(domain, uts46=True).decode("ascii")
            except UnicodeError:  # idna.IDNAError is a UnicodeError
                return _manual_domain_lookup(domain, "not a valid domain name")
            if server := _rdap_server(services, ascii_domain):
                return await _lookup_domain(client, server, domain, ascii_domain)
            return _manual_domain_lookup(domain, "no RDAP service for this ending")

        return list(await asyncio.gather(*(lookup(domain) for domain in domains)))


async def manual_trademark_check(name: str) -> CheckResult:
    return CheckResult(
        status=CheckStatus.CHECK_MANUALLY,
        evidence=Evidence(
            found=(
                "UK trademark register can't be searched automatically — "
                f"search the UK IPO for {name!r} in classes 9 and 42"
            ),
            link=IPO_TRADEMARK_SEARCH,
        ),
    )


async def check_names(
    names: Sequence[str],
    *,
    company_check: CompanyCheck = companies_house_check,
    domain_check: DomainCheck = rdap_domain_check,
    trademark_check: TrademarkCheck = manual_trademark_check,
    suffixes: Sequence[str] = DEFAULT_SUFFIXES,
) -> list[NameReport]:
    """One report per name, in the order given. A name taken at Companies House also gets a
    report for each suffix variant; variants are not suffixed again. At most
    _MAX_CONCURRENT_CHECKS names, variants included, are checked at once."""
    slots = asyncio.Semaphore(_MAX_CONCURRENT_CHECKS)

    async def check(name: str) -> NameReport:
        async with slots:
            companies_house, domains, trademark = await asyncio.gather(
                company_check(name), domain_check(name), trademark_check(name)
            )
        return NameReport(
            name=name, companies_house=companies_house, domains=domains, trademark=trademark
        )

    async def check_with_variants(name: str) -> NameReport:
        report = await check(name)
        if report.companies_house.status is CheckStatus.CONFLICT:
            variants = await asyncio.gather(*(check(f"{name} {suffix}") for suffix in suffixes))
            report.variants = list(variants)
        return report

    return list(await asyncio.gather(*(check_with_variants(name) for name in names)))
