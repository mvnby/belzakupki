"""Global feed repair must not spend additional pages or advance past failed commits."""

import json
from hashlib import sha256

import httpx
import pytest

from worker.source_guard import SourceBlocked
from worker.sources.gias_by import GiasScan
from worker.sources.goszakupki_scan import GoszakupkiScan, PAGE_SIZE


class Progress(dict):
    set = dict.__setitem__


@pytest.fixture(params=[GiasScan, lambda redis: GoszakupkiScan(redis, None)], ids=["gias", "gos"])
def feed(request):
    redis = Progress()
    factory = request.param
    ids = list(range(1, 3001))
    calls = []

    def step(commit=True, *, fail=None, error=SourceBlocked):
        calls.clear()
        scan = factory(redis)

        def read(_, page):
            calls.append(page)
            if page == fail:
                raise error()
            start = (page - 1) * PAGE_SIZE
            rows = [{"external_id": str(i)} for i in ids[start:start + PAGE_SIZE]]
            return rows, start + PAGE_SIZE < len(ids)

        rows = scan.collect([None], read, limit=120, balanced=False)
        assert len(calls) <= 6 and calls[0] == 1
        assert len(rows) <= 120
        if commit:
            scan.save()
        return [int(row["external_id"]) for row in rows], scan

    def seed(page, target):
        state = {"anchor": list(map(str, target)), "head": list(map(str, ids[:20])),
                 "page": page, "overlap": []}
        redis[factory(redis).key] = json.dumps({"queries": {sha256(b"None").hexdigest(): state}, "next": 0})

    return ids, calls, seed, step


def test_new_burst_gets_missing_middle_before_deep_cursor_closes(feed):
    ids, calls, seed, step = feed
    seed(39, range(951, 971))
    ids[:0] = range(5000, 5080)
    first, _ = step()
    assert calls == [1, 2, 3, 38, 39, 40]
    assert 5060 not in first
    ids[:0] = range(6000, 6010)
    middle, scan = step()
    assert calls == [1, 2, 3, 4, 5]
    assert set(middle) >= set(range(5000, 5080)) | set(range(6000, 6010))
    assert scan.progress["repair"]["anchor"][0] == "951"
    collected = set(first + middle)
    for _ in range(6):
        rows, scan = step()
        collected.update(rows)
        if "repair" not in scan.progress:
            break
    assert "repair" not in scan.progress
    assert set(range(761, 951)) <= collected


def test_depth_cap_preserves_exact_target_and_replays_older_gap_after_denial(feed):
    ids, calls, seed, step = feed
    seed(59, range(1321, 1341))
    first, scan = step()
    assert calls == [1, 58, 59, 60]
    stamp = scan.progress["last_gap"]
    assert scan.progress["repair"]["anchor"][0] == "1321"
    step()
    assert calls == [1]
    ids.insert(0, 7001)
    denied, scan = step(fail=61)
    assert calls == [1, 60, 61]
    assert "failures" not in scan.progress["repair"]
    assert scan.interrupted and 7001 in denied
    assert scan.progress["repair"]["page"] == 61
    ids.insert(0, 7002)
    replay, tentative = step(commit=False)
    assert "repair" in tentative.progress
    second, scan = step()
    assert replay == second and 7002 in second
    collected = set(first + denied + second)
    for _ in range(5):
        rows, scan = step()
        collected.update(rows)
        if "repair" not in scan.progress:
            break
    assert scan.progress["last_gap"] == stamp
    assert "repair" not in scan.progress
    assert set(range(1161, 1321)) <= collected
    step()
    assert calls == [1]


def test_removed_boundary_cannot_trigger_an_unbounded_history_walk(feed):
    _, calls, seed, step = feed
    seed(59, ["removed"])
    _, scan = step()
    stamp = scan.progress["last_gap"]
    for _ in range(20):
        _, scan = step()
        assert max(calls) <= 120
        if "repair" not in scan.progress:
            break
    assert "repair" not in scan.progress and scan.progress["last_gap"] == stamp
    step()
    assert calls == [1]


@pytest.mark.parametrize("error", [lambda: httpx.ReadTimeout("timeout"), ValueError, RuntimeError])
def test_bad_old_page_preserves_fresh_rows_and_stops_after_three_failures(feed, error, monkeypatch):
    events = []
    monkeypatch.setattr("worker.sources.goszakupki_scan.metric", lambda _, event: events.append(event))
    ids, calls, seed, step = feed
    seed(59, range(1321, 1341))
    step()
    step()
    for attempt in range(1, 4):
        ids.insert(0, 8000 + attempt)
        rows, scan = step(fail=61, error=error)
        assert calls == [1, 60, 61]
        assert not scan.interrupted
        assert rows[0] == 8000 + attempt
        assert next(iter(scan.progress["queries"].values()))["anchor"][0] == str(rows[0])
        if attempt < 3:
            assert scan.progress["repair"]["failures"] == attempt
            assert scan.progress["repair"]["page"] == 61
    assert "repair" not in scan.progress and scan.progress["last_gap"]
    assert events.count("repair_failed") == 3
    assert events.count("repair_exhausted") == 1
    step()
    assert calls == [1]


def test_old_head_can_move_exactly_onto_resumed_page(feed):
    ids, calls, _, step = feed
    step()
    ids[:0] = range(5151, 4999, -1)
    first, scan = step()
    assert next(iter(scan.progress["queries"].values()))["page"] == 7
    ids[:0] = range(5251, 5151, -1)
    resumed, scan = step()
    assert calls == [1, 2, 3, 6, 7, 8]
    assert next(iter(scan.progress["queries"].values()))["split"]
    collected = set(first + resumed)
    for _ in range(5):
        rows, scan = step()
        collected.update(rows)
        if "repair" not in scan.progress:
            break
    assert "repair" not in scan.progress
    assert set(range(5000, 5252)) <= collected


@pytest.mark.parametrize("repeat", [3, 6])
def test_repeated_current_head_is_still_rejected(feed, repeat):
    ids, calls, _, step = feed
    step()
    ids[:0] = range(5151, 4999, -1)
    step()
    ids[:0] = range(5251, 5151, -1)
    ids[(repeat - 1) * PAGE_SIZE:repeat * PAGE_SIZE] = ids[:PAGE_SIZE]
    with pytest.raises(RuntimeError, match="same page twice"):
        step()
    assert calls == ([1, 2, 3] if repeat == 3 else [1, 2, 3, 6])
