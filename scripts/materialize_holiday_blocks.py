"""
Materializa os feriados como bloqueios de agenda (rotina diária, idempotente).

Para cada feriado do horizonte (~18 meses) e cada médico:
  1. garante uma linha em schedule_overrides (source="holiday", windows=[]),
     que é o que a Eva lê para não oferecer horário;
  2. cria os eventos "🔒 Bloqueado" no Google Calendar do médico para as horas
     da grade daquele dia da semana, pulando hora que já tem evento (consulta
     ou bloqueio manual).

Nunca duplica: rodar duas vezes não cria linha nem evento a mais.
Run via: uv run python -m scripts.materialize_holiday_blocks
"""
import asyncio
import logging
from datetime import date, datetime, timedelta

from dotenv import load_dotenv
load_dotenv()

from googleapiclient.discovery import build

from app.google_calendar import TIMEZONE, TZ, _create_event, _credentials, _get_doctor_schedule
from app.holidays_pe import holidays_in_range
from app.schedule_overrides import add_row, list_rows, refresh_cache, set_event_ids

logger = logging.getLogger(__name__)

HORIZON_DAYS = 548  # ~18 meses
BLOCK_SUMMARY = "🔒 Bloqueado"

CALENDAR_IDS = {
    "julio": "dr.juliogouveia@gmail.com",
    "bruna": "brunalima.psiquiatra@gmail.com",
}


def _build_service():
    return build("calendar", "v3", credentials=_credentials())


def _grade_hours(doctor_key: str, d: date) -> list[int]:
    hours: list[int] = []
    for sh, sm, eh, em, _mod in _get_doctor_schedule(doctor_key, d).get(d.weekday(), []):
        end = eh + (1 if em else 0)
        hours.extend(h for h in range(sh, end) if h not in hours)
    return sorted(hours)


def _day_events(service, calendar_id: str, d: date) -> list[dict]:
    start = datetime(d.year, d.month, d.day, tzinfo=TZ)
    result = service.events().list(
        calendarId=calendar_id,
        timeMin=start.isoformat(),
        timeMax=(start + timedelta(days=1)).isoformat(),
        singleEvents=True,
        orderBy="startTime",
    ).execute()
    return [e for e in result.get("items", []) if e.get("status") != "cancelled"]


def _occupied_hours(events: list[dict], d: date) -> set[int]:
    """Horas do dia que têm qualquer evento com horário (consulta ou bloqueio)."""
    busy: set[int] = set()
    for e in events:
        s, en = e.get("start", {}), e.get("end", {})
        if "dateTime" not in s or "dateTime" not in en:
            continue  # evento de dia inteiro não ocupa hora
        start = datetime.fromisoformat(s["dateTime"]).astimezone(TZ)
        end = datetime.fromisoformat(en["dateTime"]).astimezone(TZ)
        for h in range(24):
            slot_s = datetime(d.year, d.month, d.day, h, tzinfo=TZ)
            if start < slot_s + timedelta(hours=1) and end > slot_s:
                busy.add(h)
    return busy


def _block_event(d: date, hour: int, name: str) -> dict:
    start = datetime(d.year, d.month, d.day, hour, tzinfo=TZ)
    return {
        "summary": BLOCK_SUMMARY,
        "description": f"Feriado: {name}. Horário bloqueado — não disponível para agendamento.",
        "start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE},
        "end": {"dateTime": (start + timedelta(hours=1)).isoformat(), "timeZone": TIMEZONE},
    }


async def main() -> None:
    today = datetime.now(TZ).date()
    horizon = today + timedelta(days=HORIZON_DAYS)
    holidays = holidays_in_range(today, horizon)
    if not holidays:
        print("Nenhum feriado no horizonte.")
        return

    existing = {
        (r["doctor_key"], str(r["date"])[:10]): r
        for r in await list_rows(("holiday",), through=horizon)
    }
    service = _build_service()
    new_rows = new_events = 0

    for d, name in holidays.items():
        for doctor_key, calendar_id in CALENDAR_IDS.items():
            event_ids: list[str] = []
            hours = _grade_hours(doctor_key, d)
            if hours:
                events = await asyncio.to_thread(_day_events, service, calendar_id, d)
                busy = _occupied_hours(events, d)
                for h in hours:
                    if h in busy:
                        continue
                    event_ids.append(await asyncio.to_thread(
                        _create_event, service, calendar_id, _block_event(d, h, name)))
            new_events += len(event_ids)
            row = existing.get((doctor_key, d.isoformat()))
            if row is not None:
                if event_ids:
                    # eventos novos de uma linha que já existia: guarda os ids
                    # para o delete do painel conseguir removê-los depois
                    await set_event_ids(
                        row["id"], list(row.get("calendar_event_ids") or []) + event_ids)
            else:
                await add_row(
                    doctor_key=doctor_key, d=d, windows=[], source="holiday",
                    note=name, calendar_event_ids=event_ids, created_by="scheduler", refresh=False,
                )
                new_rows += 1

    if new_rows:
        await refresh_cache()  # uma vez só, não a cada inserção

    print(f"Feriados no horizonte: {len(holidays)}. Linhas novas: {new_rows}. Eventos novos: {new_events}.")


if __name__ == "__main__":
    asyncio.run(main())
