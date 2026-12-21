from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.main import app
from apps.api.auth import validate_security_config
from belzakupki_db.base import Base
from belzakupki_db.models import Tenant, User, SearchProfile, TenderSource, Tender, TenderDocument, TenderMatch
from belzakupki_db.session import get_session
from worker.sources.goszakupki_by import parse_tender_details_html


@pytest.fixture
def integration(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    tenants = [Tenant(name="HVAC"), Tenant(name="Other")]
    session.add_all(tenants)
    session.flush()
    source = TenderSource(code="test_source", name="Test", base_url="https://example.org")
    session.add(source)
    profiles = [SearchProfile(tenant_id=t.id, name=t.name, keywords=["hvac"]) for t in tenants]
    session.add_all(profiles)
    session.flush()
    matches = []
    for i, profile in enumerate([profiles[0], profiles[1], profiles[0]]):
        tender = Tender(source_id=source.id, title=f"Tender {i}", external_id=str(i), url=f"https://example.org/{i}", deadline_at=datetime.now(timezone.utc) + timedelta(days=1))
        session.add(tender)
        session.flush()
        match = TenderMatch(tender_id=tender.id, profile_id=profile.id, score=85, ai_relevance=True, ai_analysis={"relevant": True}, matched_keywords=["hvac"])
        session.add(match)
        matches.append(match)
    session.commit()
    monkeypatch.setenv("API_SECRET_KEY", "test-api-signing-secret-long-enough-12345")
    monkeypatch.setenv("INTEGRATION_API_KEY", "test-integration-secret-long-enough-12345")
    monkeypatch.setenv("INTEGRATION_TENANT_ID", str(tenants[0].id))
    monkeypatch.delenv("INTEGRATION_PROFILE_IDS", raising=False)
    def override():
        yield session
    app.dependency_overrides[get_session] = override
    yield TestClient(app), session, matches, {"Authorization": "Bearer test-integration-secret-long-enough-12345"}
    app.dependency_overrides.clear()
    session.close()
    engine.dispose()


def test_auth_fails_closed_without_secret_and_does_not_seed(integration, monkeypatch):
    client, session, _, _ = integration
    monkeypatch.delenv("API_SECRET_KEY")
    with pytest.raises(RuntimeError, match="API_SECRET_KEY"):
        validate_security_config()
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/admin/stats").status_code == 401
    assert session.scalar(select(func.count(User.id))) == 0


def test_feed_auth_scoping_and_cursor(integration, monkeypatch):
    client, _, matches, headers = integration
    assert client.get("/api/v1/opportunities").status_code == 401
    assert client.get("/api/v1/opportunities", headers={"Authorization": "Bearer wrong"}).status_code == 401
    page = client.get("/api/v1/opportunities?limit=1", headers=headers).json()
    assert [item["id"] for item in page["items"]] == [matches[0].id]
    assert page["has_more"]
    second = client.get("/api/v1/opportunities", params={"cursor": page["next_cursor"]}, headers=headers).json()
    assert [item["id"] for item in second["items"]] == [matches[2].id]
    assert second["next_cursor"] is None and not second["has_more"]
    monkeypatch.setenv("INTEGRATION_TENANT_ID", "2")
    assert client.get("/api/v1/opportunities", params={"cursor": page["next_cursor"]}, headers=headers).status_code == 400
    assert client.get("/api/v1/opportunities", params={"cursor": "bad"}, headers=headers).status_code == 400
    assert client.get("/api/v1/opportunities?limit=101", headers=headers).status_code == 422


def test_reconciliation_catches_old_tender_updates_and_exposes_bypass(integration):
    client, session, matches, headers = integration
    initial = client.get("/api/v1/opportunities", headers=headers).json()
    assert initial["items"][0]["relevance_status"] == "confirmed"
    matches[0].ai_analysis = {"bypassed": True, "relevant": True}
    matches[0].tender.title = "Changed after first scan"
    matches[2].tender.deadline_at = datetime.now(timezone.utc) - timedelta(days=1)
    session.commit()
    refreshed = client.get("/api/v1/opportunities", headers=headers).json()["items"]
    assert refreshed[0]["relevance_status"] == "rules_only"
    assert refreshed[0]["tender"]["title"] == "Changed after first scan"
    assert refreshed[1]["eligible"] is False
    matches[0].ai_relevance = False
    session.commit()
    assert client.get("/api/v1/opportunities", headers=headers).json()["items"][0]["relevance_status"] == "rejected"


def test_profile_allowlist_and_inactive_tenant(integration, monkeypatch):
    client, session, _, headers = integration
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "2")
    assert client.get("/api/v1/opportunities", headers=headers).json()["items"] == []
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "not-an-id")
    assert client.get("/api/v1/opportunities", headers=headers).status_code == 503
    tenant = session.get(Tenant, 1)
    tenant.is_active = False
    session.commit()
    assert client.get("/api/v1/opportunities", headers=headers).status_code == 403


def test_feed_exports_existing_gias_reference_without_changing_native_access(integration):
    client, session, matches, headers = integration
    tender = matches[0].tender
    tender.source.code = "gias_by"
    tender.source.base_url = "https://gias.by"
    tender.url = "https://gias.by/gias/#/purchase/current/135259"
    tender.external_id = "135259"
    original = "https://goszakupki.by/single-source-reference/view/3732488"
    tender.raw_data = {"raw_data": {
        "auctionUrl": original,
        "oneSourcePurchase": {"auctionUrl": "https://goszakupki.by/request/view/3775146"},
    }}
    session.commit()
    exported = client.get("/api/v1/opportunities", headers=headers).json()["items"][0]["tender"]
    assert exported["canonical_url"] == original
    assert exported["source"] == "gias_by"
    assert exported["external_id"] == "135259"
    assert exported["url"] == tender.url
    detail = client.get("/api/v1/tenders/gias_by/135259", headers=headers)
    assert detail.status_code == 200 and detail.json()["source_url"] == tender.url
    other = matches[1].tender
    assert client.get(f"/api/v1/tenders/gias_by/{other.external_id}", headers=headers).status_code == 404


