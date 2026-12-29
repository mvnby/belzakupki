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


def _queued_pair(pair, monkeypatch):
    from belzakupki_db.models import DetailTask
    from worker import detail_queue
    session, redis, card, mirror = pair
    monkeypatch.delenv("REDIS_URL", raising=False)
    market = mirror.matches[0].profile
    market.keywords = ["equipment"]
    other = SearchProfile(name="CRM", keywords=["equipment"])
    session.add(other)
    session.flush()
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(market.id))
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", str(other.id))
    detail_queue.schedule(session, card, GOS, 0, targeted=True)
    session.commit()
    fetch = Mock(side_effect=SourceBlocked())
    monkeypatch.setattr(recovery.goszakupki_by, "fetch_tender_details", fetch)
    return session.get(DetailTask, card.id), fetch


@pytest.mark.parametrize("blocked", [False, True])
def test_local_lots_score_only_market_without_http_or_claiming_complete_files(pair, monkeypatch, blocked):
    from worker import detail_queue
    session, redis, card, mirror = pair
    redis.blocked = blocked
    task, fetch = _queued_pair(pair, monkeypatch)
    mirror.raw_data = {**mirror.raw_data, "contacts": {"email": "other@example.org"},
                       "estimated_value": 120, "delivery_terms": "Minsk",
                       "attachments": [{**ATT, "url": FILE.replace("123", "124")}]}
    mirror.deadline_at = mirror.deadline_at.replace(second=59)
    session.commit()
    metrics = Mock()
    monkeypatch.setattr(detail_queue, "count", metrics)
    detail_queue.drain(session, redis)
    fetch.assert_not_called()
    assert task.completed_at and task.attempts == 0
    assert card.raw_data["lot_inventory_complete"]
    assert card.raw_data["original_inventory_complete"] is False
    assert card.raw_data["attachments"] == [ATT]
    assert card.raw_data["contacts"] == {"phone": "111"}
    assert card.raw_data["estimated_value"] == 120
    assert card.raw_data["delivery_terms"] == "Minsk"
    assert [row.profile_id for row in card.matches] == [mirror.matches[0].profile_id]
    metrics.assert_any_call(GOS, "detail_from_gias")
    metrics.assert_any_call(GOS, "lot_only_match", 1)


@pytest.mark.parametrize("case", ["changed", "stale", "deadline", "id", "kind", "conflict", "disabled",
                                  "closed", "cancelled", "duplicate"])
def test_unconfirmed_or_stale_gias_snapshot_keeps_task_pending(pair, monkeypatch, case):
    from worker import detail_queue
    session, redis, card, mirror = pair
    task, fetch = _queued_pair(pair, monkeypatch)
    stamp = datetime.now(timezone.utc)
    if case == "changed":
        card.raw_data = {**card.raw_data, "listing_changed_at": stamp.isoformat()}
        mirror.raw_data = {**mirror.raw_data, "gias_detail_checked_at": (stamp - timedelta(minutes=5)).isoformat()}
    elif case == "stale":
        mirror.raw_data = {**mirror.raw_data, "gias_detail_checked_at": (stamp - timedelta(days=2)).isoformat()}
    elif case == "deadline":
        mirror.deadline_at += timedelta(minutes=1)
    elif case == "id":
        mirror.external_id = "457"
    elif case == "kind":
        card.url = KEY.replace("auction", "request")
    elif case == "conflict":
        mirror.raw_data = {**mirror.raw_data, "canonical_reference_verified": KEY.replace("123", "124")}
    elif case == "closed":
        card.status = "closed"
    elif case == "cancelled":
        mirror.status = "Отменена"
    elif case == "disabled":
        mirror.source.is_active = False
    else:
        provider = dict(PROVIDER, purchaseGiasId="458")
        data = make_json_serializable(map_gias_tender(provider, provider))
        session.add(Tender(source=mirror.source, external_id="458", url=data["url"],
                           title="Duplicate", deadline_at=mirror.deadline_at, raw_data=data))
    session.commit()
    detail_queue.drain(session, redis)
    fetch.assert_not_called()
    assert task.completed_at is None and not task.attempts
    assert "attachments" not in card.raw_data and not card.matches
    redis.blocked = False
    detail_queue.drain(session, redis)
    fetch.assert_called_once_with(card.url)
    assert task.completed_at is None


@pytest.mark.parametrize("change", [{"gias_detail_complete": False}, {"lot_inventory_complete": False},
                                     {"lots": [{"number": "1", "name": ""}]},
                                     {"lots": [{"number": "1", "name": "Unverified"}]}])
