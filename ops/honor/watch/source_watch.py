"""Report collector transitions, independently of the HONOR reachability timer."""
from datetime import datetime
import json
import os
from pathlib import Path
import time

if __name__ == "__main__":
    import devbot
    from watch import MINSK, enqueue, flush, save
    from source_probe import RESULT, SOURCES
else:
    from .watch import MINSK, enqueue, flush, save
    from .source_probe import RESULT, SOURCES

NAMES = dict(goszakupki_by="Госзакупки", icetrade_by="IceTrade",
             gias_by="ГИАС", butb_by="БУТБ")
STALE = 7200
UNKNOWN = 300
DEPTH_WARNING = 30
REASONS = {
    "captcha": ("Обнаружена CAPTCHA. Нужна ручная проверка. "
                "Ручной импорт не разблокирует сборщик."),
    "verification": "Площадка проверяет доступ. Наличие CAPTCHA не подтверждено.",
    "403": "HTTP 403. Площадка отказала в доступе.",
    "429": "HTTP 429. Площадка ограничила частоту запросов.",
    "login": "Площадка требует входа.",
    "listing": "Сборщик не смог распознать страницу поиска.",
    "redirect": "Площадка перенаправила запрос. Причина неизвестна.",
}


def parse(row, now):
    if not isinstance(row, list) or len(row) != 4:
        return None
    blocked, cooldown, status, stamp = row
    if blocked not in (0, 1) or cooldown not in (0, 1):
        return None
    last = None
    if isinstance(stamp, str):
        try:
            dt = datetime.fromisoformat(stamp)
            if dt.tzinfo and dt.timestamp() <= now + 5:
                last = dt.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    if blocked:
        return "blocked", last
    if cooldown or last is None or status not in ("ok", "failed", "blocked"):
        return None
    return status if status != "blocked" else "waiting", last


def observe(state, data, now):
    open_sites = state.setdefault("incidents", {})
    missing = []
    for site in SOURCES:
        result = parse(data.get(site), now) if data else None
        if result is None:
            missing.append(site)
            continue
        status, last = result
        incident = open_sites.get(site)
        if status == "blocked":
            if not incident or incident["kind"] != "blocked":
                incident = open_sites[site] = dict(kind="blocked", since=now, last=last, reported=[])
            reason = data.get(site + "_reason")
            if not isinstance(reason, str) or reason not in REASONS:
                reason = None
            # Older persisted incidents have already sent the generic alert.
            reported = incident.setdefault("reported", [None])
            if not reported or (reason and reason not in reported):
                reported.append(reason)
                enqueue(state, dict(kind="blocked", site=site, at=now, last=last, reason=reason))
            if last is not None:
                # A fresh denial after a brief success must supersede that success.
                incident["last"] = max(last, incident["last"] or 0)
        elif incident:
            # Expired cooldowns, stale success timestamps and lost Redis keys
            # never reopen a site. Only a new committed global search can.
            if (status == "ok" and now - last < STALE
                    and last > max(incident["since"], incident["last"] or 0)):
                del open_sites[site]
                enqueue(state, dict(kind="ok", site=site, at=now, last=last))
        elif now - last >= STALE:
            open_sites[site] = dict(kind="stale", since=now, last=last)
            enqueue(state, dict(kind="stale", site=site, at=now, last=last))

    # Keep a separate clock per source. A collector outage may affect
    # more sources while one was already unreadable.
    gaps = state.setdefault("gaps", {})
    lost, restored = [], []
    for site in SOURCES:
        if site in missing:
            gap = gaps.setdefault(site, {"since": now})
            if now - gap["since"] >= UNKNOWN and not gap.get("alerted"):
                gap["alerted"] = True
                lost.append(site)
        elif gaps.pop(site, {}).get("alerted"):
            restored.append(site)
    if lost:
        enqueue(state, dict(kind="blind", at=now, names=lost))
    if restored:
        enqueue(state, dict(kind="visible", at=now, names=restored))

    if data:
        # Keep the existing unprefixed keys for the deployed Goszakupki state.
        for site, prefix in (("goszakupki_by", ""), ("gias_by", "gias_")):
            gap_key, deep_key = prefix + "last_gap", prefix + "deep"
            gap = data.get(gap_key, 0)
            if state.get(gap_key, 0) < gap <= now + 5:
                state[gap_key] = gap
                state.pop(deep_key, None)
                enqueue(state, dict(kind="gap", site=site, at=gap))

            # A deep offset is a risk, not proof of missing tenders. When the scan
            # rolls over it may have hit its depth cap. Do not promise full recovery.
            if site in missing or site in open_sites:
                continue
            page = data.get(prefix + "page", 0)
            if page >= DEPTH_WARNING and not state.get(deep_key):
                state[deep_key] = True
                enqueue(state, dict(kind="deep", site=site, at=now, page=page))
            elif 0 < page < DEPTH_WARNING and state.pop(deep_key, False):
                enqueue(state, dict(kind="rolled", site=site, at=now))