def test_tender_detail_and_document_download_are_tenant_scoped(integration, monkeypatch):
    client, session, matches, headers = integration
    tender = matches[0].tender
    tender.customer_name = "ООО Заказчик"
    tender.raw_data = {
        "source_number": "BZ-455",
        "estimated_value": "12000 BYN",
        "currency": "BYN",
        "contacts": {"name": "Иванов И.И.", "phone": "+375291234567", "email": "mail@example.org"},
        "unp": "123456789",
        "legal_address": "г. Минск, ул. Тестовая, 1",
        "lots": [{"number": "1", "name": "Оборудование", "quantity": "8 шт."}],
        "attachments": [
            {"name": "specification.doc", "url": "https://example.org/files/specification.doc"},
            {"name": "unsafe.doc", "url": "http://example.org/files/unsafe.doc"},
            {"name": "other-host.doc", "url": "https://untrusted.example/files/other-host.doc"},
        ],
    }
    session.add(TenderDocument(tender_id=tender.id, file_name="specification.doc", content="equipment details"))
    session.commit()

    detail = client.get("/api/v1/tenders/test_source/0", headers=headers)
    assert detail.status_code == 200, detail.text
    payload = detail.json()
    assert payload["source"] == "test_source"
    assert payload["external_id"] == "0"
    assert payload["customer"] == {
        "name": "ООО Заказчик", "unp": "123456789",
        "legal_address": "г. Минск, ул. Тестовая, 1", "postal_address": None,
        "contacts": {"name": "Иванов И.И.", "phone": "+375291234567", "email": "mail@example.org"},
    }
    assert payload["objects"] == [{"number": "1", "name": "Оборудование", "quantity": "8 шт."}]
    assert len(payload["documents"]) == 1
    document = payload["documents"][0]
    assert document["name"] == "specification.doc"
    assert document["source_url"] == "https://example.org/files/specification.doc"
    assert document["extracted_text"] == "equipment details"
    assert document["extracted_text_truncated"] is False

    monkeypatch.setattr("apps.api.opportunities._download_document", lambda source, url, base_url: iter([b"original bytes"]))
    downloaded = client.get(
        f"/api/v1/tenders/test_source/0/documents/{document['id']}", headers=headers,
    )
    assert downloaded.status_code == 200
    assert downloaded.content == b"original bytes"
    assert downloaded.headers["content-disposition"] == 'attachment; filename="specification.doc"'

    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "2")
    assert client.get("/api/v1/tenders/test_source/0", headers=headers).status_code == 404
    monkeypatch.delenv("INTEGRATION_PROFILE_IDS")
    monkeypatch.setenv("INTEGRATION_TENANT_ID", "2")
    assert client.get("/api/v1/tenders/test_source/0", headers=headers).status_code == 404


def _goszakupki_tender(integration):
    _, session, matches, _ = integration
    tender = matches[0].tender
    tender.source.code = "goszakupki_by"
    tender.source.base_url = "https://goszakupki.by"
    tender.external_id = "3783338"
    tender.url = "https://goszakupki.by/request/view/3783338"
    tender.raw_data = {"attachments": []}
    session.commit()
    return tender


def test_recovers_archive_from_scoped_publication_without_reloading_saved_text(integration, monkeypatch):
    from apps.api import goszakupki_document_inventory as inventory

    client, session, _, headers = integration
    tender = _goszakupki_tender(integration)
    attachment = {"name": "Проект и смета.zip", "url": "https://goszakupki.by/get-file/estimate.zip?download=1"}
    fetch = Mock(return_value=f'<a href="{attachment["url"]}">{attachment["name"]}</a>')
    monkeypatch.setattr(inventory, "_cache", OrderedDict())
    monkeypatch.setattr(inventory, "fetch_tender_html", fetch)
    session.add(TenderDocument(tender_id=tender.id, file_name=attachment["name"], content="text from an earlier version"))
    session.commit()
    url = "/api/v1/tenders/goszakupki_by/3783338"

    assert client.get(url).status_code == 401
    fetch.assert_not_called()
    card = client.get(url, headers=headers).json()
    assert card["document_inventory_complete"]
    (file,) = card["documents"]
    assert file["name"] == attachment["name"] and file["extracted_text"] is None

    download = Mock(return_value=iter([b"archive bytes"]))
    monkeypatch.setattr("apps.api.opportunities._download_document", download)
    response = client.get(f"{url}/documents/{file['id']}", headers=headers)
    assert response.status_code == 200 and response.content == b"archive bytes"
    assert response.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
    fetch.assert_called_once_with(tender.url, timeout=3, max_page_bytes=2 * 1024 * 1024)
    download.assert_called_once_with("goszakupki_by", attachment["url"], tender.source.base_url)
    session.refresh(tender)
    assert tender.raw_data["attachments"] == []

    monkeypatch.setenv("INTEGRATION_TENANT_ID", "2")
    assert client.get(f"{url}/documents/{file['id']}", headers=headers).status_code == 404
    assert download.call_count == 1


def test_inventory_failure_is_temporarily_cached_and_then_retried(integration, monkeypatch):
    from apps.api import goszakupki_document_inventory as inventory

    client, _, _, headers = integration
    _goszakupki_tender(integration)
    fetch = Mock(side_effect=[
        httpx.ConnectError("upstream unavailable"),
        '<a href="/get-file/specification.pdf">ТЗ.pdf</a>',
    ])
    monkeypatch.setattr(inventory, "_cache", OrderedDict())
    monkeypatch.setattr(inventory, "fetch_tender_html", fetch)
    clock = Mock(return_value=1.0)
    monkeypatch.setattr(inventory, "monotonic", clock)
    url = "/api/v1/tenders/goszakupki_by/3783338"
    for _ in range(2):
        card = client.get(url, headers=headers).json()
        assert not card["documents"] and not card["document_inventory_complete"]
    assert fetch.call_count == 1

    clock.return_value = 22.0
    card = client.get(url, headers=headers).json()
    assert card["document_inventory_complete"] and len(card["documents"]) == 1
    assert fetch.call_count == 2


