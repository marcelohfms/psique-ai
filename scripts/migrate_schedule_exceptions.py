"""
Migra o SCHEDULE_EXCEPTIONS (app/google_calendar.py) para a tabela schedule_overrides.

Grava uma linha source="code" por (médico, data), created_by="migration", com a
nota tirada do comentário da linha no dicionário. Pula as datas que o
holidays_pe reconhece como feriado (esses vêm da rotina de feriados).
Idempotente: se já existe linha "code" do médico na data, não grava de novo.

Passo de deploy, rodado uma vez à mão contra o Supabase real:
Run via: uv run python -m scripts.migrate_schedule_exceptions
"""
import asyncio
import inspect
import re
from datetime import date

from dotenv import load_dotenv
load_dotenv()

from app import google_calendar
from app.google_calendar import SCHEDULE_EXCEPTIONS
from app.holidays_pe import is_holiday
from app.schedule_overrides import add_row, get_row, refresh_cache

GENERIC_NOTE = "Migrado do SCHEDULE_EXCEPTIONS"

_DOCTOR_RE = re.compile(r'^\s*"(\w+)":\s*\{\s*$')
_ENTRY_RE = re.compile(r'^\s*"(\d{4}-\d{2}-\d{2})":.*?\]\s*,\s*#\s*(.+?)\s*$')


def load_notes() -> dict[tuple[str, str], str]:
    """Comentário de cada entrada do dicionário, lido do código-fonte (melhor esforço)."""
    src = inspect.getsource(google_calendar)
    start = src.index("SCHEDULE_EXCEPTIONS:")
    end = src.index("DOCTOR_SCHEDULES:")
    notes: dict[tuple[str, str], str] = {}
    doctor = None
    for line in src[start:end].splitlines():
        m = _DOCTOR_RE.match(line)
        if m:
            doctor = m.group(1)
            continue
        m = _ENTRY_RE.match(line)
        if m and doctor:
            notes[(doctor, m.group(1))] = m.group(2)
    return notes


async def main() -> None:
    notes = load_notes()
    created = skipped_holiday = existing = 0
    for doctor_key, days in SCHEDULE_EXCEPTIONS.items():
        for date_str, windows in days.items():
            d = date.fromisoformat(date_str)
            if is_holiday(d):
                skipped_holiday += 1
                continue
            if await get_row(doctor_key, d, "code"):
                existing += 1
                continue
            await add_row(
                doctor_key=doctor_key, d=d, windows=windows, source="code",
                note=notes.get((doctor_key, date_str), GENERIC_NOTE),
                calendar_event_ids=None, created_by="migration", refresh=False,
            )
            created += 1
    await refresh_cache()
    print(f"Linhas novas: {created}. Já existiam: {existing}. Feriados pulados: {skipped_holiday}.")


if __name__ == "__main__":
    asyncio.run(main())
