from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import panel_schedule as ps
from app import schedule_overrides as so
from app.panel_booking import PanelInputError

MON = "2026-12-07"  # segunda: Júlio 9-12 e 14-18


@pytest.fixture(autouse=True)
def _clean_cache():
    so._CACHE.clear()
    yield
    so._CACHE.clear()


def _event(summary, hour, eid="x"):
    return {
        "id": eid, "summary": summary,
        "start": {"dateTime": f"2026-12-07T{hour:02d}:00:00-03:00"},
        "end": {"dateTime": f"2026-12-07T{hour + 1:02d}:00:00-03:00"},
    }


async def _block(body, events=None, cancel=None, existing=None):
    update = AsyncMock()
    create = MagicMock(side_effect=[f"ev{i}" for i in range(100)])
    add = AsyncMock(side_effect=[f"row{i}" for i in range(100)])
    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_day_events", return_value=events or []), \
         patch.object(ps, "_create_event", create), \
         patch.object(ps, "_cancel_event", cancel or MagicMock()), \
         patch.object(ps.so, "add_row", add), \
         patch.object(ps.so, "update_row", update), \
         patch.object(ps.so, "get_panel_row", AsyncMock(return_value=existing)), \
         patch.object(ps.so, "refresh_cache", AsyncMock()) as refresh:
        res = await ps.handle_block(body)
    ps._last = {"update": update, "refresh": refresh}
    return res, create, add


@pytest.mark.asyncio
async def test_block_full_day_creates_row_and_events():
    (status, out), create, add = await _block(
        {"doctor": "julio", "date_from": MON, "date_to": MON, "scope": "full_day"})
    assert status == 200 and out["ok"] and out["skipped"] == []
    assert create.call_count == 7  # 9,10,11,14,15,16,17
    kw = add.call_args.kwargs
    assert kw["source"] == "panel" and kw["windows"] == [] and kw["note"] == "dia inteiro"
    assert len(kw["calendar_event_ids"]) == 7


@pytest.mark.asyncio
async def test_block_skips_occupied_slot():
    events = [_event("Consulta - Fulano", 10, "c1")]
    (status, out), create, add = await _block(
        {"doctor": "julio", "date_from": MON, "date_to": MON, "scope": "hours", "hours": [10, 11]},
        events=events)
    assert out["skipped"] == [{"date": MON, "hour": 10}]
    assert create.call_count == 1
    assert add.call_args.kwargs["note"] == "10h, 11h"


@pytest.mark.asyncio
async def test_block_range_expands_days():
    (status, out), create, add = await _block(
        {"doctor": "julio", "date_from": "2026-12-07", "date_to": "2026-12-09", "scope": "full_day"})
    assert [b["date"] for b in out["blocks"]] == ["2026-12-07", "2026-12-08", "2026-12-09"]
    assert add.call_count == 3


@pytest.mark.asyncio
async def test_block_rejects_date_to_before_from():
    with pytest.raises(PanelInputError):
        await ps.handle_block(
            {"doctor": "julio", "date_from": "2026-12-09", "date_to": "2026-12-07", "scope": "full_day"})


@pytest.mark.asyncio
async def test_block_hours_requires_single_day_and_valid_hours():
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "date_from": MON, "date_to": "2026-12-08",
                               "scope": "hours", "hours": [10]})
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "date_from": MON, "date_to": MON,
                               "scope": "hours", "hours": [20]})
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "date_from": MON, "date_to": MON,
                               "scope": "hours", "hours": []})


@pytest.mark.asyncio
async def test_unblock_deletes_row_and_events():
    cancel = MagicMock()
    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_cancel_event", cancel), \
         patch.object(ps, "_day_events", return_value=[]), \
         patch.object(ps.so, "delete_row", AsyncMock(
             return_value={"doctor_key": "julio", "date": MON, "calendar_event_ids": ["a", "b"]})):
        status, out = await ps.handle_unblock({"id": "row1"})
    assert status == 200 and out == {"ok": True}
    assert [c.args[2] for c in cancel.call_args_list] == ["a", "b"]


