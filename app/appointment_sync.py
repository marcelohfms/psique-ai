"""Deixa Calendar, Drive e planilha Pagamentos batendo com o banco.

O banco é a fonte da verdade. Depois de editar o nome do paciente, a data, o
médico ou a modalidade de uma consulta, estas funções regravam as três frentes
externas. Cada frente é isolada: se uma falha, vira aviso e as outras seguem.
A rotina é idempotente: rodar de novo com tudo certo regrava os mesmos valores.
"""
import asyncio
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from googleapiclient.discovery import build

from app.booking_texts import DOCTOR_LABELS
from app.database import DOCTOR_IDS, get_supabase
from app.google_calendar import _credentials
from app.google_drive import _drive_file_id, build_receipt_filename, rename_file
from app.google_sheets import read_payment_rows, update_payment_row
from app.panel_appointments import _display
from app.patients import _linked_contacts_with_marker, get_patient_by_id

_logger = logging.getLogger(__name__)

_TZ = ZoneInfo("America/Recife")
_DOCTOR_BY_ID = {v: k for k, v in DOCTOR_IDS.items()}
_COLS = "status, start_time, end_time, doctor_id, patient_id, modality, session_note, consultation_type, confirmed_at"


def _digits(phone: str | None) -> str:
    return re.sub(r"\D", "", (phone or "").replace("@s.whatsapp.net", ""))


def _local(iso: str) -> datetime:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt.astimezone(_TZ)


async def _fetch_appointment(appointment_id: str) -> dict | None:
    client = await get_supabase()
    res = await (client.from_("appointments").select(_COLS)
                 .eq("appointment_id", appointment_id).limit(1).execute())
    return (res.data or [None])[0]


async def _fetch_appointment_ids(patient_id: str) -> list[str]:
    client = await get_supabase()
    res = await (client.from_("appointments").select("appointment_id")
                 .eq("patient_id", patient_id).execute())
    return [r["appointment_id"] for r in (res.data or []) if r.get("appointment_id")]


def _patch_event_name(service, calendar_id: str, event_id: str, new_name: str) -> str:
    """Troca só o nome do paciente no evento (summary e description). Devolve
    "ok", "noop" (nome já certo) ou "noparse" (descrição sem linha Paciente:)."""
    event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    description = event.get("description") or ""
    m = re.search(r"^Paciente: (.+)$", description, re.M)
    if not m:
        return "noparse"
    current = m.group(1).strip()
    if current == new_name:
        return "noop"
    # Troca só as ocorrências do nome do paciente: a linha "Paciente:" e o trecho
    # "Consulta — <nome> [Modalidade]". Médico, número e notas ficam intactos.
    description = re.sub(r"^Paciente: .+$", lambda _m: f"Paciente: {new_name}",
                         description, count=1, flags=re.M)
    summary = re.sub(r"(Consulta — ).+?( \[(?:Online|Presencial)\])",
                     lambda mm: mm.group(1) + new_name + mm.group(2),
                     event.get("summary") or "", count=1)
    service.events().patch(calendarId=calendar_id, eventId=event_id,
                           body={"summary": summary, "description": description}).execute()
    return "ok"


async def _sync_calendar(appointment_id: str, doctor_key: str, new_name: str) -> str:
    from app.graph.tools import _get_doctor_calendar_id

    calendar_id = await _get_doctor_calendar_id(doctor_key)
    if not calendar_id:
        raise RuntimeError("calendário do médico não encontrado")
    service = build("calendar", "v3", credentials=_credentials())
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _patch_event_name, service, calendar_id,
                                      appointment_id, new_name)