def clock(ts):
    return datetime.fromtimestamp(ts, MINSK).strftime("%d.%m %H:%M")


def message(event):
    kind = event["kind"]
    name = NAMES[event.get("site", "goszakupki_by")]
    if kind == "summary":
        text = ("ℹ️ Очередь DevBot переполнена. Последнее известное состояние" +
                "\n" + "\n".join(event["lines"]))
    elif kind == "blind":
        names = ", ".join(NAMES[s] for s in event["names"])
        text = f"🟠 BY не получает данные мониторинга более 5 минут\n{names}. Проверьте сборщик и Redis."
    elif kind == "visible":
        names = ", ".join(NAMES[s] for s in event["names"])
        text = f"ℹ️ Состояние площадок снова доступно для проверки\n{names}"
    elif kind == "gap":
        text = (f"🔴 {name} · возможен пропуск объявлений\n"
                "За 60 страниц сборщик не нашёл границу предыдущего обхода. "
                "Проверьте нужные закупки по другим источникам.")
    elif kind == "deep":
        text = (f"🟠 {name} · общий список ещё не дочитан\n"
                f"Продолжение со страницы {event['page']}. Часть закупок может прийти с задержкой.")
    elif kind == "rolled":
        text = (f"ℹ️ {name} · начался новый обход списка\n"
                "Полнота предыдущего обхода не подтверждена.")
    else:
        last = event["last"]
        if kind == "blocked":
            explanation = REASONS.get(event.get("reason"), "Сборщик приостановил запросы.")
            text = (f"🔴 {name} · доступ ограничен\n{explanation}\n"
                    "После часовой паузы сборщик сам проверит доступ.")
            if event.get("site") in ("goszakupki_by", "icetrade_by"):
                text += "\nРучной импорт на HONOR через BelZakupki Manager."
        elif kind == "stale":
            text = f"🟠 {name} · нет успешного планового поиска уже 2 часа или дольше"
        else:
            text = f"🟢 {name} · плановый поиск снова работает"
        if last is not None:
            text += f"\nПоследний успешный поиск {clock(last)}."
    return text + f"\n{clock(event['at'])} · Минск"


def tick(path, data, now, send):
    before = path.read_text() if path.exists() else ""
    state = json.loads(before) if before else {}
    observe(state, data, now)
    if state.pop("omitted", 0):
        # A long Telegram outage can fill the queue. Replace incomplete
        # transitions with a consistent baseline for subsequent recoveries.
        lines = []
        for site in SOURCES:
            incident = state["incidents"].get(site)
            if site in state["gaps"]:
                status = "нет данных"
            elif incident:
                status = "доступ ограничен" if incident["kind"] == "blocked" else "поиск задержан"
            else:
                status = "без тревог"
            lines.append(f"{NAMES[site]} · {status}")
        if state.get("deep"):
            lines.append("Госзакупки · список ещё не дочитан")
        if state.get("gias_deep"):
            lines.append("ГИАС · список ещё не дочитан")
        state["pending"] = [dict(kind="summary", at=now, lines=lines)]
    if json.dumps(state) != before:
        save(path, state)
    return flush(path, state, now, send, message)


def run():
    config = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "devbot.json").read_text())
    path = Path(os.environ["STATE_DIRECTORY"]) / "state.json"
    data = json.loads(RESULT.read_text())
    state = tick(path, data, time.time(), lambda text: devbot.send(
        config["token"], config["chat"], text,
        reply_to=config.get("manual_message") if "Ручной импорт на HONOR" in text else None,
    ))
    print("open=%s missing=%s depth=%s gias_depth=%s pending=%d" % (
        ",".join(state["incidents"]) or "-", bool(state["gaps"]),
        data["page"] if data else "-", data.get("gias_page", "-") if data else "-", len(state.get("pending", [])),
    ))


if __name__ == "__main__":
    run()
