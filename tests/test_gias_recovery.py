from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from belzakupki_db.base import Base
from belzakupki_db.models import SearchProfile, TenderSource, Tender, TenderMatch
from worker import recovery
from worker.ingest import make_json_serializable, upsert_tender
from worker.source_guard import SourceBlocked
from worker.sources.gias_by import map_gias_tender
from worker.sources.originals import BASE, GOS, GIAS, document_id, verified_files, original_url
from worker.document_cache import cached_chunks


KEY = BASE + "/auction/view/123"
FILE = BASE + "/auction/get-file/123?c=detail&f=0&download=1"
LINK = {"name": "TZ.pdf", "link": FILE}
PROVIDER = {"auctionUrl": KEY, "purchaseGiasId": "456", "title": "Notice", "links": [LINK],
            "organizator": {"unp": "123456789"}, "lots": [{"titleLot": "Equipment", "lotNumber": 1}]}
ATT = {"name": LINK["name"], "url": FILE}


class Progress(dict):
    blocked = True

    def exists(self, key):
        return self.blocked

    def set(self, key, value, ex):
        self[key] = value

    def mget(self, keys):
        return [self.get(k) for k in keys]


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUMENT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(recovery.goszakupki_by, "fetch_tender_html", Mock(side_effect=AssertionError))
    monkeypatch.setattr(recovery, "download_document", Mock(side_effect=AssertionError))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        gias = TenderSource(name="GIAS", code=GIAS, base_url="https://gias.by")
        gos = TenderSource(name="GOS", code=GOS, base_url=BASE)
        data = make_json_serializable(map_gias_tender(PROVIDER, PROVIDER))
        data.update(attachments=[], canonical_url=None)
        deadline = datetime.now(timezone.utc) + timedelta(days=1)
        original = Tender(source=gos, external_id="123", url=KEY, title="Original", deadline_at=deadline,
                          raw_data={"unp": "123456789", "contacts": {"phone": "111"}})
        mirror = Tender(source=gias, external_id="456", url=data["url"], title=data["title"],
                        raw_data=data, deadline_at=deadline)
        match = TenderMatch(tender=mirror, profile=SearchProfile(name="Market"), ai_relevance=True)
        session.add_all([original, match])
        session.commit()
        yield session, Progress(), original, mirror
    engine.dispose()


def test_paused_site_recovers_from_both_local_snapshots_and_replay_is_a_noop(pair):
    session, redis, original, mirror = pair
    stats = recovery.recover(session, redis)
    assert stats["updated"] == 2 and not stats["errors"]
    assert original.raw_data["lot_inventory_complete"]
    assert original.raw_data["attachments"] == mirror.raw_data["attachments"] == [ATT]
    assert mirror.raw_data["contacts"]["phone"] == "111"
    assert not recovery.recover(session, redis)["updated"]
    recovery.goszakupki_by.fetch_tender_html.assert_not_called()
    recovery.download_document.assert_not_called()
    assert len(list(session.scalars(select(TenderMatch)))) == 1
    assert mirror.matches[0].ai_relevance is True


def test_reopen_downloads_bytes_once_and_keeps_same_name_files(pair, monkeypatch):
    session, redis, original, mirror = pair
    redis.blocked = False
    second = FILE.replace("f=0", "f=1")
    html = f'<a href="{FILE}">TZ.pdf</a><a href="{second}">TZ.pdf</a>'
    monkeypatch.setattr(recovery.goszakupki_by, "fetch_tender_html", Mock(return_value=html))
    download = Mock(side_effect=lambda code, url, base, **kw: (chunk for chunk in [b"%PDF", url.encode()]))
    monkeypatch.setattr(recovery, "download_document", download)
    stats = recovery.recover(session, redis)
    assert stats["saved_files"] == 2
    assert mirror.raw_data["original_inventory_complete"]
    assert original.raw_data["attachments"] == [ATT, {**ATT, "url": second}]
    for url in (FILE, second):
        assert b"".join(cached_chunks(KEY, document_id("TZ.pdf", url))) == b"%PDF" + url.encode()
    assert recovery.recover(session, redis)["updated"] == 0
    assert download.call_count == 2


def test_denial_defers_files_but_keeps_local_inventory(pair, monkeypatch):
    session, redis, original, mirror = pair
    redis.blocked = False
    monkeypatch.setattr(recovery.goszakupki_by, "fetch_tender_html", Mock(side_effect=SourceBlocked()))
    assert recovery.recover(session, redis)["updated"] == 2
    recovery.download_document.assert_not_called()
    assert mirror.raw_data["attachments"] == [ATT]