@pytest.mark.asyncio
async def test_unblock_unknown_id_is_input_error():
    with patch.object(ps.so, "delete_row", AsyncMock(return_value=None)):
        with pytest.raises(PanelInputError):
            await ps.handle_unblock({"id": "nope"})


@pytest.mark.asyncio
async def test_reopen_holiday_writes_grade_windows():
    # feriado materializado: janelas [] vindas da camada holiday; reabrir grava a grade
    so._CACHE["julio"] = {MON: [("holiday", [])]}
    events = [_event(ps.BLOCK_SUMMARY, 9, "b1"), _event("Consulta - X", 10, "c1")]
    cancel = MagicMock()
    (status, out), create, add = await _block(
        {"doctor": "julio", "date_from": MON, "date_to": MON, "reopen_holiday": True},
        events=events, cancel=cancel)
    kw = add.call_args.kwargs
    assert kw["windows"] == [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha")]
    assert kw["note"] == "atende no feriado"
    create.assert_not_called()
    # só o "🔒 Bloqueado" é apagado, nunca a consulta
    assert [c.args[2] for c in cancel.call_args_list] == ["b1"]


@pytest.mark.asyncio
async def test_block_morning_then_afternoon_same_day_keeps_one_row():
    # já existe linha panel com a manhã bloqueada (sobra só a tarde)
    afternoon = [(14, 0, 18, 0, "escolha")]
    so._CACHE["julio"] = {MON: [("panel", afternoon)]}
    existing = {"id": "r1", "note": "manhã", "calendar_event_ids": ["old"], "windows": [list(w) for w in afternoon]}
    (status, out), create, add = await _block(
        {"doctor": "julio", "date_from": MON, "date_to": MON, "scope": "afternoon"}, existing=existing)
    add.assert_not_called()
    update = ps._last["update"]
    args = update.call_args
    assert args.args[0] == "r1" and args.args[1] == []
    assert args.args[2] == "manhã; tarde"
    assert args.args[3][0] == "old" and len(args.args[3]) == 5  # old + 14,15,16,17
    assert create.call_count == 4  # só a tarde: a manhã já estava bloqueada
    ps._last["refresh"].assert_awaited_once()


@pytest.mark.asyncio
async def test_block_hours_already_blocked_are_not_valid():
    so._CACHE["julio"] = {MON: [("panel", [(14, 0, 18, 0, "escolha")])]}
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "date_from": MON, "date_to": MON,
                               "scope": "hours", "hours": [10]})


@pytest.mark.asyncio
async def test_block_non_numeric_hours_is_input_error():
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "date_from": MON, "date_to": MON,
                               "scope": "hours", "hours": ["abc"]})


@pytest.mark.asyncio
async def test_block_range_refreshes_cache_once():
    (status, out), create, add = await _block(
        {"doctor": "julio", "date_from": "2026-12-07", "date_to": "2026-12-11", "scope": "full_day"})
    ps._last["refresh"].assert_awaited_once()
    assert all(c.kwargs["refresh"] is False for c in add.call_args_list)


@pytest.mark.asyncio
async def test_block_partial_failure_reports_saved_days():
    from app.panel_booking import BookingError
    add = AsyncMock(side_effect=["r0", RuntimeError("boom")])
    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_day_events", return_value=[]), \
         patch.object(ps, "_create_event", MagicMock(return_value="e")), \
         patch.object(ps.so, "add_row", add), \
         patch.object(ps.so, "get_panel_row", AsyncMock(return_value=None)), \
         patch.object(ps.so, "refresh_cache", AsyncMock()):
        with pytest.raises(BookingError) as exc:
            await ps.handle_block({"doctor": "julio", "date_from": "2026-12-07",
                                   "date_to": "2026-12-09", "scope": "full_day"})
    assert "2026-12-07" in str(exc.value)


def _fake_service(items):
    """Calendar falso: events().list().execute() devolve `items` (lista mutável),
    exercitando o _day_events de verdade."""
    service = MagicMock()
    service.events.return_value.list.return_value.execute.side_effect = lambda: {"items": list(items)}
    return service


