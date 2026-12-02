"""Bloquear e liberar agenda pelo painel (endpoints /admin/panel/schedule/*).

Cada bloqueio vira uma linha `panel` em schedule_overrides (o que a Eva lê) mais
eventos "🔒 Bloqueado" no Google Calendar do médico. Nunca cria evento em horário
que já tem consulta: esses horários voltam em `skipped`.
"""
import asyncio
import calendar as _cal
import logging
from datetime import date, datetime, timedelta

from app import schedule_overrides as so
from app.google_calendar import (
    TIMEZONE,
    TZ,
    _cancel_event,
    _create_event,
    _credentials,
    _get_doctor_schedule,
    subtract_windows,
)
from app.panel_booking import BookingError, PanelInputError

_logger = logging.getLogger(__name__)

BLOCK_SUMMARY = "🔒 Bloqueado"
CALENDAR_IDS = {
    "julio": "dr.juliogouveia@gmail.com",
    "bruna": "brunalima.psiquiatra@gmail.com",
}
_SCOPES = {"full_day", "morning", "afternoon", "hours"}
_MAX_DAYS = 366
_MAX_ITEMS = 400


def _service():
    from googleapiclient.discovery import build
    return build("calendar", "v3", credentials=_credentials())


def _grade_windows(doctor: str, d: date) -> list:
    return list(_get_doctor_schedule(doctor, d).get(d.weekday(), []))


def _base_windows(doctor: str, d: date) -> list:
    """Janelas efetivas do dia (tabela schedule_overrides), depois grade."""
    wins = so.effective_override(doctor, d.isoformat())
    if wins is None:
        wins = _grade_windows(doctor, d)
    return list(wins)


def _hours_of(windows) -> set[int]:
    hrs: set[int] = set()
    for sh, sm, eh, em, _m in windows:
        hrs.update(range(sh, eh + (1 if em else 0)))
    return hrs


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


def _event_hours(e: dict, d: date) -> set[int]:
    s, en = e.get("start", {}), e.get("end", {})
    if "dateTime" not in s or "dateTime" not in en:
        return set()
    start = datetime.fromisoformat(s["dateTime"]).astimezone(TZ)
    end = datetime.fromisoformat(en["dateTime"]).astimezone(TZ)
    out = set()
    for h in range(24):
        slot = datetime(d.year, d.month, d.day, h, tzinfo=TZ)
        if start < slot + timedelta(hours=1) and end > slot:
            out.add(h)
    return out


def _block_event(d: date, hour: int) -> dict:
    start = datetime(d.year, d.month, d.day, hour, tzinfo=TZ)
    return {
        "summary": BLOCK_SUMMARY,
        "description": "Horário bloqueado pelo painel — não disponível para agendamento.",
        "start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE},
        "end": {"dateTime": (start + timedelta(hours=1)).isoformat(), "timeZone": TIMEZONE},
    }


def _parse_date(raw) -> date:
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        raise PanelInputError(f"data inválida: {raw}")


def _note(scope: str, hours: list[int], reopen: bool) -> str:
    if reopen:
        return "atende no feriado"
    if scope == "full_day":
        return "dia inteiro"
    if scope == "morning":
        return "manhã"
    if scope == "afternoon":
        return "tarde"
    return ", ".join(f"{h}h" for h in sorted(set(hours)))


def _apply_day(service, calendar_id: str, doctor: str, d: date, windows: list, base: list, reopen: bool):
    """Mexe no Calendar do dia. Devolve (ids criados, horas puladas)."""
    events = _day_events(service, calendar_id, d)
    if reopen:
        for e in events:
            if e.get("summary") == BLOCK_SUMMARY:
                _cancel_event(service, calendar_id, e["id"])
        return [], []
    removed = _hours_of(base) - _hours_of(windows)
    busy_block: set[int] = set()
    busy_consult: set[int] = set()
    for e in events:
        (busy_block if e.get("summary") == BLOCK_SUMMARY else busy_consult).update(_event_hours(e, d))
    ids, skipped = [], []
    for h in sorted(removed):
        if h in busy_consult:
            skipped.append(h)
        elif h not in busy_block:
            ids.append(_create_event(service, calendar_id, _block_event(d, h)))
    return ids, skipped


