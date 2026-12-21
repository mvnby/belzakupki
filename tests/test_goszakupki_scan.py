from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import Tender
from worker import ingest
from worker.source_guard import SourceBlocked
from worker.sources import goszakupki_by as gos


class Progress(dict):
    def set(self, key, value, nx=False):
        if not nx or key not in self:
            self[key] = value


@pytest.fixture
def upstream(monkeypatch):
    client = httpx.Client
    handle = Mock()
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    redis = MagicMock()
    redis.exists.return_value = 0
    redis.get.return_value = b"token"
    monkeypatch.setattr("worker.source_guard._redis", lambda: redis)
    return handle


def listing(ids, page):
    offset = (page - 1) * 20
    rows = "".join(
        f'<tr data-key="{i}"><td>{i}</td><td>Customer<a href="/request/view/{i}">Lot {i}</a></td></tr>'
        for i in ids[offset:offset+20]
    ) or '<tr><td><div class="empty">Ничего не найдено.</div></td></tr>'
    more = '<li class="next"><a href="?page=2">»</a></li>' if len(ids) > offset + 20 else ""
    return f'<table><tbody>{rows}</tbody></table><ul class="pagination"><li class="active">{page}</li>{more}</ul>'


def serve(upstream, feed):
    requests = []

    def respond(request):
        if request.url.path == "/":
            return httpx.Response(200, text="home")
        query = request.url.params
        term = query.get("TendersSearch[text]")
        page = int(query.get("page", 1))
        requests.append((term, page))
        return httpx.Response(200, text=listing(feed[term], page))

    upstream.side_effect = respond
    return requests


def test_scheduled_feed_persists_over_twenty_notices_and_replays_idempotently(upstream):
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    redis = Progress()
    requests = serve(upstream, {None: list(range(1, 49))})
    with Session(db) as session:
        scan = gos.GoszakupkiScan(redis, None)
        first = ingest.ingest_goszakupki_tenders(session, scan=scan)
        assert first.created == 48 and not redis
        scan.save()
        repeat = ingest.ingest_goszakupki_tenders(session, scan=gos.GoszakupkiScan(redis, None))
        assert repeat.created == 0
        assert len(session.scalars(select(Tender)).all()) == 48
    assert requests == [(None, 1), (None, 2), (None, 3), (None, 1)]


def test_burst_resumes_after_commit_and_does_not_skip_on_retry(upstream):
    redis = Progress()
    feed = {None: list(range(1, 241))}
    requests = serve(upstream, feed)
    scan = gos.GoszakupkiScan(redis, None)
    # Older, unfiltered listings are our boundary. Current profile hits are not.
    scan.seed_feed(lambda: [
        *[(str(i), {"search": "text=HVAC"}) for i in range(1, 21)],
        *[(str(i), {"search": None}) for i in range(151, 171)],
    ])
    first = gos.fetch_tenders(scan=scan)
    assert len(first) == 120
    retry = gos.GoszakupkiScan(redis, None)
    assert gos.fetch_tenders(scan=retry) == first
    retry.save()
    feed[None].insert(0, 999)
    resume = gos.GoszakupkiScan(redis, None)
    rest = gos.fetch_tenders(scan=resume)
    assert rest[0]["external_id"] == "999"
    assert {row["external_id"] for row in first + rest} == {"999", *(str(i) for i in range(1, 160))}
    assert [p for _, p in requests] == [*range(1, 7), *range(1, 7), 1, 6, 7, 8]
    resume.save()
    assert len(gos.fetch_tenders(scan=gos.GoszakupkiScan(redis, None))) == 20
    assert requests[-1] == (None, 1)


def test_profile_terms_rotate_at_page_boundaries_and_keep_separate_scopes(upstream):
    redis = Progress()
    words = ["a", "b", "c", "d"]
    profiles = [SimpleNamespace(tenant_id=1, id=1, keywords=words, regions=[], categories=[])]
    requests = serve(upstream, {w: list(range(100*n, 100*n+25)) for n, w in enumerate(words, 1)})
    seen = set()
    for _ in range(3):
        scan = gos.GoszakupkiScan(redis, profiles, market_only=True)
        page = gos.fetch_dynamic_tenders(profiles, scan=scan, balanced=True)
        assert len(page) <= 60
        seen.update(row["external_id"] for row in page)
        scan.save()
    assert len(seen) == 100
    assert requests[:4] == [(word, 1) for word in words]
    assert gos.GoszakupkiScan(redis, profiles).key not in redis
    assert gos.GoszakupkiScan(redis, None).key not in redis


