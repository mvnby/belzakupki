from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from worker.market_terms import market_scoring_keywords, market_search_profiles
from worker.sources import goszakupki_by as gos, icetrade_by as ice


def profile(**changes):
    values = dict(id=8, tenant_id=1, keywords=["кондиционер", "старый запрос"], regions=[], categories=[])
    return SimpleNamespace(**{**values, **changes})


@pytest.mark.parametrize("source,key,value", [(gos, "TendersSearch[region][]", "5"), (ice, "r[6]", "6")])
def test_region_only_search_stays_local(source, key, value):
    first, second = source.build_dynamic_searches([profile(keywords=[], regions=["6"]), profile(keywords=["x"])])
    assert parse_qs(urlsplit(source.build_search_url(first)).query)[key] == [value]
    assert first.regions == ("6",) and second.text == "x"
    assert not second.regions


@pytest.mark.parametrize("source", [gos, ice])
def test_only_isolated_hvac_market_gets_targeted_queries(monkeypatch, source):
    monkeypatch.setenv("INTEGRATION_PROFILE_IDS", "1")
    monkeypatch.setenv("INTEGRATION_MARKET_PROFILE_IDS", "8")
    words = ["кондиционер", "старый запрос", "сплит-система", "вентиляция", "холодильное оборудование"]
    market = profile(keywords=words.copy(), categories=["28.25.12.200", "12.34.56"])
    queries = source.build_dynamic_searches(market_search_profiles([market], targeted=True))
    assert all(not query.regions for query in queries)
    assert len(queries) == len(set(queries))
    assert {q.okrb for q in queries if q.okrb} == {
        "43.22.12.190", "43.22.12.290", "28.25.12.200", "28.25.12.400",
        "28.25.20.000", "28.99.39.800", "12.34.56",
    }
    assert {q.text for q in queries[:6]} >= set(market.keywords[:2])
    assert {q.text for q in queries} >= set(market.keywords)
    assert {q.text for q in queries} >= {
        "чиллер", "VRV", "VRF", "сплит система", "сплит-система", "вентиляция",
        "рекуператор", "холодильная камера", "монтаж кондиционеров",
    }
    scores = market_scoring_keywords(market)
    assert {"кондиционер", "старый запрос", "чиллер", "сплит система"} <= set(scores)
    assert "28.25.12.200" not in scores
    assert market.keywords == words
    assert market.categories == ["28.25.12.200", "12.34.56"]
    assert "чиллер" not in list(market_search_profiles([market]))[0].keywords
    for other in (profile(id=1, keywords=words), profile(keywords=["кондиционер"]),
                  profile(keywords=words, regions=["2"])):
        assert "чиллер" not in market_scoring_keywords(other)
        assert "чиллер" not in list(market_search_profiles([other], targeted=True))[0].keywords
    monkeypatch.delenv("INTEGRATION_MARKET_PROFILE_IDS")
    assert "чиллер" not in market_scoring_keywords(market)


class Progress(dict):
    set = dict.__setitem__


def test_scheduled_ice_rotates_whole_pages_only_after_commit(monkeypatch):
    redis = Progress()
    profiles = [profile(keywords=list("abcd"), regions=["2"])]
    requests = []

    def get(client, method, url):
        params = parse_qs(urlsplit(url).query)
        assert params["r[2]"] == ["2"]
        word = params["search_text"][0]
        page = int(params.get("p", ["1"])[0])
        requests.append((word, page))
        start = 100 * ord(word) + (page - 1) * 20
        rows = "".join(
            f'<tr><td><a href="/tenders/all/view/{i}">AC</a></td><td>Customer</td>'
            f'<td></td><td>{i}</td><td>10</td><td>2028-01-03</td></tr>'
            for i in range(start, min(start + 20, 100 * ord(word) + 25))
        )
        link = '<a href="?p=2">2</a>' if page == 1 else '<a href="https://invalid.example/?p=3">3</a>'
        return httpx.Response(200, text=f'<table id="auctions-list">{rows}</table>{link}')

    monkeypatch.setattr(ice, "_create_client", lambda _: nullcontext(None))
    monkeypatch.setattr(ice, "_execute_request", get)

    def run():
        scan = ice.IcetradeScan(redis, profiles, market_only=True)
        return scan, ice.fetch_dynamic_tenders(profiles, scan=scan, balanced=True, limit=60)

    _, first = run()
    assert len(first) == 60 and not redis
    assert requests == [("a", 1), ("b", 1), ("c", 1)]
    requests.clear()
    ids = set()
    for _ in range(3):
        before = len(requests)
        scan, rows = run()
        assert len(requests) - before <= 3
        ids.update(row["external_id"] for row in rows)
        scan.save()
    assert requests[:8] == [(word, page) for page in [1, 2] for word in "abcd"]
    assert len(ids) == 100
    assert ice.IcetradeScan(redis, profiles).key not in redis
    assert ice.IcetradeScan(redis, [profile(tenant_id=2)], market_only=True).key not in redis


