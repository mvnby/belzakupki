"""The market may select the Goszakupki card even if only GIAS saw the originals."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from apps.api import opportunities
from belzakupki_db.models import Tender, TenderDocument, TenderSource
from tests.test_integration_api import integration
from worker.document_cache import store_document
from worker.sources.originals import BASE, GIAS, GOS, document_id

DOWNLOAD = opportunities._download_document
KEY = BASE + "/auction/view/123"
FILE = BASE + "/auction/get-file/123?c=detail&f=0&download=1"
PATH = "/api/v1/tender-market/tenders/goszakupki_by/123"


@pytest.fixture
def pair(integration, monkeypatch, tmp_path):
    client, session, matches, headers = integration
    card = matches[0].tender
    card.source.code, card.source.base_url = GOS, BASE
    card.url, card.external_id = KEY, "123"
    card.raw_data = {"listing_changed_at": None}
    source = TenderSource(name="GIAS", code=GIAS, base_url="https://gias.by")
    mirror = Tender(source=source, external_id="456", url="https://gias.by/gias/#/purchase/current/456",
                    title="Mirror", deadline_at=card.deadline_at,
                    raw_data={"raw_data": {"purchaseGiasId": "456", "auctionUrl": KEY, "links": [
                        {"link": FILE, "name": "TZ.pdf"},
                        {"link": FILE.replace("123", "124"), "name": "wrong.pdf"},
                        {"link": FILE.replace("auction", "request"), "name": "wrong.pdf"},
                        {"link": FILE + "&extra=1", "name": "wrong.pdf"},
                    ]}, "original_inventory_complete": True})
    session.add(mirror)
    session.flush()
    session.add(TenderDocument(tender_id=mirror.id, file_name="TZ.pdf", content="private text"))
    session.commit()
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(matches[0].profile_id))
    monkeypatch.setenv("DOCUMENT_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(opportunities, "refresh_inventory", Mock(side_effect=AssertionError))
    monkeypatch.setattr(opportunities, "_download_document", Mock(side_effect=AssertionError))
    return client, session, headers, card, mirror


def test_native_detail_and_cached_download_need_no_page_or_mirror_grant(pair):
    client, session, headers, card, mirror = pair
    ident = document_id("TZ.pdf", FILE)
    assert store_document(KEY, ident, iter([b"%PDF-1.6 original"]))
    detail = client.get(PATH, headers=headers).json()
    doc, = detail["documents"]
    assert doc["id"] == ident and doc["source_url"] == FILE and doc["extracted_text"] is None
    assert not detail["document_inventory_complete"] and detail["documents_source_url"] == KEY
    assert client.get(PATH + "/documents/" + ident, headers=headers).content == b"%PDF-1.6 original"
    assert client.get(PATH.replace("goszakupki_by/123", "gias_by/456"), headers=headers).status_code == 404
    assert "attachments" not in card.raw_data and not session.dirty
    opportunities.refresh_inventory.assert_not_called()
    opportunities._download_document.assert_not_called()


@pytest.mark.parametrize("reason", ["disabled", "closed", "changed", "duplicate", "stale", "deadline", "conflict"])
def test_mirror_must_remain_current_also_for_cached_download(pair, monkeypatch, reason):
    client, session, headers, card, mirror = pair
    ident = document_id("TZ.pdf", FILE)
    assert store_document(KEY, ident, iter([b"%PDF original"]))
    if reason == "disabled":
        mirror.source.is_active = False
    elif reason == "closed":
        mirror.status = "closed"
    elif reason == "changed":
        card.raw_data = {"listing_changed_at": datetime.now(timezone.utc).isoformat()}
    elif reason == "duplicate":
        provider = dict(mirror.raw_data["raw_data"], purchaseGiasId="457")
        session.add(Tender(source=mirror.source, external_id="457", title="duplicate", url=mirror.url,
                           deadline_at=mirror.deadline_at, raw_data={"raw_data": provider}))
    elif reason == "stale":
        mirror.raw_data = dict(mirror.raw_data, gias_detail_checked_at="2020-01-01T00:00:00+00:00")
    elif reason == "deadline":
        mirror.deadline_at += timedelta(minutes=1)
    else:
        mirror.raw_data = dict(mirror.raw_data, canonical_reference_verified=KEY.replace("123", "111"))
    session.commit()
    monkeypatch.setattr(opportunities, "refresh_inventory", Mock(return_value=None))
    assert not client.get(PATH, headers=headers).json()["documents"]
    assert client.get(PATH + "/documents/" + ident, headers=headers).status_code == 404
    opportunities._download_document.assert_not_called()


def test_preserve_partial_native_inventory_and_its_identifiers(pair):
    client, session, headers, card, mirror = pair
    original = FILE.replace("f=0", "f=1")
    card.raw_data = dict(card.raw_data, original_inventory_complete=False,
                         attachments=[{"url": FILE, "name": "Native.pdf"}, {"url": original, "name": "Other.pdf"}])
    session.commit()
    detail = client.get(PATH, headers=headers).json()
    assert [doc["name"] for doc in detail["documents"]] == ["Native.pdf", "Other.pdf"]
    assert not detail["document_inventory_complete"]
    opportunities.refresh_inventory.assert_not_called()


def test_uncached_original_obeys_guard(pair, monkeypatch):
    from worker.source_guard import SourceBlocked

    client, _, headers, _, _ = pair
    blocked = Mock(side_effect=SourceBlocked())
    monkeypatch.setattr(opportunities, "_download_document", DOWNLOAD)
    monkeypatch.setattr(opportunities.guard_for(GOS), "ensure_available", blocked)
    response = client.get(PATH + "/documents/" + document_id("TZ.pdf", FILE), headers=headers)
    assert response.status_code == 503
    blocked.assert_called_once_with()
    opportunities.refresh_inventory.assert_not_called()


def test_verified_lots_and_document_links_are_available_together(pair):
    client, session, headers, _, mirror = pair
    provider = dict(mirror.raw_data["raw_data"], lots=[{"lotNumber": 1, "titleLot": "Кондиционер"}])
    mirror.raw_data = dict(mirror.raw_data, raw_data=provider, gias_detail_complete=True,
                           lots=[{"number": "1", "name": "Кондиционер"}], lot_inventory_complete=True)
    session.commit()
    detail = client.get(PATH, headers=headers).json()
    assert detail["lot_inventory_complete"] and detail["lots"][0]["name"] == "Кондиционер"
    assert detail["documents"] and not detail["document_inventory_complete"]
    opportunities.refresh_inventory.assert_not_called()
