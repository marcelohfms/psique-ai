"""Tests for app/google_sheets.py — Pagamentos row + comprovante hyperlink text.

The comprovante cell (column I) shows a filename as clickable text. That text has
to be the name the file ACTUALLY has in Drive: whoever opens the sheet searches
Drive by that name. Before the shared helper existed, the sheet rebuilt its own
version of the name (comma kept, ".jpg" hardcoded) and it never matched.
"""
import os
from unittest.mock import MagicMock, patch

import pytest

from app.google_drive import build_receipt_filename
from app.google_sheets import (
    append_payment_receipt, _extend_table_to_row, read_payment_rows, update_payment_row,
)

DRIVE_LINK = "https://drive.google.com/file/d/abc123/view"


def _service_with_table(end_row_index, *, sheet_id=2138324397, start_col=0):
    """Fake Sheets service exposing one native Table on the Pagamentos sheet."""
    rng = {
        "sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": end_row_index,
        "startColumnIndex": start_col, "endColumnIndex": 10,
    }
    meta = {"sheets": [{
        "properties": {"title": "Pagamentos", "sheetId": sheet_id},
        "tables": [{"tableId": "T1", "range": rng}],
    }]}
    service = MagicMock()
    service.spreadsheets.return_value.get.return_value.execute.return_value = meta
    return service


def _batch_update(service):
    return service.spreadsheets.return_value.batchUpdate


@pytest.fixture(autouse=True)
def _payments_sheet_configured():
    old = os.environ.get("GOOGLE_SHEETS_PAYMENTS_ID")
    os.environ["GOOGLE_SHEETS_PAYMENTS_ID"] = "sheet-123"
    yield
    if old is None:
        os.environ.pop("GOOGLE_SHEETS_PAYMENTS_ID", None)
    else:
        os.environ["GOOGLE_SHEETS_PAYMENTS_ID"] = old


async def _append(**overrides):
    """Call append_payment_receipt with the Sheets API stubbed out.

    Returns (mock_append_row, mock_set_hyperlink).
    """
    kwargs = {
        "patient_name": "Maria Silva",
        "phone": "5581999999999@s.whatsapp.net",
        "doctor_name": "Dr. Júlio",
        "appointment_dt": "06/07/2026 09:00",
        "amount": "600,00",
        "drive_link": DRIVE_LINK,
    }
    kwargs.update(overrides)
    with patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock()), \
         patch("app.google_sheets._append_row_payments", MagicMock(return_value="Pagamentos!A5:J5")) as mock_row, \
         patch("app.google_sheets._set_hyperlink_cell", MagicMock()) as mock_link:
        await append_payment_receipt(**kwargs)
    return mock_row, mock_link


def _hyperlink_filename(mock_link) -> str:
    # _set_hyperlink_cell(service, spreadsheet_id, updated_range, drive_link, filename)
    return mock_link.call_args[0][4]


async def test_comprovante_text_is_the_resolved_drive_filename():
    """When the caller already knows the final Drive name (register_payment gets it
    back from rename_file), the sheet must display it verbatim — real extension
    included, so a PDF receipt is not labelled ".jpg"."""
    _, mock_link = await _append(receipt_filename="Maria_Silva_06-07-2026_R$600-00.pdf")
    assert _hyperlink_filename(mock_link) == "Maria_Silva_06-07-2026_R$600-00.pdf"


async def test_comprovante_text_falls_back_to_shared_helper():
    """Callers without a resolved name (one-off scripts, or a failed Drive rename)
    fall back to the same canonical stem the rename would have used — hyphens in
    the amount, and no invented extension."""
    _, mock_link = await _append()
    filename = _hyperlink_filename(mock_link)
    assert filename == build_receipt_filename("Maria Silva", "06/07/2026 09:00", "600,00")
    assert filename == "Maria_Silva_06-07-2026_R$600-00"
    assert "," not in filename
    assert ".jpg" not in filename


async def test_no_hyperlink_written_without_drive_link():
    _, mock_link = await _append(drive_link="")
    mock_link.assert_not_called()


