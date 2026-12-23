"""Resumable scheduled scans of newest-first, offset-paged lists."""
from __future__ import annotations

from collections import deque
from hashlib import sha256
import json
import time

from loguru import logger

from worker.collection_metrics import count as metric
from worker.source_guard import SourceBlocked
from worker.sources.base import select_search_results

_CODES = {"Goszakupki": "goszakupki_by", "GIAS": "gias_by", "IceTrade": "icetrade_by"}
PAGE_SIZE = 20
FEED_SCAN_LIMIT = 6 * PAGE_SIZE
GOSZAKUPKI_SCAN_LIMIT = FEED_SCAN_LIMIT
GOSZAKUPKI_PROFILE_LIMIT = 3 * PAGE_SIZE

# If every marker vanished, do not chase a deleted listing through millions
# of historical records. Report the gap and start tracking the head again.
_MAX_DEPTH = 60


def _refresh_head(state, read_page, limit, label):
    """Cover new arrivals without dropping the boundary of an unfinished scan."""
    # Reserve room for the previous page and forward motion. A short cursor
    # will reach the rest of the prefix in the ordinary pagination loop.
    resume = max(2, state["page"] - 1)
    count = min(3, max(1, limit // PAGE_SIZE - 2), resume - 1)
    previous = set(state["head"])
    pages = []
    matches = set()
    first = None
    last = None
    for page in range(1, count + 1):
        rows, more = read_page(None, page)
        if len(rows) > PAGE_SIZE:
            raise RuntimeError(f"Unexpected {label} page size")
        ids = [row["external_id"] for row in rows]
        if ids and ids == last:
            raise RuntimeError(f"{label} pagination returned the same page twice")
        if page == 1:
            first = ids
        last = ids
        pages.append(rows)
        matches.update(previous.intersection(ids))
        if not more or (previous and len(matches) >= min(3, len(previous))):
            state["head"] = first
            return pages, more

    # Keep the original head as the next pass's target. The gap may still
    # be filled after the older tail closes, so this is not a depth loss.
    if count + 1 < resume:
        metric(_CODES.get(label), "fresh_gap")
        logger.warning("{} scan fresh gap after {} pages; coverage incomplete", label, count)
    return pages, True


class OffsetScan:
    """One scheduled job. The caller saves progress only after the DB commit."""

    profile_request_budget = 5

    def __init__(self, redis, *, key: str, label: str):
        self.redis = redis
        self.key = key
        self.label = label
        self.progress = None
        self.interrupted = False

    def save(self) -> None:
        if self.progress is not None:
            self.redis.set(self.key, json.dumps(self.progress))

    def collect(self, searches, read_page, *, limit: int, balanced: bool) -> list[dict]:
        """Rotate whole pages between searches; never checkpoint a truncated page."""
        self.progress = None
        self.interrupted = False
        if limit < PAGE_SIZE:
            raise ValueError("Scheduled scan must allow at least one full page")
        raw = self.redis.get(self.key)
        previous = json.loads(raw) if raw is not None else {}
        queries = list(dict.fromkeys(searches))
        keys = [sha256(repr(query).encode()).hexdigest() for query in queries]
        states = {key: previous.get("queries", {}).get(key, {}) for key in keys}
        if queries == [None] and previous.get("seed"):
            states[keys[0]] = {"anchor": previous["seed"]}
        queue = deque(range(len(queries)))
        queue.rotate(-previous.get("next", 0))
        pages = []
        seen = set()
        # At most two extra requests beyond the usual first page of each
        # profile term. For the global feed, six pages cover a half-hour burst.
        budget = min(self.profile_request_budget, len(queries) + 2) if queries != [None] else FEED_SCAN_LIMIT // PAGE_SIZE
        fresh_feed = queries == [None]
        last_gap = previous.get("last_gap") if fresh_feed else None
        if (fresh_feed and states[keys[0]].get("page", 1) > 1
                and limit >= 2 * PAGE_SIZE):
            pages, more = _refresh_head(states[keys[0]], read_page, limit, self.label)
            budget -= len(pages)
            seen.update(row["external_id"] for rows in pages for row in rows)
            if not more:
                states[keys[0]] = {"anchor": states[keys[0]]["head"]}
                queue.clear()

        # A deletion before the saved offset shifts unseen notices back.
        # Overlap one full page when resuming the unfiltered feed.
        if (fresh_feed and queue and states[keys[0]].get("page", 1) > 2 and budget > 1
                and len(seen) + 2 * PAGE_SIZE <= limit):
            states[keys[0]]["page"] -= 1
        start = 0
        last_page = {}
        while queue and budget and len(seen) + PAGE_SIZE <= limit:
            index = queue.popleft()
            start = (index + 1) % len(queries)
            key = keys[index]
            state = states[key]
            page = state.get("page", 1)
            try:
                rows, has_next = read_page(queries[index], page)
            except SourceBlocked:
                # A profile can keep already validated whole pages. Do not
                # checkpoint the failed page or stamp the profile successful.
                if fresh_feed or not pages:
                    raise
                self.interrupted = True
                start = index
                queue.appendleft(index)
                break
            budget -= 1
            if len(rows) > PAGE_SIZE:
                raise RuntimeError(f"Unexpected {self.label} page size")
            ids = [row["external_id"] for row in rows]
            if ids and page > 1 and (last_page.get(key) == ids or state.get("head") == ids):
                raise RuntimeError(f"{self.label} pagination returned the same page twice")
            last_page[key] = ids
            pages.append(rows)
            seen.update(ids)
            # IDs are not monotone. Use a page of previously committed
            # markers rather than treating an external ID as a high-water mark.
            anchor = state.get("anchor", [])
            head = ids if page == 1 else state["head"]
            overlap = set(anchor).intersection(ids).union(state.get("overlap", []))
            reached = anchor and len(overlap) >= min(3, len(anchor))
            # The first scan establishes a bounded baseline, not a crawl
            # through the entire archive. Later bursts can span several jobs.
            baseline = FEED_SCAN_LIMIT if queries[index] is None else GOSZAKUPKI_PROFILE_LIMIT
            depth = _MAX_DEPTH if anchor else baseline // PAGE_SIZE
            if has_next and not reached and page < depth:
                states[key] = {"anchor": anchor, "head": head, "page": page + 1,
                               "overlap": sorted(overlap)}
                queue.append(index)
            else:
                if has_next and not reached and anchor:
                    metric(_CODES.get(self.label), "lost_overlap")
                    logger.warning("{} scan lost overlap after {} pages; coverage incomplete", self.label, page)
                    if fresh_feed:
                        last_gap = int(time.time())
                states[key] = {"anchor": head}
        if queue:
            metric(_CODES.get(self.label), "scan_deferred", len(queue))
            logger.info("{} scan deferred {} searches to the next job", self.label, len(queue))
        self.progress = {"queries": states, "next": start}
        if last_gap is not None:
            self.progress["last_gap"] = last_gap
        return select_search_results(pages, limit, balanced=balanced)


class GoszakupkiScan(OffsetScan):
    """One scheduled job. The caller saves progress only after the DB commit."""

    def __init__(self, redis, profiles, *, market_only: bool = False):
        scope = "feed" if profiles is None else ",".join(
            sorted(f"{p.tenant_id}:{p.id}" for p in profiles)
        )
        key = f"belzakupki:goszakupki:scan:v1:{int(market_only)}:{scope}"
        super().__init__(redis, key=key, label="Goszakupki")

    def seed_feed(self, recent_rows) -> None:
        """Only an unfiltered feed has an explicit null search in its saved evidence."""
        if self.redis.get(self.key) is not None:
            return
        ids = [external_id for external_id, evidence in recent_rows()
               if external_id and isinstance(evidence, dict) and "search" in evidence
               and evidence["search"] is None][:PAGE_SIZE]
        if len(ids) >= 3:
            # Persist the pre-ingest boundary. If the first DB commit succeeds
            # and Redis then fails, a retry must not seed from its own writes.
            self.redis.set(self.key, json.dumps({"seed": ids}), nx=True)
