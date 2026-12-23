from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import DetailTask, SearchProfile, TenderMatch, Tender
from worker import detail_queue as queue, ingest, routing, load_control
from worker.sources import goszakupki_by as gos
from worker.source_guard import SourceBlocked

GOS = "goszakupki_by"
NOW = datetime.now(timezone.utc)
CARD = dict(title="Технологическое оборудование", external_id="55",
            url="https://goszakupki.by/request/view/55", deadline_at=NOW + timedelta(days=1))
LOTS = dict(lots=[{"number": "1", "name": "Монтаж кондиционеров"}],
            lot_inventory_complete=True, attachments=[])


@pytest.fixture
def scheduled(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8")
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "1")
    with Session(engine, autoflush=False) as session:
        session.info["queue_details"] = True
        profiles = [SearchProfile(id=i, name=str(i), keywords=["кондиционер"]) for i in [1, 8]]
        session.add_all(profiles)
        session.commit()
        redis = Mock()
        redis.exists.return_value = 0
        yield session, profiles[1], redis
    engine.dispose()


def test_deferred_lot_replay_cache_and_changed_revision(scheduled, monkeypatch):
    session, market, redis = scheduled
    listing = Mock(return_value=[dict(CARD)])
    fetch = Mock(side_effect=[SourceBlocked(), LOTS, LOTS])
    monkeypatch.setattr(gos, "fetch_dynamic_tenders", listing)
    monkeypatch.setattr(gos, "fetch_tender_details", fetch)
    metrics = Mock()
    monkeypatch.setattr(queue, "count", metrics)

    def scan():
        return ingest.ingest_goszakupki_tenders(session, profiles=[market], market_only=True)

    assert scan().matches == 0
    fetch.assert_not_called()
    session.expunge_all()
    market = session.get(SearchProfile, 8)
    queue.drain(session, redis)
    assert session.scalar(select(DetailTask)).completed_at is None
    redis.exists.return_value = 1
    queue.drain(session, redis)
    assert fetch.call_count == 1
    redis.exists.return_value = 0
    queue.drain(session, redis)
    metrics.assert_any_call(GOS, "lot_only_match", 1)
    assert [m.profile_id for m in session.scalars(select(TenderMatch))] == [8]
    listing.return_value[0].update(search="a", search_text="кондиционер", search_regions=["2"])
    assert scan().matches == 1
    queue.drain(session, redis)
    assert fetch.call_count == 2
    assert session.scalar(select(Tender)).raw_data["search_regions"] == ["2"]
    listing.return_value[0]["title"] += " (изменение)"
    scan()
    queue.drain(session, redis)
    assert fetch.call_count == 3


def test_global_ambiguous_and_targeted_outside_title_filter_survive(scheduled, monkeypatch):
    session, market, redis = scheduled
    items = [CARD, dict(CARD, external_id="56", title="Мебель", url=CARD["url"][:-1] + "6")]
    monkeypatch.setattr(ingest, "fetch_tenders", Mock(return_value=items))
    monkeypatch.setattr(gos, "fetch_dynamic_tenders", Mock(return_value=[items[1]]))
    monkeypatch.setattr(gos, "fetch_tender_details", Mock(return_value=LOTS))
    ingest.ingest_goszakupki_tenders(session)
    routing.run_local_profile_routing(session)
    assert session.query(DetailTask).count() == 1
    ingest.ingest_goszakupki_tenders(session, profiles=[market], market_only=True)
    assert session.query(DetailTask).count() == 2
    queue.drain(session, redis)
    assert session.query(TenderMatch).count() == 2


def test_blank_and_partial_details_do_not_complete_or_lose_evidence(scheduled, monkeypatch):
    session, market, redis = scheduled
    monkeypatch.setattr(gos, "fetch_dynamic_tenders", Mock(return_value=[CARD]))
    monkeypatch.setattr(gos, "fetch_tender_details", Mock(side_effect=[
        gos.details_with_files("<html></html>", CARD["url"]), dict(LOTS, lot_inventory_complete=False)]))
    ingest.ingest_goszakupki_tenders(session, profiles=[market], market_only=True)
    queue.drain(session, redis)
    task = session.scalar(select(DetailTask))
    assert task.completed_at is None and task.attempts == 1
    task.ready_at = NOW
    session.commit()
    queue.drain(session, redis)
    assert task.completed_at is None and task.attempts == 2
    assert session.scalar(select(TenderMatch)).profile_id == 8