@pytest.mark.asyncio
async def test_unblock_on_holiday_sweeps_by_listing_and_restores_holiday_events():
    # após apagar a linha reopen, só o feriado (janelas []) vale de novo
    so._CACHE["julio"] = {MON: [("holiday", [])]}
    items = [_event(ps.BLOCK_SUMMARY, 9, "b1"), _event("Consulta - X", 10, "c1")]

    def cancel(service, cal, eid):
        items[:] = [e for e in items if e["id"] != eid]

    create = MagicMock(side_effect=[f"n{i}" for i in range(20)])
    with patch.object(ps, "_service", return_value=_fake_service(items)), \
         patch.object(ps, "_cancel_event", side_effect=cancel) as canc, \
         patch.object(ps, "_create_event", create), \
         patch.object(ps.so, "delete_row", AsyncMock(return_value={
             "doctor_key": "julio", "date": MON, "note": "atende no feriado", "calendar_event_ids": []})):
        status, out = await ps.handle_unblock({"id": "row1"})
    assert out == {"ok": True}
    # apagou o 🔒 listando o dia, nunca a consulta
    assert [c.args[2] for c in canc.call_args_list] == ["b1"]
    # recriou os 🔒 do feriado nas horas da grade, menos a da consulta (10h)
    assert create.call_count == 6  # 9,11,14,15,16,17


GRADE = [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha")]


async def test_month_status_classifies_kinds():
    so._CACHE["julio"] = {
        "2026-12-07": [("panel", [])],
        "2026-12-08": [("panel", [(9, 0, 12, 0, "escolha")])],  # subconjunto
        "2026-12-09": [("panel", GRADE)],  # igual à grade
        "2026-12-10": [("panel", GRADE + [(18, 0, 19, 0, "escolha")])],  # 18h extra
        "2026-12-25": [("holiday", [])],
        "2027-01-04": [("panel", [])],  # outro mês, não entra
    }
    ids = {("2026-12-07", "panel"): "id-7", ("2026-12-09", "panel"): "id-9",
           ("2026-12-25", "holiday"): "id-25"}
    with patch.object(so, "month_row_ids", AsyncMock(return_value=ids)), \
         patch.object(ps, "_grade_windows", return_value=GRADE):
        out = await ps.month_status("julio", 2026, 12)
    got = {r["date"]: (r["kind"], r["id"]) for r in out}
    assert got == {
        "2026-12-07": ("dia_bloqueado", "id-7"),
        "2026-12-08": ("bloqueio_parcial", None),
        "2026-12-09": ("reaberto", "id-9"),
        "2026-12-10": ("horario_extra", None),
        "2026-12-25": ("feriado", "id-25"),
    }


async def test_month_status_ids_failure_returns_none_ids():
    so._CACHE["julio"] = {"2026-12-07": [("panel", [])]}
    with patch.object(so, "month_row_ids", AsyncMock(side_effect=RuntimeError("db"))), \
         patch.object(ps, "_grade_windows", return_value=GRADE):
        out = await ps.month_status("julio", 2026, 12)
    assert out == [{"date": "2026-12-07", "kind": "dia_bloqueado", "id": None}]


@pytest.mark.parametrize("year,month", [(0, 12), (10000, 1), (2026, 13), (2026, 0)])
async def test_month_status_rejects_bad_year_month(year, month):
    with pytest.raises(PanelInputError):
        await ps.month_status("julio", year, month)


def _ev_range(summary, start_h, end_h, eid="e"):
    return {
        "id": eid, "summary": summary,
        "start": {"dateTime": f"2026-12-07T{start_h:02d}:00:00-03:00"},
        "end": {"dateTime": f"2026-12-07T{end_h:02d}:00:00-03:00"},
    }


async def test_week_availability_marks_free_busy_blocked():
    # 11h removida por bloqueio do painel; consulta de 2h às 9h; 15h consulta de 1h
    so._CACHE["julio"] = {MON: [("panel", [(9, 0, 11, 0, "escolha"), (14, 0, 18, 0, "escolha")])]}
    items = {MON: [_ev_range("Consulta - A", 9, 11, "c1"), _ev_range("Consulta - B", 15, 16, "c2"),
                   _ev_range(ps.BLOCK_SUMMARY, 11, 12, "b1"),
                   {"id": "allday", "summary": "Feriado", "start": {"date": MON}, "end": {"date": "2026-12-08"}}]}

    def day_events(service, cal, d):
        return items.get(d.isoformat(), [])

    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_day_events", side_effect=day_events), \
         patch.object(ps, "_grade_windows",
                      side_effect=lambda doc, d: GRADE if d.weekday() == 0 else []), \
         patch.object(so, "month_row_ids", AsyncMock(return_value={(MON, "panel"): "row-7"})):
        out = await ps.week_availability("julio", __import__("datetime").date(2026, 12, 7))
    assert len(out) == 7
    mon = {s["hour"]: s for s in out[MON]["slots"]}
    assert out[MON]["day_kind"] == "bloqueio_parcial" and out[MON]["day_id"] == "row-7"
    assert out["2026-12-08"] == {"day_kind": None, "day_id": None, "slots": []}
    assert sorted(mon) == [9, 10, 11, 14, 15, 16, 17]
    assert mon[9]["status"] == "busy" and mon[10]["status"] == "busy"
    assert mon[11] == {"hour": 11, "status": "blocked", "id": "row-7"}
    assert mon[14]["status"] == "free" and mon[15]["status"] == "busy"
    assert mon[16]["status"] == "free"


