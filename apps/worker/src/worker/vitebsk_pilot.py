"""One shared public discovery pass, with a separate cursor for each site."""
from dataclasses import replace
import json
import os

import httpx

from belzakupki_db.integration_scope import integration_profile_ids, market_profile_ids
from worker.collection_metrics import count
from worker.market_terms import MarketSearch
from worker.source_guard import SourceBlocked
from worker.sources.base import select_search_results

# Source searches are literal on some sites. Rotate variants rather than
# assuming that every portal understands morphology or wildcards.
TERMS = (
    "кондиционер", "кондиционирование", "сплит-система",
    "кондиционеров", "кондиционирования", "сплит систем",
    "кондиционеры", "мультисплит", "сплит-систем",
    "кондиционера", "VRF", "VRV",
)


def enabled():
    return os.getenv("VITEBSK_PILOT", "").lower() == "true"


def shared_profile(ident):
    return enabled() and ident in (*integration_profile_ids("INTEGRATION_PROFILE_IDS"), *market_profile_ids())


class RegionalScan:
    vitebsk_pilot = True

    def __init__(self, redis, source):
        self.redis = redis
        self.source = source
        self.key = f"belzakupki:vitebsk:v1:{source}"
        self.state = json.loads(redis.get(self.key) or "{}")
        self.start = self.state.get("next", 0) % len(TERMS)
        self.interrupted = False
        self.incomplete = False
        self.terms = list((TERMS + TERMS)[self.start:self.start + 3])

    def profiles(self):
        return [MarketSearch(keywords=self.terms, regions=["2"], categories=[])]

    def collect(self, searches, read_page, *, limit, balanced):
        queries = list(searches)
        if ([q.text for q in queries] != self.terms or any(q.regions != ("2",) for q in queries)
                or limit < 60):
            raise ValueError("Invalid regional scan")
        pages = []
        pending = self.state.setdefault("pages", {})
        # Always open on fresh regional results, including the single recovery
        # probe. Use at most one saved continuation within the three-page cap.
        fresh = iter(queries)
        advanced = 0
        for index in range(3):
            query = None
            page = 1
            if index == 2 and pending:
                term = next(iter(pending))
                if term in TERMS:
                    query = replace(queries[0], text=term)
                    page = pending[term]
            if query is None:
                query = next(fresh)
            try:
                rows, more = read_page(query, page)
                if len(rows) > 20:
                    raise ValueError("Unexpected regional page size")
            except SourceBlocked:
                if not pages:
                    raise
                self.interrupted = True
                break
            except (ValueError, RuntimeError, httpx.HTTPError):
                if not pages:
                    raise
                self.incomplete = True
                count(self.source, "vitebsk_partial")
                if page > 1:
                    # Discard a broken offset, revisit this term from page one.
                    pending.pop(query.text, None)
                    count(self.source, "vitebsk_restart")
                break
            pages.append(rows)
            count(self.source, "vitebsk_pages")
            if page == 1:
                advanced += 1
                self.state["next"] = (self.start + advanced) % len(TERMS)
            if more and page < 60:
                pending[query.text] = max(page + 1, pending.get(query.text, 0))
            else:
                pending.pop(query.text, None)
                if more:
                    count(self.source, "vitebsk_depth_limit")
        return select_search_results(pages, limit, balanced=balanced)

    def save(self):
        if self.source in ("gias_by", "butb_by"):
            self.state["next"] = (self.start + len(self.terms)) % len(TERMS)
        self.redis.set(self.key, json.dumps(self.state))
