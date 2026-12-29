from datetime import datetime, timezone
import json
from subprocess import TimeoutExpired
from unittest.mock import Mock, patch

import pytest

from ops.honor.watch import source_probe, source_watch as monitor


def sample(now, page=1, **rows):
    data = {site: row(now) for site in monitor.SOURCES}
    return dict(data, page=page, last_gap=0, gias_page=1, gias_last_gap=0) | rows


def row(at, status="ok", pending=0, cooldown=0):
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None
    return [pending, cooldown, status, stamp]


def test_real_denial_and_expiry_across_restart(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(return_value=(True, 0))

    def run(now, ice):
        return monitor.tick(path, sample(now, icetrade_by=ice), now, send)

    run(100, row(90))
    send.assert_not_called()
    run(160, row(90, "blocked", 1, 1))
    run(220, row(90, "blocked", 1, 0))
    run(280, row(250, "ok", 1, 1))
    run(340, row(250, "ok"))
    run(400, row(350, "ok", 0, 1))
    run(460, row(250, "blocked"))
    run(520, row(250, "failed"))
    monitor.tick(path, None, 580, send)
    assert send.call_count == 1
    assert "IceTrade" in send.call_args.args[0]
    state = run(640, row(620))
    run(700, row(620))
    assert send.call_count == 2 and "снова работает" in send.call_args.args[0]
    assert not state["incidents"]


def test_independent_states_and_missing_data(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(return_value=(True, 0))
    data = sample(10_000, goszakupki_by=row(100, "ok"), icetrade_by=row(None, "blocked", 1, 1))
    state = monitor.tick(path, data, 10_000, send)
    assert set(state["incidents"]) == {"goszakupki_by", "icetrade_by"}
    assert "2 часа" in send.call_args.args[0]
    monitor.tick(path, data, 10_060, send)
    assert "ограничен" in send.call_args.args[0]
    data["goszakupki_by"] = row(10_061)
    state = monitor.tick(path, data, 10_120, send)
    assert list(state["incidents"]) == ["icetrade_by"]
    assert "Госзакупки" in send.call_args.args[0]
    assert "снова работает" in send.call_args.args[0]


def test_temporary_read_error_does_not_close_or_trigger(tmp_path):
    send = Mock(return_value=(True, 0))
    path = tmp_path / "state.json"
    monitor.tick(path, None, 0, send)
    monitor.tick(path, sample(280), 280, send)
    monitor.tick(path, sample(310, gias_by=None), 310, send)
    monitor.tick(path, sample(590, butb_by=None), 590, send)
    send.assert_not_called()
    monitor.tick(path, sample(900, butb_by=None), 900, send)
    assert "БУТБ" in send.call_args.args[0] and "ГИАС" not in send.call_args.args[0]
    monitor.tick(path, None, 960, send)
    monitor.tick(path, None, 1260, send)
    assert "ГИАС" in send.call_args.args[0] and "Госзакупки" in send.call_args.args[0]
    monitor.tick(path, sample(1320), 1320, send)
    assert "снова доступно" in send.call_args.args[0]
    assert send.call_count == 3


def test_backlog_only_on_crossing_with_valid_cursor(tmp_path):
    send = Mock(return_value=(True, 0))
    path = tmp_path / "state.json"
    for i, depth in enumerate([1, 29, 30, 39, 0, 56, 1, 5]):
        monitor.tick(path, sample(i, page=depth), i, send)
    assert send.call_count == 2
    assert "страницы 30" in send.call_args_list[0].args[0]
    assert "Полнота" in send.call_args.args[0]


def test_retry_retains_both_transitions(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(side_effect=[(False, 180), (True, 0), (True, 0)])
    monitor.tick(path, sample(500, goszakupki_by=row(400, "ok", 1)), 500, send)
    for now in [560, 620, 690, 750]:
        state = monitor.tick(path, sample(now), now, send)
    assert send.call_count == 3
    assert send.call_args_list[0] == send.call_args_list[1]
    assert "снова работает" in send.call_args.args[0]
    assert state["pending"] == []


def test_full_queue_summarizes_current_conditions(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(return_value=(False, 86400))
    for now in range(1, 34):
        state = monitor.tick(path, sample(now, goszakupki_by=row(now, pending=now % 2)), now, send)
    assert len(state["pending"]) == 1
    assert "Госзакупки · доступ ограничен" in monitor.message(state["pending"][0])


@pytest.mark.parametrize("bad", [None, [], [0, 0, "ok", "bad"], [0, 0, "ok", "2030-01-01"],
                                 row(50000), [0, 1, "ok", None]])
def test_invalid_health_is_never_success(bad):
    assert monitor.parse(bad, 1000) is None


def test_read_only_probe_and_bad_output():
    with patch.object(source_probe.subprocess, "run") as run:
        run.return_value.stdout = json.dumps([row(10)] * 4 + [39, 0, 1, 0]).encode()
        assert source_probe.snapshot() == sample(10, page=39)
        args = run.call_args.args[0]
        assert "EVAL_RO" in args and "belzakupki-redis-1" in args
        assert run.call_args.kwargs["timeout"] == 8
        for raw in [b"oops", b"[]", b'{"error":true}', b"x" * 2049]:
            run.return_value.stdout = raw
            assert source_probe.snapshot() is None
        run.side_effect = TimeoutExpired("docker", 8)
        assert source_probe.snapshot() is None


def test_gap_is_reported_once_without_misleading_recovery(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(return_value=(True, 0))
    monitor.tick(path, sample(100, page=56), 100, send)
    for now in (200, 300, 400):
        monitor.tick(path, sample(now, last_gap=175), now, send)
    assert send.call_count == 2
    assert "60 страниц" in send.call_args.args[0]
    monitor.tick(path, sample(500, last_gap=450), 500, send)
    assert send.call_count == 3


def test_gias_and_gos_coverage_remain_independent_at_upgrade(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"deep": True, "pending": [{"kind": "deep", "page": 31, "at": 50}]}))
    send = Mock(return_value=(True, 0))
    monitor.tick(path, sample(100, page=41, gias_page=51), 100, send)
    assert "Госзакупки" in send.call_args.args[0]
    monitor.tick(path, sample(200, page=45, gias_page=58), 200, send)
    assert "ГИАС" in send.call_args.args[0] and "51" in send.call_args.args[0]
    state = monitor.tick(path, sample(300, page=45, gias_last_gap=251), 300, send)
    assert "ГИАС" in send.call_args.args[0] and "60 страниц" in send.call_args.args[0]
    assert state["deep"] and not state.get("gias_deep")
    monitor.tick(path, sample(400, page=45, gias_last_gap=251), 400, send)
    assert send.call_count == 3


def test_reason_from_probe_without_disclosing_urls():
    with patch.object(source_probe.subprocess, "run") as run:
        run.return_value.stdout = json.dumps([
            row(10, pending=1) + ["captcha"], row(10, pending=1) + ["https://example.org/private"],
            row(10) + [False], row(10) + [False], 1, 0, 1, 0,
        ]).encode()
        snapshot = source_probe.snapshot()
        assert snapshot["goszakupki_by_reason"] == "captcha"
        assert snapshot["goszakupki_by"] == row(10, pending=1)
        assert "private" not in repr(snapshot)


def test_captcha_is_distinct_from_redirect_and_reported_once_per_incident(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(return_value=(True, 0))
    for i, reason in enumerate(("verification", "verification", "captcha", "403", "captcha", "verification")):
        monitor.tick(path, sample(100, icetrade_by=row(90, pending=1), icetrade_by_reason=reason),
                     100 + i * 60, send)
    assert send.call_count == 3
    messages = [call.args[0] for call in send.call_args_list]
    assert "не подтверждено" in messages[0]
    assert "Нужна ручная проверка" in messages[1] and "не разблокирует" in messages[1]
    assert "HTTP 403" in messages[2]
    monitor.tick(path, sample(600), 600, send)
    monitor.tick(path, sample(700, icetrade_by=row(600, pending=1), icetrade_by_reason="captcha"), 700, send)
    assert send.call_count == 5 and "Нужна ручная проверка" in send.call_args.args[0]


def test_manual_launcher_only_for_supported_blocked_sources():
    for site in monitor.NAMES:
        body = monitor.message(dict(kind="blocked", site=site, last=None, at=100, reason="captcha"))
        assert ("Ручной импорт на HONOR" in body) == (site in ("goszakupki_by", "icetrade_by"))
        assert "HONOR" not in monitor.message(dict(kind="ok", site=site, last=None, at=200))
