"""No live service or credentials required."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest
from redis.exceptions import ConnectionError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import DetailTask, SearchProfile, Tender, TenderMatch, TenderSource
from worker import collection_metrics as metrics
from worker.source_guard import SourceBlocked, guard_for
from worker.sources.proxy import source_client_options

GOS, ICE = metrics.HTTP_SOURCES
END = datetime(2026, 12, 24, 5, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


class RedisDouble:
    def __init__(self):
        self.hashes = defaultdict(dict)
        self.unique = defaultdict(set)
        self.ttl = {}
        self.reads = []
        self.flags = {}

    def pipeline(self, *, transaction):
        self.reads = []
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def hincrby(self, key, field, amount):
        self.hashes[key][field] = self.hashes[key].get(field, 0) + amount

    def hset(self, key, field, value):
        self.hashes[key][field] = value

    def hgetall(self, key):
        self.reads.append(self.hashes.get(key, {}))

    def set(self, key, value, ex=None):
        self.flags[key] = value

    def pfadd(self, key, item):
        self.unique[key].add(item)

    def pfcount(self, *keys):
        return len(set().union(*(self.unique.get(key, ()) for key in keys)))

    def expire(self, key, ttl):
        self.ttl[key] = ttl

    def execute(self):
        return self.reads


@pytest.fixture
def redis(monkeypatch):
    client = RedisDouble()
    monkeypatch.setattr(metrics, "_client", lambda: client)
    monkeypatch.setattr("worker.load_control.record_request", lambda code: None)
    monkeypatch.setattr(metrics, "_now", lambda: END - HOUR)
    monkeypatch.setattr("worker.source_guard._redis", lambda: client)
    monkeypatch.setenv("REDIS_URL", "redis://unused.invalid")
    monkeypatch.delenv("GOSZAKUPKI_PROXY", raising=False)
    monkeypatch.delenv("ICETRADE_PROXY", raising=False)
    return client


def test_http_hooks_count_redirect_stream_denial_and_failed_attempt_without_credentials(redis):
    def handle(request):
        if request.url.path == "/":
            return httpx.Response(302, headers={"Location": "/tenders/posted?q=private"})
        if request.url.path == "/bad":
            raise httpx.ReadTimeout("private")
        return httpx.Response(200, stream=httpx.ByteStream(b"<title>Verification</title>"))

    with httpx.Client(transport=httpx.MockTransport(handle), **source_client_options(GOS)) as client:
        with client.stream("GET", "https://goszakupki.by/", follow_redirects=True) as response:
            assert not response.is_stream_consumed
            guard = guard_for(GOS)
            guard.check_response(response)
            with pytest.raises(SourceBlocked):
                guard.check_response(response, prefix=response.read())
        with pytest.raises(httpx.ReadTimeout):
            client.get("https://goszakupki.by/bad")
    data = redis.hashes[metrics._key(GOS, END - HOUR)]
    assert data["requests"] == 3 and data["responses"] == 2
    assert data["http_200"] == data["http_302"] == data["denied_verification"] == 1
    assert data["warmup_requests"] == data["search_requests"] == data["detail_requests"] == 1
    assert data["headers_ms"] >= 0 and data["denied_search"] == 1
    assert all(redis.ttl[key] == 14 * 86400 for key in [*redis.hashes, *redis.unique])
    assert "private" not in repr(vars(redis)) and "goszakupki.by" not in repr(vars(redis))


def test_result_scope_does_not_bleed_into_detail_or_document(redis):
    transport = httpx.MockTransport(lambda request: httpx.Response(429))
    url = "https://icetrade.by/tenders/all/view/57"
    with httpx.Client(transport=transport, **source_client_options(ICE)) as client:
        with pytest.raises(SourceBlocked), metrics.result_requests():
            guard_for(ICE).check_response(client.get(url))
        client.get(url)
    with httpx.Client(transport=transport, **source_client_options(ICE, "document")) as client:
        client.get(url + "/file")
    data = redis.hashes[metrics._key(ICE, END - HOUR)]
    assert data["detail_requests"] == data["document_requests"] == data["result_requests"] == 1
    assert data["http_429"] == 3 and data["denied_result"] == data["denied_429"] == 1


def test_failed_metrics_storage_cannot_suppress_guard_or_leak_config(redis, monkeypatch, capsys):
    def broken():
        raise ConnectionError("secret connection")
    monkeypatch.setattr(metrics, "_client", broken)
    metrics.count(ICE, "detail_queued")
    with pytest.raises(SourceBlocked):
        guard_for(ICE).check_response(httpx.Response(403))
    assert redis.flags["belzakupki:icetrade_by:cooldown"] == "blocked"
    assert "secret connection" not in capsys.readouterr().err


def test_two_window_report_keeps_missing_telemetry_unknown_and_counts_unique_cards(redis, monkeypatch):
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8,9")
    monkeypatch.delenv("INTEGRATION_PROFILE_IDS", raising=False)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        source = TenderSource(id=1, code=GOS, name="Test", base_url="https://unused.invalid")
        for i in range(5):
            when = END - i * HOUR
            card = Tender(id=i + 1, source=source, external_id=str(i), title="Private", url="private",
                          created_at=when, deadline_at=when + HOUR)
            db.add(card)
            db.add(DetailTask(tender_id=card.id, revision="a", queued_at=when, ready_at=when, priority=1,
                              attempts=1, completed_at=END if i != 2 else None))
            if i == 2:
                for profile in (8, 9):
                    db.add(TenderMatch(tender=card, profile=SearchProfile(id=profile, name="Private")))
        db.commit()

    monkeypatch.setattr(metrics, "_now", lambda: END - 3 * HOUR)
    metrics.denied(GOS, httpx.Response(403))
    for i in (2, 1):
        monkeypatch.setattr(metrics, "_now", lambda: END - i * HOUR)
        metrics._write(GOS, {"requests": 1}, fingerprint=b"opaque")
    metrics.recovered(GOS)
    metrics.count(GOS, "detail_done", 3)
    monkeypatch.setattr(metrics, "_now", lambda: END)
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA query_only=ON")
        result = metrics.report(conn, redis, until=END, hours=2, hourly=True)
    engine.dispose()
    row = result["current"]["sources"][GOS]
    assert len(result["breakdown"]) == 2
    assert row["new_cards"] == result["baseline"]["sources"][GOS]["new_cards"] == 2
    assert row["market_cards"] == 1 and row["market_cards_per_100_requests"] == 50
    assert row["estimated_repeat_requests"] == 1 and row["counters"]["detail_done"] == 3
    assert row["observed_pause_seconds"] == 3600
    assert result["vitebsk_queue_now"][GOS]["pending"] == 0
    assert result["queue_now"][GOS] == dict(pending=1, expired=1, ready=1, oldest_minutes=120)
    assert result["current"]["sources"][ICE]["counters"] is None
    assert "private" not in json.dumps(result).lower()


def test_rejected_redirect_never_consumes_request_budget_or_metrics(redis, monkeypatch):
    admitted = []
    monkeypatch.setattr("worker.load_control.record_request", admitted.append)
    monkeypatch.setenv("GOSZAKUPKI_PROXY", "http://honor-proxy:3128")
    options = source_client_options(GOS)
    options.pop("proxy")
    transport = httpx.MockTransport(lambda req: httpx.Response(302, headers={"Location": "https://other.invalid"}))
    with httpx.Client(transport=transport, follow_redirects=True, **options) as client:
        with pytest.raises(httpx.RequestError, match="destination"):
            client.get("https://goszakupki.by/")
    assert admitted == [GOS]
    assert redis.hashes[metrics._key(GOS, END - HOUR)]["requests"] == 1


@pytest.mark.parametrize(("status", "target", "category"), [
    (303, "/site/login?secret=abc", "login"),
    (302, "/captcha/private?user=abc", "verification"),
    (303, "/unexpected/private?secret=abc", "other"),
    (303, "https://user:password@foo.invalid/private", "external"),
    (303, "https://foo.invalid:bad/path", "invalid"),
])
def test_redirect_metrics_include_only_fixed_categories(redis, monkeypatch, status, target, category):
    monkeypatch.setattr(redis, "transaction", lambda *a, **k: True, raising=False)
    requests = []
    def reply(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": target})

    with httpx.Client(transport=httpx.MockTransport(reply), follow_redirects=True,
                      **source_client_options(GOS)) as client:
        with pytest.raises(SourceBlocked) as exc:
            client.get("https://goszakupki.by/request/view/555?query=private")
    assert len(requests) == 1
    counters = redis.hashes[metrics._key(GOS, END - HOUR)]
    assert counters[f"http_{status}"] == counters[f"redirect_{status}_detail_{category}"] == 1
    assert counters["technical_pauses"] == 1 and "denials" not in counters
    for secret in ("password", "private", "secret", "foo.invalid", "555"):
        assert secret not in repr(vars(redis)) and secret not in str(exc.value)


def test_ordinary_document_see_other_is_not_a_site_pause(redis):
    def reply(request):
        if request.url.path == "/download":
            return httpx.Response(303, headers={"Location": "/files/attachment?token=private"})
        return httpx.Response(200, content=b"document")
    with httpx.Client(transport=httpx.MockTransport(reply), follow_redirects=True,
                      **source_client_options(ICE, "document")) as client:
        assert client.get("https://icetrade.by/download").content == b"document"
    counters = redis.hashes[metrics._key(ICE, END - HOUR)]
    assert counters["redirect_303_document_other"] == 1
    assert "technical_pauses" not in counters
    assert "private" not in repr(vars(redis))
