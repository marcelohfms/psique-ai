from datetime import date, timedelta

from starlette.testclient import TestClient

import eva_client
import main as dashboard_main
from tests.conftest import FakeClient

AUTH = ("user", "s3nha-teste")


def _client():
    return TestClient(dashboard_main.app)


def _iso(days):
    return (date.today() + timedelta(days=days)).isoformat()


def test_agenda_page_requires_auth():
    assert _client().get("/agenda").status_code == 401


def test_agenda_page_lists_blocks_and_holidays(monkeypatch):
    store = {"schedule_overrides": [
        {"id": "p1", "doctor_key": "julio", "date": _iso(3), "windows": [], "source": "panel",
         "note": "dia inteiro", "calendar_event_ids": []},
        {"id": "h1", "doctor_key": "bruna", "date": _iso(10), "windows": [], "source": "holiday",
         "note": "Natal", "calendar_event_ids": []},
        {"id": "old", "doctor_key": "julio", "date": _iso(-5), "windows": [], "source": "panel",
         "note": "passado", "calendar_event_ids": []},
    ]}
    monkeypatch.setattr(dashboard_main, "get_supabase", lambda: FakeClient(store))
    r = _client().get("/agenda", auth=AUTH)
    assert r.status_code == 200
    assert "dia inteiro" in r.text
    assert "Natal" in r.text
    assert "passado" not in r.text
    assert "Reabrir" in r.text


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
