from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import DetailTask, SearchProfile, Tender, TenderMatch
from tests.test_source_guard import MemoryRedis
from worker import detail_queue as queue, ingest, routing
from worker.sources import goszakupki_by, icetrade_by
from worker.vitebsk_pilot import RegionalScan


GOS, ICE = queue.SOURCES
NOW = datetime.now(timezone.utc)
CARD = dict(title="Материалы", external_id="55", deadline_at=NOW + timedelta(days=1),
            search_regions=["2"], search_text="кондиционер", url="https://goszakupki.by/request/view/55")


@pytest.fixture
def db(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("VITEBSK_PILOT", "true")
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "1")
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        session.info["queue_details"] = True
        session.add_all([SearchProfile(id=i, name=str(i), keywords=["кондиционер"]) for i in [1, 8]])
        session.commit()
        yield session
    engine.dispose()


@pytest.mark.parametrize("code,site,collect,url", [
    (GOS, goszakupki_by, ingest.ingest_goszakupki_tenders, CARD["url"]),
    (ICE, icetrade_by, ingest.ingest_icetrade_tenders, "https://icetrade.by/tenders/all/view/55"),
])
def test_pilot_keyword_is_evidence_for_queue_only(db, monkeypatch, code, site, collect, url):
    redis = MemoryRedis()
    monkeypatch.setattr(site, "fetch_dynamic_tenders", Mock(return_value=[dict(CARD, url=url)]))
    fetch = Mock(return_value=dict(lots=[{"name": "Монтаж кондиционеров"}], lot_inventory_complete=True))
    monkeypatch.setattr(site, "fetch_tender_details", fetch)
    collect(db, scan=RegionalScan(redis, code), limit=60)
    assert routing.run_local_profile_routing(db) == 0
    assert db.scalars(select(DetailTask)).one().priority == 1
    assert not db.scalar(select(TenderMatch))
    monkeypatch.setattr(queue, "has_capacity", lambda _: False)
    queue.drain(db, redis)
    fetch.assert_not_called()
    monkeypatch.setattr(queue, "has_capacity", lambda _: True)
    queue.drain(db, redis)
    fetch.assert_called_once_with(url)
    assert db.scalars(select(TenderMatch)).one().profile_id == 8
    assert db.scalars(select(DetailTask)).one().completed_at


def test_repeated_pilot_promotes_legacy_without_resetting_retry(db, monkeypatch):
    source = ingest.get_or_create_source(db, GOS, "Гос", goszakupki_by.BASE_URL)
    card = dict(CARD, title="Поставка оборудования")
    tender, _ = ingest.upsert_tender(db, source, dict(card, search_text="оборудование"))
    revision = tender.content_hash
    routing.run_local_profile_routing(db)
    task = db.get(DetailTask, tender.id)
    assert task.priority == 2
    task.ready_at = NOW + timedelta(hours=4)
    task.attempts = 2
    db.commit()
    ready = task.ready_at
    monkeypatch.setattr(goszakupki_by, "fetch_dynamic_tenders", Mock(return_value=[card]))
    for expected in [False, True]:
        ingest.ingest_goszakupki_tenders(db, scan=RegionalScan(MemoryRedis(), GOS), limit=60)
        assert tender.is_matched_checked is expected
        routing.run_local_profile_routing(db)
        assert task.priority == 1 and task.ready_at == ready and task.attempts == 2
        assert tender.content_hash == revision and tender.raw_data["search_text"] == "кондиционер"


def test_direct_first_then_oldest_and_exact_pilot_scope(db):
    source = ingest.get_or_create_source(db, GOS, "Гос", goszakupki_by.BASE_URL)
    for i, overrides in enumerate([
        {}, {"deadline_at": NOW + timedelta(hours=1)},
        {"title": "Кондиционер"}, {"title": "Кондиционер"}, {"title": "Кондиционер"},
        {"search_regions": ["2", "1"]}, {"search_text": "мебель"}, {"search_regions": ["1"]}, {},
    ], 1):
        row = {**CARD, "external_id": str(i), **overrides}
        tender, _ = ingest.upsert_tender(db, source, row, regional_scan=i != 9)
        # Even another targeted profile's P1 must not enter the pilot.
        queue.schedule(db, tender, GOS, int(i in (3, 4, 5)), targeted=True)
    db.commit()
    now = NOW + timedelta(minutes=5)
    assert queue._batch(db, GOS, now) == [3, 4, 1]
    assert queue._offline_batch(db, MemoryRedis(), now, [3, 4, 1]) == [2, 5]
    assert queue._offline_batch(db, MemoryRedis(), now, []) == [1, 2, 3, 4, 5]
