from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from worker.market_terms import MarketSearch
from worker.sources import butb_by, gias_by, vitebsk


def profile(*terms, region="2"):
    return MarketSearch(keywords=list(terms), regions=[region], categories=[])


@pytest.mark.parametrize("registry", [butb_by, gias_by])
@pytest.mark.parametrize("search", [
    profile("кондиционер", region="1"),
    profile("вентиляция", "кондиционер", "холодильник", "фанкойл", "чиллер"),
])
def test_bad_regional_search_stops_before_http(monkeypatch, registry, search):
    client = MagicMock()
    monkeypatch.setattr(registry.httpx, "Client", client)
    with pytest.raises(ValueError):
        registry.fetch_market_tenders([search], vitebsk_pilot=True)
    client.assert_not_called()


def test_gias_vitebsk_filters_before_details_and_checks_final_region(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(gias_by.httpx, "Client", lambda **kw: client)
    http = client.__enter__.return_value
    row = {"title": "Ремонт кондиционеров", "organizator": {"location": "210015, Витебская обл."},
           "stateName": "Подача предложений"}
    http.post.return_value.json.return_value = {"content": [
        {**row, "purchaseGiasId": "gone", "stateName": "Договор подписан"},
        {**row, "purchaseGiasId": "other", "organizator": {"location": "г. Минск, ул. Витебская"}},
        {**row, "purchaseGiasId": "unknown", "organizator": {}},
        {**row, "purchaseGiasId": "bad", "title": "Игрушки"},
        {**row, "purchaseGiasId": "changed"},
        {**row, "purchaseGiasId": "good"},
    ]}
    http.get.side_effect = [
        MagicMock(**{"json.return_value": {"purchaseGiasId": "changed", "region": 7}}),
        MagicMock(**{"json.return_value": {"purchaseGiasId": "good"}}),
    ]
    rows = gias_by.fetch_market_tenders([profile("Кондиционер", "сплит-система", "кондиционер")],
                                        limit=2, vitebsk_pilot=True)
    assert [(r["external_id"], r["region"]) for r in rows] == [("good", "2")]
    assert [c.kwargs["json"]["title"] for c in http.post.call_args_list] == ["кондиционер", "сплит-система"]
    assert [c.args[0].rsplit("/", 1)[-1] for c in http.get.call_args_list] == ["changed", "good"]


def test_butb_vitebsk_filters_before_limit(monkeypatch):
    form = '<form id="fra"><a id="open">Раскрыть форму поиска</a></form>'
    expanded = """<form id="fra"><table><tr><td>Предмет закупки</td>
        <td><input type="text" name="title"></td></tr></table>
        <input type="submit" value="Искать" id="search"></form>"""
    rows = "".join(
        f"<tr><td>RQ{i}</td><td>Установка сплит-систем</td><td></td><td></td><td></td>"
        f"<td>{org}</td><td></td><td></td><td>Подача предложений</td></tr>"
        for i, org in enumerate(["Минская обл.", "Неизвестно", "Оршанский завод"])
    )
    monkeypatch.setattr(butb_by, "_registry_page", lambda *args: form.encode())
    search = MagicMock(side_effect=[
        {"fra": expanded, "javax.faces.ViewState": "ok"},
        {"fra:reestrAu": "<table>" + rows + "</table>"},
    ])
    monkeypatch.setattr(butb_by, "_search_action", search)
    found = butb_by.fetch_market_tenders([profile("сплит система")], limit=1, vitebsk_pilot=True)
    assert [(r["external_id"], r["region"]) for r in found] == [("RQ2", "2")]
    assert search.call_count == 2


def test_vitebsk_excludes_expired_before_detail():
    assert not vitebsk.eligible({"title": "Кондиционер", "region": "2",
                                "deadline_at": datetime.now(timezone.utc) - timedelta(days=1)}, ["кондиционер"])
