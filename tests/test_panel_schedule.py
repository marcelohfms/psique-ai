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


async def _block(body, events=None, cancel=None):
    create = MagicMock(side_effect=[f"ev{i}" for i in range(100)])
    add = AsyncMock(side_effect=[f"row{i}" for i in range(100)])
    with patch.object(ps, "_service", return_value=MagicMock()), \
         patch.object(ps, "_day_events", return_value=events or []), \
         patch.object(ps, "_create_event", create), \
         patch.object(ps, "_cancel_event", cancel or MagicMock()), \
         patch.object(ps.so, "add_row", add):
        res = await ps.handle_block(body)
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
         patch.object(ps.so, "delete_row", AsyncMock(
             return_value={"doctor_key": "julio", "calendar_event_ids": ["a", "b"]})):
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
