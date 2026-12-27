"""One independent access pause per procurement site, shared across RQ processes."""
from __future__ import annotations

from functools import lru_cache
import os
import re
from typing import NoReturn
from uuid import uuid4

import httpx
from redis import Redis

from worker.collection_metrics import count, denied, recovered, technical_pause


PAUSE_SECONDS = 3600


class SourceBlocked(RuntimeError):
    def __init__(self, message: str = "Source access suspended"):
        super().__init__(message)


@lru_cache(maxsize=1)
def _redis() -> Redis:
    # A connection failure must propagate before making any upstream request.
    return Redis.from_url(
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def _verification_page(prefix: bytes) -> bool:
    sample = prefix[:8192].decode("utf-8", "ignore").casefold()
    # A proxy can identify itself in normal responses too. Its Server header
    # alone is not evidence that the site denied a request.
    return bool(
        re.search(r"<title[^>]*>\s*(verification|access denied|hosterguard|403 forbidden)\b", sample)
        or re.match(r"\s*forbidden\s+transaction id:", sample)
        or ("hosterguard" in sample and "<table" not in sample)
        or "доступ к странице был заблокирован" in sample
    )


_HTML = re.compile(rb"<(?:!doctype\s+html|html|head|body|title|script|form)\b", re.I)


def invalid_document_prefix(prefix: bytes) -> bool:
    """Reject the same login and denial pages for cached and on-demand files."""
    sample = prefix[:8192].replace(b"\x00", b"")
    return bool(_HTML.search(sample) or _verification_page(sample)
                or re.match(rb"\s*(?:403\s+)?(?:forbidden|access denied|verification required)\b", sample, re.I))


def _redirect_target(response: httpx.Response) -> str:
    """Only fixed classes may leave this function, never Location or URL fragments."""
    location = response.headers.get("location")
    if not location:
        return "missing"
    try:
        target = response.request.url.join(location)
    except (httpx.InvalidURL, ValueError):
        return "invalid"
    path = target.path.casefold().rstrip("/")
    if re.search(r"(?:^|/)(?:login|signin|sign-in|auth)(?:/|$)", path):
        return "login"
    if re.search(r"captcha|challenge|verification|hosterguard|access-denied", path):
        return "verification"
    if (target.host != response.request.url.host or target.scheme != "https"
            or target.port not in (443, None) or target.userinfo):
        return "external"
    if path in {"/tenders/posted", "/search/auctions"}:
        return "search"
    if not path:
        return "home"
    return "other"


class SourceGuard:
    def __init__(self, source: str):
        self.source = source
        self._pending = f"belzakupki:{source}:probe-required"
        self._cooldown = f"belzakupki:{source}:cooldown"

    def pause_remaining(self, redis: Redis) -> int:
        return max(0, redis.ttl(self._cooldown))

    def requires_probe(self, redis: Redis) -> bool:
        return bool(redis.exists(self._pending))

    def ensure_available(self) -> None:
        if self.requires_probe(_redis()):
            raise SourceBlocked(f"{self.source} access suspended")

    def claim_probe(self) -> bytes | None:
        """Only the unfiltered first search page can test for restored access."""
        redis = _redis()
        if not self.requires_probe(redis):
            return None

        token = uuid4().hex.encode()

        def claim(pipe):
            if not pipe.exists(self._pending):
                return None
            if pipe.exists(self._cooldown):
                raise SourceBlocked(f"{self.source} access suspended")
            pipe.multi()
            # If a probe crashes or times out, the next one must wait a full pause.
            pipe.set(self._cooldown, token, ex=PAUSE_SECONDS)
            return token

        return redis.transaction(claim, self._pending, self._cooldown, value_from_callable=True)

    def ensure_probe_current(self, token: bytes) -> None:
        """Stop a multi-step probe if its lease expired or a newer denial arrived."""
        if not token or _redis().get(self._cooldown) != token:
            raise SourceBlocked(f"{self.source} probe superseded")

    def complete_probe(self, token: bytes) -> None:
        """A late successful response cannot clear a newer block or lease."""
        def release(pipe):
            if not token or pipe.get(self._cooldown) != token:
                raise SourceBlocked(f"{self.source} probe superseded")
            pipe.multi()
            pipe.delete(self._pending, self._cooldown)

        _redis().transaction(release, self._cooldown)
        recovered(self.source)

    def pause_collection(self, reason: str) -> NoReturn:
        """A missing listing or redirect is an operational failure, not proof of denial."""
        def pause(pipe):
            if pipe.exists(self._pending):
                # A failed recovery request leaves its existing one-hour lease intact.
                return False
            pipe.multi()
            pipe.set(self._pending, 1)
            pipe.set(self._cooldown, "paused", ex=PAUSE_SECONDS)
            return True

        if _redis().transaction(pause, self._pending, self._cooldown, value_from_callable=True):
            technical_pause(self.source, reason)
        raise SourceBlocked(f"{self.source} collection suspended after {reason}")

    def check_redirect(self, response: httpx.Response) -> None:
        """Run after status accounting, before HTTPX follows any redirect."""
        if not response.is_redirect:
            return
        kind = response.extensions.get("collection_kind", "unknown")
        target = _redirect_target(response)
        count(self.source, f"redirect_{response.status_code}_{kind}_{target}")
        # Document delivery may legitimately use See Other. The existing
        # destination and exact-file checks still apply to those transfers.
        if target in {"login", "verification"} or (response.status_code == 303 and kind != "document"):
            self.pause_collection(f"redirect_{response.status_code}_{kind}_{target}")

    def check_response(self, response: httpx.Response, *, prefix: bytes | None = None) -> None:
        """Check HTML and streamed downloads without reading an unbounded body."""
        if response.status_code in {403, 429}:
            reason = f"HTTP {response.status_code}"
        elif response.status_code == 200:
            if prefix is None:
                if not response.is_stream_consumed:
                    return
                prefix = response.content
            if not _verification_page(prefix):
                return
            reason = "verification page"
        else:
            return

        # Keep the marker after expiry. Only a successful search reopens access.
        with _redis().pipeline(transaction=True) as pipe:
            pipe.set(self._pending, 1)
            pipe.set(self._cooldown, "blocked", ex=PAUSE_SECONDS)
            pipe.execute()
        denied(self.source, response)
        raise SourceBlocked(f"{self.source} access suspended after {reason}")


_GUARDS = {source: SourceGuard(source) for source in ("icetrade_by", "goszakupki_by")}


def guard_for(source_code: str) -> SourceGuard | None:
    return _GUARDS.get(source_code)
