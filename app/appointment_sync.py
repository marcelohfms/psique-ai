"""Deixa Calendar, Drive e planilha Pagamentos batendo com o banco.

O banco é a fonte da verdade. Depois de editar o nome do paciente, a data, o
médico ou a modalidade de uma consulta, estas funções regravam as três frentes
externas. Cada frente é isolada: se uma falha, vira aviso e as outras seguem.
A rotina é idempotente: rodar de novo com tudo certo regrava os mesmos valores.
"""
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app.booking_texts import DOCTOR_LABELS
from app.database import DOCTOR_IDS, get_supabase
from app.google_calendar import update_event
from app.google_drive import _drive_file_id, build_receipt_filename, rename_file
from app.google_sheets import read_payment_rows, update_payment_row
from app.panel_appointments import _display
from app.patients import _linked_contacts_with_marker, get_patient_by_id

_logger = logging.getLogger(__name__)

_TZ = ZoneInfo("America/Recife")
_DOCTOR_BY_ID = {v: k for k, v in DOCTOR_IDS.items()}
_COLS = "start_time, end_time, doctor_id, patient_id, modality, session_note, consultation_type, confirmed_at"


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


async def _sync_calendar(appointment_id: str, appt: dict, patient: dict, doctor_key: str,
                         start: datetime, phone: str) -> None:
    from app.graph.tools import _get_doctor_calendar_id

    calendar_id = await _get_doctor_calendar_id(doctor_key)
    if not calendar_id:
        raise RuntimeError("calendário do médico não encontrado")
    minutes = int((_local(appt["end_time"]) - start).total_seconds() // 60)
    await update_event(
        calendar_id=calendar_id, event_id=appointment_id, new_start=start,
        slot_minutes=minutes, patient_name=_display(patient),
        doctor_name=DOCTOR_LABELS[doctor_key], modality=appt.get("modality") or "",
        patient_email=patient.get("email") or "", patient_number=phone,
        session_note=appt.get("session_note") or "",
        is_minor_first=appt.get("consultation_type") == "primeira_consulta" and minutes == 120,
        confirmed=bool(appt.get("confirmed_at")),
    )


async def sync_appointment_external(
    appointment_id: str, *, old_name: str | None = None, old_appointment_dt: str | None = None,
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

    # Calendar
    if appointment_id:
        try:
            await _sync_calendar(appointment_id, appt, patient, doctor_key, start,
                                 phones[0] if phones else "")
            fronts["calendar"] = "ok"
        except Exception as exc:
            _logger.exception("sync externo: Calendar falhou appt=%s", appointment_id)
            fronts["calendar"] = "fail"
            warnings.append(f"Calendar não atualizado: {exc}")

    # Planilha + Drive
    match_date = (old_appointment_dt or new_prefix).split(" ")[0]
    linked_digits = {_digits(p) for p in phones if _digits(p)}
    try:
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
    """Roda o sync em todas as consultas do paciente (qualquer status: o financeiro persiste)."""
    results = []
    for appointment_id in await _fetch_appointment_ids(patient_id):
        results.append(await sync_appointment_external(appointment_id, old_name=old_name))
    return results