def test_page_overlap_counts_unique_ids_and_preserves_filters(upstream):
    ids = list(range(1, 21)) + list(range(18, 38))
    requests = serve(upstream, {"hvac": ids})
    term = gos.GoszakupkiSearch(text="hvac", regions=("2",))
    rows = gos.fetch_tenders_for_searches([term], scan=gos.GoszakupkiScan(Progress(), []))
    assert len(rows) == 37
    assert requests == [("hvac", 1), ("hvac", 2)]
    assert all(call.args[0].url.params["TendersSearch[region][]"] == "2"
               for call in upstream.call_args_list[1:])


@pytest.mark.parametrize("bad_html", [
    "<html>Missing table</html>",
    listing(list(range(1, 22)), 1),
    listing(list(range(1, 22)), 2).replace("href=", "broken="),
])
def test_malformed_or_repeated_page_cannot_advance_progress(upstream, bad_html):
    upstream.side_effect = [
        httpx.Response(200), httpx.Response(200, text=listing(list(range(1, 22)), 1)),
        httpx.Response(200, text=bad_html),
    ]
    db = Progress()
    scan = gos.GoszakupkiScan(db, None)
    with pytest.raises(RuntimeError, match="Goszakupki"):
        gos.fetch_tenders(scan=scan)
    scan.save()
    assert not db


@pytest.mark.parametrize("fetch", [
    gos.fetch_tender_details, gos.fetch_tender_result, gos.fetch_tender_attachments,
    lambda url: gos.fetch_tender_html(url, max_page_bytes=4096),
    lambda _: gos.fetch_tenders_for_searches([gos.GoszakupkiSearch(text="hvac")]),
])
def test_suspended_site_never_warms_up_or_fetches_details(upstream, monkeypatch, fetch):
    monkeypatch.setattr(gos.guard, "ensure_available", Mock(side_effect=SourceBlocked()))
    with pytest.raises(SourceBlocked):
        fetch(gos.BASE_URL + "/request/view/1")
    upstream.assert_not_called()


@pytest.mark.parametrize("status", [200, 302, 403, 503])
def test_global_probe_reuses_guest_session_and_only_reopens_for_valid_results(upstream, monkeypatch, status):
    monkeypatch.setenv("GOSZAKUPKI_COOKIE", "personal=must-not-be-sent")
    monkeypatch.setattr(gos.guard, "claim_probe", lambda: b"token")
    complete = Mock()
    monkeypatch.setattr(gos.guard, "complete_probe", complete)
    upstream.side_effect = [
        httpx.Response(200, text="home", headers={"Set-Cookie": "guest=example; Path=/; Secure"}),
        httpx.Response(status, text=listing([1], 1), headers={"Location": "/site/login"}),
    ]
    if status == 200:
        assert gos.fetch_tenders(limit=1)[0]["external_id"] == "1"
        complete.assert_called_once_with(b"token")
    else:
        with pytest.raises(SourceBlocked):
            gos.fetch_tenders(limit=1)
        complete.assert_not_called()
    assert [str(call.args[0].url) for call in upstream.call_args_list] == [gos.BASE_URL, gos.URL]
    assert "cookie" not in upstream.call_args_list[0].args[0].headers
    assert upstream.call_args.args[0].headers["cookie"] == "guest=example"


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "/site/login"}),
    httpx.Response(403), httpx.Response(429), httpx.Response(503), httpx.Response(204),
    httpx.Response(200, text="<title>Verification</title>"),
    httpx.Response(200, text="<title>Вход в систему</title>"),
    httpx.Response(200, text="<title>CAPTCHA</title>"),
    httpx.ReadTimeout("timeout"),
])
def test_probe_stops_at_failed_guest_session(upstream, monkeypatch, response):
    monkeypatch.setattr(gos.guard, "claim_probe", lambda: b"token")
    complete = Mock()
    monkeypatch.setattr(gos.guard, "complete_probe", complete)
    upstream.side_effect = [response]
    with pytest.raises(SourceBlocked):
        gos.fetch_tenders(limit=1)
    complete.assert_not_called()
    upstream.assert_called_once()
    assert str(upstream.call_args.args[0].url) == gos.BASE_URL


def test_streamed_verification_page_is_not_returned_as_a_document(upstream):
    upstream.side_effect = [
        httpx.Response(200, stream=httpx.ByteStream(b"home")),
        httpx.Response(200, stream=httpx.ByteStream(b"<title>Verification</title>")),
    ]
    with pytest.raises(SourceBlocked):
        gos.fetch_tender_html(gos.BASE_URL + "/request/view/1", max_page_bytes=8192)