# ── Encaixe da linha na Tabela nativa ─────────────────────────────────────────
# `values().append` grava a linha logo abaixo da Tabela e com o alinhamento padrão
# do Sheets. Ela fica torta de duas formas até alguém abrir a planilha: um degrau
# fora da borda (sem formatação/dropdown) e "descentralizada" (colunas que deviam
# ser centralizadas saem à esquerda/direita). _extend_table_to_row conserta as duas:
# estica a borda e copia o formato da linha de cima para a linha nova.

def _requests(service):
    return _batch_update(service).call_args.kwargs["body"]["requests"]


def _request_types(service):
    return [next(iter(r)) for r in _requests(service)]


def test_extend_table_grows_when_new_row_is_below_the_table():
    service = _service_with_table(end_row_index=581)  # tabela vai até a linha 581
    _extend_table_to_row(service, "sheet-123", "Pagamentos!A583:J583")

    _batch_update(service).assert_called_once()
    assert _request_types(service) == ["updateTable", "copyPaste"]
    req = _requests(service)[0]["updateTable"]
    assert req["table"]["tableId"] == "T1"
    assert req["table"]["range"]["endRowIndex"] == 583  # exclusivo → inclui a linha 583
    assert req["fields"] == "range"


def test_extend_table_reformats_row_already_inside():
    # A linha já está dentro da borda, mas pode ter entrado "descentralizada": ainda
    # precisamos copiar o formato da linha de cima. Não há updateTable, só copyPaste.
    service = _service_with_table(end_row_index=600)
    _extend_table_to_row(service, "sheet-123", "Pagamentos!A583:J583")

    _batch_update(service).assert_called_once()
    assert _request_types(service) == ["copyPaste"]


def test_extend_table_copies_format_from_the_row_above():
    service = _service_with_table(end_row_index=600)
    _extend_table_to_row(service, "sheet-123", "Pagamentos!A583:J583")

    cp = next(r["copyPaste"] for r in _requests(service) if "copyPaste" in r)
    assert cp["pasteType"] == "PASTE_FORMAT"
    # Linha 583 (1-based) = índice 582 (0-based); a fonte é a linha de cima (581 → 582).
    assert cp["source"]["startRowIndex"] == 581 and cp["source"]["endRowIndex"] == 582
    assert cp["destination"]["startRowIndex"] == 582 and cp["destination"]["endRowIndex"] == 583
    assert cp["source"]["startColumnIndex"] == 0 and cp["source"]["endColumnIndex"] == 10


def test_extend_table_noop_on_unparseable_range():
    service = _service_with_table(end_row_index=10)
    _extend_table_to_row(service, "lixo-sem-linha", "")
    _batch_update(service).assert_not_called()


def test_extend_table_ignores_table_not_anchored_on_column_a():
    # Uma tabela que não começa na coluna A não é a de Pagamentos — não mexer.
    service = _service_with_table(end_row_index=100, start_col=3)
    _extend_table_to_row(service, "sheet-123", "Pagamentos!A583:J583")
    _batch_update(service).assert_not_called()


async def test_append_payment_receipt_extends_table_with_appended_range():
    with patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock()), \
         patch("app.google_sheets._append_row_payments", MagicMock(return_value="Pagamentos!A5:J5")), \
         patch("app.google_sheets._set_hyperlink_cell", MagicMock()), \
         patch("app.google_sheets._extend_table_to_row", MagicMock()) as mock_extend:
        await append_payment_receipt(
            patient_name="Maria Silva",
            phone="5581999999999@s.whatsapp.net",
            doctor_name="Dr. Júlio",
            appointment_dt="06/07/2026 09:00",
            amount="600,00",
            drive_link=DRIVE_LINK,
        )
    mock_extend.assert_called_once()
    # _extend_table_to_row(service, spreadsheet_id, updated_range)
    assert mock_extend.call_args[0][2] == "Pagamentos!A5:J5"


