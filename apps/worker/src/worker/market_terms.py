"""Equivalent spellings used by public market profiles only."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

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


def market_search_profiles(profiles: Iterable[SearchProfile]) -> Iterable[MarketSearch]:
    """Expand source queries without modifying a persisted profile or its score."""
    for profile in profiles:
        terms = []
        for term in profile.keywords or []:
            if _SPLIT.search(term):
                terms.extend([_SPLIT.sub("сплит-", term).casefold(), market_text(term).casefold()])
            else:
                terms.append(term)
        yield MarketSearch(
            keywords=list(dict.fromkeys(terms)),
            regions=profile.regions, categories=profile.categories,
        )