def _validate_request(doctor: str, body: dict) -> dict:
    """Valida um pedido (período + alcance). Devolve o pedido normalizado."""
    d_from, d_to = _parse_date(body.get("date_from")), _parse_date(body.get("date_to"))
    if d_to < d_from:
        raise PanelInputError("a data final é anterior à inicial")
    if (d_to - d_from).days >= _MAX_DAYS:
        raise PanelInputError("período longo demais")
    scope = body.get("scope")
    reopen = bool(body.get("reopen_holiday"))
    try:
        hours = [int(h) for h in (body.get("hours") or [])]
    except (TypeError, ValueError):
        raise PanelInputError("horários inválidos")
    if not reopen:
        if scope not in _SCOPES:
            raise PanelInputError("alcance inválido")
        if scope == "hours":
            if d_from != d_to:
                raise PanelInputError("bloqueio por horas vale para um dia só")
            valid = _hours_of(_base_windows(doctor, d_from))
            if not hours or not set(hours) & valid:
                raise PanelInputError("nenhum dos horários existe na grade desse dia")
            hours = [h for h in hours if h in valid]
    return {"d_from": d_from, "d_to": d_to, "scope": scope, "hours": hours, "reopen": reopen}


async def _apply_request(service, doctor: str, req: dict, created_by: str) -> tuple[list, list]:
    calendar_id = CALENDAR_IDS[doctor]
    d_from, d_to, scope, hours, reopen = (
        req["d_from"], req["d_to"], req["scope"], req["hours"], req["reopen"])
    blocks, skipped, saved = [], [], []
    d = d_from
    try:
        while d <= d_to:
            base = _base_windows(doctor, d)
            windows = _grade_windows(doctor, d) if reopen else subtract_windows(base, scope, hours)
            ids, skip = await asyncio.to_thread(
                _apply_day, service, calendar_id, doctor, d, windows, base, reopen)
            note = _note(scope, hours, reopen)
            existing = await so.get_panel_row(doctor, d)
            if existing:
                row_id = existing["id"]
                old_note = existing.get("note") or ""
                await so.update_row(
                    row_id, windows,
                    f"{old_note}; {note}" if old_note and old_note != note else note,
                    list(existing.get("calendar_event_ids") or []) + ids,
                    refresh=False,
                )
            else:
                row_id = await so.add_row(
                    doctor_key=doctor, d=d, windows=windows, source="panel",
                    note=note, calendar_event_ids=ids, created_by=created_by, refresh=False,
                )
            saved.append(d.isoformat())
            blocks.append({"id": row_id, "date": d.isoformat(), "windows": [list(w) for w in windows]})
            skipped.extend({"date": d.isoformat(), "hour": h} for h in skip)
            d += timedelta(days=1)
    except Exception as exc:
        _logger.exception("painel: falha ao bloquear %s %s", doctor, d)
        done = ", ".join(saved) if saved else "nenhum"
        raise BookingError(
            f"Não consegui concluir o bloqueio em {d.isoformat()}. "
            f"Dias já gravados: {done}. Confira a agenda antes de tentar de novo."
        ) from exc
    return blocks, skipped


async def handle_block(body: dict) -> tuple[int, dict]:
    """Bloqueia um pedido único ou um lote: {"doctor", "items": [{date, scope, hours?}]}."""
    doctor = body.get("doctor")
    if doctor not in CALENDAR_IDS:
        raise PanelInputError("médico inválido")
    items = body.get("items")
    if items is None:
        reqs = [_validate_request(doctor, body)]
    else:
        if not isinstance(items, list) or not items:
            raise PanelInputError("nenhum item para bloquear")
        if len(items) > _MAX_ITEMS:
            raise PanelInputError("itens demais no lote")
        reqs = []
        for it in items:
            if not isinstance(it, dict):
                raise PanelInputError("item inválido")
            reqs.append(_validate_request(doctor, {
                "date_from": it.get("date"), "date_to": it.get("date"),
                "scope": it.get("scope"), "hours": it.get("hours"),
            }))
    created_by = body.get("created_by") or body.get("user") or "painel"
    service = await asyncio.to_thread(_service)
    blocks, skipped = [], []
    try:
        for req in reqs:
            b, sk = await _apply_request(service, doctor, req, created_by)
            blocks.extend(b)
            skipped.extend(sk)
    finally:
        await so.refresh_cache()
    return 200, {"ok": True, "blocks": blocks, "skipped": skipped}


def _sweep_blocks(service, calendar_id: str, d: date) -> None:
    for e in _day_events(service, calendar_id, d):
        if e.get("summary") == BLOCK_SUMMARY:
            _cancel_event(service, calendar_id, e["id"])


def _restore_blocks(service, calendar_id: str, doctor: str, d: date) -> None:
    """Depois de liberar: apaga os 🔒 do dia (listando) e recria os que a regra vigente
    (feriado/código) ainda exige, para o Calendar e a Eva dizerem a mesma coisa."""
    _sweep_blocks(service, calendar_id, d)
    windows = _base_windows(doctor, d)
    _apply_day(service, calendar_id, doctor, d, windows, _grade_windows(doctor, d), False)