def test_detail_recovers_misparsed_lots_and_attachments_in_the_same_lookup(integration, monkeypatch):
    from apps.api import goszakupki_document_inventory as inventory

    client, session, _, headers = integration
    tender = _goszakupki_tender(integration)
    tender.raw_data = {"lots": [
        {"number": "Техническое обслуживание кондиционеров", "quantity": "Подача предложений"},
        {"number": "Лот ", "quantity": "Место поставки: г. Витебск"},
    ]}
    session.commit()
    fetch = Mock(return_value="""
        <a href="/get-file/specification.pdf">specification.pdf</a>
        <table id="lotsList"><tbody><tr class="lot-row">
          <th class="lot-num">1</th><td class="lot-description">Техническое обслуживание кондиционеров</td>
          <td class="lot-count-price">9 единиц, 1 368.00 BYN</td><td class="lot-status">Подача предложений</td>
        </tr><tr class="lot-inf" id="lot-inf-1"><td>
          <b>Место поставки товара:</b><span class="col-md-6">г. Витебск</span>
        </td></tr></tbody></table>
    """)
    monkeypatch.setattr(inventory, "_cache", OrderedDict())
    monkeypatch.setattr(inventory, "fetch_tender_html", fetch)
    card = client.get("/api/v1/tenders/goszakupki_by/3783338", headers=headers).json()
    assert card["document_inventory_complete"] and len(card["documents"]) == 1
    assert card["lot_inventory_complete"]
    assert len(card["lots"]) == 1 and card["lots"][0]["delivery_place"] == "г. Витебск"
    fetch.assert_called_once_with(tender.url, timeout=3, max_page_bytes=2 * 1024 * 1024)
    session.refresh(tender)
    assert tender.raw_data["lots"][1]["number"] == "Лот "


def test_opportunity_feed_uses_saved_public_lot_fields_without_live_requests(integration, monkeypatch):
    from apps.api import goszakupki_document_inventory as inventory

    client, session, matches, headers = integration
    tender = _goszakupki_tender(integration)
    tender.raw_data = {
        "lot_inventory_complete": True,
        "lots": [{"number": "1", "name": "Монтаж кондиционера", "delivery_place": "г. Лепель",
                  "status": "Подача предложений", "unrelated_raw_field": "do not export"}],
    }
    session.commit()
    source_read = Mock(side_effect=AssertionError("Feed must use saved data"))
    monkeypatch.setattr(inventory, "fetch_tender_html", source_read)
    payload = client.get("/api/v1/opportunities", headers=headers).json()
    item = next(item for item in payload["items"] if item["id"] == matches[0].id)
    assert item["tender"]["lot_inventory_complete"]
    (lot,) = item["tender"]["lots"]
    assert lot["number"] == "1" and lot["delivery_place"] == "г. Лепель"
    assert "unrelated_raw_field" not in lot
    source_read.assert_not_called()


def test_market_uses_its_own_profiles_cursor_and_original_scope(integration, monkeypatch):
    from worker.ingest import get_pending_ai_analysis_max_id, run_ai_analysis_for_new_matches

    client, session, matches, headers = integration
    source = _goszakupki_tender(integration).source
    tenant_id = matches[0].profile.tenant_id
    profile = SearchProfile(tenant_id=tenant_id, name="Общий рынок HVAC", keywords=["HVAC"])
    another_profile = SearchProfile(tenant_id=tenant_id, name="Другая рыночная выборка", keywords=["HVAC"])
    session.add_all([profile, another_profile])
    session.flush()
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=40)
    for index, status in enumerate(("open", "Отменен", "open"), 1):
        tender = Tender(
            source_id=source.id, external_id=str(4000 + index), title=f"Общая закупка {index}",
            url=f"https://goszakupki.by/request/view/{4000 + index}", customer_name="Организация",
            status=status, created_at=old if index == 3 else now, updated_at=old if index == 3 else now,
            raw_data={
                "contacts": {"email": "private@example.test"},
                "lot_inventory_complete": True,
                "lots": [{"number": "1", "name": "Монтаж вентиляции", "delivery_place": "г. Витебск"}],
                "attachments": [{"name": "ТЗ.pdf", "url": "https://goszakupki.by/get-file/specification.pdf"}],
            },
        )
        session.add(tender)
        session.flush()
        session.add(TenderMatch(tender_id=tender.id, profile_id=profile.id, score=15,
                                ai_analysis={"reason": "tenant-only analysis"}))
    session.commit()
    operations = "/api/v1/tender-market/publications"
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", str(matches[0].profile_id))
    monkeypatch.delenv("INTEGRATION_MARKET_PROFILE_IDS", raising=False)
    assert client.get(operations).status_code == 401
    assert client.get(operations, headers=headers).status_code == 503
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(profile.id))
    assert get_pending_ai_analysis_max_id(session, source.code) is None
    assert run_ai_analysis_for_new_matches(session, source.code).selected_count == 0

    response = client.get(operations, params={"limit": 1}, headers=headers)
    assert response.status_code == 200, response.text
    page = response.json()
    (first,) = page["items"]
    assert first["external_id"] == "4001" and first["active"]
    assert first["lot_inventory_complete"] and first["lots"][0]["delivery_place"] == "г. Витебск"
    assert "customer_name" not in first and "contacts" not in first and "ai_analysis" not in first
    next_page = client.get(operations, params={"cursor": page["next_cursor"]}, headers=headers).json()
    assert next_page["items"][0]["external_id"] == "4002" and not next_page["items"][0]["active"]
    assert not next_page["has_more"]
    assert client.get("/api/v1/opportunities", params={"cursor": page["next_cursor"]}, headers=headers).status_code == 400
    crm = client.get("/api/v1/opportunities", headers=headers).json()
    assert all(item["tender"]["external_id"] != "4001" for item in crm["items"])

    detail_url = "/api/v1/tender-market/tenders/goszakupki_by/4001"
    response = client.get(detail_url, headers=headers)
    assert response.status_code == 200 and response.json()["customer"]["contacts"] is None
    document = response.json()["documents"][0]
    monkeypatch.setattr("apps.api.opportunities._download_document", lambda *args: iter([b"original"]))
    assert client.get(f"{detail_url}/documents/{document['id']}", headers=headers).content == b"original"
    assert client.get("/api/v1/tenders/goszakupki_by/4001", headers=headers).status_code == 404
    assert client.get("/api/v1/tender-market/tenders/goszakupki_by/3783338", headers=headers).status_code == 404
    monkeypatch.delenv("INTEGRATION_PROFILE_IDS")
    assert all(item["tender"]["external_id"] != "4001" for item in client.get("/api/v1/opportunities", headers=headers).json()["items"])
    assert client.get("/api/v1/tenders/goszakupki_by/4001", headers=headers).status_code == 404
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", str(matches[0].profile_id))
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(another_profile.id))
    assert client.get(operations, params={"cursor": page["next_cursor"]}, headers=headers).status_code == 400
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(matches[0].profile_id))
    assert client.get(operations, headers=headers).status_code == 503
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "123456789")
    assert client.get(operations, headers=headers).status_code == 503


