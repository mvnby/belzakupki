from unittest.mock import MagicMock

import httpx
import pytest

from worker.analyzer import deepseek_client, text_extractor
from worker.document_transport import download_document
from worker.ingest import run_ai_analysis_for_new_matches
from worker.sources import goszakupki_by as gos, icetrade_by as ice
from worker.sources.proxy import source_proxy_options


@pytest.fixture
def routed(monkeypatch):
    monkeypatch.setenv("GOSZAKUPKI_PROXY", "http://honor-proxy:3128")
    monkeypatch.setenv("ICETRADE_PROXY", "http://ice-proxy:3129")
    redis = MagicMock()
    redis.exists.return_value = 0
    monkeypatch.setattr("worker.source_guard._redis", lambda: redis)
    monkeypatch.setattr(ice, "_apply_throttling", lambda: None)
    calls = []

    def respond(transport, request):
        proxy = transport._pool._proxy_url
        calls.append((request.url.host, proxy.host, proxy.port))
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://other.example/file"})
        if request.url.path == "/local":
            return httpx.Response(302, headers={"Location": "/file"})
        return httpx.Response(200, text='<table id="auctions-list"></table>')

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    return calls


@pytest.mark.parametrize(("source", "code", "search", "route"), [
    (gos, "goszakupki_by", gos.GoszakupkiSearch(), ("goszakupki.by", b"honor-proxy", 3128)),
    (ice, "icetrade_by", ice.IcetradeSearch(), ("icetrade.by", b"ice-proxy", 3129)),
])
def test_proxy_selected_for_search_details_results_and_documents(routed, source, code, search, route):
    url = source.BASE_URL + "/notice"
    source.fetch_tenders(limit=1)
    source.fetch_tenders_for_searches([search])
    source.fetch_tender_attachments(url)
    source.fetch_tender_result(url)
    assert b"".join(download_document(code, url, source.BASE_URL))
    assert routed == [route] * (10 if source is gos else 6)


def test_same_origin_redirect_allowed_and_cross_origin_redirect_rejected(routed):
    with ice._create_client(ice.should_verify_ssl()) as client:
        assert client.get(ice.BASE_URL + "/local").status_code == 200
        with pytest.raises(httpx.RequestError, match="destination"):
            client.get(ice.BASE_URL + "/redirect")
    assert routed == [("icetrade.by", b"ice-proxy", 3129)] * 3


@pytest.mark.parametrize("url", [
    "https://goszakupki.by.evil.test/", "https://sub.goszakupki.by/",
    "https://name:secret@goszakupki.by/", "http://goszakupki.by/", "https://goszakupki.by:8443/", "https://icetrade.by/",
])
def test_unexpected_origin_never_reaches_transport(routed, url):
    with httpx.Client(**source_proxy_options("goszakupki_by")) as client:
        with pytest.raises(httpx.RequestError, match="destination"):
            client.get(url)
    assert routed == []


def test_empty_and_unrelated_routes_leave_transport_unchanged(monkeypatch):
    monkeypatch.setenv("GOSZAKUPKI_PROXY", "http://honor-proxy:3128")
    monkeypatch.setenv("ICETRADE_PROXY", "")
    for source in ("icetrade_by", "butb_by", "gias_by", "unknown"):
        assert not source_proxy_options(source)
    monkeypatch.delenv("GOSZAKUPKI_PROXY")
    assert not source_proxy_options("goszakupki_by")


@pytest.mark.parametrize("url", [
    "http://host:0", "http://host:99999", "https://host:-1", "socks5://host:3128",
    "bad://name:secret@host", "http://name:secret@host", "http://host:3128/?secret",
])
def test_invalid_proxy_does_not_expose_credentials(monkeypatch, url):
    monkeypatch.setenv("GOSZAKUPKI_PROXY", url)
    with pytest.raises(ValueError) as error:
        source_proxy_options("goszakupki_by")
    assert str(error.value) == "Invalid GOSZAKUPKI_PROXY configuration"


@pytest.mark.parametrize("url", ["http://host:1", "https://host:65535", "https://host"])
def test_proxy_accepts_http_and_https(monkeypatch, url):
    monkeypatch.setenv("GOSZAKUPKI_PROXY", url)
    assert source_proxy_options("goszakupki_by")["proxy"].url == httpx.URL(url)


