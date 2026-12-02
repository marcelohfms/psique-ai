from datetime import date, timedelta

from starlette.testclient import TestClient

import eva_client
import main as dashboard_main

AUTH = ("user", "s3nha-teste")


def _client():
    return TestClient(dashboard_main.app)


def _iso(days):
    return (date.today() + timedelta(days=days)).isoformat()


def test_agenda_page_requires_auth():
    assert _client().get("/agenda").status_code == 401


def test_agenda_page_renders():
    r = _client().get("/agenda", auth=AUTH)
    assert r.status_code == 200
    assert "Bloqueio de agenda" in r.text
    assert "Dr. Júlio" in r.text and "Dra. Bruna" in r.text
    assert "/api/agenda/month" in r.text and "/api/agenda/week" in r.text
    assert "prefers-reduced-motion" in r.text


def _fake_get(calls, data):
    async def fake_get(path, params=None, timeout=30.0):
        calls["args"] = (path, params)
        return 200, data

    return fake_get


def test_api_month_forwards(monkeypatch):
    calls = {}
    rows = [{"date": "2026-12-25", "kind": "feriado", "id": "h1"}]
    monkeypatch.setattr(eva_client, "get", _fake_get(calls, rows))
    r = _client().get("/api/agenda/month?doctor=julio&year=2026&month=12", auth=AUTH)
    assert r.status_code == 200
    assert r.json() == rows
    assert calls["args"][0] == "/admin/panel/schedule/month"
    assert calls["args"][1] == {"doctor": "julio", "year": 2026, "month": 12}


def test_api_week_forwards(monkeypatch):
    calls = {}
    data = {"2026-12-14": [{"hour": 9, "status": "free"}]}
    monkeypatch.setattr(eva_client, "get", _fake_get(calls, data))
    r = _client().get("/api/agenda/week?doctor=bruna&start=2026-12-14", auth=AUTH)
    assert r.status_code == 200
    assert r.json() == data
    assert calls["args"][0] == "/admin/panel/schedule/week"
    assert calls["args"][1] == {"doctor": "bruna", "start": "2026-12-14"}


def test_block_single_forwards(monkeypatch):
    calls = {}

    async def fake_post(path, body, timeout=30.0):
        calls["args"] = (path, body)
        return 200, {"ok": True, "blocks": [{"id": "b1"}], "skipped": []}

    monkeypatch.setattr(eva_client, "post", fake_post)
    body = {"doctor": "julio", "date_from": "2026-12-10", "date_to": "2026-12-10", "scope": "morning"}
    r = _client().post("/api/agenda/block", auth=AUTH, json=body)
    assert r.status_code == 200
    sent = calls["args"][1]
    assert sent["scope"] == "morning" and sent["date_from"] == "2026-12-10"
    assert "items" not in sent


def test_block_bulk_forwards_and_returns_skipped(monkeypatch):
    calls = {}

    async def fake_post(path, body, timeout=30.0):
        calls["args"] = (path, body)
        return 200, {"ok": True, "blocks": [{"id": "b1"}], "skipped": [{"date": "2026-12-10", "hour": 9}]}

    monkeypatch.setattr(eva_client, "post", fake_post)
    body = {"doctor": "julio", "items": [
        {"date": "2026-12-10", "scope": "hours", "hours": [9, 10]},
        {"date": "2026-12-11", "scope": "full_day"},
    ]}
    r = _client().post("/api/agenda/block", auth=AUTH, json=body)
    assert r.status_code == 200
    assert r.json()["skipped"] == [{"date": "2026-12-10", "hour": 9}]
    sent = calls["args"][1]
    assert calls["args"][0] == "/admin/panel/schedule/block"
    assert sent["doctor"] == "julio"
    assert len(sent["items"]) == 2
    assert sent["items"][0] == {"date": "2026-12-10", "scope": "hours", "hours": [9, 10]}
    assert "date_from" not in sent


def test_block_without_dates_or_items_is_422():
    r = _client().post("/api/agenda/block", auth=AUTH, json={"doctor": "julio"})
    assert r.status_code == 422


def test_get_eva_unavailable_and_timeout(monkeypatch):
    async def boom(path, params=None, timeout=30.0):
        raise eva_client.EvaUnavailable("fora")

    monkeypatch.setattr(eva_client, "get", boom)
    r = _client().get("/api/agenda/month?doctor=julio&year=2026&month=12", auth=AUTH)
    assert r.status_code == 503

    async def slow(path, params=None, timeout=30.0):
        raise eva_client.EvaTimeout("lento")

    monkeypatch.setattr(eva_client, "get", slow)
    r = _client().get("/api/agenda/week?doctor=julio&start=2026-12-14", auth=AUTH)
    assert r.status_code == 504