async def sync_appointment_external(
    appointment_id: str, *, old_name: str | None = None, old_appointment_dt: str | None = None,
    rows: list[dict] | None = None,
) -> dict:
    fronts = {"calendar": "skip", "drive": "skip", "sheet": "skip"}
    warnings: list[str] = []
    result = {"appointment_id": appointment_id, "fronts": fronts, "warnings": warnings}

    try:
        appt = await _fetch_appointment(appointment_id)
        if not appt:
            raise LookupError("consulta não encontrada")
        patient = await get_patient_by_id(appt["patient_id"])
        if not patient:
            raise LookupError("paciente não encontrado")
        doctor_key = _DOCTOR_BY_ID[appt["doctor_id"]]
        start = _local(appt["start_time"])
        linked = await _linked_contacts_with_marker(appt["patient_id"], include_inactive=True)
        phones = [lc["contact"]["phone"] for lc in linked if lc["contact"].get("phone")]
    except Exception as exc:
        _logger.exception("sync externo: leitura do banco falhou appt=%s", appointment_id)
        for k in fronts:
            fronts[k] = "fail"
        warnings.append(f"não foi possível ler a consulta no banco: {exc}")
        return result

    new_full = start.strftime("%d/%m/%Y %H:%M")
    new_prefix = start.strftime("%d/%m/%Y")
    label = DOCTOR_LABELS[doctor_key]
    name = _display(patient)

    # Calendar: só o nome do paciente muda; número, notas e horário ficam como estão.
    if appointment_id and appt.get("status") != "canceled":
        try:
            outcome = await _sync_calendar(appointment_id, doctor_key, name)
            if outcome == "noparse":
                warnings.append("evento do Calendar sem linha 'Paciente:'; não foi alterado")
            else:
                fronts["calendar"] = "ok"
        except Exception as exc:
            _logger.exception("sync externo: Calendar falhou appt=%s", appointment_id)
            fronts["calendar"] = "fail"
            warnings.append(f"Calendar não atualizado: {exc}")

    # Planilha + Drive
    match_date = (old_appointment_dt or new_prefix).split(" ")[0]
    linked_digits = {_digits(p) for p in phones if _digits(p)}
    try:
        if rows is None:
            rows = await read_payment_rows()
    except Exception as exc:
        _logger.exception("sync externo: leitura da planilha falhou appt=%s", appointment_id)
        fronts["sheet"] = "fail"
        warnings.append(f"planilha não lida: {exc}")
        return result

    sheet_ok = sheet_fail = drive_ok = drive_fail = 0
    for row in rows:
        if not (row.get("data_consulta") or "").startswith(match_date):
            continue
        by_phone = _digits(row.get("telefone")) in linked_digits and bool(_digits(row.get("telefone")))
        by_name = old_name is not None and row.get("paciente") == old_name
        if not (by_phone or by_name):
            continue
        kwargs = {"paciente": name, "medico": label, "data_consulta": new_full}
        uri = row.get("comprovante_uri") or ""
        if uri:
            try:
                final = await rename_file(_drive_file_id(uri),
                                          build_receipt_filename(name, new_full, row.get("valor") or ""))
                kwargs["comprovante"] = (uri, final)
                drive_ok += 1
            except Exception as exc:
                _logger.warning("sync externo: rename falhou linha=%s: %s", row["row"], exc)
                drive_fail += 1
                warnings.append(f"arquivo do comprovante da linha {row['row']} não renomeado: {exc}")
        try:
            await update_payment_row(row["row"], **kwargs)
            sheet_ok += 1
        except Exception as exc:
            _logger.exception("sync externo: linha %s da planilha falhou", row["row"])
            sheet_fail += 1
            warnings.append(f"linha {row['row']} da planilha não atualizada: {exc}")
            if "comprovante" in kwargs:
                warnings.append(f"linha {row['row']}: o arquivo no Drive ficou com o nome novo "
                                "e a linha da planilha com o antigo")

    if sheet_fail:
        fronts["sheet"] = "fail"
    elif sheet_ok:
        fronts["sheet"] = "ok"
    if drive_fail:
        fronts["drive"] = "fail"
    elif drive_ok:
        fronts["drive"] = "ok"
    return result


async def sync_patient_external(patient_id: str, *, old_name: str) -> list[dict]:
    """Roda o sync em todas as consultas do paciente (qualquer status: o financeiro persiste).
    A planilha é lida uma vez e repassada a cada consulta."""
    try:
        ids = await _fetch_appointment_ids(patient_id)
    except Exception:
        _logger.exception("sync externo: lista de consultas falhou patient=%s", patient_id)
        return []
    if not ids:
        return []
    try:
        rows = await read_payment_rows()
    except Exception:
        rows = None  # cada consulta tenta de novo e registra a falha da planilha
    return [await sync_appointment_external(i, old_name=old_name, rows=rows) for i in ids]