def test_gos_cookie_never_reaches_external_redirect(monkeypatch, routed):
    monkeypatch.setenv("GOSZAKUPKI_COOKIE", "session=test-only")
    seen = []

    def respond(transport, request):
        seen.append((request.url.host, request.headers.get("cookie")))
        return httpx.Response(302, headers={"Location": "https://other.example/file"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    with pytest.raises(httpx.RequestError, match="destination"):
        gos.fetch_tender_html(gos.BASE_URL + "/notice")
    assert seen == [("goszakupki.by", "session=test-only")]


@pytest.mark.parametrize(("source", "code", "route"), [
    (gos, "goszakupki_by", ("goszakupki.by", b"honor-proxy", 3128)),
    (ice, "icetrade_by", ("icetrade.by", b"ice-proxy", 3129)),
])
def test_ai_attachment_download_uses_source_proxy(monkeypatch, routed, source, code, route):
    match = MagicMock(id=1)
    match.profile.tenant_id = None
    match.tender.id = 1
    match.tender.url = source.BASE_URL + "/request/view/1"
    match.tender.raw_data = {}
    session = MagicMock()
    session.execute.return_value.scalars.return_value = [match]
    monkeypatch.setattr(deepseek_client, "is_ai_provider_configured", lambda tenant: True)
    monkeypatch.setattr(deepseek_client, "analyze_relevance_by_metadata", lambda **kw: {"relevant": True})
    analyze = MagicMock(return_value={"relevant": True})
    monkeypatch.setattr(deepseek_client, "analyze_tender_relevance", analyze)
    monkeypatch.setattr(source, "fetch_tender_attachments", lambda url: [
        {"name": "notice.pdf", "url": source.BASE_URL + "/file"},
    ])
    monkeypatch.setattr(text_extractor, "extract_text_from_file", lambda path: "downloaded document")

    run_ai_analysis_for_new_matches(session, code)

    assert routed == [route] * (2 if source is gos else 1)
    assert "downloaded document" in analyze.call_args.kwargs["documents_text"]


@pytest.mark.parametrize("body, mime", [
    (b"", "application/pdf"),
    (b"<html><form>Sign in</form></html>", "application/octet-stream"),
    (b"Access denied", "text/plain"),
    (b"<div>Login required</div>", "text/html; charset=utf-8"),
    (b"<div>Login required</div>", "application/xhtml+xml"),
])
def test_api_rejects_empty_or_login_page_as_attachment(monkeypatch, routed, body, mime):
    from fastapi import HTTPException
    from apps.api.opportunities import _download_document

    def upstream(transport, request):
        assert transport._pool._proxy_url.host == b"honor-proxy"
        return httpx.Response(200, headers={"Content-Type": mime}, content=body if request.url.path == "/download" else b"home")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", upstream)
    with pytest.raises(HTTPException) as exc:
        next(_download_document("goszakupki_by", gos.BASE_URL + "/download", gos.BASE_URL))
    assert exc.value.status_code == 502


def test_api_public_inventory_and_uncached_download_use_honor(monkeypatch, routed):
    from apps.api.goszakupki_document_inventory import refresh_inventory
    from apps.api.opportunities import _download_document

    def upstream(transport, request):
        routed.append((request.url.host, transport._pool._proxy_url.host))
        if "/view/" in request.url.path:
            data = b'<a href="/request/get-file/456721?c=detail&amp;f=123">file.pdf</a>'
        elif "/get-file/" in request.url.path:
            data = b"%PDF-1.7 original"
        else:
            data = b"home"
        return httpx.Response(200, stream=httpx.ByteStream(data))

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", upstream)
    inventory = refresh_inventory(gos.BASE_URL + "/request/view/456721")
    assert inventory and inventory.complete
    url = inventory.attachments[0]["url"]
    assert b"".join(_download_document("goszakupki_by", url, gos.BASE_URL)) == b"%PDF-1.7 original"
    assert routed == [("goszakupki.by", b"honor-proxy")] * 4


def test_gias_analysis_uses_cached_original_and_preserves_lots(monkeypatch, tmp_path):
    from worker.document_cache import store_document
    from worker.sources.originals import document_id
    from worker import document_transport
    from unittest.mock import Mock

    key = "https://goszakupki.by/marketing/view/789"
    url = "https://goszakupki.by/marketing/get-file/789?c=detail&f=0&download=1"
    monkeypatch.setenv("DOCUMENT_CACHE_DIR", str(tmp_path))
    assert store_document(key, document_id("TZ.pdf", url), iter([b"%PDF-1.6 test"]))
    match = MagicMock(id=1)
    match.profile.tenant_id = None
    tender = match.tender
    tender.id, tender.external_id, tender.description = 1, "123", "Описание"
    tender.url = "https://gias.by/gias/#/purchase/current/123"
    tender.raw_data = {"lots": [{"name": "Монтаж"}], "raw_data": {
        "purchaseGiasId": "123", "auctionUrl": key, "links": [{"name": "TZ.pdf", "link": url}]}}
    session = MagicMock()
    session.execute.return_value.scalars.return_value = [match]
    monkeypatch.setattr(document_transport, "download_document", Mock(side_effect=AssertionError))
    monkeypatch.setattr(deepseek_client, "is_ai_provider_configured", lambda tenant: True)
    monkeypatch.setattr(deepseek_client, "analyze_relevance_by_metadata", lambda **kw: {"relevant": True})
    analyze = MagicMock(return_value={"relevant": True})
    monkeypatch.setattr(deepseek_client, "analyze_tender_relevance", analyze)
    monkeypatch.setattr(text_extractor, "extract_text_from_file", lambda path: "Кондиционер")
    run_ai_analysis_for_new_matches(session, "gias_by")
    assert all(t in analyze.call_args.kwargs["documents_text"] for t in ("Кондиционер", "Монтаж", "Описание"))
    document_transport.download_document.assert_not_called()
