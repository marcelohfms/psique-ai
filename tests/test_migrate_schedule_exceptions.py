"""Migração do SCHEDULE_EXCEPTIONS para a tabela schedule_overrides (Supabase em memória)."""
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app import schedule_overrides as so
from app.google_calendar import SCHEDULE_EXCEPTIONS
from app.holidays_pe import is_holiday
from scripts import migrate_schedule_exceptions as mig


class _Query:
    def __init__(self, store, table):
        self.store, self.table = store, table
        self.filters, self.payload, self.op = {}, None, "select"

    def select(self, *_):
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def eq(self, k, v):
        self.filters[k] = v
        return self

    def limit(self, *_):
        return self

    async def execute(self):
        rows = self.store.setdefault(self.table, [])
        if self.op == "insert":
            row = {**self.payload, "id": f"id{len(rows)}"}
            rows.append(row)
            return type("R", (), {"data": [row]})()
        data = [r for r in rows if all(r.get(k) == v for k, v in self.filters.items())]
        return type("R", (), {"data": data})()


class _Client:
    def __init__(self):
        self.store = {}

    def table(self, name):
        return _Query(self.store, name)


@pytest.fixture
def fake():
    so._CACHE.clear()
    client = _Client()
    with patch("app.schedule_overrides.get_supabase", AsyncMock(return_value=client)):
        yield client
    so._CACHE.clear()


def _non_holiday():
    return {
        doc: {d: w for d, w in days.items() if not is_holiday(date.fromisoformat(d))}
        for doc, days in SCHEDULE_EXCEPTIONS.items()
    }


async def test_migration_fidelity(fake):
    await mig.main()
    await so.refresh_cache()
    for doc, days in _non_holiday().items():
        got = so.effective_overrides(doc)
        for d, windows in days.items():
            assert got[d] == windows, (doc, d)
        assert set(got) == set(days)


async def test_migration_skips_holidays(fake):
    await mig.main()
    holiday_dates = {
        (doc, d) for doc, days in SCHEDULE_EXCEPTIONS.items() for d in days
        if is_holiday(date.fromisoformat(d))
    }
    assert holiday_dates  # o dicionário tem feriados
    rows = fake.store.get("schedule_overrides", [])
    assert all(r["source"] == "code" and r["created_by"] == "migration" for r in rows)
    assert not holiday_dates & {(r["doctor_key"], r["date"]) for r in rows}


async def test_migration_idempotent(fake):
    await mig.main()
    n = len(fake.store["schedule_overrides"])
    assert n > 0
    await mig.main()
    assert len(fake.store["schedule_overrides"]) == n
    keys = [(r["doctor_key"], r["date"]) for r in fake.store["schedule_overrides"]]
    assert len(keys) == len(set(keys))


def test_notes_come_from_inline_comments():
    notes = mig.load_notes()
    assert notes[("julio", "2026-06-02")] == "Terça: sem atendimento"
    assert notes[("bruna", "2026-06-29")].startswith("Segunda: só manhã")