def test_protocol_request_detects_denial_after_a_successful_card(upstream):
    upstream.side_effect = [
        httpx.Response(200), httpx.Response(200, text='<a href="/protocol/1">result</a>'),
        httpx.Response(403),
    ]
    with pytest.raises(SourceBlocked):
        gos.fetch_tender_result(gos.BASE_URL + "/request/view/1")
    assert upstream.call_count == 3


def test_invalid_successful_probe_does_not_reopen(upstream, monkeypatch):
    monkeypatch.setattr(gos.guard, "claim_probe", lambda: b"token")
    complete = Mock()
    monkeypatch.setattr(gos.guard, "complete_probe", complete)
    upstream.side_effect = [
        httpx.Response(200, text="home"),
        httpx.Response(200, text=listing([1], 1).replace("/request/view/1", "/site/login")),
    ]
    with pytest.raises(SourceBlocked):
        gos.fetch_tenders(limit=1)
    complete.assert_not_called()
    assert upstream.call_count == 2


def test_fresh_globally_collected_rows_are_the_only_bootstrap_boundary(upstream):
    from datetime import datetime, timedelta, timezone

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    requests = serve(upstream, {None: list(range(1, 181))})
    redis = Progress()
    with Session(engine) as session:
        source = ingest.get_or_create_source(session, ingest.SOURCE_CODE, ingest.SOURCE_NAME, ingest.BASE_URL)
        now = datetime.now(timezone.utc)
        for i, dt, search in [
            (1, now - timedelta(days=2), None),
            (2, now - timedelta(days=2), None),
            (3, now - timedelta(days=2), None),
            (11, now, "text=hvac"), (12, now, "text=hvac"), (13, now, "text=hvac"),
            (132, now, None), (133, now, None), (134, now, None),
        ]:
            session.add(Tender(source_id=source.id, external_id=str(i), created_at=dt,
                               url=f"{gos.BASE_URL}/request/view/{i}", title="lot", raw_data={"search": search}))
        session.commit()
        for _ in range(2):
            scan = gos.GoszakupkiScan(redis, None)
            ingest.ingest_goszakupki_tenders(session, scan=scan)
            scan.save()
    assert [p for _, p in requests] == [1, 2, 3, 4, 5, 6, 1, 6, 7]


def test_feed_overlap_after_an_earlier_listing_is_removed(upstream):
    redis = Progress()
    feed = {None: list(range(1, 201))}
    serve(upstream, feed)
    scan = gos.GoszakupkiScan(redis, None)
    scan.seed_feed(lambda: [(str(i), {"search": None}) for i in range(151, 171)])
    gos.fetch_tenders(scan=scan)
    scan.save()
    feed[None].pop(0)
    resumed = gos.fetch_tenders(scan=gos.GoszakupkiScan(redis, None))
    assert "121" in {row["external_id"] for row in resumed}


def _pending_feed(redis, page=39):
    import json
    from hashlib import sha256

    scan = gos.GoszakupkiScan(redis, None)
    # A v1 cursor saved by an earlier release, well behind the latest listings.
    state = {"anchor": [str(i) for i in range(851, 871)],
             "head": [str(i) for i in range(1, 21)], "page": page, "overlap": []}
    redis.set(scan.key, json.dumps({"queries": {sha256(b"None").hexdigest(): state}, "next": 0}))
    return scan


def _feed_state(scan):
    return next(iter(scan.progress["queries"].values()))


def test_deep_feed_prioritizes_new_pages_and_advances_despite_continuous_arrivals(upstream):
    redis = Progress()
    scan = _pending_feed(redis)
    feed = {None: list(range(1, 1001))}
    requests = serve(upstream, feed)
    for n in range(3):
        new = list(range(2000 + 50 * n, 2050 + 50 * n))
        feed[None][:0] = new
        requests.clear()
        rows = gos.fetch_tenders(scan=scan)
        assert [row["external_id"] for row in rows[:50]] == list(map(str, new))
        start = 38 + 2 * n
        assert [p for _, p in requests] == [1, 2, 3, start, start + 1, start + 2]
        assert _feed_state(scan)["page"] == start + 3
        assert _feed_state(scan)["anchor"][0] == "851"
        assert _feed_state(scan)["head"][0] == str(new[0])
        assert len(rows) == len({row["external_id"] for row in rows}) == 120
        scan.save()
        scan = gos.GoszakupkiScan(redis, None)


