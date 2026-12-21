"""Confirm Tailscale reachability transitions and retain messages until delivery."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time

MINSK = timezone(timedelta(hours=3))
MAX_EVENTS = 32


def observe(state: dict, sample: str, now: int) -> None:
    if sample not in ("up", "unreachable", "local"):
        raise ValueError("unexpected sample")
    # Ignore partial streaks left behind by a long timer gap or clock correction.
    if not 0 <= now - state.get("last", now) <= 75:
        state["streak"] = 0
    state["last"] = now
    online = sample == "up"
    incident = state.get("down_since")
    if online == (incident is None):
        state["streak"] = 0
        return
    if not state.get("streak"):
        state["first"] = now
        state["local"] = False
    state["streak"] = state.get("streak", 0) + 1
    state["local"] |= sample == "local"
    if state["streak"] < (2 if online else 3):
        return
    first = state["first"]
    state["streak"] = 0
    state["down_since"] = None if online else first
    if not online:
        state["probe_error"] = state["local"]
    enqueue(state, {"at": first, "online": online, "local": state["probe_error"], "since": incident})


def enqueue(state: dict, event: dict) -> None:
    events = state.setdefault("pending", [])
    if len(events) >= MAX_EVENTS:
        # Keep the outstanding oldest event and the most recent state.
        del events[1:3]
        state["omitted"] = state.get("omitted", 0) + 2
    events.append(event)


def message(event: dict) -> str:
    stamp = datetime.fromtimestamp(event["at"], MINSK).strftime("%d.%m %H:%M:%S")
    if event["online"]:
        duration = max(0, event["at"] - event["since"])
        elapsed = f"{duration // 60} мин {duration % 60} с"
        if event["local"]:
            title = "🟢 Проверка на BY работает, HONOR на связи"
            detail = f"Доступность не удавалось подтвердить около {elapsed}."
        else:
            title = "🟢 HONOR снова на связи"
            detail = f"Связь с BY восстановлена. Перерыв около {elapsed}."
    elif event["local"]:
        title = "🟠 Сбой проверки HONOR на BY"
        detail = "Состояние ноутбука неизвестно. Проверьте Docker и Tailscale на сервере."
    else:
        title = "🔴 HONOR недоступен с BY"
        detail = "Нет ответа по Tailscale. Проверьте питание HONOR, Wi-Fi и интернет."
    return f"{title}\n{stamp} · Витебск\n{detail}"


def save(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def tick(path: Path, sample: str, now: int, send) -> dict:
    state = json.loads(path.read_text()) if path.exists() else {}
    observe(state, sample, now)
    save(path, state)
    return flush(path, state, now, send, message)


def flush(path: Path, state: dict, now: int, send, render) -> dict:
    """Deliver one previously persisted event. Preserve order across restarts."""
    if state.get("pending") and state.get("retry_at", 0) <= now:
        event = state["pending"][0]
        started = time.monotonic()
        delivered, delay = send(render(event))
        if delivered:
            state["pending"].pop(0)
            state.update(retry_at=0, backoff=0)
        else:
            backoff = min(300, max(30, 2 * state.get("backoff", 0)))
            state.update(backoff=backoff, retry_at=now + int(time.monotonic() - started) + max(backoff, delay))
        save(path, state)
    return state


def run():
    from functools import partial
    import sys
    import tempfile
    import devbot

    settings = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "devbot.json").read_text())
    deliver = partial(devbot.send, settings["token"], settings["chat"])
    if sys.argv[1:] == ["--test-pair"]:
        with tempfile.TemporaryDirectory() as temp:
            simulate(Path(temp) / "test.json", deliver)
        return
    if len(sys.argv) != 1:
        raise SystemExit(2)
    sample = Path("/run/honor-watch.result").read_text().strip()
    state = tick(Path(os.environ["STATE_DIRECTORY"]) / "state.json", sample, int(time.time()), deliver)
    print("sample=%s streak=%s incident=%s pending=%d" % (
        sample, state["streak"], state.get("down_since") is not None, len(state.get("pending", []))
    ))


def simulate(path, deliver):
    """Run only on explicit request, never feed synthetic samples into the live timer."""
    start = int(time.time()) - 120
    count = 0

    def send_test(text):
        nonlocal count
        if count:
            time.sleep(2)
        ok, delay = deliver("ТЕСТ · имитация, HONOR не отключали\n" + text)
        if not ok:
            raise SystemExit(f"Test delivery {count+1} not confirmed, retry_after={delay}")
        count += 1
        print(f"Telegram confirmed test {count}", flush=True)
        return True, 0

    for i, sample in enumerate(["unreachable"]*3 + ["up"]*2):
        tick(path, sample, start + i*30, send_test)
    if count != 2:
        raise SystemExit("Unexpected test count")


if __name__ == "__main__":
    run()
