from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from apps.api import tender_market
from belzakupki_db.base import Base
from belzakupki_db.models import SearchProfile, Tenant, Tender, TenderMatch, TenderSource
from worker.manual_page import import_page

GOS = "goszakupki_by"
ICE = "icetrade_by"
ROW = dict(url="https://goszakupki.by/request/view/123", title="Поставка кондиционеров",
           customer_name="Школа", deadline="01.02.2099 13:15:02", status="Подача предложений")
ICE_ROW = dict(ROW, url="https://icetrade.by/tenders/all/view/123", status="posted")


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("INTEGRATION_TENANT_ID", "1")
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8")
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "1")
    monkeypatch.setenv("VITEBSK_PILOT", "true")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([
            Tenant(id=1, name="Tenant"),
            SearchProfile(id=1, name="CRM", tenant_id=1, keywords=["кондиционер"]),
            SearchProfile(id=8, name="Market", tenant_id=1, negative_keywords=["автомобиль"],
                          keywords=["кондиционер", "сплит-система", "вентиляция", "холодильное оборудование"]),
            TenderSource(id=1, name="Гос", code=GOS, base_url="https://goszakupki.by"),
            TenderSource(id=2, name="Ice", code=ICE, base_url="https://icetrade.by"),
        ])
        session.commit()
        yield session


def test_preview_import_and_market_feed(db, monkeypatch):
    rows = [ICE_ROW, ICE_ROW, dict(ICE_ROW, title="Песок", url=ICE_ROW["url"] + "1")]
    expected = dict(received=3, added=1, existing=0, skipped=2)
    assert import_page(db, ICE, rows, preview=True) == expected
    assert not db.new and not db.dirty and not db.scalar(select(Tender))
    assert import_page(db, ICE, rows, preview=False) == expected
    tender = db.scalars(select(Tender)).one()
    assert tender.is_matched_checked and tender.raw_data["manual_page"]
    assert tender.raw_data["search_regions"] == ["2"]
    assert tender.deadline_at == datetime(2099, 2, 1, 10, 15, 2)
    match = db.scalars(select(TenderMatch)).one()
    assert match.profile_id == 8 and match.status == "new"
    monkeypatch.setattr(tender_market, "market_health", lambda _: [])
    page = tender_market.publications(cursor=None, limit=100, history_days=1, tenant_id=1, session=db)
    assert [(item.active, item.canonical_url) for item in page.items] == [(True, ICE_ROW["url"])]
    db.rollback()
    assert not db.scalar(select(Tender)) and not db.scalar(select(TenderMatch))


def test_repeated_import_preserves_decision_and_card(db):
    assert import_page(db, GOS, [dict(ROW, deadline="01.02.2099")], preview=False)["added"] == 1
    match = db.scalars(select(TenderMatch)).one()
    match.status = "rejected"
    db.commit()
    assert import_page(db, GOS, [dict(ROW, title="Перезапись")], preview=False)["existing"] == 1
    db.commit()
    assert match.status == "rejected" and match.tender.title == ROW["title"]
    assert match.tender.deadline_at == datetime(2099, 2, 1, 20, 59)
    match.tender.status = "closed"
    db.commit()
    assert import_page(db, GOS, [ROW], preview=True)["skipped"] == 1


def test_matching_saved_cards_uses_saved_facts_only(db):
    rows = []
    for i, overrides in enumerate([{}, {"title": "Песок"}, {"status": "closed"},
                                   {"raw_data": {"region": "1"}}, {"deadline_at": datetime(2001, 1, 1)}], 1):
        url = ROW["url"] + str(i)
        rows.append(dict(ROW, url=url))
        values = dict(id=i, title="Сплит-система", url=url, source_id=1, external_id="123" + str(i),
                      status="posted", deadline_at=datetime(2099, 1, 1, tzinfo=timezone.utc), raw_data={})
        db.add(Tender(**{**values, **overrides}))
    db.commit()
    assert import_page(db, GOS, rows, preview=False)["added"] == 1
    match = db.scalars(select(TenderMatch)).one()
    assert match.tender_id == 1 and match.profile_id == 8 and "Витебская" in match.reason
    assert match.tender.title == "Сплит-система" and match.tender.raw_data == {}


def test_invalid_or_unrelated_rows_create_nothing(db):
    changes = [
        {"url": ICE_ROW["url"]}, {"url": ROW["url"].replace("https:", "http:")},
        {"url": ROW["url"] + "?a=1"}, {"url": ROW["url"].replace(".by", ".by.evil")},
        {"url": ROW["url"] + "1" * 128}, {"deadline": "31.02.2099"}, {"deadline": "01.01.2000"},
        {"deadline": "01.01.2099 27:00"}, {"deadline": "01.01.2099 extra"}, {"status": "closed"},
        {"customer_name": ""}, {"title": "a" * 1001}, {"title": "Кондиционер автомобиля"},
        {"title": "Песок"}, {"title": None}, {"profile_id": 1},
    ]
    rows = [dict(ROW, **change) for change in changes]
    assert import_page(db, GOS, rows, preview=False)["skipped"] == len(rows)
    db.get(SearchProfile, 8).min_score = 100
    db.flush()
    assert import_page(db, GOS, [ROW], preview=False)["skipped"] == 1
    assert not db.scalar(select(Tender))


def test_scope_and_batch_limits(db, monkeypatch):
    for source, rows in [("gias_by", [ROW]), (ICE, []), (GOS, [ROW] * 101)]:
        with pytest.raises(ValueError):
            import_page(db, source, rows, preview=False)
    for name, value in [("INTEGRATION_PROFILE_IDS", "8"), ("INTEGRATION_MARKET_PROFILE_IDS", "8,9"),
                        ("INTEGRATION_TENANT_ID", "2")]:
        with monkeypatch.context() as context:
            context.setenv(name, value)
            with pytest.raises(RuntimeError):
                import_page(db, GOS, [ROW], preview=False)
    db.get(TenderSource, 1).is_active = False
    db.flush()
    with pytest.raises(RuntimeError):
        import_page(db, GOS, [ROW], preview=False)
    assert not db.scalar(select(Tender))