async def handle_unblock(body: dict) -> tuple[int, dict]:
    row_id = body.get("id")
    if not row_id:
        raise PanelInputError("informe o id do bloqueio")
    row = await so.delete_row(str(row_id))
    if row is None:
        raise PanelInputError("bloqueio não encontrado")
    doctor = row.get("doctor_key")
    if doctor in CALENDAR_IDS:
        calendar_id = CALENDAR_IDS[doctor]
        service = await asyncio.to_thread(_service)
        for event_id in row.get("calendar_event_ids") or []:
            try:
                await asyncio.to_thread(_cancel_event, service, calendar_id, event_id)
            except Exception:
                # evento já apagado à mão não pode travar a liberação
                _logger.warning("painel: não apaguei o evento %s (já removido?)", event_id)
        d = _parse_date(row.get("date"))
        await asyncio.to_thread(_restore_blocks, service, calendar_id, doctor, d)
    return 200, {"ok": True}


def _day_kind(doctor: str, d: date, ids: dict) -> tuple[str | None, str | None]:
    """Classificação de nível de dia (kind, id da linha vencedora); (None, None) sem exceção."""
    ds = d.isoformat()
    wins = so.effective_override(doctor, ds)
    if wins is None:
        return None, None
    source = so.effective_source(doctor, ds)
    if source == "holiday":
        kind = "feriado"
    else:
        eff, grade = _hours_of(wins), _hours_of(_grade_windows(doctor, d))
        if not eff:
            kind = "dia_bloqueado"
        elif eff < grade:
            kind = "bloqueio_parcial"
        elif eff == grade:
            kind = "reaberto"
        else:
            kind = "horario_extra"
    return kind, ids.get((ds, source))


async def month_status(doctor: str, year: int, month: int) -> list[dict]:
    """Datas do mês com exceção efetiva: {date, kind, id}. Só cache + grade (sem Calendar).

    kind: feriado (linha holiday); dia_bloqueado (sem janelas); bloqueio_parcial
    (subconjunto próprio da grade); reaberto (janelas iguais à grade, ex.: atende
    no feriado); horario_extra (tem hora além da grade). `id` é da linha vencedora.
    """
    if doctor not in CALENDAR_IDS:
        raise PanelInputError("médico inválido")
    if not (1 <= year <= 9999) or not (1 <= month <= 12):
        raise PanelInputError("mês ou ano inválido")
    last = _cal.monthrange(year, month)[1]
    ids: dict = {}
    try:
        ids = await so.month_row_ids(doctor, date(year, month, 1), date(year, month, last))
    except Exception:
        _logger.exception("painel: não consegui ids das exceções de %s/%s", month, year)
    out = []
    for day in range(1, last + 1):
        d = date(year, month, day)
        ds = d.isoformat()
        kind, row_id = _day_kind(doctor, d, ids)
        if kind is None:
            continue
        out.append({"date": ds, "kind": kind, "id": row_id})
    return out


async def week_availability(doctor: str, start_date: date) -> dict:
    """Disponibilidade hora a hora de 7 dias a partir de start_date.

    Cada dia: {day_kind, day_id, slots}. day_kind/day_id seguem a mesma classificação
    do month_status (None sem exceção). Só entram as horas da grade do dia (fora dela
    o painel desenha hachurado).
    Status: blocked (fora das janelas efetivas; traz `id` da linha quando houver),
    busy (consulta no Calendar cobrindo a hora, 2h marca as duas) ou free.
    """
    if doctor not in CALENDAR_IDS:
        raise PanelInputError("médico inválido")
    days = [start_date + timedelta(days=i) for i in range(7)]
    ids: dict = {}
    try:
        ids = await so.month_row_ids(doctor, days[0], days[-1])
    except Exception:
        _logger.exception("painel: não consegui ids das exceções da semana")
    calendar_id = CALENDAR_IDS[doctor]
    service = await asyncio.to_thread(_service)
    out: dict = {}
    for d in days:
        ds = d.isoformat()
        day_kind, day_id = _day_kind(doctor, d, ids)
        grade_hours = sorted(_hours_of(_grade_windows(doctor, d)))
        if not grade_hours:
            out[ds] = {"day_kind": day_kind, "day_id": day_id, "slots": []}
            continue
        open_hours = _hours_of(_base_windows(doctor, d))
        events = await asyncio.to_thread(_day_events, service, calendar_id, d)
        busy: set[int] = set()
        for e in events:
            if e.get("summary") != BLOCK_SUMMARY:
                busy |= _event_hours(e, d)
        source = so.effective_source(doctor, ds)
        slots = []
        for h in grade_hours:
            if h not in open_hours:
                slot = {"hour": h, "status": "blocked"}
                row_id = ids.get((ds, source))
                if row_id:
                    slot["id"] = row_id
            else:
                slot = {"hour": h, "status": "busy" if h in busy else "free"}
            slots.append(slot)
        out[ds] = {"day_kind": day_kind, "day_id": day_id, "slots": slots}
    return out