def _cell(text=None, uri=None):
    cell = {}
    if text is not None:
        cell["formattedValue"] = text
    if uri:
        cell["textFormatRuns"] = [{"format": {"link": {"uri": uri}}}]
    return cell


async def test_read_payment_rows_extracts_values_and_hyperlink():
    uri = "https://drive.google.com/file/d/FILEID/view"
    header = [_cell(h) for h in (
        "Data do Pagamento", "Paciente", "Médico", "Data da Consulta", "Valor",
        "Telefone", "Tipo", "Forma de Pagamento", "Comprovante", "Conferência Humana",
    )]
    row_a = [
        _cell("01/07/2026 10:00"), _cell("Maria Silva"), _cell("Dr. Júlio"),
        _cell("06/07/2026 09:00"), _cell("100,00"), _cell("5581999999999"),
        _cell("Taxa"), _cell("PIX"), _cell("comp.jpg", uri),
    ]
    row_b = [
        _cell("02/07/2026 10:00"), _cell("João Souza"), _cell("Dra. Bruna"),
        _cell("07/07/2026 10:00"), _cell("100,00"), _cell("5581888888888"),
        _cell("Taxa"), _cell("PIX"), _cell("sem link"),
    ]
    grid = {"sheets": [{"data": [{"rowData": [
        {"values": header}, {"values": row_a}, {"values": row_b}, {},
    ]}]}]}
    service = MagicMock()
    service.spreadsheets.return_value.get.return_value.execute.return_value = grid
    with patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock(return_value=service)):
        rows = await read_payment_rows()
    assert len(rows) == 3
    assert [r["row"] for r in rows] == [2, 3, 4]
    assert rows[0]["paciente"] == "Maria Silva"
    assert rows[0]["medico"] == "Dr. Júlio"
    assert rows[0]["data_consulta"] == "06/07/2026 09:00"
    assert rows[0]["valor"] == "100,00"
    assert rows[0]["telefone"] == "5581999999999"
    assert rows[0]["comprovante_uri"] == uri
    assert rows[1]["paciente"] == "João Souza"
    assert rows[1]["comprovante_uri"] == ""
    assert rows[2]["paciente"] == "" and rows[2]["comprovante_uri"] == ""


async def test_read_payment_rows_without_sheet_id_returns_empty():
    os.environ.pop("GOOGLE_SHEETS_PAYMENTS_ID", None)
    assert await read_payment_rows() == []


def _update_calls(service):
    """(range, values) de cada values().update feito no serviço fake."""
    calls = service.spreadsheets.return_value.values.return_value.update.call_args_list
    return [(c.kwargs["range"], c.kwargs["body"]["values"], c.kwargs["valueInputOption"]) for c in calls]


async def test_update_payment_row_writes_only_given_cells():
    service = MagicMock()
    link = "https://drive/FILEID"
    name = "Arthur_Canto_Raposo_R$100-00.jpg"
    with patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock(return_value=service)), \
         patch("app.google_sheets._set_hyperlink_cell") as set_link:
        await update_payment_row(
            5, paciente="Arthur Canto Raposo", data_consulta="25/11/2026 15:00",
            comprovante=(link, name),
        )
    calls = _update_calls(service)
    assert ("Pagamentos!B5", [["Arthur Canto Raposo"]], "USER_ENTERED") in calls
    assert ("Pagamentos!D5", [["25/11/2026 15:00"]], "USER_ENTERED") in calls
    assert all(rng != "Pagamentos!C5" for rng, _, _ in calls)
    set_link.assert_called_once_with(service, "sheet-123", "Pagamentos!I5:I5", link, name)


async def test_update_payment_row_never_writes_column_i_via_values_update():
    service = MagicMock()
    with patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock(return_value=service)), \
         patch("app.google_sheets._set_hyperlink_cell") as set_link:
        await update_payment_row(7, medico="Dra. Bruna", comprovante=("https://x", "a.jpg"))
    ranges = [rng for rng, _, _ in _update_calls(service)]
    assert ranges == ["Pagamentos!C7"]
    assert not any("I" in r.split("!")[1] for r in ranges)
    set_link.assert_called_once()


