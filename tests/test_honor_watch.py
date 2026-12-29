import json
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import Mock, patch

import pytest

from ops.honor.watch.probe import probe
from ops.honor.watch.watch import observe, tick, MAX_EVENTS


def test_transitions_across_restarts(tmp_path):
    state = tmp_path / "state.json"
    send = Mock(return_value=(True, 0))
    samples = ["up", "unreachable", "unreachable", "up", "unreachable", "unreachable",
               "unreachable", "unreachable", "up", "local", "up", "up", "up"]
    for i, sample in enumerate(samples):
        current = tick(state, sample, 1000 + 30*i, send)
        assert send.call_count == int(i >= 6) + int(i >= 11)
        assert current == json.loads(state.read_text())
    assert "недоступен" in send.call_args_list[0].args[0]
    assert "снова на связи" in send.call_args_list[1].args[0]
    assert "3 мин 0 с" in send.call_args.args[0]
    assert current["down_since"] is None


def test_initial_unavailable_and_interrupted_streak(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(return_value=(True, 0))
    for t in (0, 30, 900, 930):
        tick(path, "local", t, send)
    send.assert_not_called()
    state = tick(path, "local", 960, send)
    assert state["down_since"] == 900
    assert "Docker" in send.call_args.args[0]
    assert "недоступен" not in send.call_args.args[0]
    tick(path, "up", 990, send)
    tick(path, "up", 1020, send)
    assert send.call_count == 2
    assert "Проверка на BY работает" in send.call_args.args[0]
    assert "Перерыв" not in send.call_args.args[0]


def test_delayed_telegram_delivery_preserves_order(tmp_path):
    path = tmp_path / "state.json"
    send = Mock(side_effect=[(False, 120), (True, 0), (True, 0)])
    for i, sample in enumerate(["unreachable"]*3 + ["up"]*3):
        state = tick(path, sample, 30*i, send)
    assert [e["online"] for e in state["pending"]] == [False, True]
    assert send.call_count == 1
    tick(path, "up", 180, send)
    state = tick(path, "up", 210, send)
    assert send.call_args_list[0] == send.call_args_list[1]
    assert "восстановлена" in send.call_args.args[0]
    assert state["pending"] == []


def test_queue_bounded_on_long_delivery_failure():
    state = {}
    for i, sample in enumerate((["local"]*3 + ["up"]*2)*60):
        observe(state, sample, i*30)
    assert len(state["pending"]) <= MAX_EVENTS
    assert state["omitted"] + len(state["pending"]) == 120
    assert state["pending"][0]["at"] == 0
    assert state["pending"][-1]["online"]


@pytest.mark.parametrize("rc,out,expected", [
    (0, b"pong from laptop (100.64.33.15, 4567) via TSMP in 14ms", "up"),
    (1, b"ping timed out", "unreachable"),
    (1, b"no such container", "local"),
    (0, b"unexpected", "local"),
])
def test_probe(rc, out, expected):
    with patch("ops.honor.watch.probe.subprocess.run", return_value=CompletedProcess([], rc, out, b"")) as run:
        assert probe("100.64.33.15") == expected
        assert "--tsmp" in run.call_args.args[0]
        assert run.call_args.kwargs["timeout"] == 9


def test_invalid_target_or_hung_docker():
    with patch("ops.honor.watch.probe.subprocess.run", side_effect=TimeoutExpired("docker", 9)) as run:
        for host in ("", "127.0.0.1", "192.168.1.1", "100.64.0.3;exit"):
            assert probe(host) == "local"
        run.assert_not_called()
        assert probe("100.64.33.15") == "local"


def test_private_recipient_only():
    from ops.honor.watch.pair_mac import recipient

    def msg(chat_id, text="123", private=True, bot=False):
        return {"message": {"chat": {"type": "private" if private else "group", "id": chat_id},
                            "from": {"is_bot": bot, "id": chat_id}, "text": text}}
    assert recipient([msg(1, "other"), msg(2), msg(3, private=False), msg(4, bot=True)], "123") == 2
    assert recipient([msg(1), msg(2)], "123") is None
    assert recipient(None, "123") is None
    assert recipient([msg(-1)], "123") is None


def test_two_labelled_test_messages(tmp_path):
    from ops.honor.watch.watch import simulate

    delivered = Mock(return_value=(True, 0))
    with patch("time.sleep"):
        simulate(tmp_path / "test.json", delivered)
    texts = [args.args[0] for args in delivered.call_args_list]
    assert len(texts) == 2 and all(msg.startswith("ТЕСТ") for msg in texts)
    assert "недоступен" in texts[0] and "восстановлена" in texts[1]


def test_test_notification_not_retried_on_error(tmp_path):
    from ops.honor.watch.watch import simulate

    send = Mock(return_value=(False, 1))
    with pytest.raises(SystemExit):
        simulate(tmp_path / "test.json", send)
    assert send.call_count == 1


@pytest.mark.parametrize("status,reply,expected", [
    (200, {"ok": True, "result": {"message_id": 41, "chat": {"id": 8, "type": "private"}}}, (True, 0)),
    (200, {"ok": True, "result": {"message_id": 41, "chat": {"id": 9, "type": "private"}}}, (False, 0)),
    (200, {"ok": True, "result": {}}, (False, 0)),
    (429, {"ok": False, "parameters": {"retry_after": 73}}, (False, 73)),
    (302, {}, (False, 0)),
])
def test_telegram_delivery(status, reply, expected):
    from ops.honor.watch import devbot

    with patch.object(devbot.http.client, "HTTPSConnection") as factory:
        response = factory.return_value.getresponse.return_value
        response.status = status
        response.read.return_value = json.dumps(reply).encode()
        assert devbot.send("123456:"+("x"*35), 8, "test") == expected
        factory.assert_called_once_with("api.telegram.org", timeout=8)
        factory.return_value.request.assert_called_once()
        factory.return_value.close.assert_called_once()


def test_no_credentials_in_errors(capsys):
    from ops.honor.watch import devbot

    token = "123456:"+("x"*35)
    with patch.object(devbot.http.client, "HTTPSConnection") as factory:
        factory.return_value.request.side_effect = OSError(token)
        assert devbot.send(token, 8, "test") == (False, 0)
    assert token not in str(capsys.readouterr())


def test_manual_document_reply_is_optional(monkeypatch):
    from ops.honor.watch import devbot
    def check(token, method, **fields):
        assert fields["reply_parameters"] == {"message_id": 45, "allow_sending_without_reply": True}
        return {"message_id": 46, "chat": {"id": 8, "type": "private"}}, 0
    monkeypatch.setattr(devbot, "call", check)
    assert devbot.send("123456:"+("x"*35), 8, "test", reply_to=45) == (True, 0)