def test_market_butb_uses_calendar_cutoffs_and_publishes_explicit_deadline_times(integration, monkeypatch):
    client, session, matches, headers = integration
    profile = SearchProfile(tenant_id=matches[0].profile.tenant_id, name="Рынок БУТБ", keywords=["охлаждение"])
    source = TenderSource(code="butb_by", name="БУТБ", base_url="https://zakupki.butb.by")
    session.add_all([profile, source])
    session.flush()
    cutoff = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    for identity, date_only in (("EZ101", True), ("EZ102", False)):
        tender = Tender(
            source_id=source.id, external_id=identity, title="Охлаждение",
            url=f"https://zakupki.butb.by/auctions/viewinvitation.html?auction={identity}",
            status="подача предложений / документов", deadline_at=cutoff,
            raw_data={"deadline_date_only": date_only},
        )
        session.add(tender)
        session.flush()
        session.add(TenderMatch(tender_id=tender.id, profile_id=profile.id, score=20))
    session.commit()
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(profile.id))
    response = client.get("/api/v1/tender-market/publications", headers=headers)
    assert response.status_code == 200
    rows = {item["external_id"]: item for item in response.json()["items"]}
    assert rows["EZ101"]["active"] and rows["EZ101"]["deadline_at"] is None
    assert rows["EZ102"]["active"] and datetime.fromisoformat(rows["EZ102"]["deadline_at"]) == cutoff


