"""Resumable scheduled scans of newest-first, offset-paged lists."""
from __future__ import annotations

from collections import deque
from hashlib import sha256
import json
import time

import httpx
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
_MAX_REPAIR_FAILURES = 3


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
        if ids and (ids == last or ids == first):
            raise RuntimeError(f"{label} pagination returned the same page twice")
        if page == 1:
            first = ids
        last = ids
        pages.append(rows)
        matches.update(previous.intersection(ids))
        if not more or (previous and len(matches) >= min(3, len(previous))):
            state["head"] = first
            return pages, more

    # Preserve the last contiguous head for the next scan. A busy feed
    # can otherwise read pages 1..3 dozens of times while skipping page 4.
    if count + 1 < resume:
        state["split"] = True
        metric(_CODES.get(label), "fresh_gap")
        logger.warning("{} scan fresh gap after {} pages; coverage incomplete", label, count)
    return pages, True


def _queue_repair(pending, state, page):
    """Combine overlapping old intervals, retaining the oldest target."""
    if pending:
        pending["page"] = min(pending["page"], page)
        return pending
    return {"anchor": state["anchor"], "page": page, "overlap": state.get("overlap", []),
            "remaining": 2 * _MAX_DEPTH}


def _repair(pending, read_page, pages, available, label):
    """Continue an older interval only with spare capacity after fresh work."""
    # Allow one deletion page of overlap. Always make forward progress.
    if available < 2:
        return pending
    head = [row["external_id"] for row in pages[0]]
    previous = None
    anchor = set(pending["anchor"])
    start = pending["page"] - 1
    for page in range(start, start + available):
        rows, more = read_page(None, page)
        if len(rows) > PAGE_SIZE:
            raise RuntimeError(f"Unexpected {label} page size")
        ids = [row["external_id"] for row in rows]
        if ids and (ids == previous or ids == head):
            raise RuntimeError(f"{label} pagination returned the same page twice")
        previous = ids
        pages.append(rows)
        pending["remaining"] -= 1
        overlap = anchor.intersection(ids).union(pending["overlap"])
        if not more or len(overlap) >= min(3, len(anchor)):
            metric(_CODES.get(label), "repair_completed")
            return None
        if page >= 2 * _MAX_DEPTH or not pending["remaining"]:
            metric(_CODES.get(label), "repair_exhausted")
            logger.warning("{} repair lost overlap after {} pages; coverage incomplete", label, page)
            return None
        pending.update(page=page + 1, overlap=sorted(overlap))
    return pending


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
        repair = previous.get("repair") if fresh_feed else None
        confirmed = repair is not None and not repair.pop("confirm", False)
        if fresh_feed and states[keys[0]].get("split"):
            # Start from page one and allow the full batch to reach the old
            # head. The older cursor remains independent of this new boundary.
            old = states[keys[0]]
            repair = _queue_repair(repair, old, old["page"])
            states[keys[0]] = {"anchor": old["head"]}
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
            # A saved head can legitimately shift onto the resumed offset.
            # Only the first page fetched in this feed run detects a repeat.
            first_page = state.get("head")
            if fresh_feed:
                first_page = [row["external_id"] for row in pages[0]] if pages else None
            if ids and page > 1 and (last_page.get(key) == ids or first_page == ids):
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
                if state.get("split"):
                    states[key]["split"] = True
                queue.append(index)
            else:
                if has_next and not reached and anchor:
                    metric(_CODES.get(self.label), "lost_overlap")
                    logger.warning("{} scan lost overlap after {} pages; coverage incomplete", self.label, page)
                    if fresh_feed:
                        last_gap = int(time.time())
                        repair = _queue_repair(repair, state, page + 1)
                        # Re-establish the fresh boundary on the following
                        # run before spending capacity beyond the depth cap.
                        repair["confirm"] = True
                states[key] = {"anchor": head}
        if queue:
            metric(_CODES.get(self.label), "scan_deferred", len(queue))
            logger.info("{} scan deferred {} searches to the next job", self.label, len(queue))
        elif confirmed and not repair.get("confirm"):
            available = min(budget, (limit - len(seen)) // PAGE_SIZE)
            try:
                repair = _repair(repair, read_page, pages, available, self.label)
            except SourceBlocked:
                # The fresh scan finished. Preserve its valid rows and the
                # failed offset while the normal access guard stays closed.
                self.interrupted = True
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                # A bad archive page must not roll back a complete fresh scan.
                # Count across the whole interval: replaying a valid overlap
                # page before the same broken offset must not reset the cap.
                repair["failures"] = repair.get("failures", 0) + 1
                metric(_CODES.get(self.label), "repair_failed")
                logger.warning("{} repair failed ({}/{}): {}", self.label, repair["failures"],
                               _MAX_REPAIR_FAILURES, type(exc).__name__)
                if repair["failures"] >= _MAX_REPAIR_FAILURES:
                    metric(_CODES.get(self.label), "repair_exhausted")
                    last_gap = int(time.time())
                    repair = None
        self.progress = {"queries": states, "next": start}
        if repair:
            self.progress["repair"] = repair
            metric(_CODES.get(self.label), "repair_pending")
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
