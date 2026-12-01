from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import schedule_overrides as so


@pytest.fixture(autouse=True)
def _clean_cache():
    so._CACHE.clear()
    yield
    so._CACHE.clear()


W_CODE = [(9, 0, 12, 0, "online")]
W_PANEL = [(14, 0, 16, 0, "escolha")]
W_HOLIDAY = [(8, 0, 10, 0, "online")]


def test_effective_override_picks_highest_priority():
    so._CACHE["julio"] = {"2026-12-10": [("code", W_CODE), ("panel", W_PANEL)]}
    assert so.effective_override("julio", "2026-12-10") == W_PANEL


def test_effective_override_none_when_no_row():
    so._CACHE["julio"] = {"2026-12-10": [("code", W_CODE)]}
    assert so.effective_override("julio", "2026-12-11") is None
    assert so.effective_override("bruna", "2026-12-10") is None


def test_effective_override_holiday_beats_code():
    so._CACHE["julio"] = {"2026-12-25": [("code", W_CODE), ("holiday", W_HOLIDAY)]}
    assert so.effective_override("julio", "2026-12-25") == W_HOLIDAY


def test_effective_overrides_maps_all_dates():
    so._CACHE["julio"] = {
        "2026-12-10": [("code", W_CODE), ("panel", W_PANEL)],
        "2026-12-25": [("holiday", W_HOLIDAY)],
    }
    assert so.effective_overrides("julio") == {
        "2026-12-10": W_PANEL,
        "2026-12-25": W_HOLIDAY,
    }
    assert so.effective_overrides("bruna") == {}


async def test_refresh_cache_survives_supabase_error():
    with patch("app.schedule_overrides.get_supabase", AsyncMock(side_effect=RuntimeError("down"))):
        await so.refresh_cache()
    assert so._CACHE == {}

    so._CACHE["julio"] = {"2026-12-10": [("panel", W_PANEL)]}
    with patch("app.schedule_overrides.get_supabase", AsyncMock(side_effect=RuntimeError("down"))):
        await so.refresh_cache()
    assert so.effective_override("julio", "2026-12-10") == W_PANEL


async def test_refresh_cache_parses_rows_into_tuples():
    rows = [{"doctor_key": "julio", "date": "2026-12-10", "source": "panel",
             "windows": [[14, 0, 16, 0, "escolha"]]}]
    client = MagicMock()
    client.table.return_value.select.return_value.execute = AsyncMock(
        return_value=type("R", (), {"data": rows})())
    with patch("app.schedule_overrides.get_supabase", AsyncMock(return_value=client)):
        await so.refresh_cache()
    assert so.effective_override("julio", "2026-12-10") == [(14, 0, 16, 0, "escolha")]


async def test_list_rows_through_is_upper_bound():
    from datetime import date
    q = MagicMock()
    for m in ("select", "in_", "gte", "lte", "order"):
        getattr(q, m).return_value = q
    q.execute = AsyncMock(return_value=type("R", (), {"data": [{"id": "1"}]})())
    client = MagicMock()
    client.table.return_value = q
    with patch("app.schedule_overrides.get_supabase", AsyncMock(return_value=client)):
        rows = await so.list_rows(("holiday",), through=date(2027, 6, 1))
    assert rows == [{"id": "1"}]
    q.in_.assert_called_once_with("source", ["holiday"])
    q.gte.assert_called_once_with("date", date.today().isoformat())
    q.lte.assert_called_once_with("date", "2027-06-01")


def test_effective_override_excluding_panel_ignores_panel_row():
    so._CACHE["julio"] = {"2026-12-10": [("code", W_CODE), ("panel", W_PANEL), ("holiday", W_HOLIDAY)]}
    assert so.effective_override_excluding_panel("julio", "2026-12-10") == W_HOLIDAY
    so._CACHE["julio"] = {"2026-12-10": [("panel", W_PANEL)]}
    assert so.effective_override_excluding_panel("julio", "2026-12-10") is None
