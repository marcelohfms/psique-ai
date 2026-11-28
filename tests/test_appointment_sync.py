"""Testes de app/appointment_sync.py: Calendar, Drive e planilha batendo com o banco."""
from unittest.mock import AsyncMock, MagicMock, patch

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
    "session_note": None, "status": "scheduled", "consultation_type": "retorno", "confirmed_at": None,
}
LINKED = [{"contact": {"id": "c1", "phone": "5581999990000"}, "is_self": False, "relationship": "mae"}]


def row(n, *, paciente="Thassia Canto Raposo", data="25/11/2026 15:00", uri=URI, tel="5581999990000", valor="100,00"):
    return {"row": n, "paciente": paciente, "medico": "Dr. Júlio", "data_consulta": data,
            "valor": valor, "telefone": tel, "comprovante_uri": uri}


EVENT = {
    "summary": "Consulta — Thassia Canto Raposo [Presencial]",
    "description": ("Paciente: Thassia Canto Raposo\nMédico: Dr. Júlio\nModalidade: Presencial\n"
                    "Número: 5581777770000\n\nNota manual da clínica"),
}


@pytest.fixture
def m():
    service = MagicMock()
    service.events.return_value.get.return_value.execute.return_value = dict(EVENT)
    patch_call = service.events.return_value.patch
    with patch.object(sync, "_fetch_appointment", AsyncMock(return_value=APPT)), \
         patch.object(sync, "get_patient_by_id", AsyncMock(return_value=PATIENT)), \
         patch.object(sync, "_linked_contacts_with_marker", AsyncMock(return_value=LINKED)), \
         patch("app.graph.tools._get_doctor_calendar_id", AsyncMock(return_value="cal1")), \
         patch.object(sync, "build", return_value=service), \
         patch.object(sync, "_credentials", MagicMock()), \
         patch.object(sync, "read_payment_rows", AsyncMock(return_value=[row(2)])) as rr, \
         patch.object(sync, "update_payment_row", AsyncMock()) as up, \
         patch.object(sync, "rename_file", AsyncMock(side_effect=lambda fid, n: n + ".jpg")) as rf:
        yield {"service": service, "patch": patch_call, "rr": rr, "up": up, "rf": rf}


async def test_name_change_renames_drive_rewrites_sheet_and_calendar(m):
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"] == {"calendar": "ok", "drive": "ok", "sheet": "ok"}
    stem = build_receipt_filename("Arthur Canto Raposo", "25/11/2026 15:00", "100,00")
    m["rf"].assert_awaited_once_with("FILE1", stem)
    kw = m["up"].await_args.kwargs
    assert kw["paciente"] == "Arthur Canto Raposo" and kw["medico"] == "Dr. Júlio"
    assert kw["data_consulta"] == "25/11/2026 15:00"
    assert kw["comprovante"] == (URI, stem + ".jpg")
    body = m["patch"].call_args.kwargs["body"]
    assert set(body) == {"summary", "description"}
    assert "Arthur Canto Raposo" in body["summary"] and "Thassia" not in body["summary"]
    assert body["description"].startswith("Paciente: Arthur Canto Raposo\n")
    assert "Número: 5581777770000" in body["description"]
    assert body["description"].endswith("Nota manual da clínica")
    assert "[Presencial]" in body["summary"]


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
         patch.object(sync, "read_payment_rows", AsyncMock(return_value=[])), \
         patch.object(sync, "sync_appointment_external", AsyncMock(return_value={"x": 1})) as s:
        out = await sync.sync_patient_external("p1", old_name="Velho")
    assert len(out) == 2
    s.assert_any_await("A", old_name="Velho", rows=[])


async def test_calendar_skipped_when_canceled(m):
    with patch.object(sync, "_fetch_appointment", AsyncMock(return_value={**APPT, "status": "canceled"})):
        r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"]["calendar"] == "skip"
    m["patch"].assert_not_called()


async def test_calendar_noparse_warns_and_skips(m):
    m["service"].events.return_value.get.return_value.execute.return_value = {"summary": "x", "description": "sem nome"}
    r = await sync.sync_appointment_external("EV1")
    assert r["fronts"]["calendar"] == "skip" and r["warnings"]
    m["patch"].assert_not_called()


async def test_sync_patient_reads_sheet_once(m):
    with patch.object(sync, "_fetch_appointment_ids", AsyncMock(return_value=["A", "B", "C"])):
        out = await sync.sync_patient_external("p1", old_name="Thassia Canto Raposo")
    assert len(out) == 3
    m["rr"].assert_awaited_once()


async def test_sync_patient_fetch_ids_failure_returns_empty(m):
    with patch.object(sync, "_fetch_appointment_ids", AsyncMock(side_effect=RuntimeError("db"))):
        assert await sync.sync_patient_external("p1", old_name="X") == []


async def test_matches_by_phone_without_old_name(m):
    await sync.sync_appointment_external("EV1")
    assert m["up"].await_count == 1


async def test_same_phone_different_date_not_matched(m):
    m["rr"].return_value = [row(2, data="10/10/2026 09:00")]
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert m["up"].await_count == 0 and r["fronts"]["sheet"] == "skip"


async def test_same_name_other_contact_phone_matches_by_name(m):
    m["rr"].return_value = [row(2, tel="5581000000000")]
    await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert m["up"].await_count == 1


async def test_calendar_failure_only(m):
    m["service"].events.return_value.get.return_value.execute.side_effect = RuntimeError("cal fora")
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"] == {"calendar": "fail", "drive": "ok", "sheet": "ok"}


async def test_idempotent_calendar_no_patch_when_name_equal(m):
    m["service"].events.return_value.get.return_value.execute.return_value = {
        "summary": "Consulta — Arthur Canto Raposo [Presencial]",
        "description": "Paciente: Arthur Canto Raposo\nMédico: Dr. Júlio"}
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"]["calendar"] == "ok"
    m["patch"].assert_not_called()


async def test_rename_ok_but_sheet_update_fails_warns(m):
    m["up"].side_effect = RuntimeError("sheets 500")
    r = await sync.sync_appointment_external("EV1", old_name="Thassia Canto Raposo")
    assert r["fronts"]["sheet"] == "fail"
    assert any("nome novo" in w for w in r["warnings"])


def test_patch_event_name_nome_curto_nao_toca_medico_numero_nem_nota():
    event = {
        "summary": "✅ Consulta — Bruna [Presencial] (retorno)",
        "description": ("Paciente: Bruna\nMédico: Dra. Bruna\nModalidade: Presencial\n"
                        "Número: 5581777770000\n\nLigar pra Bruna antes da consulta"),
    }
    service = MagicMock()
    service.events.return_value.get.return_value.execute.return_value = event
    out = sync._patch_event_name(service, "cal1", "EV1", "Ana Luiza")
    assert out == "ok"
    body = service.events.return_value.patch.call_args.kwargs["body"]
    assert body["summary"] == "✅ Consulta — Ana Luiza [Presencial] (retorno)"
    assert body["description"] == event["description"].replace("Paciente: Bruna", "Paciente: Ana Luiza")
    assert "Médico: Dra. Bruna" in body["description"]
    assert "Número: 5581777770000" in body["description"]
    assert "Ligar pra Bruna antes da consulta" in body["description"]
