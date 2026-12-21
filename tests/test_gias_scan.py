import json
from unittest.mock import Mock

import httpx
import pytest

from worker.sources import gias_by as gias
from worker.sources.goszakupki_scan import GoszakupkiScan


class Progress(dict):
    def set(self, key, value):
        self[key] = value


@pytest.fixture
def upstream(monkeypatch):
    client = httpx.Client
    handle = Mock()
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    return handle


def serve(upstream, ids, *, detail=None):
    pages, details = [], []

    def respond(request):
        assert request.extensions["timeout"]["read"] == 6
        if request.method == "POST":
            assert str(request.url) == gias.SEARCH_API_URL
            payload = json.loads(request.content)
            index = payload["page"]
            assert payload == {"page": index, "pageSize": 20, "sortField": "dtCreate", "sortOrder": "DESC"}
            pages.append(index)
            offset = index * 20
            return httpx.Response(200, json={
                "number": index,
                "totalElements": len(ids),
                "content": [{"purchaseGiasId": i, "title": f"Notice {i}"} for i in ids[offset:offset+20]],
            })
        assert request.method == "GET"
        external_id = request.url.path.rsplit("/", 1)[-1]
        assert str(request.url) == f"{gias.DETAIL_API_URL}/{external_id}"
        details.append(external_id)
        if detail is not None:
            return detail(external_id)
        return httpx.Response(200, json={"purchaseGiasId": external_id, "title": f"Detail {external_id}"})

    upstream.side_effect = respond
    return pages, details


def test_scan_deduplicates_before_detail_and_saves_only_after_caller_commit(upstream):
    redis = Progress()
    gos_key = GoszakupkiScan(redis, None).key
    redis[gos_key] = "independent"
    pages, details = serve(upstream, [*range(1, 21), *range(19, 39)])
    scan = gias.GiasScan(redis)
    rows = gias.fetch_tenders(limit=120, scan=scan)
    assert pages == [0, 1]
    assert details == [str(i) for i in range(1, 39)]
    assert [row["external_id"] for row in rows] == details
    assert all(row["gias_detail_complete"] and not row["lot_inventory_complete"] for row in rows)
    assert redis == {gos_key: "independent"}
    retry = gias.GiasScan(redis)
    assert gias.fetch_tenders(limit=120, scan=retry) == rows
    retry.save()
    assert redis[gos_key] == "independent"
    assert len(gias.fetch_tenders(limit=120, scan=gias.GiasScan(redis))) == 20
    assert pages == [0, 1, 0, 1, 0]


def test_burst_resumes_overlapping_old_offsets_and_includes_new_head(upstream):
    redis = Progress()
    ids = list(range(151, 301))
    pages, details = serve(upstream, ids)
    scan = gias.GiasScan(redis)
    assert len(gias.fetch_tenders(scan=scan)) == 120
    scan.save()
    assert pages == list(range(6))
    ids[:0] = range(1, 151)
    scan = gias.GiasScan(redis)
    first = gias.fetch_tenders(limit=120, scan=scan)
    assert len(first) == 120
    scan.save()
    ids.insert(0, 500)
    pages.clear()
    details.clear()
    scan = gias.GiasScan(redis)
    rest = gias.fetch_tenders(limit=120, scan=scan)
    assert pages == [0, 5, 6, 7]
    assert len(details) == len(set(details)) == len(rest)
    assert rest[0]["external_id"] == "500"
    assert {row["external_id"] for row in first + rest} == {"500", *(str(i) for i in range(1, 160))}
    scan.save()
    assert len(gias.fetch_tenders(scan=gias.GiasScan(redis))) == 20


@pytest.mark.parametrize("bad_page", [
    {"content": [{"purchaseGiasId": i} for i in range(1, 21)]},
    {"content": [{"title": "Missing identity"}]},
    {"content": [{"purchaseGiasId": 21}], "last": False},
    {"content": [{"purchaseGiasId": 21}], "number": 0},
    {"content": None},
])
def test_bad_pages_do_not_save_progress_or_issue_detail_requests(upstream, bad_page):
    redis = Progress()
    scan = gias.GiasScan(redis)
    upstream.side_effect = [
        httpx.Response(200, json={"content": [{"purchaseGiasId": i} for i in range(1, 21)]}),
        httpx.Response(200, json=bad_page),
    ]
    with pytest.raises((RuntimeError, ValueError), match="GIAS"):
        gias.fetch_tenders(scan=scan)
    scan.save()
    assert not redis
    assert upstream.call_count == 2