def test_market_gias_originals_follow_exact_publication_without_an_extra_profile_match(integration, monkeypatch):
    from apps.api.goszakupki_document_inventory import PublicInventory
    from worker.sources.gias_by import map_gias_tender

    client, session, matches, headers = integration
    tender = matches[0].tender
    tender.source.code = "gias_by"
    tender.source.base_url = "https://gias.by"
    tender.url = "https://gias.by/gias/#/purchase/current/142802"
    tender.external_id = "142802"
    canonical = "https://goszakupki.by/single-source/view/3876716"
    original = "https://goszakupki.by/get-file/tz.docx"
    tender.raw_data = map_gias_tender({"purchaseGiasId": "142802"}, {
        "purchaseGiasId": "142802", "auctionUrl": canonical,
        "organizator": {"location": "г. Минск"},
        "lots": [{"lotNumber": 1, "titleLot": "Монтаж кондиционера", "deliveryLot": "Витебская область, г. Лепель"}],
    })
    tender.status = "open"
    session.commit()
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(matches[0].profile_id))

    def inventory(url):
        assert url == canonical
        return PublicInventory(({"name": "Задание.docx", "url": original},), True, (), False)

    def download(source_code, url, base_url):
        assert (source_code, url, base_url) == ("goszakupki_by", original, "https://goszakupki.by")
        return iter([b"public original"])

    monkeypatch.setattr("apps.api.opportunities.refresh_inventory", inventory)
    monkeypatch.setattr("apps.api.opportunities._download_document", download)
    feed = client.get("/api/v1/tender-market/publications", headers=headers)
    assert feed.status_code == 200
    item = next(row for row in feed.json()["items"] if row["external_id"] == tender.external_id)
    assert item["lot_inventory_complete"]
    assert item["lots"][0]["delivery_place"] == "Витебская область, г. Лепель"
    base = "/api/v1/tender-market/tenders"
    gias_url = f"{base}/gias_by/142802"
    response = client.get(gias_url, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source_url"] == tender.url and data["documents_source_url"] == canonical
    assert data["document_inventory_complete"]
    (document,) = data["documents"]
    assert client.get(f"{gias_url}/documents/{document['id']}", headers=headers).content == b"public original"
    assert client.get(f"{base}/goszakupki_by/3876716", headers=headers).status_code == 404
    assert client.get("/api/v1/tenders/gias_by/142802", headers=headers).status_code == 404
    tender.raw_data = {**tender.raw_data, "canonical_reference_conflict": True}
    session.commit()
    assert client.get(gias_url, headers=headers).json()["documents"] == []
    assert client.get(f"{gias_url}/documents/{document['id']}", headers=headers).status_code == 404


def test_goszakupki_source_customer_fields_reach_scoped_api(integration):
    from pathlib import Path

    client, session, matches, headers = integration
    html = Path(__file__).parent.joinpath(
        "fixtures/goszakupki_customer_details.html"
    ).read_text(encoding="utf-8")
    tender = matches[0].tender
    tender.customer_name = "Организация-заказчик"
    tender.raw_data = parse_tender_details_html(html)
    session.commit()

    response = client.get("/api/v1/tenders/test_source/0", headers=headers)
    assert response.status_code == 200, response.text
    customer = response.json()["customer"]
    assert customer == {
        "name": "Организация-заказчик",
        "unp": "300050210",
        "legal_address": "г. Минск, ул. Примерная, 12",
        "postal_address": None,
        "contacts": {
            "name": "Иванов Иван Иванович",
            "phone": "+375 29 123-45-67",
            "email": "customer@example.by",
        },
    }


def test_document_download_validates_each_redirect(monkeypatch):
    from apps.api import opportunities

    class Response:
        def __init__(self, status_code, headers=None, chunks=()):
            self.status_code = status_code
            self.headers = headers or {}
            self._chunks = chunks

        @property
        def is_redirect(self):
            return 300 <= self.status_code < 400

        def raise_for_status(self):
            if self.status_code >= 400:
                raise HTTPException(self.status_code, "upstream error")

        def iter_bytes(self, chunk_size):
            yield from self._chunks

    class Stream:
        def __init__(self, response):
            self.response = response

        def __enter__(self):
            return self.response

        def __exit__(self, *args):
            return False

    class Client:
        responses = []
        requested_urls = []

        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return Response(200)

        def stream(self, method, url):
            self.requested_urls.append(url)
            return Stream(self.responses.pop(0))

    monkeypatch.setattr(opportunities.httpx, "Client", Client)
    monkeypatch.setattr(opportunities, "_provider_download_settings", lambda source: ({}, True, None))

    Client.responses = [
        Response(302, {"location": "/files/final.doc"}),
        Response(200, {"content-length": "2"}, [b"ok"]),
    ]
    assert list(opportunities._download_document(
        "test_source", "https://example.org/files/start.doc", "https://example.org",
    )) == [b"ok"]
    assert Client.requested_urls == [
        "https://example.org/files/start.doc", "https://example.org/files/final.doc",
    ]

    for partial in (Response(206), Response(200, {"content-range": "bytes 0-1/4"}),
                    Response(200, {"content-length": "10"}, [b"cut"])):
        Client.responses = [partial]
        with pytest.raises(HTTPException, match="document response"):
            list(opportunities._download_document(
                "test_source", "https://example.org/files/start.doc", "https://example.org",
            ))
    Client.requested_urls = []
    Client.responses = [Response(302, {"location": "https://127.0.0.1/private"})]
    with pytest.raises(HTTPException, match="redirect is unavailable"):
        list(opportunities._download_document(
            "test_source", "https://example.org/files/start.doc", "https://example.org",
        ))
    assert Client.requested_urls == ["https://example.org/files/start.doc"]

    monkeypatch.setattr("worker.document_transport.guard_for", lambda source: None)
    Client.requested_urls = []
    Client.responses = [Response(302, {"location": "/request/get-file/456?c=detail&f=1&download=1"})]
    original = "https://goszakupki.by/request/get-file/123?c=detail&f=1&download=1"
    with pytest.raises(HTTPException, match="redirect is unavailable"):
        list(opportunities._download_document("goszakupki_by", original, "https://goszakupki.by"))
    assert Client.requested_urls == [original]

    assert opportunities._safe_source_url("https://example.org:444/doc", "https://example.org") is None
    assert opportunities._safe_source_url("https://user:pass@example.org/doc", "https://example.org") is None
    assert opportunities._safe_source_url("https://example.org/doc", "https://user:pass@example.org") is None
    assert opportunities._safe_source_url(
        "https://cdn.example.org:8443/doc", "https://example.org:8443",
    ) == "https://cdn.example.org:8443/doc"


def test_health_is_json_and_readiness_detects_stopped_worker(monkeypatch):
    import apps.api.health as health
    class Redis:
        def exists(self, key):
            return True
    monkeypatch.setattr(health, "dependencies_ready", lambda: Redis())
    monkeypatch.setattr(health.Worker, "all", lambda **kwargs: [])
    client = TestClient(app)
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/api/ready").status_code == 503
    def failed():
        raise ConnectionError()
    monkeypatch.setattr(health, "dependencies_ready", failed)
    assert client.get("/api/health").status_code == 503


def test_notifications_can_be_disabled_without_touching_database(monkeypatch):
    from worker.notifications import _dispatch_notification_batch
    monkeypatch.setenv("WORKER_NOTIFICATIONS_ENABLED", "false")
    assert _dispatch_notification_batch(None) == (0, 0)


def test_recovery_window_follows_signed_cursor_and_preserves_audience(integration, monkeypatch):
    client, session, matches, headers = integration
    source = _goszakupki_tender(integration).source
    profile = SearchProfile(tenant_id=matches[0].profile.tenant_id, name="market", keywords=["climate"])
    session.add(profile)
    session.flush()
    now = datetime.now(timezone.utc)
    for days in (1, 9, 29, 31):
        changed = now - timedelta(days=days, hours=1)
        tender = Tender(source_id=source.id, external_id=str(9000 + days), title="Cooling",
                        url=f"https://goszakupki.by/request/view/{days}", status="closed",
                        updated_at=now - timedelta(days=40) if days == 9 else changed, deadline_at=changed)
        session.add(tender)
        session.flush()
        session.add(TenderMatch(tender_id=tender.id, profile_id=profile.id, score=20,
                                created_at=now if days in (9, 31) else changed))
    session.commit()
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(profile.id))
    monkeypatch.delenv("REDIS_URL", raising=False)
    endpoint = "/api/v1/tender-market/publications"
    late, = client.get(endpoint, headers=headers).json()["items"]
    assert late["external_id"] == "9009" and not late["active"]
    result = client.get(endpoint, params={"history_days": 30, "limit": 1}, headers=headers).json()
    assert result["history_days"] == 30 and len(result["source_health"]) == 4
    assert all(item["state"] == "unknown" for item in result["source_health"])
    cursor = result["next_cursor"]
    page = client.get(endpoint, params={"cursor": cursor, "history_days": 1}, headers=headers).json()
    assert page["history_days"] == 30
    assert [item["external_id"] for item in page["items"]] == ["9009", "9029"]
    assert all(not item["active"] for item in page["items"])
    assert client.get(endpoint, params={"cursor": cursor + "x"}, headers=headers).status_code == 400
    assert client.get(endpoint, params={"history_days": 31}, headers=headers).status_code == 422


def test_source_denial_before_stream_returns_503(monkeypatch):
    from types import SimpleNamespace
    from apps.api import opportunities
    from worker.source_guard import SourceBlocked

    denied = Mock(side_effect=SourceBlocked())
    monkeypatch.setattr(opportunities, "_document_links", lambda *args, **kwargs: (
        [SimpleNamespace(id="1", name="spec.pdf", source_url="https://goszakupki.by/file")], True, None,
    ))
    monkeypatch.setattr(opportunities.guard_for("goszakupki_by"), "ensure_available", denied)
    source = SimpleNamespace(code="goszakupki_by", base_url="https://goszakupki.by")
    with pytest.raises(HTTPException) as error:
        opportunities._tender_document_response(SimpleNamespace(source=source), "1", None)
    assert error.value.status_code == 503
    denied.assert_called_once()


