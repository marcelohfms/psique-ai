"""Testes de app/appointment_sync.py: Calendar, Drive e planilha batendo com o banco."""
from unittest.mock import AsyncMock, patch

import pytest

from app import appointment_sync as sync
from app.database import DOCTOR_IDS
from app.google_drive import build_receipt_filename

URI = "https://drive.google.com/file/d/FILE1/view"
URI2 = "https://drive.google.com/file/d/FILE2/view"
PATIENT = {"id": "p1", "name": "Arthur Canto Raposo", "social_name": None, "email": "a@x.com"}
APPT = {
    "start_time": "2026-11-25T18:00:00+00:00", "end_time": "2026-11-25T19:00:00+00:00",
    "doctor_id": DOCTOR_IDS["julio"], "patient_id": "p1", "modality": "presencial",
    "session_note": None, "consultation_type": "retorno", "confirmed_at": None,
}
LINKED = [{"contact": {"id": "c1", "phone": "5581999990000"}, "is_self": False, "relationship": "mae"}]


def row(n, *, paciente="Thassia Canto Raposo", data="25/11/2026 15:00", uri=URI, tel="5581999990000", valor="100,00"):
    return {"row": n, "paciente": paciente, "medico": "Dr. Júlio", "data_consulta": data,
            "valor": valor, "telefone": tel, "comprovante_uri": uri}


@pytest.fixture
def m():
    with patch.object(sync, "_fetch_appointment", AsyncMock(return_value=APPT)), \
         patch.object(sync, "get_patient_by_id", AsyncMock(return_value=PATIENT)), \
         patch.object(sync, "_linked_contacts_with_marker", AsyncMock(return_value=LINKED)), \
         patch("app.graph.tools._get_doctor_calendar_id", AsyncMock(return_value="cal1")), \
         patch.object(sync, "update_event", AsyncMock()) as ue, \
         patch.object(sync, "read_payment_rows", AsyncMock(return_value=[row(2)])) as rr, \
         patch.object(sync, "update_payment_row", AsyncMock()) as up, \
         patch.object(sync, "rename_file", AsyncMock(side_effect=lambda fid, n: n + ".jpg")) as rf:
        yield {"ue": ue, "rr": rr, "up": up, "rf": rf}


async def test_name_change_renames_drive_rewrites_sheet_and_calendar(m):
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"] == {"calendar": "ok", "drive": "ok", "sheet": "ok"}
    stem = build_receipt_filename("Arthur Canto Raposo", "25/11/2026 15:00", "100,00")
    m["rf"].assert_awaited_once_with("FILE1", stem)
    kw = m["up"].await_args.kwargs
    assert kw["paciente"] == "Arthur Canto Raposo" and kw["medico"] == "Dr. Júlio"
    assert kw["data_consulta"] == "25/11/2026 15:00"
    assert kw["comprovante"] == (URI, stem + ".jpg")
    assert m["ue"].await_args.kwargs["patient_name"] == "Arthur Canto Raposo"
    assert m["ue"].await_args.kwargs["confirmed"] is False


async def test_sweeps_row_without_comprovante(m):
    m["rr"].return_value = [row(2, uri="")]
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"]["drive"] == "skip" and r["fronts"]["sheet"] == "ok"
    m["rf"].assert_not_awaited()
    assert "comprovante" not in m["up"].await_args.kwargs


async def test_does_not_touch_other_patient_same_date(m):
    m["rr"].return_value = [row(2), row(3, paciente="Outro Paciente", tel="5581888880000", uri=URI2)]
    await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert [c.args[0] for c in m["up"].await_args_list] == [2]
    assert m["rf"].await_count == 1


async def test_multiple_comprovantes_same_consulta(m):
    m["rr"].return_value = [row(2), row(3, uri=URI2, valor="450,00")]
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert m["rf"].await_count == 2 and m["up"].await_count == 2
    assert r["fronts"]["drive"] == "ok"


async def test_partial_failure_sheet_down(m):
    m["rr"].side_effect = RuntimeError("sheets fora")
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"]["sheet"] == "fail" and r["fronts"]["calendar"] == "ok"
    assert any("planilha" in w for w in r["warnings"])


async def test_foreign_drive_file_skipped(m):
    m["rf"].side_effect = RuntimeError("403 forbidden")
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"]["drive"] == "fail" and r["fronts"]["calendar"] == "ok" and r["fronts"]["sheet"] == "ok"
    assert "comprovante" not in m["up"].await_args.kwargs
    assert r["warnings"]


async def test_date_change_matches_by_old_date(m):
    m["rr"].return_value = [row(2, data="24/11/2026 15:00")]
    await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo",
                                         old_appointment_dt="24/11/2026 15:00")
    kw = m["up"].await_args.kwargs
    assert kw["data_consulta"] == "25/11/2026 15:00"
    assert m["rf"].await_args.args[1] == build_receipt_filename("Arthur Canto Raposo", "25/11/2026 15:00", "100,00")


async def test_idempotent_second_run(m):
    await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    first = m["up"].await_args.kwargs
    m["rr"].return_value = [row(2, paciente="Arthur Canto Raposo")]
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert m["up"].await_args.kwargs == first
    assert r["warnings"] == []


async def test_sync_patient_external_runs_each_appointment():
    with patch.object(sync, "_fetch_appointment_ids", AsyncMock(return_value=["A", "B"])), \
         patch.object(sync, "sync_appointment_external", AsyncMock(return_value={"x": 1})) as s:
        out = await sync.sync_patient_external("p1", old_name="Velho")
    assert len(out) == 2
    s.assert_any_await("A", old_name="Velho")
