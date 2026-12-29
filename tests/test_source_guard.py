from contextlib import nullcontext
from unittest.mock import Mock

import httpx
import pytest
from redis.exceptions import ConnectionError

from worker.source_guard import SourceBlocked, guard_for
from worker.sources import icetrade_by as ice

guard = guard_for("icetrade_by")
CARD = "https://icetrade.by/tenders/all/view/1407896"
LISTING = f"""
<table id="auctions-list"><tr>
<td><a href="{CARD}">Equipment</a></td><td>Customer</td><td></td>
<td>1407896</td><td>1000</td><td>2027-01-03</td>
</tr></table>"""


class MemoryRedis:
    """Single-threaded Redis double. Tests explicitly expire the timer."""
    def __init__(self):
        self.values = {}
        self.timers = {}

    def set(self, key, value, ex=None):
        self.values[key] = value
        if ex:
            self.timers[key] = ex

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.timers.pop(key, None)

    def exists(self, key):
        return key in self.values

    def get(self, key):
        return self.values.get(key)

    def ttl(self, key):
        return self.timers.get(key, -2)

    def expire_timers(self):
        self.delete(*self.timers)

    def pipeline(self, *, transaction):
        assert transaction
        return nullcontext(self)

    def transaction(self, action, *watched, **kwargs):
        assert watched
        return action(self)

    def multi(self):
        pass

    def execute(self):
        pass


@pytest.fixture
def redis(monkeypatch):
    db = MemoryRedis()
    monkeypatch.setattr("worker.source_guard._redis", lambda: db)
    return db


@pytest.fixture
def request_handler(monkeypatch):
    handle = Mock()
    monkeypatch.setattr(ice, "_apply_throttling", lambda: None)
    monkeypatch.setattr(ice, "_create_client", lambda _: httpx.Client(transport=httpx.MockTransport(handle)))
    return handle


@pytest.mark.parametrize(("status", "text"), [
    (403, "Denied"),
    (429, "Rate limited"),
    (200, "<HTML><TITLE> Verification </TITLE></HTML>"),
    (200, "<title>Access denied</title>"),
    (200, "<h1>HosterGuard</h1>"),
    (200, "Forbidden\r\nTransaction ID: example"),
    (200, "Доступ к странице был заблокирован"),
])
def test_denial_blocks_every_route_until_the_next_global_search(redis, request_handler, status, text):
    request_handler.return_value = httpx.Response(status, text=text)
    with pytest.raises(SourceBlocked):
        ice.fetch_tenders(limit=1)
    assert guard.requires_probe(redis)
    assert guard.pause_remaining(redis) == 3600

    with pytest.raises(SourceBlocked):
        ice.fetch_tenders(limit=1)
    redis.expire_timers()
    assert guard.pause_remaining(redis) == 0
    assert guard.requires_probe(redis)
    for fetch in [ice.fetch_tender_details, ice.fetch_tender_result, ice.fetch_tender_attachments]:
        with pytest.raises(SourceBlocked):
            fetch(CARD)
    with pytest.raises(SourceBlocked):
        ice.fetch_tenders_for_searches([ice.IcetradeSearch(text="HVAC")])
    assert request_handler.call_count == 1

    def probe(request):
        # A second worker arrives while the first one is in flight.
        with pytest.raises(SourceBlocked):
            ice.fetch_tenders(limit=1)
        return httpx.Response(200, text=LISTING, headers={"Server": "HosterGuard"})

    request_handler.side_effect = probe
    assert ice.fetch_tenders(limit=1)[0]["url"] == CARD
    assert request_handler.call_count == 2
    assert not guard.requires_probe(redis)
    assert guard.pause_remaining(redis) == 0
    request_handler.side_effect = None
    request_handler.return_value = httpx.Response(200, text="<table></table>")
    assert ice.fetch_tender_attachments(CARD) == []


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html></html>"),
    httpx.Response(200, text=LISTING.replace(CARD, "/login")),
    httpx.Response(200, text="<title>Verification</title>"),
    httpx.Response(403),
    httpx.Response(503),
    httpx.ReadTimeout("timeout"),
])
def test_failed_probe_sends_exactly_one_request_then_pauses(redis, request_handler, response):
    request_handler.side_effect = [httpx.Response(403), response]
    with pytest.raises(SourceBlocked):
        ice.fetch_tender_details(CARD)
    redis.expire_timers()
    for _ in range(2):
        with pytest.raises(SourceBlocked):
            ice.fetch_tenders(limit=1)
    assert request_handler.call_count == 2
    assert guard.pause_remaining(redis) == 3600