async def test_week_day_off_has_no_slots():
    import datetime as dt
    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_day_events", return_value=[]), \
         patch.object(ps, "_grade_windows", return_value=[]), \
         patch.object(so, "month_row_ids", AsyncMock(return_value={})):
        out = await ps.week_availability("julio", dt.date(2026, 12, 7))
    assert out["2026-12-13"] == {"day_kind": None, "day_id": None, "slots": []} and len(out) == 7


async def test_week_day_kind_holiday_and_reopened():
    import datetime as dt
    so._CACHE["julio"] = {
        "2026-12-07": [("holiday", [])],
        "2026-12-08": [("panel", GRADE)],  # reaberto
    }
    ids = {("2026-12-07", "holiday"): "h7", ("2026-12-08", "panel"): "p8"}
    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_day_events", return_value=[]), \
         patch.object(ps, "_grade_windows", return_value=GRADE), \
         patch.object(so, "month_row_ids", AsyncMock(return_value=ids)):
        out = await ps.week_availability("julio", dt.date(2026, 12, 7))
    assert (out["2026-12-07"]["day_kind"], out["2026-12-07"]["day_id"]) == ("feriado", "h7")
    assert all(s["status"] == "blocked" for s in out["2026-12-07"]["slots"])
    assert (out["2026-12-08"]["day_kind"], out["2026-12-08"]["day_id"]) == ("reaberto", "p8")


@pytest.mark.asyncio
async def test_block_bulk_applies_all_items():
    (status, out), create, add = await _block({"doctor": "julio", "items": [
        {"date": "2026-12-07", "scope": "full_day"},
        {"date": "2026-12-09", "scope": "morning"},
        {"date": "2026-12-10", "scope": "hours", "hours": [15, 16]},
    ]})
    assert status == 200 and out["ok"] and out["skipped"] == []
    assert [b["date"] for b in out["blocks"]] == ["2026-12-07", "2026-12-09", "2026-12-10"]
    assert add.call_count == 3
    assert create.call_count == 7 + 3 + 2
    ps._last["refresh"].assert_awaited_once()


@pytest.mark.asyncio
async def test_block_bulk_skips_consulta_keeps_rest():
    events = [_event("Consulta - Fulano", 10, "c1")]
    (status, out), create, add = await _block({"doctor": "julio", "items": [
        {"date": MON, "scope": "hours", "hours": [10]},
        {"date": "2026-12-08", "scope": "full_day"},
    ]}, events=events)
    assert out["skipped"] == [{"date": MON, "hour": 10}]
    assert [b["date"] for b in out["blocks"]] == [MON, "2026-12-08"]
    assert add.call_count == 2


@pytest.mark.asyncio
async def test_block_bulk_empty_or_invalid_item_is_input_error():
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "items": []})
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "items": [{"date": "xx", "scope": "full_day"}]})
    with pytest.raises(PanelInputError):
        await ps.handle_block({"doctor": "julio", "items": [{"date": MON, "scope": "hours", "hours": [3]}]})
