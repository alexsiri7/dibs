import pytest

from dibs.models import CheckStatus, Company
from dibs.names import domain_label, match_company, name_words


def company(title: str, number: str = "12345678", status: str = "active") -> Company:
    return Company(title=title, company_number=number, company_status=status)


def match(name: str, *companies: Company) -> tuple[CheckStatus, Company] | None:
    return match_company(name_words(name), companies)


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("BLUEFERN", "BLUE FERN LIMITED"),
        ("Blue Fern Limited", "BLUE-FERN LTD."),
        ("interstellarai.net", "INTERSTELLAR AI LTD"),
        ("interstellarai.com", "INTERSTELLAR AI LTD"),
        ("InterstellarAI.CO.UK", "INTERSTELLAR AI LTD"),
        ("interstellarai.org", "INTERSTELLAR AI LTD"),
        ("O'Brien Labs", "OBRIEN LABS LTD"),
        ("O’Brien Labs", "OBRIEN LABS LTD"),
        ("Fern and Moss", "FERN & MOSS LIMITED"),
        ("The Blue Ferns PLC", "BLUE FERN LTD"),
        ("Blue Fern & Co", "BLUE FERN LTD"),
        ("Blue Fern", "BLUE FERN UK LTD"),
        ("Blue Fern", "BLUE FERN LLP"),
        ("Two Ferns", "2 FERNS LTD"),
        ("Café Fern", "CAFE FERN LTD"),
        ("Fern™", "FERN LTD"),
        ("Interstellar AI", "INTERSTELLAR AI COMPANY UK LTD"),
        (
            "Northern Lights Renewable Energy Consulting And Engineering North",
            "NORTHERN LIGHTS RENEWABLE ENERGY CONSULTING AND ENGINEERING SOUTH LTD",
        ),
    ],
)
def test_same_as_rules(name: str, title: str) -> None:
    same = company(title)

    assert match(name, same) == (CheckStatus.CONFLICT, same)


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("Blue Fern Ltd", ("blue", "fern")),
        ("interstellarai.com", ("interstellarai",)),
        ("InterstellarAI.CO.UK", ("interstellarai",)),
        ("Path to Market", ("path", "to", "market")),
        ("Ltd", ()),
    ],
)
def test_name_words(name: str, words: tuple[str, ...]) -> None:
    assert name_words(name) == words


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("Interstellar AI Labs", "INTERSTELLAR AI LTD"),
        ("Blue Fern", "BLUE FERN STUDIO LTD"),
        ("Blue Ferns", "BLUE FERNS STUDIO LTD"),
    ],
)
def test_extra_word_either_side_is_a_near_match(name: str, title: str) -> None:
    near = company(title)

    assert match(name, near) == (CheckStatus.POSSIBLE_CONFLICT, near)


def test_part_of_a_word_is_not_a_near_match() -> None:
    assert match("Fern", company("FERNWOOD LTD")) is None


def test_dissolved_company_is_ignored() -> None:
    assert match("Blue Fern", company("BLUE FERN LIMITED", status="dissolved")) is None


@pytest.mark.parametrize(
    "status", ["liquidation", "administration", "receivership", "insolvency-proceedings"]
)
def test_companies_on_the_register_but_not_dissolved_still_conflict(status: str) -> None:
    same = company("BLUE FERN LTD", status=status)

    assert match("Blue Fern", same) == (CheckStatus.CONFLICT, same)


def test_same_name_beats_near_match() -> None:
    same = company("BLUE FERN LTD", "22222222")

    assert match("Blue Fern", company("BLUE FERN STUDIO LTD", "11111111"), same) == (
        CheckStatus.CONFLICT,
        same,
    )


def test_dissolved_exact_match_does_not_hide_live_exact_match() -> None:
    live = company("BLUE FERN LIMITED", "22222222")

    assert match("Blue Fern", company("BLUE FERN LTD", "11111111", "dissolved"), live) == (
        CheckStatus.CONFLICT,
        live,
    )


def test_dissolved_exact_match_does_not_affect_live_near_match() -> None:
    near = company("BLUE FERN STUDIO LTD", "22222222")

    assert match("Blue Fern", company("BLUE FERN LTD", "11111111", "dissolved"), near) == (
        CheckStatus.POSSIBLE_CONFLICT,
        near,
    )


@pytest.mark.parametrize(
    ("name", "label"),
    [("Blue Fern", "bluefern"), ("Fern & Moss_Ltd.", "fernmossltd"), ("Café", "café")],
)
def test_domain_label(name: str, label: str) -> None:
    assert domain_label(name) == label