def test_newer_block_fences_late_probe_and_streaming_keeps_body_unread(redis):
    denial = httpx.Response(403, stream=httpx.ByteStream(b"Forbidden"))
    with pytest.raises(SourceBlocked):
        guard.check_response(denial)
    assert not denial.is_stream_consumed
    redis.expire_timers()
    token = guard.claim_probe()
    ok = httpx.Response(200, stream=httpx.ByteStream(b"document"))
    guard.check_response(ok)
    guard.check_response(ok, prefix=b"document")
    with pytest.raises(SourceBlocked):
        guard.check_response(ok, prefix=b"<title>Verification</title>")
    assert not ok.is_stream_consumed
    with pytest.raises(SourceBlocked):
        guard.complete_probe(token)
    assert guard.requires_probe(redis)
    assert guard.pause_remaining(redis) == 3600


def test_no_outgoing_request_if_redis_is_unavailable(redis, request_handler):
    redis.exists = Mock(side_effect=ConnectionError("offline"))
    with pytest.raises(ConnectionError):
        ice.fetch_tenders(limit=1)
    request_handler.assert_not_called()


def test_access_and_recovery_are_independent_per_site(redis):
    gos = guard_for("goszakupki_by")
    assert guard_for("butb_by") is None
    assert guard_for("gias_by") is None

    with pytest.raises(SourceBlocked):
        gos.check_response(httpx.Response(403))
    guard.ensure_available()
    assert not guard.requires_probe(redis)
    assert guard.pause_remaining(redis) == 0
    assert gos.pause_remaining(redis) == 3600
    with pytest.raises(SourceBlocked):
        guard.check_response(httpx.Response(200, text="<title>Verification</title>"))

    redis.expire_timers()
    token = guard.claim_probe()
    with pytest.raises(SourceBlocked):
        gos.complete_probe(token)
    gos_token = gos.claim_probe()
    gos.complete_probe(gos_token)
    gos.ensure_available()
    with pytest.raises(SourceBlocked):
        guard.ensure_available()
    guard.complete_probe(token)
    guard.ensure_available()


def test_market_health_scoped_combination_and_live_pause():
    from unittest.mock import MagicMock
    from worker.source_health import _read

    redis = MagicMock()
    redis.exists.side_effect = lambda key: "icetrade_by" in key
    ok = {"state": "ok", "last_success_at": "2026-12-17T10:00:00+00:00"}
    older = dict(ok, last_success_at="2026-12-17T09:00:00+00:00")
    pipe = redis.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = [ok, older, ok, ok, {}, ok, dict(ok, state="failed"), ok]
    rows = _read(redis, [1, 3])
    assert [row["state"] for row in rows] == ["ok", "blocked", "unknown", "failed"]
    assert rows[0]["last_success_at"].isoformat() == older["last_success_at"]
    assert rows[2]["last_success_at"] is None
    assert {call.args[0].split(":")[-1] for call in pipe.hgetall.call_args_list} == {"1", "3"}


def test_source_tls_requires_hostname_and_root_even_with_old_env(monkeypatch):
    import ssl
    from worker.sources import goszakupki_by, gias_by, butb_by
    monkeypatch.setenv("GOSZAKUPKI_VERIFY_SSL", "false")
    for source in (ice, goszakupki_by):
        tls = source.should_verify_ssl()
        assert tls.check_hostname and tls.verify_mode == ssl.CERT_REQUIRED
        assert not tls.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
    assert gias_by.should_verify_ssl() and butb_by.should_verify_ssl()


def test_unrecognized_http_200_is_not_a_healthy_empty_search(redis, request_handler):
    request_handler.return_value = httpx.Response(200, text="<title>Unknown listing</title>")
    with pytest.raises(RuntimeError, match="Unexpected IceTrade listing"):
        ice.fetch_tenders(limit=1)
    request_handler.return_value = httpx.Response(200, text='<table id="auctions-list"></table>')
    assert ice.fetch_tenders(limit=1) == []


def test_goszakupki_lost_probe_stops_before_listing(redis):
    from worker.sources import goszakupki_by as gos

    with pytest.raises(SourceBlocked):
        gos.guard.check_response(httpx.Response(403))
    redis.expire_timers()

    def home(request):
        assert request.url.path == "/"
        with pytest.raises(SourceBlocked):
            gos.guard.claim_probe()
        with pytest.raises(SourceBlocked):
            gos.guard.check_response(httpx.Response(429))
        return httpx.Response(200, text="home")

    handle = Mock(side_effect=home)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(SourceBlocked):
            gos._global_start(client)
    handle.assert_called_once()
    assert gos.guard.requires_probe(redis)
    assert gos.guard.pause_remaining(redis) == 3600


