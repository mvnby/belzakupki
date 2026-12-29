"""The first filtered page may serve as a single leased recovery probe."""

from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from tests.test_source_guard import LISTING, MemoryRedis
from worker.source_guard import SourceBlocked, guard_for
from worker.sources import goszakupki_by as gos, icetrade_by as ice

GOS_LISTING = '<table><tbody><tr data-key="1"><td>1</td><td>Customer<a href="/request/view/1">Lot 1</a></td></tr></tbody></table>'


@pytest.fixture(params=[gos, ice])
def pilot(request, monkeypatch):
    site = request.param
    db = MemoryRedis()
    monkeypatch.setattr("worker.source_guard._redis", lambda: db)
    monkeypatch.setattr(ice, "_apply_throttling", lambda: None)
    guard = guard_for("goszakupki_by" if site == gos else "icetrade_by")
    calls = []
    state = SimpleNamespace(guard=guard, redis=db, site=site, calls=calls,
                            body=GOS_LISTING if site == gos else LISTING, status=200)
    db.set(guard._pending, 1)

    def serve(transport, req):
        calls.append(req.url)
        assert guard.pause_remaining(db) == 3600
        if req.url.path == "/":
            assert site == gos
            return httpx.Response(200)
        return httpx.Response(state.status, text=state.body, headers={"Location": "/verification"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)

    def run(*, enabled=True, region=("2",), text="кондиционер", page=1):
        profile = SimpleNamespace(tenant_id=1, id=1, keywords=[text], regions=region, categories=[])
        scan = (gos.GoszakupkiScan if site == gos else ice.IcetradeScan)(db, [profile])
        scan.vitebsk_pilot = enabled
        if page != 1:
            scan.collect = lambda searches, read, **opts: read(next(iter(searches)), page)
        return site.fetch_dynamic_tenders([profile], scan=scan, verify_ssl=False)

    state.run = run
    return state


def test_recovery_uses_the_vitebsk_listing_once(pilot):
    rows = pilot.run()
    assert len(rows) == 1 and rows[0]["search_regions"] == ["2"]
    assert not pilot.guard.requires_probe(pilot.redis)
    assert len(pilot.calls) == (2 if pilot.site == gos else 1)
    params = parse_qs(pilot.calls[-1].query.decode())
    if pilot.site == gos:
        assert params["TendersSearch[region][]"] == ["2"]
        assert params["TendersSearch[text]"] == ["кондиционер"]
    else:
        assert [k for k in params if k.startswith("r[")] == ["r[2]"]
        assert params["search_text"] == ["кондиционер"]


def test_only_first_page_of_explicit_pilot_can_probe(pilot):
    for options in (dict(enabled=False), dict(region=("6",)), dict(region=()), dict(text=""), dict(page=2)):
        with pytest.raises(SourceBlocked):
            pilot.run(**options)
    pilot.redis.set(pilot.guard._cooldown, 1, ex=3600)
    with pytest.raises(SourceBlocked):
        pilot.run()
    assert not pilot.calls


def test_explicit_empty_filtered_listing_can_confirm_access(pilot):
    pilot.body = ('<table><tbody><tr><td class="empty">Ничего не найдено.</td></tr></tbody></table>'
                  if pilot.site == gos else
                  '<table id="auctions-list"><tr><td colspan="6">Ничего не найдено.</td></tr></table>')
    assert pilot.run() == []
    assert not pilot.guard.requires_probe(pilot.redis)


@pytest.mark.parametrize("status", [200, 303, 403, 503])
def test_probe_failure_preserves_cooldown_without_retry(pilot, status):
    pilot.status = status
    pilot.body = '<table id="auctions-list"><tbody><tr><td class="empty">?</td></tr></tbody></table>'
    for _ in range(2):
        with pytest.raises(SourceBlocked):
            pilot.run()
    assert len(pilot.calls) == (2 if pilot.site == gos else 1)
    assert pilot.guard.requires_probe(pilot.redis)
    assert pilot.guard.pause_remaining(pilot.redis) == 3600


def test_listing_under_challenge_does_not_confirm_access(pilot):
    pilot.body = "<title>Captcha</title>" + pilot.body
    with pytest.raises(SourceBlocked):
        pilot.run()
    assert pilot.guard.requires_probe(pilot.redis)
    assert pilot.guard.pause_remaining(pilot.redis) == 3600