@pytest.mark.parametrize("market", [False, True])
def test_recovered_gias_cached_download_requires_current_scope_and_procedure(integration, tmp_path, monkeypatch, market):
    from worker.document_cache import store_document
    from worker.sources.originals import document_id

    client, session, matches, headers = integration
    monkeypatch.setenv("DOCUMENT_CACHE_DIR", str(tmp_path))
    if market:
        monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(matches[0].profile_id))
    tender = matches[0].tender
    tender.source.code, tender.source.base_url = "gias_by", "https://gias.by"
    tender.url = "https://gias.by/gias/#/purchase/current/123"
    tender.external_id = "123"
    origin = "https://goszakupki.by/request/view/456"
    file = "https://goszakupki.by/request/get-file/456?c=detail&f=1&download=1"
    doc = document_id("TZ.pdf", file)
    tender.raw_data = {"raw_data": {"purchaseGiasId": "123", "auctionUrl": origin,
                        "links": [{"name": "TZ.pdf", "link": file}, {"name": "x", "link": "https://evil.test"}]}}
    session.commit()
    assert store_document(origin, doc, [b"%PDF-1.6"])
    monkeypatch.setattr("apps.api.opportunities.refresh_inventory", Mock(return_value=None))
    monkeypatch.setattr("apps.api.opportunities._download_document", Mock(side_effect=AssertionError))
    base = "/api/v1/" + ("tender-market/" if market else "") + "tenders/gias_by/"
    endpoint = base + "123"
    data = client.get(endpoint, headers=headers).json()
    assert data["documents_source_url"] == origin and data["source_url"] == tender.url
    assert not data["document_inventory_complete"]
    assert [row["id"] for row in data["documents"]] == [doc]
    path = "/documents/" + doc
    assert client.get(endpoint + path, headers=headers).content == b"%PDF-1.6"
    assert client.get(base + matches[1].tender.external_id + path, headers=headers).status_code == 404
    tender.raw_data = {**tender.raw_data, "canonical_reference_conflict": True}
    session.commit()
    assert client.get(endpoint + path, headers=headers).status_code == 404


def test_native_inventory_rejects_another_kind_with_the_same_id(integration, monkeypatch):
    monkeypatch.setattr("apps.api.opportunities.refresh_inventory", Mock(return_value=None))
    client, session, matches, headers = integration
    tender = matches[0].tender
    tender.source.code, tender.source.base_url = "goszakupki_by", "https://goszakupki.by"
    tender.url = "https://goszakupki.by/request/view/456"
    tender.external_id = "456"
    file = "https://goszakupki.by/request/get-file/456?c=detail&f=1&download=1"
    tender.raw_data = {"attachments": [{"name": "spec.pdf", "url": file},
                                      {"name": "wrong.pdf", "url": file.replace("request", "auction")}]}
    session.commit()
    data = client.get("/api/v1/tenders/goszakupki_by/456", headers=headers).json()
    assert [row["name"] for row in data["documents"]] == ["spec.pdf"]
    assert not data["document_inventory_complete"]


def _first_tender(client, headers):
    return client.get("/api/v1/opportunities", headers=headers).json()["items"][0]["tender"]


def test_feed_distinguishes_confirmed_zero_unknown_and_partial_without_network(integration, monkeypatch):
    from worker.sources.goszakupki_by import details_with_files

    client, session, _, headers = integration
    tender = _goszakupki_tender(integration)
    no_read = Mock(side_effect=AssertionError("list endpoint must not read the upstream"))
    monkeypatch.setattr("apps.api.opportunities.refresh_inventory", no_read)
    monkeypatch.setattr("apps.api.opportunities._download_document", no_read)
    file = "https://goszakupki.by/request/get-file/3783338?c=detail&f=1&download=1"
    good = {"name": "ТЗ.pdf", "url": file}
    wrong = {"name": "Other.pdf", "url": file.replace("request", "auction")}
    cases = [
        ({}, None, False),
        (details_with_files("<p>Войдите</p>", tender.url), None, False),
        (details_with_files("<p>Документы отсутствуют.</p>", tender.url), 0, True),
        ({"attachments": [good, wrong]}, 1, False),
        ({"attachments": [good, good]}, 1, True),
        ({"attachments": [good], "original_inventory_complete": False}, 1, False),
        ({"attachments": [wrong], "original_inventory_complete": True}, None, False),
        ({"attachments": [good], "canonical_reference_conflict": True}, None, False),
    ]
    for raw, count, complete in cases:
        tender.raw_data = raw
        session.commit()
        item = _first_tender(client, headers)
        assert item["document_count"] == count
        assert item["document_inventory_complete"] is complete
        assert "documents" not in item and "attachments" not in item
    no_read.assert_not_called()


@pytest.mark.parametrize("market", [False, True])
@pytest.mark.parametrize("delegated", [False, True])
def test_refresh_partial_inventory_and_download_new_link(integration, monkeypatch, market, delegated):
    from apps.api import goszakupki_document_inventory as inventory

    client, session, matches, headers = integration
    tender = _goszakupki_tender(integration)
    origin = tender.url
    first = origin.replace("/view/", "/get-file/") + "?c=detail&f=1&download=1"
    second = first.replace("f=1", "f=2")
    saved = {"attachments": [{"name": "Old.pdf", "url": first}], "original_inventory_complete": False}
    if delegated:
        tender.source.code, tender.source.base_url = "gias_by", "https://gias.by"
        tender.url, tender.external_id = "https://gias.by/gias/#/purchase/current/123", "123"
        saved["raw_data"] = {"purchaseGiasId": "123", "auctionUrl": origin}
    tender.raw_data = saved
    session.add(TenderDocument(tender_id=tender.id, file_name="New.pdf", content="stale text"))
    session.commit()
    if market:
        monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", str(matches[0].profile_id))
    fetch = Mock(return_value=f'<a href="{first}">Renamed.pdf</a><a href="{second}">New.pdf</a>')
    download = Mock(return_value=iter([b"new file"]))
    monkeypatch.setattr(inventory, "_cache", OrderedDict())
    monkeypatch.setattr(inventory, "fetch_tender_html", fetch)
    monkeypatch.setattr("apps.api.opportunities._download_document", download)
    if not market:
        item = _first_tender(client, headers)
        assert item["document_count"] == 1 and not item["document_inventory_complete"]
        fetch.assert_not_called()
    route = "/api/v1/" + ("tender-market/" if market else "") + "tenders/"
    endpoint = route + tender.source.code + "/" + tender.external_id
    assert client.get(endpoint).status_code == 401
    fetch.assert_not_called()
    detail = client.get(endpoint, headers=headers).json()
    assert detail["document_inventory_complete"]
    assert [doc["name"] for doc in detail["documents"]] == ["Old.pdf", "New.pdf"]
    new = detail["documents"][1]
    assert new["extracted_text"] is None
    download.assert_not_called()
    path = endpoint + "/documents/" + new["id"]
    assert client.get(path, headers=headers).content == b"new file"
    fetch.assert_called_once_with(origin, timeout=3, max_page_bytes=2 * 1024 * 1024)
    download.assert_called_once_with("goszakupki_by", second, "https://goszakupki.by")
    assert client.get(path + "bad", headers=headers).status_code == 404
    session.refresh(tender)
    assert tender.raw_data == saved
    if delegated:
        assert detail["documents_source_url"] == origin
        assert client.get(route + "goszakupki_by/3783338", headers=headers).status_code == 404
        tender.raw_data = {**saved, "canonical_reference_conflict": True}
        session.commit()
        assert client.get(path, headers=headers).status_code == 404
        assert not client.get(endpoint, headers=headers).json()["documents"]
        download.assert_called_once()


