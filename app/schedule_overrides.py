"""Exceções de agenda por data, lidas da tabela `schedule_overrides`.

O cache em memória é lido de forma síncrona (grid_violation é sync). Só as
funções que tocam o Supabase são async. A rotina de feriados e a migração rodam
em subprocesso, então o processo web também recarrega o cache periodicamente.
"""
import asyncio
import logging
from datetime import date

from app.supabase_client import get_supabase

logger = logging.getLogger(__name__)

Window = tuple[int, int, int, int, str]

SOURCE_PRIORITY = {"panel": 3, "holiday": 2, "code": 1}

# médico -> data (YYYY-MM-DD) -> lista de (source, janelas)
_CACHE: dict[str, dict[str, list[tuple[str, list[Window]]]]] = {}

_TABLE = "schedule_overrides"


def _to_windows(raw) -> list[Window]:
    return [(int(w[0]), int(w[1]), int(w[2]), int(w[3]), str(w[4])) for w in (raw or [])]


def _pick(entries: list[tuple[str, list[Window]]]) -> list[Window]:
    return max(entries, key=lambda e: SOURCE_PRIORITY.get(e[0], 0))[1]


async def refresh_cache() -> None:
    """Recarrega o cache. Em qualquer falha, mantém o cache anterior."""
    global _CACHE
    try:
        client = await get_supabase()
        resp = await client.table(_TABLE).select("*").execute()
        new: dict[str, dict[str, list[tuple[str, list[Window]]]]] = {}
        for row in resp.data or []:
            try:
                new.setdefault(row["doctor_key"], {}).setdefault(str(row["date"])[:10], []).append(
                    (row["source"], _to_windows(row.get("windows")))
                )
            except Exception:
                logger.exception("schedule_overrides: linha inválida ignorada: %r", row)
        _CACHE = new
    except Exception:
        logger.exception("schedule_overrides: refresh_cache falhou; mantendo cache anterior")


async def start_refresh_loop(interval_s: int = 60) -> None:
    while True:
        await asyncio.sleep(interval_s)
        await refresh_cache()


def cache_size() -> int:
    """Total de datas com exceção no cache (todos os médicos)."""
    return sum(len(d) for d in _CACHE.values())


def effective_override(doctor_key: str, date_str: str) -> list[Window] | None:
    entries = _CACHE.get(doctor_key, {}).get(date_str)
    if not entries:
        return None
    return _pick(entries)


def effective_source(doctor_key: str, date_str: str) -> str | None:
    """Fonte da linha que vence na data (panel > holiday > code), ou None."""
    entries = _CACHE.get(doctor_key, {}).get(date_str)
    if not entries:
        return None
    return max(entries, key=lambda e: SOURCE_PRIORITY.get(e[0], 0))[0]


def effective_overrides(doctor_key: str) -> dict[str, list[Window]]:
    return {d: _pick(e) for d, e in _CACHE.get(doctor_key, {}).items() if e}


async def add_row(
    doctor_key: str,
    d: date,
    windows: list[Window],
    source: str,
    note: str,
    calendar_event_ids: list[str] | None,
    created_by: str,
    refresh: bool = True,
) -> str:
    client = await get_supabase()
    resp = await client.table(_TABLE).insert({
        "doctor_key": doctor_key,
        "date": d.isoformat(),
        "windows": [list(w) for w in windows],
        "source": source,
        "note": note,
        "calendar_event_ids": calendar_event_ids or [],
        "created_by": created_by,
    }).execute()
    if refresh:
        await refresh_cache()
    return resp.data[0]["id"]


async def get_row(doctor_key: str, d: date, source: str) -> dict | None:
    """Linha da fonte dada do médico na data (no máximo uma), direto do banco."""
    client = await get_supabase()
    resp = await (
        client.table(_TABLE).select("*")
        .eq("doctor_key", doctor_key).eq("date", d.isoformat()).eq("source", source)
        .limit(1).execute()
    )
    return resp.data[0] if resp.data else None


async def get_panel_row(doctor_key: str, d: date) -> dict | None:
    """Linha `panel` do médico na data (no máximo uma), direto do banco."""
    return await get_row(doctor_key, d, "panel")


async def update_row(
    row_id: str,
    windows: list[Window],
    note: str,
    calendar_event_ids: list[str],
    refresh: bool = True,
) -> None:
    client = await get_supabase()
    await client.table(_TABLE).update({
        "windows": [list(w) for w in windows],
        "note": note,
        "calendar_event_ids": calendar_event_ids,
    }).eq("id", row_id).execute()
    if refresh:
        await refresh_cache()


async def delete_row(row_id: str) -> dict | None:
    client = await get_supabase()
    resp = await client.table(_TABLE).delete().eq("id", row_id).execute()
    await refresh_cache()
    return resp.data[0] if resp.data else None


async def set_event_ids(row_id: str, calendar_event_ids: list[str]) -> None:
    client = await get_supabase()
    await client.table(_TABLE).update({"calendar_event_ids": calendar_event_ids}).eq("id", row_id).execute()


async def list_rows(sources: tuple[str, ...], through: date | None = None) -> list[dict]:
    """Linhas das fontes dadas, de hoje em diante. `through` é o limite superior
    (inclusive): devolve today <= date <= through. Sem `through`, só o piso de hoje."""
    client = await get_supabase()
    q = client.table(_TABLE).select("*").in_("source", list(sources))
    q = q.gte("date", date.today().isoformat())
    if through is not None:
        q = q.lte("date", through.isoformat())
    resp = await q.order("date").execute()
    return resp.data or []


async def month_row_ids(doctor_key: str, start: date, end: date) -> dict[tuple[str, str], str]:
    """(data ISO, source) -> id das linhas do médico entre start e end (inclusive)."""
    client = await get_supabase()
    resp = await (
        client.table(_TABLE).select("id,date,source")
        .eq("doctor_key", doctor_key)
        .gte("date", start.isoformat()).lte("date", end.isoformat()).execute()
    )
    # duas linhas no mesmo (date, source): a última vence (aceitável por ora)
    return {(str(r["date"])[:10], r["source"]): r["id"] for r in resp.data or []}
