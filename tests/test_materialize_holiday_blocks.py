from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts import materialize_holiday_blocks as m

# 16/07/2026 é quinta (Carmo):
# Júlio trabalha quinta (9-12, 14-18, 18-20), Bruna não.
HOLIDAYS = {date(2026, 7, 16): "Nossa Senhora do Carmo"}


class FakeService:
    def __init__(self, existing=None):
        self.events_by_cal = existing or {}
        self.created = []

    def events(self):
        svc = self

        class _E:
            def list(self, calendarId, timeMin, timeMax, **kw):
                items = svc.events_by_cal.get(calendarId, []) + [
                    e for (c, e) in svc.created if c == calendarId]
                return MagicMock(execute=lambda: {"items": items})
        return _E()


def _setup(existing_rows=None, existing_events=None):
    service = FakeService(existing_events)
    rows = existing_rows if existing_rows is not None else []
    added = []

    async def add_row(**kw):
        added.append(kw)
        rows.append({"doctor_key": kw["doctor_key"], "date": kw["d"].isoformat()})
        return "id"

    def create_event(svc, cal, ev):
        svc.created.append((cal, ev))
        return f"evt{len(svc.created)}"

    return service, rows, added, add_row, create_event


async def _run(service, rows, add_row, create_event, extra=None):
    extra = {} if extra is None else extra
    with patch.object(m, "holidays_in_range", return_value=HOLIDAYS), \
         patch.object(m, "list_rows", AsyncMock(side_effect=lambda *a, **k: list(rows))), \
         patch.object(m, "add_row", add_row), \
         patch.object(m, "refresh_cache", extra.setdefault("refresh", AsyncMock())), \
         patch.object(m, "set_event_ids", extra.setdefault("set_ids", AsyncMock())), \
         patch.object(m, "_create_event", create_event), \
         patch.object(m, "_build_service", return_value=service):
        await m.main()


async def test_creates_rows_and_events():
    service, rows, added, add_row, create_event = _setup()
    await _run(service, rows, add_row, create_event)
    # Só Júlio trabalha na quinta: 9,10,11,14,15,16,17,18,19 = 9 horas
    assert sorted(a["doctor_key"] for a in added) == ["bruna", "julio"]
    a = next(x for x in added if x["doctor_key"] == "julio")
    assert next(x for x in added if x["doctor_key"] == "bruna")["calendar_event_ids"] == []
    assert a["source"] == "holiday" and a["windows"] == [] and a["created_by"] == "scheduler"
    assert a["note"] == "Nossa Senhora do Carmo"
    assert len(service.created) == 9
    assert all(c == "dr.juliogouveia@gmail.com" for c, _ in service.created)
    assert all(e["summary"] == "🔒 Bloqueado" for _, e in service.created)
    assert a["calendar_event_ids"] == [f"evt{i}" for i in range(1, 10)]


async def test_idempotent_no_duplicates():
    service, rows, added, add_row, create_event = _setup()
    await _run(service, rows, add_row, create_event)
    n_events, n_rows = len(service.created), len(added)
    await _run(service, rows, add_row, create_event)
    assert len(service.created) == n_events
    assert len(added) == n_rows


async def test_skips_occupied_slot():
    existing = {"dr.juliogouveia@gmail.com": [
        {"summary": "Consulta - Fulano", "status": "confirmed",
         "start": {"dateTime": "2026-07-16T10:00:00-03:00"},
         "end": {"dateTime": "2026-07-16T11:00:00-03:00"}},
        {"summary": "🔒 Bloqueado", "status": "confirmed",
         "start": {"dateTime": "2026-07-16T14:00:00-03:00"},
         "end": {"dateTime": "2026-07-16T15:00:00-03:00"}},
    ]}
    service, rows, added, add_row, create_event = _setup(existing_events=existing)
    await _run(service, rows, add_row, create_event)
    hours = sorted(int(e["start"]["dateTime"][11:13]) for _, e in service.created)
    assert 10 not in hours and 14 not in hours
    assert len(hours) == 7


async def test_existing_row_gets_new_event_ids():
    rows = [{"id": "r1", "doctor_key": "julio", "date": "2026-07-16",
             "calendar_event_ids": ["old"]},
            {"id": "r2", "doctor_key": "bruna", "date": "2026-07-16",
             "calendar_event_ids": []}]
    existing = {"dr.juliogouveia@gmail.com": [
        {"summary": "🔒 Bloqueado", "status": "confirmed",
         "start": {"dateTime": f"2026-07-16T{h:02d}:00:00-03:00"},
         "end": {"dateTime": f"2026-07-16T{h+1:02d}:00:00-03:00"}}
        for h in (9, 10, 11, 14, 15, 16, 17, 18)]}
    service, rows, added, add_row, create_event = _setup(rows, existing)
    extra = {"set_ids": AsyncMock()}
    await _run(service, rows, add_row, create_event, extra)
    assert added == []
    assert len(service.created) == 1  # só a hora 19 estava livre
    extra["set_ids"].assert_awaited_once_with("r1", ["old", "evt1"])