def test_gias_detail_recovers_exact_saved_original_without_cross_scope_text(integration, monkeypatch):
    client, session, matches, headers = integration
    tender = matches[0].tender
    tender.source.code, tender.source.base_url = "gias_by", "https://gias.by"
    tender.url, tender.external_id = "https://gias.by/gias/#/purchase/current/123", "123"
    origin = "https://goszakupki.by/auction/view/123"
    file = origin.replace("/view/", "/get-file/") + "?c=detail&f=2&download=1"
    tender.raw_data = {"raw_data": {"purchaseGiasId": "123", "auctionUrl": origin}}
    source = TenderSource(code="goszakupki_by", name="GOS", base_url="https://goszakupki.by")
    mirror = Tender(source=source, external_id="123", title="Original", url=origin,
                    raw_data={"attachments": [{"name": "spec.pdf", "url": file}]})
    session.add(mirror)
    session.flush()
    session.add(TenderDocument(tender_id=mirror.id, file_name="spec.pdf", content="private text"))
    session.commit()
    monkeypatch.setattr("apps.api.opportunities.refresh_inventory", Mock(side_effect=AssertionError))
    endpoint = "/api/v1/tenders/gias_by/123"
    data = client.get(endpoint, headers=headers).json()
    doc, = data["documents"]
    assert data["document_inventory_complete"] and data["documents_source_url"] == origin
    assert doc["source_url"] == file and doc["extracted_text"] is None
    source.is_active = False
    session.commit()
    assert not client.get(endpoint, headers=headers).json()["documents"]
    assert client.get(endpoint + "/documents/" + doc["id"], headers=headers).status_code == 404


def test_explicit_empty_page_does_not_confirm_stale_links(integration, monkeypatch):
    from worker.ingest import enrich_tender_if_needed
    from worker.sources import goszakupki_by

    client, session, _, headers = integration
    tender = _goszakupki_tender(integration)
    tender.raw_data = {
        "url": tender.url,
        "attachments": [{"name": "Old.pdf", "url": "https://goszakupki.by/get-file/old.pdf"}],
        "original_inventory_complete": True,
    }
    monkeypatch.setattr(goszakupki_by, "fetch_tender_html", Mock(return_value="<p>Файлы отсутствуют</p>"))
    enrich_tender_if_needed(session, tender, True, 0, "goszakupki_by")
    session.commit()
    item = _first_tender(client, headers)
    assert item["document_count"] == 1 and not item["document_inventory_complete"]


def test_empty_gias_lookup_does_not_claim_a_delegated_inventory(integration, monkeypatch):
    client, session, matches, headers = integration
    tender = matches[0].tender
    tender.source.code, tender.source.base_url = "gias_by", "https://gias.by"
    tender.url, tender.external_id = "https://gias.by/gias/#/purchase/current/123", "123"
    tender.raw_data = {"raw_data": {
        "purchaseGiasId": "123", "auctionUrl": "https://goszakupki.by/auction/view/123",
    }}
    session.commit()
    monkeypatch.setattr("apps.api.opportunities.refresh_inventory", Mock(return_value=None))
    data = client.get("/api/v1/tenders/gias_by/123", headers=headers).json()
    assert data["documents"] == [] and data["documents_source_url"] is None
    assert data["document_inventory_complete"] is False


INVITATION = "/api/v1/invitations/tenders/goszakupki_by/3959649"
PUBLICATION = "https://goszakupki.by/request/view/3959649"
FILE_LINK = "https://goszakupki.by/request/get-file/3959649?c=detail&f=1&download=1"
FILE_PAGE = '<h1>Поставка</h1><a href="/request/get-file/3959649?c=detail&amp;f=1">ТЗ.pdf</a>'


@pytest.fixture
def invitation(integration, monkeypatch):
    client, session, matches, headers = integration
    source = TenderSource(code="goszakupki_by", name="GOS", base_url="https://goszakupki.by")
    session.add(source)
    session.commit()
    monkeypatch.setenv("INTEGRATION_INVITATIONS_ENABLED", "true")
    monkeypatch.setattr("apps.api.goszakupki_document_inventory._cache", OrderedDict())
    fetch = Mock(return_value=FILE_PAGE)
    monkeypatch.setattr("apps.api.goszakupki_document_inventory.fetch_tender_html", fetch)
    download = Mock(side_effect=lambda *args: iter([b"file"]))
    monkeypatch.setattr("apps.api.opportunities._download_document", download)
    monkeypatch.setattr("apps.api.opportunities.cached_chunks", Mock(return_value=None))
    return client, session, headers, source, fetch, download


def test_invitation_requires_opt_in_active_tenant_and_source(invitation, monkeypatch):
    client, session, headers, source, fetch, download = invitation
    for url in (INVITATION, INVITATION + "/documents/" + "a" * 64):
        monkeypatch.delenv("INTEGRATION_INVITATIONS_ENABLED", raising=False)
        assert client.get(url + "?kind=request").status_code == 401
        assert client.get(url + "?kind=request", headers=headers).status_code == 403
        monkeypatch.setenv("INTEGRATION_INVITATIONS_ENABLED", "true")
        tenant = session.get(Tenant, 1)
        tenant.is_active = False
        session.commit()
        assert client.get(url + "?kind=request", headers=headers).status_code == 403
        tenant.is_active = True
        source.is_active = False
        session.commit()
        assert client.get(url + "?kind=request", headers=headers).status_code == 404
        source.is_active = True
        session.commit()
    fetch.assert_not_called()
    download.assert_not_called()


