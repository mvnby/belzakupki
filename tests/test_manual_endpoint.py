import hashlib
from unittest.mock import Mock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from apps.api import manual_page


def test_manual_auth_first_and_explicit_selection(monkeypatch):
    app = FastAPI()
    app.include_router(manual_page.router)
    save = Mock(return_value={"added": 1})
    monkeypatch.setattr(manual_page, "_save", save)
    token = "4" * 64
    headers = {"Authorization": "Bearer " + token}
    url = "/api/v1/manual-page"
    data = dict(source="goszakupki_by", rows=[{"title": "test"}], preview=True, vitebsk_confirmed=True)
    client = TestClient(app)
    monkeypatch.delenv("MANUAL_PAGE_KEY_SHA256", raising=False)
    assert client.post(url, json=data, headers=headers).status_code == 401
    monkeypatch.setenv("MANUAL_PAGE_KEY_SHA256", hashlib.sha256(token.encode()).hexdigest())
    assert client.post(url, content="malformed").status_code == 401
    assert client.post(url, content="x" * (manual_page.MAX_BODY + 1),
                       headers={**headers, "Content-Type": "application/json"}).status_code == 413
    for changes in ({"vitebsk_confirmed": False}, {"preview": "false"}, {"tenant_id": 1}, {"rows": []}):
        assert client.post(url, json={**data, **changes}, headers=headers).status_code == 422
    save.assert_not_called()
    assert client.post(url, json=data, headers=headers).json() == {"added": 1}
    assert save.call_args.args[0].preview is True
