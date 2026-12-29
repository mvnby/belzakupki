from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import SearchProfile, TenderMatch, TenderSource, Tender
from tests.test_source_guard import MemoryRedis
from worker import ingest, routing, tasks
from worker.source_guard import SourceBlocked
from worker.sources import gias_by, butb_by, goszakupki_by, icetrade_by
from worker.vitebsk_pilot import TERMS, RegionalScan, shared_profile


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setenv("VITEBSK_PILOT", "true")
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "1")
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8")
    redis = MemoryRedis()
    redis.hset = Mock()
    monkeypatch.setattr(tasks, "get_redis", lambda: redis)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([SearchProfile(id=i, name=str(i), regions=regions,
                                  keywords=["кондиционер"] if i == 1 else ["кондиционер", "кондиционирование"],
                                  negative_keywords=["автомобильный кондиционер"])
                    for i, regions in [(1, ["2"]), (8, [])]])
        db.commit()
        yield db, redis
    engine.dispose()


def test_shared_regional_ingestion_and_routing(pilot, monkeypatch):
    db, redis = pilot
    assert shared_profile(1) and shared_profile(8) and not shared_profile(6)
    calls = []

    def registry(profiles, **kw):
        assert kw["vitebsk_pilot"] and profiles[0].regions == ["2"]
        calls.append("registry")
        return []

    def dynamic(profiles, *, limit, balanced, scan):
        calls.append(scan.source)
        assert balanced and limit == 60 and profiles[0].keywords == list(TERMS[:3])
        def read(query, page):
            assert query.regions == ("2",) and page == 1
            if scan.source == "icetrade_by":
                raise SourceBlocked()
            return [dict(external_id="42", title="Обслуживание систем кондиционирования",
                         url="https://goszakupki.by/request/view/42", search_regions=["2"])], False
        return scan.collect(goszakupki_by.build_dynamic_searches(profiles), read, limit=limit, balanced=True)

    for site in [gias_by, butb_by]:
        monkeypatch.setattr(site, "fetch_market_tenders", registry)
    for site in [goszakupki_by, icetrade_by]:
        monkeypatch.setattr(site, "fetch_dynamic_tenders", dynamic)
    assert tasks._ingest_sources(db, profiles=None) == ([], True)
    assert calls == ["goszakupki_by", "registry", "icetrade_by", "registry"]
    assert RegionalScan(redis, "goszakupki_by").start == 3
    assert RegionalScan(redis, "icetrade_by").start == 0
    assert routing.run_local_profile_routing(db) == 2
    assert set(db.scalars(select(TenderMatch.profile_id))) == {1, 8}
    for title, region in [("Кондиционер", "1"), ("Автомобильный кондиционер", "2")]:
        row = Tender(title=title, raw_data={"region": region})
        assert list(ingest.matching_profiles(row, [db.get(SearchProfile, 1)], market_scan=False)) == []


@pytest.mark.parametrize("failure", [None, RuntimeError, SourceBlocked])
def test_continuation_does_not_skip_displaced_term(failure):
    redis = MemoryRedis()
    scan = RegionalScan(redis, "goszakupki_by")
    calls = []

    def read(q, page):
        calls.append((q.text, page))
        if page > 1 and failure:
            raise failure()
        return [dict(external_id=q.text)], page == 1
    rows = scan.collect(goszakupki_by.build_dynamic_searches(scan.profiles()), read, limit=60, balanced=True)
    assert calls == [(TERMS[0], 1), (TERMS[1], 1), (TERMS[0], 2)]
    assert len(rows) == 2
    assert scan.interrupted == (failure is SourceBlocked)
    assert scan.incomplete == (failure is RuntimeError)
    assert not redis.get(scan.key)
    scan.save()
    assert RegionalScan(redis, scan.source).terms[0] == TERMS[2]


@pytest.mark.parametrize("city", ["Орша", "Полоцк", "Новополоцк"])
def test_city_in_location_and_changed_lots(pilot, city):
    db, _ = pilot
    data = {"purchaseGiasId": "123", "title": "Монтаж кондиционеров",
            "stateName": "Подача предложений", "organizator": {"location": f"г. {city}, ул. Минская"}}
    item = gias_by.map_gias_tender(data)
    assert gias_by._eligible_vitebsk(item, ["кондиционер"])
    source = TenderSource(name="GIAS", code="gias_by", base_url="https://gias.by")
    db.add(source)
    db.flush()
    tender, _ = ingest.upsert_tender(db, source, item)
    tender.is_matched_checked = True
    db.flush()
    ingest.upsert_tender(db, source, {**item, "lots": [{"name": "Монтаж кондиционеров"}]})
    assert not tender.is_matched_checked
