"""Companies House's "same as" and near-match rules, and the domain label a name gives.

Pure functions of names and company titles: no network, no environment.
"""

import re
import unicodedata
from collections.abc import Sequence

from dibs.models import CheckStatus, Company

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


def name_words(name: str) -> tuple[str, ...]:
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


def match_company(
    candidate: tuple[str, ...], companies: Sequence[Company]
) -> tuple[CheckStatus, Company] | None:
    """The first live company with the same name as the candidate's words, else the first that
    is a near match (one name's words appear whole within the other's), else None. Dissolved
    companies are ignored."""
    live = [
        (company, words)
        for company in companies
        if company.company_status != "dissolved" and (words := name_words(company.title))
    ]
    key = _same_as_key(candidate)
    for company, words in live:
        if _same_as_key(words) == key:
            return CheckStatus.CONFLICT, company
    near = _comparable(candidate)
    for company, words in live:
        words = _comparable(words)
        if _contains_words(words, near) or _contains_words(near, words):
            return CheckStatus.POSSIBLE_CONFLICT, company
    return None


def domain_label(name: str) -> str:
    """The name lowercased with everything but letters and digits dropped."""
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFC", name).lower())
