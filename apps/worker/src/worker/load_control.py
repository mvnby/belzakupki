"""Shared pressure signal. Never cancel a listing mid-page or an interactive download."""
import os
from time import time

from redis.exceptions import RedisError

from worker.source_guard import _redis


def _key(source, minute):
    return f"belzakupki:traffic:v1:{source}:{minute}"


def record_request(source):
    if not os.getenv("REDIS_URL"):
        return
    try:
        key = _key(source, int(time() // 60))
        with _redis().pipeline() as pipe:
            pipe.incr(key).expire(key, 420).execute()
    except (RedisError, OSError, ValueError):
        # The independent access guard remains mandatory.
        pass


def has_capacity(source, *, maintenance=False):
    if not os.getenv("REDIS_URL"):
        return True
    minute = int(time() // 60)
    try:
        used = sum(int(n or 0) for n in _redis().mget([_key(source, minute - i) for i in range(6)]))
    except (RedisError, OSError, ValueError):
        return False
    # Soft admission limits, including guest warmups, redirects and API traffic.
    # Details leave room for one protocol or original download. Searches
    # retain priority over all background work.
    return used < (12 if maintenance else 8)