@pytest.mark.parametrize("source", ["icetrade_by", "goszakupki_by"])
def test_redirect_pauses_without_following_and_only_global_probe_can_reopen(redis, monkeypatch, source):
    from worker.sources import goszakupki_by as gos

    monkeypatch.setattr(ice, "_apply_throttling", lambda: None)
    handle = Mock()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: handle(request))
    site = guard_for(source)
    adapter = gos if source == "goszakupki_by" else ice
    listing = ('''<table><tbody><tr data-key="1"><td>1</td>
                  <td>Client<a href="/request/view/1">Lot</a></td></tr></tbody></table>'''
               if adapter is gos else LISTING)
    card = gos.BASE_URL + "/request/view/1" if adapter is gos else CARD
    page = httpx.Response(200, text=listing)
    # First ordinary request redirects. A later guest probe also redirects.
    # The pending lease survives both failures. A valid guest listing is required.
    handle.side_effect = [
        httpx.Response(303, headers={"Location": "/unexpected?secret=abc"}),
        httpx.Response(303, headers={"Location": "/verification/secret"}),
        *([httpx.Response(200, text="home")] if adapter is gos else []),
        page,
    ]
    with pytest.raises(SourceBlocked, match="redirect_303"):
        adapter.fetch_tenders(limit=1)
    assert site.requires_probe(redis) and site.pause_remaining(redis) == 3600
    before = dict(redis.values)
    with pytest.raises(SourceBlocked):
        adapter.fetch_tender_details(card)
    with pytest.raises(SourceBlocked):
        adapter.fetch_tenders(limit=1)
    assert handle.call_count == 1 and redis.values == before

    redis.expire_timers()
    with pytest.raises(SourceBlocked, match="verification"):
        adapter.fetch_tenders(limit=1)
    assert handle.call_count == 2 and site.requires_probe(redis)
    assert site.pause_remaining(redis) == 3600
    assert isinstance(redis.get(site._cooldown), bytes)  # probe token was not replaced
    with pytest.raises(SourceBlocked):
        adapter.fetch_tenders(limit=1)
    redis.expire_timers()
    assert len(adapter.fetch_tenders(limit=1)) == 1
    assert not site.requires_probe(redis)


def test_unrecognised_gos_listing_stops_other_routes_and_keeps_cursor(redis, monkeypatch):
    from worker.sources import goszakupki_by as gos

    handle = Mock(side_effect=[httpx.Response(200), httpx.Response(200, text="<html>Unknown page</html>")])
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: handle(request))
    scan = gos.GoszakupkiScan(redis, None)
    with pytest.raises(SourceBlocked, match="Unrecognised Goszakupki listing"):
        gos.fetch_tenders(scan=scan)
    scan.save()
    assert redis.get(scan.key) is None
    assert gos.guard.requires_probe(redis) and gos.guard.pause_remaining(redis) == 3600
    assert not guard.requires_probe(redis)
    for operation in (gos.fetch_tender_details, gos.fetch_tender_result, gos.fetch_tender_attachments):
        with pytest.raises(SourceBlocked):
            operation(gos.BASE_URL + "/request/view/1")
    with pytest.raises(SourceBlocked):
        gos.fetch_tenders_for_searches([gos.GoszakupkiSearch(text="HVAC")])
    assert handle.call_count == 2


def test_normal_empty_page_and_unrelated_technical_failure_do_not_mark_denial(redis, monkeypatch):
    from worker.sources import goszakupki_by as gos

    empty = '<table><tbody><tr><td class="empty">Empty</td></tr></tbody></table>'
    handle = Mock(side_effect=[httpx.Response(200), httpx.Response(200, text=empty),
                               httpx.Response(200), httpx.Response(503)])
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: handle(request))
    scan = gos.GoszakupkiScan(redis, None)
    assert gos.fetch_tenders(scan=scan) == []
    with pytest.raises(httpx.HTTPStatusError):
        gos.fetch_tenders(scan=scan)
    assert not gos.guard.requires_probe(redis)


@pytest.mark.parametrize(("status", "body", "reason"), [
    (200, "<title>Login</title>", "login"),
    (200, "<title>CAPTCHA</title>", "captcha"),
    (403, "<title>Проверка безопасности</title><div class='h-captcha'>", "captcha"),
    (200, "<title>Verification</title>", "verification"),
    (403, "access denied", "403"),
    (429, "slow down", "429"),
])
def test_incident_code_is_bounded_and_only_removed_after_success(redis, status, body, reason):
    with pytest.raises(SourceBlocked):
        guard.check_response(httpx.Response(status, text=body))
    assert redis.get(guard._pending) == reason
    redis.expire_timers()
    token = guard.claim_probe()
    guard.check_response(httpx.Response(200, text="<script src='captcha.js'></script>" + LISTING))
    guard.complete_probe(token)
    assert not redis.exists(guard._pending)


def test_failed_probe_can_refine_diagnosis_without_losing_lease(redis):
    def redirect(path):
        with pytest.raises(SourceBlocked):
            guard.check_redirect(httpx.Response(303, headers={"Location": path},
                                                request=httpx.Request("GET", "https://icetrade.by/")))

    redirect("/verification?token=private")
    assert redis.get(guard._pending) == "verification"
    redis.expire_timers()
    token = guard.claim_probe()
    redirect("/captcha/image?token=private")
    assert redis.get(guard._pending) == "captcha"
    assert redis.get(guard._cooldown) == token
    assert "private" not in repr(redis.values)
