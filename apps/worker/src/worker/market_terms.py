"""Search terms and scoring vocabulary for public market profiles."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from itertools import zip_longest

from belzakupki_db.integration_scope import isolated_market_profile_ids
from belzakupki_db.models import SearchProfile
from worker.morphology import normalise_for_matching


_SPLIT = re.compile(r"сплит[-‐‑–—\s]+(?=систем)", re.IGNORECASE)


def market_text(value: str) -> str:
    # Let the normal morphological scorer inflect the second word.
    return _SPLIT.sub("сплит ", value)


def market_keywords(keywords: list[str] | None) -> list[str]:
    terms = {}
    for value in keywords or []:
        term = market_text(value)
        key = normalise_for_matching(term) if _SPLIT.search(term) else term
        terms.setdefault(key, term)
    return list(terms.values())


@dataclass(frozen=True)
class MarketSearch:
    keywords: list[str]
    regions: list[str] | None
    categories: list[str] | None


# These are discovery hints for the isolated Belarus-wide HVAC market.
# An OKRB hit alone is never a positive keyword match.
_HVAC_CODES = ("43.22.12.190", "43.22.12.290", "28.25.12.200", "28.25.12.400",
               "28.25.20.000", "28.99.39.800")
_HVAC_GROUPS = (
    ("кондиционер", "кондиционирование", "сплит-система", "мультисплит", "VRF", "VRV", "чиллер", "фанкойл"),
    ("вентиляция", "вентиляционная установка", "рекуператор"),
    ("холодильник", "холодильная камера", "холодильное оборудование"),
    ("монтаж кондиционеров", "ремонт кондиционеров", "обслуживание кондиционеров"),
)
_HVAC_TERMS = tuple(term for group in zip_longest(*_HVAC_GROUPS) for term in group if term)


def climate_market(profile: SearchProfile) -> bool:
    # Only the existing nationwide, multi-discipline market opts in.
    # A regional contractor or a narrowly scoped equipment buyer must not
    # inherit the wider vocabulary even if they also use market collection.
    if profile.regions or profile.id not in isolated_market_profile_ids():
        return False
    terms = {market_text(word).strip().casefold() for word in profile.keywords or []}
    return {"кондиционер", "сплит система", "вентиляция", "холодильное оборудование"} <= terms


# Local scoring only. Keep the network search rotation unchanged.
_LOCAL_HVAC = ("холодоснабжение", "фреоновая система", "камера охлаждения",
               "вентиляционная система", "вентиляционный канал")


@lru_cache(maxsize=32)
def _climate_keywords(keywords: tuple[str, ...]) -> tuple[str, ...]:
    # Equivalent inflections must not inflate a match score.
    words = {}
    for term in market_keywords([*keywords, *_HVAC_TERMS, *_LOCAL_HVAC]):
        words.setdefault(normalise_for_matching(term), term)
    return tuple(words.values())


def market_scoring_keywords(profile: SearchProfile) -> list[str]:
    if not climate_market(profile):
        return market_keywords(profile.keywords)
    return list(_climate_keywords(tuple(profile.keywords)))


def _search_terms(keywords: Iterable[str]) -> list[str]:
    terms = {}
    for term in keywords:
        variants = (term,)
        if _SPLIT.search(term):
            variants = (_SPLIT.sub("сплит-", term).casefold(), market_text(term).casefold())
        for value in variants:
            terms.setdefault(value.casefold(), value)
    return list(terms.values())


def market_search_profiles(
    profiles: Iterable[SearchProfile], *, targeted: bool = False,
) -> Iterable[MarketSearch]:
    """Expand source queries without modifying a persisted profile or its score."""
    for profile in profiles:
        terms = _search_terms(profile.keywords or [])
        if not targeted or not climate_market(profile):
            yield MarketSearch(keywords=terms, regions=profile.regions, categories=profile.categories)
            continue

        # Interleave existing terms with discovery queries instead of making
        # them wait behind all six codes and every additional phrase.
        original = {word.casefold() for word in terms}
        extra = [word for word in _search_terms(_HVAC_TERMS) if word.casefold() not in original]
        codes = dict.fromkeys([*(profile.categories or []), *_HVAC_CODES])
        for prior, code, new in zip_longest(terms, codes, extra):
            yield MarketSearch(
                keywords=[word for word in (prior, new) if word],
                regions=profile.regions, categories=[code] if code else [],
            )
