"""Public search progress, separate from the profile's whole-job timestamp."""

from datetime import datetime, timezone
import os

from loguru import logger
from redis import Redis
from redis.exceptions import RedisError

from worker.source_guard import guard_for

SOURCES = ("goszakupki_by", "icetrade_by", "butb_by", "gias_by")


def deferred_key(profile_id: int) -> str:
    return f"belzakupki:profile:{profile_id}:deferred"


def _key(source: str, profile_id: int | None):
    return f"belzakupki:search:{source}:{profile_id or 'global'}"


def record_search(redis, source, profile_id, state):
    fields = {"state": state}
    if state == "ok":
        fields["last_success_at"] = datetime.now(timezone.utc).isoformat()
    try:
        redis.hset(_key(source, profile_id), mapping=fields)
    except RedisError:
        logger.warning("Cannot record search state for {}", source)


def _read(redis, profile_ids):
    result = []
    with redis.pipeline(transaction=False) as pipe:
        for source in SOURCES:
            for profile_id in profile_ids:
                pipe.hgetall(_key(source, profile_id))
        data = iter(pipe.execute())
    for source in SOURCES:
        searches = [next(data) for _ in profile_ids]
        states = {item.get("state", "unknown") for item in searches}
        guard = guard_for(source)
        if guard and guard.requires_probe(redis):
            states.add("blocked")
        state = next((name for name in ("blocked", "failed", "unknown") if name in states), "ok")
        # A combined feed is only as current as its oldest contributing profile.
        timestamps = [item.get("last_success_at") for item in searches]
        latest = min(datetime.fromisoformat(value) for value in timestamps) if all(timestamps) else None
        result.append(dict(source=source, state=state, last_success_at=latest))
    return result


def market_health(profile_ids):
    url = os.getenv("REDIS_URL")
    if url:
        try:
            with Redis.from_url(url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1) as redis:
                return _read(redis, profile_ids)
        except (RedisError, ValueError, TypeError):
            logger.warning("Search progress unavailable")
    return [dict(source=source, state="unknown", last_success_at=None) for source in SOURCES]