def test_fresh_gap_keeps_old_head_until_missing_middle_can_be_read(upstream, monkeypatch):
    from worker.sources import goszakupki_scan as scans

    redis = Progress()
    scan = _pending_feed(redis)
    feed = {None: [*range(2000, 2080), *range(1, 1001)]}
    requests = serve(upstream, feed)
    warn = Mock()
    monkeypatch.setattr(scans.logger, "warning", warn)
    first = gos.fetch_tenders(scan=scan)
    assert [p for _, p in requests] == [1, 2, 3, 38, 39, 40]
    assert _feed_state(scan)["head"][0] == "1"
    assert "last_gap" not in scan.progress
    assert "fresh gap after 3 pages" in warn.call_args.args[0].format(*warn.call_args.args[1:])
    # Simulate a failed commit. Nothing was persisted, so the exact batch replays.
    scan = gos.GoszakupkiScan(redis, None)
    assert gos.fetch_tenders(scan=scan) == first
    scan.save()
    collected = {row["external_id"] for row in first}
    for _ in range(5):
        requests.clear()
        scan = gos.GoszakupkiScan(redis, None)
        collected.update(row["external_id"] for row in gos.fetch_tenders(scan=scan))
        assert len(requests) <= 6
        assert "last_gap" not in scan.progress
        scan.save()
    assert {str(i) for i in range(2000, 2080)} <= collected
    assert {str(i) for i in range(761, 851)} <= collected
    assert _feed_state(scan)["anchor"][0] == "2000"


def test_depth_loss_is_bounded_and_last_gap_survives_normal_scans(upstream, monkeypatch):
    import json
    from worker.sources import goszakupki_scan as scans

    redis = Progress()
    scan = _pending_feed(redis, page=59)
    feed = {None: [*range(1, 800), *range(1001, 1801)]}
    requests = serve(upstream, feed)
    warn = Mock()
    monkeypatch.setattr(scans.logger, "warning", warn)
    monkeypatch.setattr(scans, "time", SimpleNamespace(time=lambda: 1780000000.75))
    gos.fetch_tenders(scan=scan)
    assert [p for _, p in requests] == [1, 58, 59, 60]
    assert "page" not in _feed_state(scan)
    assert "last_gap" not in json.loads(redis[scan.key])
    assert "lost overlap after 60 pages" in warn.call_args.args[0].format(*warn.call_args.args[1:])
    scan.save()
    assert json.loads(redis[scan.key])["last_gap"] == 1780000000
    requests.clear()
    resumed = gos.GoszakupkiScan(redis, None)
    gos.fetch_tenders(scan=resumed)
    assert requests == [(None, 1)]
    resumed.save()
    assert json.loads(redis[scan.key])["last_gap"] == 1780000000
    warn.assert_called_once()


def test_failure_during_fresh_pages_cannot_advance_tail_or_head(upstream):
    redis = Progress()
    scan = _pending_feed(redis)
    before = dict(redis)
    fresh = list(range(2000, 2080))
    upstream.side_effect = [
        httpx.Response(200), httpx.Response(200, text=listing(fresh, 1)), httpx.Response(429),
    ]
    with pytest.raises(SourceBlocked):
        gos.fetch_tenders(scan=scan)
    scan.save()
    assert redis == before
    assert upstream.call_count == 3


def test_shortened_listing_keeps_only_the_actual_first_page_as_anchor(upstream):
    redis = Progress()
    scan = _pending_feed(redis)
    requests = serve(upstream, {None: list(range(2000, 2025))})
    assert len(gos.fetch_tenders(scan=scan)) == 25
    assert [p for _, p in requests] == [1, 2]
    assert _feed_state(scan) == {"anchor": list(map(str, range(2000, 2020)))}
    assert "last_gap" not in scan.progress


def test_repeated_fresh_page_cannot_be_checkpointed(upstream):
    redis = Progress()
    scan = _pending_feed(redis)
    before = dict(redis)
    serve(upstream, {None: list(range(2000, 2020)) * 3})
    with pytest.raises(RuntimeError, match="same page twice"):
        gos.fetch_tenders(scan=scan)
    scan.save()
    assert redis == before


def test_two_fresh_pages_leave_four_for_tail_and_never_truncate_results(upstream):
    redis = Progress()
    scan = _pending_feed(redis)
    requests = serve(upstream, {None: [*range(2000, 2035), *range(1, 1001)]})
    rows = gos.fetch_tenders(scan=scan)
    assert [p for _, p in requests] == [1, 2, 38, 39, 40, 41]
    assert len(rows) == 120
    assert _feed_state(scan)["page"] == 42
    assert _feed_state(scan)["head"][0] == "2000"