async def test_update_payment_row_without_fields_does_nothing():
    service = MagicMock()
    with patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock(return_value=service)), \
         patch("app.google_sheets._set_hyperlink_cell") as set_link:
        await update_payment_row(3)
    assert _update_calls(service) == []
    set_link.assert_not_called()


# ── Solicitações: observação da nota fiscal com dois e-mails ─────────────────
# Incidente de 04/12/2026: a Eva disse que a nota iria para o e-mail da mãe da
# paciente, com cópia para o e-mail do responsável
# financeiro. Na planilha a coluna E-mail recebe só o do financeiro, então o
# e-mail da mãe (o destino principal prometido) sumia do registro.

async def _append_doc(**overrides):
    from app.google_sheets import append_document_request
    kwargs = {
        "patient_name": "Marina Souza",
        "patient_age": 7,
        "phone": "5581999999999@s.whatsapp.net",
        "patient_email": "mae@example.com",
        "document_type": "nota_fiscal",
        "doctor_name": "Dr. Júlio",
        "patient_cpf": "11122233344",
    }
    kwargs.update(overrides)
    with patch.dict(os.environ, {"GOOGLE_SHEETS_DOC_ID": "doc-123"}), \
         patch("app.google_sheets._credentials", MagicMock()), \
         patch("app.google_sheets.build", MagicMock()), \
         patch("app.google_sheets._append_row", MagicMock()) as mock_row:
        await append_document_request(**kwargs)
    # _append_row(service, spreadsheet_id, row)
    return mock_row.call_args[0][2]


async def test_nf_observacao_registra_email_de_envio_e_copia():
    row = await _append_doc(
        financial_name="Sergio Souza", financial_cpf="99988877766",
        financial_email="pai@example.com",
    )
    assert row[4] == "pai@example.com"  # coluna E-mail segue sendo a do financeiro
    obs = row[6]
    assert "Referente à consulta do paciente Marina Souza" in obs
    assert "mae@example.com" in obs
    assert "cópia para pai@example.com" in obs


async def test_nf_observacao_sem_segundo_email_fica_como_antes():
    # Financeiro sem e-mail próprio: a coluna E-mail já mostra o único e-mail.
    row = await _append_doc(financial_name="Sergio Souza", financial_cpf="99988877766")
    assert row[4] == "mae@example.com"
    assert row[6] == "Referente à consulta do paciente Marina Souza"


async def test_nf_observacao_mesmo_email_nao_repete():
    row = await _append_doc(
        financial_name="Sergio Souza", financial_cpf="99988877766",
        financial_email="MAE@example.com",
    )
    assert row[6] == "Referente à consulta do paciente Marina Souza"


async def test_nf_paciente_e_o_proprio_financeiro_com_outro_email():
    # Mesmo nome, mas e-mail financeiro diferente: o e-mail do cadastro não pode sumir.
    row = await _append_doc(
        financial_name="Marina Souza", financial_email="financeiro@example.com",
    )
    assert "mae@example.com" in row[6]
    assert "cópia para financeiro@example.com" in row[6]


# ── Solicitações: CPF começado em zero ───────────────────────────────────────
# A linha é gravada com USER_ENTERED, então um CPF só de dígitos virava número e
# a planilha comia o zero da frente (11 dígitos viravam 10). O apóstrofo inicial
# força texto e não aparece na célula.

async def test_cpf_so_digitos_e_gravado_como_texto():
    row = await _append_doc(financial_name="Sergio Souza", financial_cpf="01234567890")
    assert row[8] == "'01234567890"


async def test_cpf_do_paciente_tambem_e_gravado_como_texto():
    row = await _append_doc(document_type="laudo", patient_cpf="09876543210")
    assert row[8] == "'09876543210"


async def test_cpf_formatado_ou_vazio_fica_como_esta():
    row = await _append_doc(document_type="laudo", patient_cpf="012.345.678-90")
    assert row[8] == "012.345.678-90"
    row = await _append_doc(document_type="laudo", patient_cpf="")
    assert row[8] == ""
