"""Aggregate procurement traffic and compare two equal UTC windows without contacting any site."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import os
import re
from time import monotonic

from loguru import logger
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

HTTP_SOURCES = ("goszakupki_by", "icetrade_by")
SOURCES = (*HTTP_SOURCES, "gias_by", "butb_by")
RETENTION_HOURS = 14 * 24
HOUR = timedelta(hours=1)
_in_results = ContextVar("collection_result_request", default=False)


@contextmanager
def result_requests():
    # A results check opens exactly the same notice URL as a detail lookup.
    token = _in_results.set(True)
    try:
        yield
    finally:
        _in_results.reset(token)


def _now():
    return datetime.now(timezone.utc)


def _key(source, stamp):
    return f"belzakupki:collection:v1:{source}:{stamp:%Y%m%d%H}"


@lru_cache(maxsize=1)
def _client():
    # Short independent timeout. A metrics write must never change access control.
    return Redis.from_url(os.environ["REDIS_URL"], decode_responses=True,
                          socket_connect_timeout=.15, socket_timeout=.2, retry=Retry(NoBackoff(), 0))


def _write(source, fields, *, fingerprint=None, transition=None, stamp=None):
    if source not in SOURCES or not os.getenv("REDIS_URL"):
        return
    try:
        now = _now()
        key = _key(source, stamp or now)
        ttl = RETENTION_HOURS * 3600
        with _client().pipeline(transaction=True) as pipe:
            for field, amount in fields.items():
                pipe.hincrby(key, field, amount)
            if transition:
                pipe.hset(key, f"access:{int(now.timestamp() * 1000)}", transition)
            pipe.expire(key, ttl)
            if fingerprint:
                pipe.pfadd(key + ":unique", fingerprint)
                pipe.expire(key + ":unique", ttl)
            pipe.execute()
    except (RedisError, OSError, ValueError, KeyError):
        logger.warning("Collection counters unavailable for {}", source)


def count(source, event, amount=1):
    """Increment a fixed application counter. Never supply URLs, IDs or user input as event names."""
    if amount and re.fullmatch(r"[a-z][a-z0-9_]{0,47}", event):
        _write(source, {event: amount})


def request_hooks(source, operation=None):
    def begin(request):
        path = request.url.path
        if path == "/":
            kind = "warmup"
        elif operation == "document":
            kind = "document"
        elif _in_results.get():
            kind = "result"
        elif path.rstrip("/") in {"/tenders/posted", "/search/auctions"}:
            kind = "search"
        else:
            kind = "detail"

        # Only send an opaque digest to HyperLogLog. Exclude guest session warmups.
        fingerprint = None
        if kind != "warmup":
            fingerprint = hashlib.sha256(request.method.encode() + b":" + request.url.raw_path).digest()
        stamp = _now()
        _write(source, {"requests": 1, kind + "_requests": 1}, fingerprint=fingerprint, stamp=stamp)
        request.extensions["collection"] = (kind, stamp, monotonic())

    def headers(response):
        # HTTPX invokes the hooks for each redirect hop, before consuming a stream.
        kind, stamp, started = response.request.extensions["collection"]
        response.extensions["collection_kind"] = kind
        _write(source, {"responses": 1, "http_" + str(response.status_code): 1,
                        "headers_ms": round(1000 * (monotonic() - started))}, stamp=stamp)

    return begin, headers


def denied(source, response):
    reason = {403: "403", 429: "429"}.get(response.status_code, "verification")
    kind = getattr(response, "extensions", {}).get("collection_kind", "unknown")
    _write(source, {"denials": 1, "denied_" + reason: 1, "denied_" + kind: 1},
           transition=kind + ":" + reason)
    logger.warning("Source {} access suspended on {} ({})", source, kind, reason)


def technical_pause(source, reason):
    _write(source, {"technical_pauses": 1}, transition="technical:" + reason)
    logger.warning("Source {} collection suspended ({})", source, reason)


def recovered(source):
    _write(source, {"recoveries": 1}, transition="recovered")


def _cohorts(conn, start, end):
    """Count each new card once even when several market profiles match."""
    from sqlalchemy import select
    from belzakupki_db.integration_scope import market_profile_ids
    from belzakupki_db.models import Tender, TenderMatch, TenderSource

    matched = select(TenderMatch.id).where(
        TenderMatch.tender_id == Tender.id, TenderMatch.profile_id.in_(market_profile_ids())
    ).exists()
    query = select(TenderSource.code, Tender.created_at, matched).select_from(Tender).join(
        TenderSource, TenderSource.id == Tender.source_id
    ).where(TenderSource.code.in_(SOURCES), Tender.created_at >= start, Tender.created_at < end)
    totals = {}
    with conn.execute(query.execution_options(yield_per=512)) as rows:
        for code, stamp, match in rows:
            hour = (stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc))
            values = totals.setdefault((code, hour.replace(minute=0, second=0, microsecond=0)), Counter())
            values["cards"] += 1
            values["market_cards"] += int(match)
    return totals


def _queue(conn, now, *, regional=False):
    from sqlalchemy import func, select
    from belzakupki_db.models import DetailTask, Tender, TenderSource

    query = select(
        TenderSource.code, func.count(), func.min(DetailTask.queued_at),
        func.count().filter(Tender.deadline_at <= now),
        func.count().filter(DetailTask.ready_at <= now),
    ).select_from(DetailTask).join(Tender, Tender.id == DetailTask.tender_id).join(
        TenderSource, TenderSource.id == Tender.source_id
    ).where(DetailTask.completed_at.is_(None), TenderSource.code.in_(SOURCES)).group_by(TenderSource.code)
    if regional:
        from worker.detail_queue import regional_queue_filter
        query = query.where(regional_queue_filter())
    queue = {code: dict(pending=0, expired=0, ready=0, oldest_minutes=None) for code in HTTP_SOURCES}
    for code, pending, oldest, expired, ready in conn.execute(query):
        if not oldest.tzinfo:
            oldest = oldest.replace(tzinfo=timezone.utc)
        queue[code] = dict(pending=pending, expired=expired, ready=ready,
                           oldest_minutes=max(0, int((now - oldest).total_seconds() // 60)))
    return queue


def _traffic(redis, end):
    # Include transitions before the baseline so an ongoing pause crosses window boundaries.
    hours = [end - i * HOUR for i in range(RETENTION_HOURS, 0, -1)]
    pairs = [(code, hour) for code in SOURCES for hour in hours]
    with redis.pipeline(transaction=False) as pipe:
        for code, hour in pairs:
            pipe.hgetall(_key(code, hour))
        rows = pipe.execute()

    events = {code: [] for code in SOURCES}
    counters = {}
    for pair, row in zip(pairs, rows, strict=True):
        if not row:
            continue
        data = Counter()
        for field, value in row.items():
            if field.startswith("access:"):
                stamp = datetime.fromtimestamp(int(field[7:]) / 1000, tz=timezone.utc)
                events[pair[0]].append((stamp, value))
            else:
                data[field] = int(value)
        counters[pair] = data
    for series in events.values():
        series.sort()
    return counters, events


def _pauses(series, start, end):
    paused = None
    seconds = 0
    incidents = []
    for stamp, event in series:
        if stamp >= end:
            break
        if stamp >= start:
            incidents.append(dict(at=stamp.isoformat(), event=event))
        if event != "recovered":
            paused = paused or stamp
        elif paused:
            seconds += max(0, (stamp - max(start, paused)).total_seconds())
            paused = None
    if paused:
        seconds += (end - max(paused, start)).total_seconds()
    return dict(observed_pause_seconds=round(seconds), access_events=incidents)


def report(conn, redis, *, until, hours=48, hourly=False):
    if until.tzinfo is None or not 1 <= hours <= RETENTION_HOURS // 2:
        raise ValueError("Invalid collection window")
    end = until.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - 2 * hours * HOUR
    cohorts = _cohorts(conn, start, end)
    counters, events = _traffic(redis, end)

    def period(begin, stop):
        stamps = [begin + n * HOUR for n in range((stop - begin) // HOUR)]
        sources = {}
        for code in SOURCES:
            cards, metrics = Counter(), Counter()
            observed = 0
            for stamp in stamps:
                cards.update(cohorts.get((code, stamp), {}))
                if (code, stamp) in counters:
                    observed += 1
                    metrics.update(counters[code, stamp])
            source = sources[code] = dict(new_cards=cards["cards"], market_cards=cards["market_cards"],
                                          observed_hours=observed, counters=dict(metrics) if observed else None)
            if code in HTTP_SOURCES and (observed or events[code]):
                source.update(_pauses(events[code], begin, stop))
                responses, requests = metrics["responses"], metrics["requests"]
                if responses:
                    source["mean_headers_ms"] = round(metrics["headers_ms"] / responses, 1)
                if requests:
                    unique = redis.pfcount(*[_key(code, stamp) + ":unique" for stamp in stamps])
                    source["estimated_repeat_requests"] = max(0, requests - metrics["warmup_requests"] - unique)
                    if observed == len(stamps):
                        source["market_cards_per_100_requests"] = round(100 * cards["market_cards"] / requests, 2)
        return dict(start=begin.isoformat(), until_exclusive=stop.isoformat(), sources=sources)

    pivot = end - hours * HOUR
    step = (1 if hourly else 24) * HOUR
    return dict(
        hours=hours, queue_now=_queue(conn, _now()), vitebsk_queue_now=_queue(conn, _now(), regional=True),
        interpretation="UTC. New cards by first save and current market matches. Observed hours have at least "
                       "one event. Missing telemetry is unknown. HTTP metrics cover Goszakupki and IceTrade. "
                       "Repeat estimates exclude warmups. Pause durations include recorded denials and technical pauses.",
        baseline=period(start, pivot), current=period(pivot, end),
        breakdown=[period(t, min(t + step, end)) for t in (pivot + i * HOUR for i in range(0, hours, step // HOUR))],
    )


def main(argv=None):
    from sqlalchemy.exc import SQLAlchemyError
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=48, help="1–168 completed UTC hours per window")
    parser.add_argument("--hourly", action="store_true", help="Break down the current period by hour instead of day")
    parser.add_argument("--until", help="Exclusive end YYYY-MM-DDTHH:00 UTC, default start of current hour")
    args = parser.parse_args(argv)
    try:
        until = datetime.strptime(args.until, "%Y-%m-%dT%H:00").replace(tzinfo=timezone.utc) if args.until else _now()
        from belzakupki_db.session import engine
        with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            data = report(conn, _client(), until=until, hours=args.hours, hourly=args.hourly)
    except (SQLAlchemyError, RedisError, OSError, KeyError, ValueError, OverflowError):
        parser.exit(1, "Check the collection window, market profiles, database and Redis connection.\n")
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
