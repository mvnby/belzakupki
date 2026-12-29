"""Small subject searches on registries with no verified regional search parameter."""
from datetime import datetime, timezone
import re

from belzakupki_db.market_scope import OPEN_STATES
from worker.market_terms import market_text
from worker.morphology import normalise_for_matching

# Fallback for customers identified by city rather than an oblast.
_LOCAL = re.compile(
    r"\b(?:витебск\w*|(?:ново)?полоцк\w*|орш(?:а|е|и|у|анск\w*)|лепел\w*|"
    r"браслав\w*|постав(?:ы|ах|ск\w*)|глубокое|глубокск\w*|"
    r"верхнедвинск\w*|городокск\w*|докшиц\w*|дубровенск\w*|лиозно|"
    r"миорск\w*|россонск\w*|сенненск\w*|толочин\w*|ушач\w*|чашник\w*|"
    r"шарковщин\w*|шумилин\w*|новолукомл\w*|бешенкович\w*)\b", re.I,
)


def locality(segment: str) -> bool:
    return bool(_LOCAL.search(segment))


def search_terms(profiles, *, vitebsk_pilot: bool) -> list[str]:
    terms = {}
    for profile in profiles:
        if vitebsk_pilot and tuple(profile.regions or ()) != ("2",):
            raise ValueError("Vitebsk search requires region 2 only")
        for keyword in profile.keywords or []:
            if keyword.strip():
                terms[keyword.strip().casefold()] = None
    if vitebsk_pilot:
        if len(terms) > 4:
            raise ValueError("Vitebsk search accepts up to four terms per run")
        return list(terms)
    return sorted(terms)


def eligible(row: dict, terms: list[str], *, confirmed_listing: bool = False) -> bool:
    """Filter before balancing and detail requests, without asserting a delivery address."""
    if (row.get("status") or "posted").strip().casefold() not in OPEN_STATES:
        return False
    if row.get("deadline_at") and row["deadline_at"] <= datetime.now(timezone.utc):
        return False
    title = row.get("title") or ""
    if row.get("region"):
        if row["region"] != "2":
            return False
    elif not confirmed_listing and not _LOCAL.search((row.get("customer_name") or "") + " " + title):
        return False
    if not confirmed_listing:
        normalized = normalise_for_matching(market_text(title))
        if not any(term in title.casefold() or normalise_for_matching(market_text(term)) in normalized
                   for term in terms):
            return False
    row["region"] = "2"
    return True