def test_block_calls_eva_and_returns_skipped(monkeypatch):
    calls = {}

    async def fake_post(path, body, timeout=30.0):
        calls["args"] = (path, body)
        return 200, {"ok": True, "blocks": [], "skipped": [{"date": "2026-12-10", "hour": 9}]}

    monkeypatch.setattr(eva_client, "post", fake_post)
    body = {"doctor": "julio", "date_from": "2026-12-10", "date_to": "2026-12-10",
            "scope": "hours", "hours": [9, 10]}
    r = _client().post("/api/agenda/block", auth=AUTH, json=body)
    assert r.status_code == 200
    assert r.json()["skipped"] == [{"date": "2026-12-10", "hour": 9}]
    assert calls["args"][0] == "/admin/panel/schedule/block"
    assert calls["args"][1]["doctor"] == "julio"
    assert calls["args"][1]["hours"] == [9, 10]
    assert calls["args"][1]["reopen_holiday"] is False


def test_unblock_calls_eva(monkeypatch):
    calls = {}

    async def fake_post(path, body, timeout=30.0):
        calls["args"] = (path, body)
        return 200, {"ok": True}

    monkeypatch.setattr(eva_client, "post", fake_post)
    r = _client().post("/api/agenda/unblock", auth=AUTH, json={"id": "p1"})
    assert r.status_code == 200
    assert calls["args"] == ("/admin/panel/schedule/unblock", {"id": "p1"})


def test_eva_unavailable_surfaces_error(monkeypatch):
    async def boom(path, body, timeout=30.0):
        raise eva_client.EvaUnavailable("fora")

    monkeypatch.setattr(eva_client, "post", boom)
    body = {"doctor": "julio", "date_from": "2026-12-10", "date_to": "2026-12-10", "scope": "full_day"}
    r = _client().post("/api/agenda/block", auth=AUTH, json=body)
    assert r.status_code == 503
    assert "Nada foi alterado" in r.json()["detail"]
    r = _client().post("/api/agenda/unblock", auth=AUTH, json={"id": "p1"})
    assert r.status_code == 503


def test_eva_error_status_passes_message(monkeypatch):
    async def bad(path, body, timeout=30.0):
        return 400, {"detail": "período longo demais"}

    monkeypatch.setattr(eva_client, "post", bad)
    body = {"doctor": "julio", "date_from": "2026-12-10", "date_to": "2027-12-10", "scope": "full_day"}
    r = _client().post("/api/agenda/block", auth=AUTH, json=body)
    assert r.status_code == 400
    assert "longo" in r.json()["detail"]


def test_reopen_holiday_forwards_body(monkeypatch):
    calls = {}

    async def fake_post(path, body, timeout=30.0):
        calls["args"] = (path, body)
        return 200, {"ok": True, "blocks": [], "skipped": []}

    monkeypatch.setattr(eva_client, "post", fake_post)
    body = {"doctor": "bruna", "date_from": "2026-12-25", "date_to": "2026-12-25",
            "scope": "full_day", "hours": [], "reopen_holiday": True}
    r = _client().post("/api/agenda/block", auth=AUTH, json=body)
    assert r.status_code == 200
    sent = calls["args"][1]
    assert calls["args"][0] == "/admin/panel/schedule/block"
    assert sent["doctor"] == "bruna"
    assert sent["date_from"] == sent["date_to"] == "2026-12-25"
    assert sent["scope"] == "full_day"
    assert sent["reopen_holiday"] is True


def test_eva_timeout_is_504_check_agenda(monkeypatch):
    async def boom(path, body, timeout=30.0):
        raise eva_client.EvaTimeout("lento")

    monkeypatch.setattr(eva_client, "post", boom)
    r = _client().post("/api/agenda/unblock", auth=AUTH, json={"id": "p1"})
    assert r.status_code == 504
    assert "Confira a agenda" in r.json()["detail"]


def test_eva_auth_error_maps_to_503(monkeypatch):
    for code in (401, 403):
        async def denied(path, body, timeout=30.0, _c=code):
            return _c, {"detail": "no"}

        monkeypatch.setattr(eva_client, "post", denied)
        r = _client().post("/api/agenda/unblock", auth=AUTH, json={"id": "p1"})
        assert r.status_code == 503
        assert "Nada foi alterado" in r.json()["detail"]