def test_sparse_ice_results_do_not_exhaust_all_terms(monkeypatch):
    profiles = [profile(keywords=list("abcdefghij"))]
    get = Mock(return_value=httpx.Response(200, text='<table id="auctions-list"></table>'))
    monkeypatch.setattr(ice, "_create_client", lambda _: nullcontext(None))
    monkeypatch.setattr(ice, "_execute_request", get)
    redis = Progress()
    scan = ice.IcetradeScan(redis, profiles)
    assert not ice.fetch_dynamic_tenders(profiles, scan=scan)
    assert get.call_count == 3
    scan.save()
    original = dict(redis)
    get.side_effect = [get.return_value, RuntimeError("interrupted")]
    scan = ice.IcetradeScan(redis, profiles)
    with pytest.raises(RuntimeError, match="interrupted"):
        ice.fetch_dynamic_tenders(profiles, scan=scan)
    scan.save()
    assert redis == original


def test_ice_details_and_files_share_one_request(monkeypatch):
    body = '<table><tr><th>Телефон</th><td>123</td></tr></table><a href="/getFile/5">Документ</a>'
    get = Mock(return_value=httpx.Response(200, text=body))
    monkeypatch.setattr(ice, "_create_client", lambda _: nullcontext(None))
    monkeypatch.setattr(ice, "_execute_request", get)
    details = ice.fetch_tender_details("https://icetrade.by/tenders/all/view/1407896")
    assert get.call_count == 1
    assert details["contacts"]["phone"] == "123"
    assert details["attachments"] == [{"name": "Документ", "url": "https://icetrade.by/download/5"}]


@pytest.mark.parametrize("body", [
    "<html>unexpected</html>",
    '<table id="auctions-list"><tr>' + '<td>broken</td>' * 6 + '</tr></table>',
    '<table id="auctions-list"></table><a href="?p=2">2</a>',
])
def test_incomplete_ice_listing_does_not_checkpoint(monkeypatch, body):
    profiles = [profile()]
    monkeypatch.setattr(ice, "_create_client", lambda _: nullcontext(None))
    monkeypatch.setattr(ice, "_execute_request", Mock(return_value=httpx.Response(200, text=body)))
    redis = Progress()
    scan = ice.IcetradeScan(redis, profiles)
    with pytest.raises(RuntimeError, match="IceTrade listing"):
        ice.fetch_dynamic_tenders(profiles, scan=scan)
    scan.save()
    assert not redis


@pytest.mark.parametrize("body", ["<html></html>", '<table id="auctions-list"><tr><td>item</td></tr></table>'])
def test_ice_empty_response_or_listing_is_not_a_completed_detail(monkeypatch, body):
    monkeypatch.setattr(ice, "_create_client", lambda _: nullcontext(None))
    monkeypatch.setattr(ice, "_execute_request", Mock(return_value=httpx.Response(200, text=body)))
    with pytest.raises(RuntimeError, match="IceTrade detail"):
        ice.fetch_tender_details("https://icetrade.by/tenders/all/view/1407896")
