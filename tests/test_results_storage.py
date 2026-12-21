from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from belzakupki_db.base import Base
from belzakupki_db.models import SearchProfile, TenderMatch, Tender, TenderResult, TenderSource
from worker import ingest


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def test_result_failure_rolls_back_only_its_tender_and_keeps_full_winner_name(
    db_session,
    monkeypatch,
) -> None:
    source = TenderSource(code="goszakupki_by", name="Goszakupki", base_url="https://goszakupki.by")
    db_session.add(source)
    db_session.flush()
    deadline = datetime.now(timezone.utc) - timedelta(days=1)
    failed_tender = Tender(
        source_id=source.id,
        external_id="failed",
        title="Failed protocol",
        url="https://goszakupki.by/failed",
        deadline_at=deadline,
    )
    successful_tender = Tender(
        source_id=source.id,
        external_id="successful",
        title="Successful protocol",
        url="https://goszakupki.by/successful",
        deadline_at=deadline,
    )
    profile = SearchProfile(name="HVAC")
    db_session.add_all([TenderMatch(tender=t, profile=profile) for t in (failed_tender, successful_tender)])
    db_session.commit()

    full_winner_name = "Победитель " + "длинное наименование " * 40
    result_by_url = {
        failed_tender.url: {"winner_name": "Broken", "unserializable": {"value"}},
        successful_tender.url: {"winner_name": full_winner_name, "status": "Состоялась"},
    }
    monkeypatch.setattr(
        "worker.sources.goszakupki_by.fetch_tender_result",
        lambda url: result_by_url[url],
    )

    batch = ingest.check_results_for_active_tenders(db_session)

    assert batch.selected_count == 2
    assert db_session.scalar(
        select(TenderResult).where(TenderResult.tender_id == failed_tender.id)
    ) is None
    assert db_session.get(Tender, failed_tender.id).status == "posted"
    saved_result = db_session.scalar(
        select(TenderResult).where(TenderResult.tender_id == successful_tender.id)
    )
    assert saved_result is not None
    assert saved_result.winner_name == full_winner_name
    assert saved_result.raw_result_data["winner_name"] == full_winner_name


def test_recent_or_participating_only_and_same_snapshot_boundary(db_session, monkeypatch):
    now = datetime.now(timezone.utc)
    profile = SearchProfile(name="HVAC")
    market = SearchProfile(name="All regions")
    inactive = SearchProfile(name="Old", is_active=False)
    gos = TenderSource(code="goszakupki_by", name="Gos", base_url="https://goszakupki.by")
    ice = TenderSource(code="icetrade_by", name="Ice", base_url="https://icetrade.by")
    other = TenderSource(code="gias_by", name="GIAS", base_url="https://gias.by")
    db_session.add_all([profile, market, inactive, gos, ice, other])
    db_session.flush()
    monkeypatch.setattr(ingest, "isolated_market_profile_ids", lambda: (market.id,))

    def make(key, days, *, source=gos, owner=profile, **match):
        tender = Tender(source=source, external_id=key, title=key, url=f"{source.base_url}/{key}",
                        deadline_at=None if days is None else now - timedelta(days=days))
        db_session.add(tender)
        if owner:
            db_session.add(TenderMatch(tender=tender, profile=owner, **match))
        db_session.flush()
        return tender

    first = make("recent", 13, ai_relevance=True)
    db_session.add(TenderMatch(tender=first, profile=market))
    make("pending", 1, source=ice)
    make("accepted", 45, status="accepted", owner=inactive)
    make("proposal", 45, status="proposal_sent")
    make("work", 45, status="in_work")
    last = make("crm", 45, crm_deal_id="linked")
    make("done", 45, crm_deal_id="closed", status="won")
    make("old", 15)
    make("unrelated", 1, owner=None)
    make("disabled", 1, owner=inactive)
    make("market", 1, owner=market)
    make("future", -2)
    make("unknown", None)
    make("other", 1, source=other)
    make("rejected", 2, status="rejected")
    make("negative", 2, ai_relevance=False)
    make("terminal", 4).status = "closed"
    make("already", 3).result = TenderResult(status="done")
    db_session.commit()
    assert ingest.get_pending_results_max_id(db_session) == last.id
    calls = []

    def fetch(url):
        calls.append(url.rsplit("/", 1)[-1])

    monkeypatch.setattr("worker.sources.goszakupki_by.fetch_tender_result", fetch)
    monkeypatch.setattr("worker.sources.icetrade_by.fetch_tender_result", fetch)
    batch = ingest.check_results_for_active_tenders(db_session)
    assert batch.last_selected_id == last.id
    assert calls == ["recent", "pending", "accepted", "proposal", "work", "crm"]