def test_priority_and_oldest_slot_and_rollback(scheduled, monkeypatch):
    session, market, redis = scheduled
    source = ingest.get_or_create_source(session, GOS, "Gos", gos.BASE_URL)
    for i in range(7):
        tender, _ = ingest.upsert_tender(session, source, dict(CARD, external_id=str(i)))
        queue.schedule(session, tender, GOS, int(i > 1))
    session.commit()
    assert queue._batch(session, GOS, NOW + timedelta(minutes=5)) == [3, 4, 1]
    tender, _ = ingest.upsert_tender(session, source, dict(CARD, external_id="99"))
    queue.schedule(session, tender, GOS, 1)
    session.rollback()
    assert session.query(DetailTask).count() == 7
    monkeypatch.setattr(queue, "has_capacity", lambda _: False)
    queue.drain(session, redis)
    assert all(not t.attempts for t in session.scalars(select(DetailTask)))


def test_combined_traffic_admission_reserves_maintenance(monkeypatch):
    redis = Mock()
    monkeypatch.setenv("REDIS_URL", "redis://unused")
    monkeypatch.setattr(load_control, "_redis", lambda: redis)
    redis.mget.return_value = [b"6", b"2", None, None, None, None]
    assert not load_control.has_capacity(GOS)
    assert load_control.has_capacity(GOS, maintenance=True)
    redis.mget.return_value = [b"12"]
    assert not load_control.has_capacity(GOS, maintenance=True)


def test_control_sample_finds_unexpected_lot(scheduled, monkeypatch):
    from hashlib import sha256
    session, market, redis = scheduled
    ident = next(str(i) for i in range(1, 10000)
                 if int(sha256(f"{GOS}:{i}".encode()).hexdigest(), 16) % 100 == 0)
    source = ingest.get_or_create_source(session, GOS, "Gos", gos.BASE_URL)
    card, _ = ingest.upsert_tender(session, source, dict(CARD, external_id=ident, title="Комплект"))
    queue.schedule(session, card, GOS, 0)
    session.commit()
    assert session.scalar(select(DetailTask)).priority == 3
    metrics = Mock()
    monkeypatch.setattr(queue, "count", metrics)
    monkeypatch.setattr(gos, "fetch_tender_details", Mock(return_value=LOTS))
    queue.drain(session, redis)
    metrics.assert_any_call(GOS, "sample_matched")
    assert session.scalar(select(TenderMatch)).profile_id == market.id


def test_ai_reuses_only_exact_public_original(tmp_path, monkeypatch):
    from worker import document_transport
    monkeypatch.setenv("DOCUMENT_CACHE_DIR", str(tmp_path))
    url = "https://goszakupki.by/request/get-file/55?c=detail&f=1&download=1"
    fetch = Mock(side_effect=lambda *a, **k: (data for data in [b"content"]))
    monkeypatch.setattr(document_transport, "download_document", fetch)
    path = tmp_path / "file.pdf"
    for _ in range(2):
        ingest._original_for_analysis(CARD["url"], "file.pdf", url, path)
        assert path.read_bytes() == b"content"
    fetch.assert_called_once()


def test_profile_denial_keeps_valid_pages_and_retries_failed_query():
    from worker.sources.icetrade_by import IcetradeScan

    class Progress(dict):
        set = dict.__setitem__

    redis = Progress()
    profile = SearchProfile(id=8, name="market")
    scan = IcetradeScan(redis, [profile])

    def page(term, number):
        if term == "b":
            raise SourceBlocked()
        return [CARD], False

    assert scan.collect(["a", "b", "c"], page, limit=60, balanced=True) == [CARD]
    assert scan.interrupted and not redis
    scan.save()
    retry = IcetradeScan(redis, [profile])
    fetch = Mock(return_value=([], False))
    retry.collect(["a", "b", "c"], fetch, limit=60, balanced=True)
    assert fetch.call_args_list[0].args == ("b", 1)


def test_no_protocol_backoff_and_source_pause_are_independent(scheduled, monkeypatch):
    session, _, redis = scheduled
    session.info["results_redis"] = redis
    redis.get.return_value = None
    source = ingest.get_or_create_source(session, GOS, "Gos", gos.BASE_URL)
    card, _ = ingest.upsert_tender(session, source, CARD)
    card.deadline_at = NOW - timedelta(hours=1)
    session.add(TenderMatch(tender=card, profile_id=1))
    session.commit()
    fetch = Mock(return_value=None)
    monkeypatch.setattr(gos, "fetch_tender_result", fetch)
    redis.exists.return_value = 1
    ingest.check_results_for_active_tenders(session)
    fetch.assert_not_called()
    redis.set.assert_not_called()
    redis.exists.return_value = 0
    ingest.check_results_for_active_tenders(session)
    redis.set.assert_called_once_with(f"belzakupki:results:missing:{card.id}", "1", ex=21600)
    redis.get.return_value = b"1"
    ingest.check_results_for_active_tenders(session)
    fetch.assert_called_once()