def test_partial_gias_files_survive_native_denial_without_completing_task(pair, monkeypatch, change):
    from worker import detail_queue
    session, redis, card, mirror = pair
    redis.blocked = False
    task, fetch = _queued_pair(pair, monkeypatch)
    mirror.raw_data = {**mirror.raw_data, **change}
    session.commit()
    detail_queue.drain(session, redis)
    fetch.assert_called_once_with(card.url)
    assert task.completed_at is None
    assert card.raw_data["attachments"] == [ATT]
    assert not card.raw_data["original_inventory_complete"]
    assert not card.raw_data.get("lots") and not card.matches


def test_native_recovery_uses_unmatched_gias_before_requesting_inventory(pair, monkeypatch):
    session, redis, card, mirror = pair
    redis.blocked = False
    mirror.matches[0].tender = card
    session.commit()
    monkeypatch.setattr(recovery.document_cache, "cache_ready", lambda: False)
    stats = recovery.recover(session, redis)
    assert stats["from_gias"] == 1 and not stats["errors"]
    recovery.goszakupki_by.fetch_tender_html.assert_not_called()
    assert card.raw_data["lot_inventory_complete"]
    assert card.raw_data["attachments"] == [ATT]
    assert not card.raw_data["original_inventory_complete"]
    assert not mirror.matches


def test_offline_cursor_reaches_late_mirror_without_postponing_urgent_work(pair, monkeypatch):
    from worker import detail_queue
    from belzakupki_db.models import DetailTask
    session, redis, card, mirror = pair
    task, fetch = _queued_pair(pair, monkeypatch)
    card.external_id = "999"
    card.url = KEY.replace("123", "999")
    for number in [*range(500, 530), 123]:
        row = Tender(source=card.source, title="Original", external_id=str(number),
                     url=KEY.replace("123", str(number)), deadline_at=card.deadline_at)
        session.add(row)
        session.flush()
        detail_queue.schedule(session, row, GOS, 1)
    session.commit()
    late = session.get(DetailTask, row.id)
    first = detail_queue._batch(session, GOS, datetime.now(timezone.utc))
    detail_queue.drain(session, redis)
    assert late.completed_at is None
    detail_queue.drain(session, redis)
    assert late.completed_at and row.matches
    assert detail_queue._batch(session, GOS, datetime.now(timezone.utc)) == first
    assert not task.attempts and not task.completed_at
    fetch.assert_not_called()
    redis.blocked = False
    detail_queue.drain(session, redis)
    fetch.assert_called_once_with(session.get(Tender, first[0]).url)


def test_unrelated_native_write_does_not_invalidate_provider_check(pair, monkeypatch):
    from worker import detail_queue
    session, redis, card, mirror = pair
    task, fetch = _queued_pair(pair, monkeypatch)
    now = datetime.now(timezone.utc)
    mirror.raw_data = {**mirror.raw_data, "gias_detail_checked_at": (now - timedelta(minutes=5)).isoformat()}
    card.created_at = now - timedelta(minutes=3)
    card.updated_at = now - timedelta(minutes=1)
    card.raw_data = {**card.raw_data, "listing_changed_at": None, "search_regions": ["2"]}
    session.commit()
    detail_queue.drain(session, redis)
    fetch.assert_not_called()
    assert task.completed_at and card.raw_data["search_regions"] == ["2"]


