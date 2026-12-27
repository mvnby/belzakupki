from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import SearchProfile, Tender, TenderMatch, TenderSource
from worker.ingest import upsert_tender
from worker.market_recheck import review
from worker.morphology import normalise_for_matching
from worker.scoring import score_text


def test_punctuation_and_exclusions():
    assert normalise_for_matching("43.22.12.190 10,5 VRF-20") == "43.22.12.190 10,5 vrf-20"
    assert score_text("«Вентиляции»,ремонт.", ["вентиляция"], []).score == 20
    assert not score_text("Ремонт (вентиляции).", ["ремонт"], ["вентиляция"]).score


def test_missing_matches_use_live_scoring_and_require_review(monkeypatch):
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8")
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "1")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        profile = SearchProfile(id=8, tenant_id=1, name="Market", negative_keywords=["автомобиль"],
                                keywords=["кондиционер", "сплит-система", "вентиляция", "холодильное оборудование"])
        source = TenderSource(code="goszakupki_by", base_url="https://goszakupki.by", name="Гос")
        db.add_all([profile, source])
        titles = ["Монтаж 2-х независимых фреоновых систем холодоснабжения в 2-х камерах охлаждения",
                  "Услуги по обслуживанию систем пожарной сигнализации, противодымной вентиляции, пожаротушения",
                  "Строительство", "Вентиляция автомобиля", "Вентиляция", "Вентиляция", "Спорт"]
        for i, title in enumerate(titles, 1):
            db.add(Tender(id=i, source=source, external_id=str(i), url=f"https://goszakupki.by/request/view/{i}",
                          title=title, status="closed" if i == 5 else "posted",
                          deadline_at=now - timedelta(days=1) if i == 6 else None,
                          raw_data={"lots": [{"name": "Монтаж вентиляционных систем"}]} if i == 3 else {}))
        db.commit()
        with pytest.raises(ValueError):
            review(db, 2, 8)
        report = review(db, 1, 8)
        assert [row["id"] for row in report["candidates"]] == [1, 2, 3]
        assert set(report["candidates"][0]["keywords"]) == {"холодоснабжение", "камера охлаждения", "фреоновая система"}
        assert not db.new and not db.scalar(select(TenderMatch))
        profile.min_score = 40
        db.flush()
        with pytest.raises(ValueError, match="changed"):
            review(db, 1, 8, report["digest"])
        db.rollback()
        assert review(db, 1, 8, report["digest"])["inserted"] == 3
        db.commit()
        assert review(db, 1, 8)["candidates"] == []
        assert [m.profile_id for m in db.scalars(select(TenderMatch))] == [8] * 3


@pytest.mark.parametrize("code", ["gias_by", "goszakupki_by"])
def test_listing_evidence_timestamps_are_outside_content_hash(code):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        source = TenderSource(code=code, base_url="https://goszakupki.by", name=code)
        db.add(source)
        db.flush()
        item = dict(external_id="1", title="A", url="https://goszakupki.by/request/view/1",
                    gias_detail_complete=code == "gias_by")
        card, _ = upsert_tender(db, source, item)
        initial = card.content_hash
        assert card.raw_data.get("listing_changed_at") is None
        if code == "gias_by":
            assert card.raw_data["gias_detail_checked_at"]
            card.raw_data = {**card.raw_data, "gias_detail_checked_at": "old"}
        upsert_tender(db, source, item)
        assert initial == card.content_hash
        if code == "gias_by":
            assert card.raw_data["gias_detail_checked_at"] != "old"
        else:
            assert card.raw_data["listing_changed_at"] is None
            upsert_tender(db, source, {**item, "title": "B"})
            assert card.raw_data["listing_changed_at"]


def test_manual_enrichment_does_not_assume_gias_files_are_complete(monkeypatch):
    from unittest.mock import Mock
    from worker import ingest

    card = Tender(raw_data={"lot_inventory_complete": True, "original_inventory_complete": False,
                            "attachments": [{"url": "https://goszakupki.by/file/1"}]})
    enrich = Mock()
    monkeypatch.setattr(ingest, "enrich_tender_if_needed", enrich)
    with Session() as db:
        ingest._route_source_notice(db, card, False, "goszakupki_by", [])
        enrich.assert_called_once_with(db, card, True, 0, "goszakupki_by")