def test_invitation_normalized_native_identity_outside_profiles(invitation, integration):
    client, session, headers, source, fetch, download = invitation
    tender = integration[2][1].tender  # second tenant only
    tender.source = source
    tender.url = PUBLICATION
    tender.external_id = "3959649"
    tender.raw_data = {"source_number": "auc0003959649", "contacts": {"name": "Private"},
                       "attachments": [{"name": "Old.pdf", "url": FILE_LINK}]}
    session.commit()
    assert client.get("/api/v1/tenders/goszakupki_by/3959649", headers=headers).status_code == 404
    response = client.get(INVITATION, headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"source", "external_id", "title", "deadline_at", "source_url",
                            "documents", "document_inventory_complete"}
    assert payload["source_url"] == PUBLICATION and payload["source"] == "goszakupki_by"
    assert payload["title"] == tender.title and payload["deadline_at"] is not None
    assert payload["external_id"] == "3959649" and payload["document_inventory_complete"]
    assert len(payload["documents"]) == 1
    document = payload["documents"][0]
    assert document == {"id": document["id"], "name": "ТЗ.pdf", "source_url": FILE_LINK}
    assert client.get(INVITATION + "?kind=request", headers=headers).json() == payload
    fetch.assert_called_once_with(PUBLICATION, timeout=3, max_page_bytes=2 * 1024 * 1024)
    download.assert_not_called()


@pytest.mark.parametrize("suffix", [
    "03959649", "auc0003959649", "0", "１２３４", "3959649?kind=unknown", "3959649?kind=auction&kind=request",
    "3959649?kind=request%2fother", "3959649?url=https://example.org", "3959649/documents/invalid?kind=request",
])
def test_invitation_rejects_malformed_input_before_fetch(invitation, suffix):
    client, _, headers, _, fetch, download = invitation
    assert client.get(INVITATION.rsplit("/", 1)[0] + "/" + suffix, headers=headers).status_code == 422
    fetch.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("raw, url, query", [
    ({"source_number": "auc0003959650"}, PUBLICATION, ""),
    ({"source_number": "auc0003959649extra"}, PUBLICATION, ""),
    ({"canonical_url": PUBLICATION.replace("request", "auction")}, PUBLICATION, ""),
    ({"canonical_reference_conflict": True}, PUBLICATION, "?kind=request"),
    ({}, PUBLICATION, "?kind=auction"),
    ({}, PUBLICATION + "0", "?kind=request"),
    ({}, "https://example.org/request/view/3959649", ""),
])
def test_invitation_native_conflicts_fail_closed(invitation, raw, url, query):
    client, session, headers, source, fetch, download = invitation
    session.add(Tender(source_id=source.id, external_id="3959649", title="Example", url=url, raw_data=raw))
    session.commit()
    assert client.get(INVITATION + query, headers=headers).status_code == 409
    fetch.assert_not_called()
    download.assert_not_called()


def test_invitation_only_exact_link_without_index_and_recheck_before_stream(invitation, monkeypatch):
    client, session, headers, _, fetch, download = invitation
    other = session.scalar(select(Tender))
    other.external_id = "3959649"
    other.raw_data = {"source_number": "auc0003959649", "canonical_url": PUBLICATION}
    session.commit()
    assert client.get(INVITATION, headers=headers).status_code == 404
    fetch.assert_not_called()
    initial_count = session.scalar(select(func.count(Tender.id)))
    fetch.return_value = FILE_PAGE + '''
        <a href="/request/get-file/3959650?c=detail&amp;f=2">Foreign.pdf</a>
        <a href="/auction/get-file/3959649?c=detail&amp;f=2">Wrong type</a>
        <a href="/get-file/shared.pdf">Unbound.pdf</a>
        <a href="/request/get-file/3959649?c=detail&amp;f=2&amp;url=foreign">Wrong args</a>
        <a href="https://example.org/request/get-file/3959649?c=detail&amp;f=1">External</a>
    '''
    payload = client.get(INVITATION + "?kind=request", headers=headers).json()
    assert payload["title"] == "Поставка" and payload["deadline_at"] is None
    assert not payload["document_inventory_complete"]
    assert len(payload["documents"]) == 1
    ident = payload["documents"][0]["id"]
    document_url = INVITATION + "/documents/" + ident
    assert client.get(document_url, headers=headers).status_code == 404
    assert client.get(INVITATION + "/documents/" + "a" * 64 + "?kind=request", headers=headers).status_code == 404
    download.assert_not_called()
    assert client.get(document_url + "?kind=request", headers=headers).content == b"file"
    download.assert_called_once_with("goszakupki_by", FILE_LINK, "https://goszakupki.by")
    fetch.assert_called_once()
    monkeypatch.setattr("apps.api.goszakupki_document_inventory._cache", OrderedDict())
    cache = Mock(return_value=iter([b"old"]))
    monkeypatch.setattr("apps.api.opportunities.cached_chunks", cache)
    fetch.return_value = FILE_PAGE.replace("f=1", "f=2")
    assert client.get(document_url + "?kind=request", headers=headers).status_code == 404
    cache.assert_not_called()
    assert session.scalar(select(func.count(Tender.id))) == initial_count


@pytest.mark.parametrize("html, status", [
    ("<h1>Вход</h1>", 404),
    ('<a href="/request/view/3959649">Related</a><p>Файлы отсутствуют</p>', 404),
    ('<li class="active"><a href="/auction/view/3959649">Other</a></li>' + FILE_PAGE, 409),
    ('<link rel="canonical" href="/request/view/123">' + FILE_PAGE, 409),
    ('<li class="active"><a href="/request/view/3959649">Current</a></li><p>Файлы отсутствуют</p>', 200),
    (None, 503),
])
def test_invitation_verify_current_publication_page(invitation, html, status):
    client, _, headers, _, fetch, download = invitation
    if html is None:
        fetch.side_effect = httpx.ReadTimeout("timeout")
    else:
        fetch.return_value = html
    response = client.get(INVITATION + "?kind=request", headers=headers)
    assert response.status_code == status
    if status == 200:
        assert response.json()["document_inventory_complete"] and response.json()["documents"] == []
    download.assert_not_called()