def _regional(pair, monkeypatch):
    session, redis, original, mirror = pair
    monkeypatch.setenv("VITEBSK_PILOT", "true")
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(mirror.matches[0].profile_id))
    monkeypatch.delenv("INTEGRATION_PROFILE_IDS", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    mirror.raw_data = {**mirror.raw_data, "region": "2"}
    session.commit()
    return pair


def test_pilot_file_first_then_local_analysis_and_replay(pair, monkeypatch):
    from worker.regional_documents import report
    from worker import regional_documents
    session, redis, original, mirror = _regional(pair, monkeypatch)
    redis.blocked = False
    download = Mock(side_effect=lambda *a, **k: (x for x in [b"%PDF-1.6 test"]))
    monkeypatch.setattr(recovery, "download_document", download)
    extract = Mock(return_value="Техническое обслуживание кондиционеров")
    monkeypatch.setattr(regional_documents, "_extract", extract)
    stats = recovery.recover(session, redis)
    assert stats["saved_files"] == stats["screen_hvac"] == stats["linked"] == 1
    recovery.goszakupki_by.fetch_tender_html.assert_not_called()
    assert download.call_args.args == (GOS, FILE, BASE)
    result, = report(session, redis)
    assert result["origin"] == KEY and result["paired_id"] == original.id
    assert result["files"][0]["screen"]["terms"] == ["кондиционер"]
    redis.blocked = True
    assert not recovery.recover(session, redis)["errors"]
    assert extract.call_count == download.call_count == 1


def test_pilot_missing_index_retains_reference_and_waits_for_guard(pair, monkeypatch):
    session, redis, original, mirror = _regional(pair, monkeypatch)
    mirror.raw_data = {**mirror.raw_data, "raw_data": {**PROVIDER, "links": []}}
    session.commit()
    assert recovery.recover(session, redis)["needs_index"] == 1
    recovery.goszakupki_by.fetch_tender_html.assert_not_called()
    redis.blocked = False
    fetch = Mock(side_effect=SourceBlocked("paused"))
    monkeypatch.setattr(recovery.goszakupki_by, "fetch_tender_html", fetch)
    stats = recovery.recover(session, redis)
    assert stats["pages"] == 1 and not stats["errors"]
    assert fetch.call_args.args == (KEY,)
    assert original_url(GIAS, mirror.url, mirror.external_id, mirror.raw_data) == KEY
    recovery.download_document.assert_not_called()


@pytest.mark.parametrize("reason", ["closed", "expired", "unknown", "foreign", "other_profile"])
def test_pilot_recovery_scoped_to_active_regional_matches(pair, monkeypatch, reason):
    session, redis, original, mirror = _regional(pair, monkeypatch)
    if reason == "closed":
        mirror.status = "closed"
    if reason == "expired":
        mirror.deadline_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    if reason in ("unknown", "foreign"):
        mirror.raw_data = {**mirror.raw_data, "region": "1" if reason == "foreign" else None}
    if reason == "other_profile":
        monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "777")
    session.commit()
    redis.blocked = False
    assert not recovery.recover(session, redis)["checked"]
    recovery.download_document.assert_not_called()
    recovery.goszakupki_by.fetch_tender_html.assert_not_called()


def test_first_party_registry_file_uses_its_own_host_and_cache_during_gos_pause(pair, monkeypatch):
    from worker import regional_documents
    session, redis, original, mirror = _regional(pair, monkeypatch)
    url = "https://gias.by/public/test.docx"
    links = [dict(LINK, link=target) for target in [url, "https://gias.by.evil/a", "https://gias.by@evil/a"]]
    mirror.raw_data = dict(mirror.raw_data, raw_data=dict(PROVIDER, links=links))
    session.commit()
    download = Mock(side_effect=lambda *a, **k: (x for x in [b"file"]))
    monkeypatch.setattr(recovery, "download_document", download)
    monkeypatch.setattr(regional_documents, "_extract", lambda _: "сплит-системы")
    stats = recovery.recover(session, redis)
    assert stats["registry_links"] == stats["saved_files"] == stats["screen_hvac"] == 1
    download.assert_called_once_with(GIAS, url, "https://gias.by", timeout=6)
    recovery.goszakupki_by.fetch_tender_html.assert_not_called()
    report, = regional_documents.report(session, redis)
    assert report["files"][0]["cached"]


def test_regional_reader_runs_in_child_and_detects_real_docx(tmp_path):
    from docx import Document
    from worker.regional_documents import _extract
    doc = Document()
    doc.add_paragraph("Поставка кондиционеров")
    path = tmp_path / "test.docx"
    doc.save(path)
    assert "кондиционеров" in _extract(str(path))


def test_partial_original_manifest_never_becomes_complete(pair, monkeypatch):
    session, redis, original, mirror = _regional(pair, monkeypatch)
    mirror.raw_data = dict(mirror.raw_data, raw_data=dict(PROVIDER, links=[]))
    session.commit()
    redis.blocked = False
    monkeypatch.setattr(recovery.goszakupki_by, "fetch_tender_html", lambda *a, **k: "detail")
    monkeypatch.setattr(recovery.goszakupki_by, "details_with_files", lambda *a: {
        "attachments": [ATT, dict(ATT, url=FILE.replace("123", "124"))]})
    monkeypatch.setattr(recovery, "download_document", Mock(side_effect=SourceBlocked()))
    assert not recovery.recover(session, redis)["errors"]
    assert original.raw_data["original_inventory_complete"] is False
    assert mirror.raw_data["original_inventory_complete"] is False


def test_regional_ocr_has_own_thread_budget_without_changing_worker(monkeypatch):
    import os
    from unittest.mock import MagicMock
    from worker import regional_documents as regional

    monkeypatch.setenv("OMP_THREAD_LIMIT", "4")
    popen = MagicMock()
    child = popen.return_value.__enter__.return_value
    child.communicate.return_value = (b"document", None)
    child.returncode = 0
    monkeypatch.setattr(regional.subprocess, "Popen", popen)
    assert regional._extract("example.pdf") == "document"
    child.communicate.assert_called_once_with(timeout=12)
    assert popen.call_args.kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
    assert os.environ["OMP_THREAD_LIMIT"] == "4"