def test_wrong_procedure_or_unp_never_transfers_customer(pair):
    session, redis, original, mirror = pair
    original.raw_data = {"unp": "999", "contacts": {"phone": "999"}}
    session.commit()
    recovery.recover(session, redis)
    assert not mirror.raw_data["contacts"]
    original.url = KEY.replace("auction", "marketing")
    original.raw_data = {}
    session.commit()
    recovery.recover(session, redis)
    assert original.raw_data == {}


def test_missing_detail_retry_matches_exact_id_and_does_not_change_expired_deadline(pair, monkeypatch):
    session, redis, original, mirror = pair
    mirror.raw_data = map_gias_tender({"purchaseGiasId": "456", "title": "Notice"})
    mirror.deadline_at = datetime.now(timezone.utc) - timedelta(days=2)
    session.commit()
    old = mirror.deadline_at
    fetch = Mock(return_value=map_gias_tender(PROVIDER, PROVIDER))
    monkeypatch.setattr(recovery.gias_by, "fetch_detail", fetch)
    recovery.recover(session, redis)
    fetch.assert_called_once_with("456")
    assert mirror.raw_data["attachments"] == [ATT]
    assert mirror.raw_data["gias_detail_complete"] and mirror.deadline_at == old


def test_search_fallback_cannot_remove_prior_data(pair):
    session, redis, original, mirror = pair
    recovery.recover(session, redis)
    fallback = map_gias_tender({"purchaseGiasId": "456", "title": "New", "auctionUrl": None})
    upsert_tender(session, mirror.source, fallback)
    session.commit()
    assert mirror.raw_data["attachments"] == [ATT]
    assert mirror.raw_data["lots"] and mirror.raw_data["contacts"]["phone"] == "111"
    assert original_url(GIAS, mirror.url, mirror.external_id, mirror.raw_data) == KEY


def test_denied_or_mismatched_delegation_fails_closed(pair):
    session, redis, original, mirror = pair
    assert original_url(GIAS, mirror.url, "other", mirror.raw_data) is None
    for extra in ({"canonical_reference_conflict": True}, {"canonical_url": KEY.replace("auction", "request")},
                  {"canonical_reference_verified": KEY.replace("123", "456")}):
        assert original_url(GIAS, mirror.url, "456", {**mirror.raw_data, **extra}) is None
    original.source.is_active = False
    session.commit()
    assert not recovery.recover(session, redis)["updated"]


@pytest.mark.parametrize("bad", [
    FILE.replace("123", "124"), FILE.replace("auction", "other"), FILE.replace("https", "http"),
    FILE.replace(".by", ".by.evil"), FILE + "&redirect=x", FILE.replace("c=detail", "c=secret"),
])
def test_foreign_file_rejected(bad):
    assert verified_files(KEY, [{**LINK, "link": bad}]) == []


def test_budget_moves_failed_details_behind_unvisited_notices(pair, monkeypatch):
    session, redis, _, mirror = pair
    monkeypatch.setattr(recovery.gias_by, "detail_paused", lambda: False)
    profile = mirror.matches[0].profile
    for i in range(12):
        data = map_gias_tender({"purchaseGiasId": str(i), "title": "Short"})
        tender = Tender(source=mirror.source, title="Short", external_id=str(i), url=data["url"],
                        deadline_at=mirror.deadline_at, raw_data=data)
        session.add(TenderMatch(tender=tender, profile=profile))
    session.commit()
    fetch = Mock(side_effect=ValueError("temporary"))
    monkeypatch.setattr(recovery.gias_by, "fetch_detail", fetch)
    for _ in range(3):
        recovery.recover(session, redis)
    assert {call.args[0] for call in fetch.call_args_list} == {str(i) for i in range(12)}


def test_gias_shorter_list_preserves_recovered_files(pair):
    session, redis, _, mirror = pair
    extra = {**ATT, "url": FILE.replace("f=0", "f=1")}
    mirror.raw_data = {**mirror.raw_data, "attachments": [ATT, extra], "original_inventory_complete": True}
    session.commit()
    upsert_tender(session, mirror.source, map_gias_tender(PROVIDER, PROVIDER))
    session.commit()
    assert mirror.raw_data["attachments"] == [ATT, extra]
    assert not mirror.raw_data["original_inventory_complete"]


def test_changed_customer_does_not_inherit_contact_or_tax_number(pair):
    session, redis, _, mirror = pair
    recovery.recover(session, redis)
    assert mirror.raw_data["contacts"]["phone"]
    new = {**PROVIDER, "organizator": {"unp": "987654321"}}
    upsert_tender(session, mirror.source, map_gias_tender(new, new))
    session.commit()
    assert not mirror.raw_data.get("unp")
    assert not mirror.raw_data.get("contacts")


def test_gias_inventory_does_not_prove_native_page_was_checked(pair):
    session, redis, original, mirror = pair
    recovery.recover(session, redis)
    assert original.raw_data["original_inventory_complete"] is False
    assert mirror.raw_data["original_inventory_complete"] is False