@pytest.mark.parametrize(("status", "count"), [(403, 1), (429, 1), (503, 3)])
def test_detail_outage_retains_search_rows_and_limits_load(upstream, status, count):
    _, details = serve(upstream, list(range(1, 26)), detail=lambda _: httpx.Response(status))
    rows = gias.fetch_tenders(limit=120, scan=gias.GiasScan(Progress()))
    assert len(rows) == 25
    assert len(details) == count
    assert all(not row["gias_detail_complete"] and row["title"].startswith("Notice ") for row in rows)


@pytest.mark.parametrize("identity", ["123", "fee63844-3327-4288-b053-02a33d567001"])
def test_targeted_detail_is_exact_mapped_and_does_not_follow_redirects(upstream, identity):
    upstream.side_effect = [
        httpx.Response(200, json={"purchaseGiasId": identity, "title": "Verified", "auctionUrl": "auction"}),
        httpx.Response(200, json={"purchaseGiasId": "456"}),
        httpx.Response(302, headers={"Location": "https://example.test/"}),
        httpx.ReadTimeout("timeout"),
    ]
    result = gias.fetch_detail(identity)
    assert result["external_id"] == identity and result["gias_detail_complete"]
    assert result["raw_data"]["auctionUrl"] == "auction"
    assert not result["lot_inventory_complete"]
    with pytest.raises(ValueError, match="identify"):
        gias.fetch_detail(identity)
    with pytest.raises(httpx.HTTPStatusError):
        gias.fetch_detail(identity)
    with pytest.raises(httpx.ReadTimeout):
        gias.fetch_detail(identity)
    assert upstream.call_count == 4
    for call in upstream.call_args_list:
        req = call.args[0]
        assert str(req.url) == f"{gias.DETAIL_API_URL}/{identity}"
        assert req.extensions["timeout"]["read"] == 6


@pytest.mark.parametrize("identity", ["", "../123", "123?test=1", "-1", "123/456", "foo", "a" * 36])
def test_invalid_targeted_identity_never_requests_an_upstream_page(upstream, identity):
    with pytest.raises(ValueError):
        gias.fetch_detail(identity)
    upstream.assert_not_called()


def test_detail_for_another_purchase_cannot_override_the_search_row():
    listing = {"purchaseGiasId": 123, "title": "Listed"}
    other = {"purchaseGiasId": 234, "title": "Unrelated"}
    mapped = gias.map_gias_tender(listing, other)
    assert not mapped["gias_detail_complete"]
    assert mapped["title"] == "Listed" and mapped["external_id"] == "123"


def test_scheduled_global_retry_after_db_rollback_replays_the_same_boundary(upstream, monkeypatch):
    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session

    from belzakupki_db.base import Base
    from belzakupki_db.models import Tender
    from worker import tasks

    redis = Progress()
    pages, _ = serve(upstream, list(range(1, 25)))
    job = Mock(meta={"completed_sources": ["goszakupki_by", "icetrade_by", "butb_by"]})
    monkeypatch.setattr(tasks, "get_current_job", lambda: job)
    monkeypatch.setattr(tasks, "get_redis", lambda: redis)
    monkeypatch.setattr(tasks, "record_search", Mock())
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        with monkeypatch.context() as m:
            m.setattr(session, "commit", Mock(side_effect=RuntimeError("commit failed")))
            failures, _ = tasks._ingest_sources(session, profiles=None)
        assert failures and not redis and not session.scalar(select(func.count(Tender.id)))
        assert tasks._ingest_sources(session, profiles=None) == ([], False)
        assert session.scalar(select(func.count(Tender.id))) == 24
        assert gias.GiasScan(redis).key in redis
        assert pages == [0, 1, 0, 1]
    engine.dispose()


def test_gias_prioritizes_three_fresh_pages_and_records_depth_loss(upstream):
    redis = Progress()
    scan = gias.GiasScan(redis)
    ids = list(range(1, 1900))
    pages, details = serve(upstream, ids)
    gias.fetch_tenders(limit=120, scan=scan)
    scan.save()
    state = next(iter(scan.progress["queries"].values()))
    state.update(head=state["anchor"], page=59, anchor=["removed"])
    scan.save()
    ids[:0] = range(2000, 2050)
    pages.clear()
    details.clear()
    again = gias.GiasScan(redis)
    rows = gias.fetch_tenders(limit=120, scan=again)
    assert pages == [0, 1, 2, 57, 58, 59]
    assert [r["external_id"] for r in rows[:50]] == list(map(str, range(2000, 2050)))
    assert len(details) == 120
    assert "last_gap" not in json.loads(redis[again.key])
    again.save()
    assert json.loads(redis[again.key])["last_gap"] > 0
