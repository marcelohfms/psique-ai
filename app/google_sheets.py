import asyncio
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

TZ = ZoneInfo("America/Recife")

# Column order: Data, Nome completo, Idade, Telefone, E-mail, Tipo de solicitação, Observação
_SHEET_RANGE = "Solicitações!A:G"

CONTROLLED_MEDICATIONS: list[str] = [
    # Benzodiazepínicos (princípio ativo + nomes comerciais)
    "clonazepam", "rivotril", "clonotril",
    "diazepam", "valium", "compaz", "dienpax", "kiatrium",
    "alprazolam", "xanax", "frontal", "apraz", "altrox",
    "lorazepam", "lorax", "mesmerin",
    "bromazepam", "lexotan", "somalium", "brozepax", "deptran", "nervium",
    "midazolam", "dormicum", "dormonid",
    "nitrazepam", "mogadon", "sonebon",
    "flurazepam", "dalmadorm",
    "clobazam", "frisium", "urbanil",
    "zolpidem", "stilnox", "nuit flash", "patz", "lioram",
    # Estimulantes (TDAH)
    "metilfenidato", "ritalina", "ritalin", "concerta", "rubifen",
    "lisdexanfetamina", "venvanse", "vyvanse", "lidexor",
    "atomoxetina", "strattera",
    "dexanfetamina", "dextroamphetamine",
]

# Column order: Data do Pagamento | Paciente | Médico | Data da Consulta | Valor | Telefone | Tipo | Forma de Pagamento | Comprovante | Conferência Humana
_PAYMENTS_SHEET_RANGE = "Pagamentos!A:J"


def _credentials() -> Credentials:
    return Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
        ],
    )


def _append_row(service, spreadsheet_id: str, row: list) -> None:
    service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_SHEET_RANGE,
        valueInputOption="USER_ENTERED",
        body={"values": [row]},
    ).execute()


def _append_row_payments(service, spreadsheet_id: str, row: list) -> str:
    """Append a row and return the A1 range that was written (e.g. 'Pagamentos!A5:J5')."""
    response = service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=_PAYMENTS_SHEET_RANGE,
        valueInputOption="USER_ENTERED",
        body={"values": [row]},
    ).execute()
    return response.get("updates", {}).get("updatedRange", "")


def _set_hyperlink_cell(service, spreadsheet_id: str, updated_range: str, drive_link: str, filename: str) -> None:
    """Update the comprovante cell (column I) with a clickable hyperlink.

    Uses textFormatRuns + userEnteredValue (stringValue) instead of a HYPERLINK formula.
    This approach is fully locale-independent: no formula syntax, no separator issues
    between pt_BR (semicolons) and en_US (commas) locales.
    The cell displays `filename` as clickable text that opens `drive_link`.
    """
    import re
    # Extract sheet name and row number from the updated_range, e.g. "Pagamentos!A5:J5"
    match = re.search(r"'?([^'!]+)'?!(?:[A-Z]+)(\d+)", updated_range)
    if not match:
        logger.warning("_set_hyperlink_cell: could not parse range %r — skipping hyperlink update", updated_range)
        return

    sheet_name = match.group(1)
    row_number = int(match.group(2))  # 1-based

    # Get sheet ID
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets(properties)").execute()
    sheet_id = next(
        (s["properties"]["sheetId"] for s in meta.get("sheets", [])
         if s["properties"]["title"] == sheet_name),
        None,
    )
    if sheet_id is None:
        logger.warning("_set_hyperlink_cell: sheet %r not found", sheet_name)
        return

    # Column I = index 8 (0-based)
    col_index = 8
    safe_link = drive_link.strip()

    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            "requests": [{
                "updateCells": {
                    "rows": [{
                        "values": [{
                            "userEnteredValue": {"stringValue": filename},
                            "textFormatRuns": [{
                                "startIndex": 0,
                                "format": {"link": {"uri": safe_link}},
                            }],
                        }]
                    }],
                    "fields": "userEnteredValue,textFormatRuns",
                    "start": {
                        "sheetId": sheet_id,
                        "rowIndex": row_number - 1,  # 0-based
                        "columnIndex": col_index,
                    },
                }
            }]
        },
    ).execute()


def _extend_table_to_row(service, spreadsheet_id: str, updated_range: str) -> None:
    """Encaixa a linha recém-anexada na Tabela nativa da aba Pagamentos.

    A aba Pagamentos é uma Tabela nativa do Google Sheets. `values().append`
    escreve a linha logo ABAIXO da tabela e com o alinhamento padrão do Sheets
    (texto à esquerda, número/data à direita), então a linha nova fica torta de
    DUAS formas até alguém abrir a planilha no navegador:

    1. Fica um degrau de fora da borda — sem a formatação listrada nem o menu
       suspenso da coluna "Conferência Humana".
    2. Fica "descentralizada" — as colunas que a tabela mostra centralizadas
       (Médico, Data da consulta, Valor, Tipo, Comprovante) saem à esquerda/direita.

    Quando o navegador absorve a linha vizinha ele conserta as duas coisas; o
    `updateTable` por API SÓ move a borda e não repinta o alinhamento. Por isso
    aqui, além de esticar a borda, copiamos a formatação da linha de cima (uma irmã
    já dentro da tabela) para a linha nova. Best-effort: uma falha aqui NUNCA pode
    desfazer a gravação da linha (o chamador isola em try/except).
    """
    import re

    match = re.search(r"'?([^'!]+)'?!(?:[A-Z]+)(\d+)", updated_range)
    if not match:
        return
    sheet_name = match.group(1)
    row_number = int(match.group(2))  # 1-based, a linha que foi anexada

    meta = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets(properties(title,sheetId),tables(tableId,range))",
    ).execute()
    for sh in meta.get("sheets", []):
        props = sh.get("properties", {})
        if props.get("title") != sheet_name:
            continue
        sheet_id = props.get("sheetId")
        for tbl in sh.get("tables", []):
            rng = tbl.get("range", {})
            if rng.get("sheetId") != sheet_id:
                continue
            if rng.get("startColumnIndex", 0) != 0:
                continue  # só a tabela ancorada na coluna A (a de Pagamentos)

            requests = []
            # 1. Estica a borda se a linha caiu fora dela.
            if rng.get("endRowIndex", 0) < row_number:
                new_range = dict(rng)
                new_range["endRowIndex"] = row_number  # endRowIndex é exclusivo
                requests.append({
                    "updateTable": {
                        "table": {"tableId": tbl["tableId"], "range": new_range},
                        "fields": "range",
                    }
                })
            # 2. Copia o formato da linha de cima para a linha nova — o updateTable
            #    só move a borda, não aplica o alinhamento das colunas. row_number>=3
            #    garante que há uma linha de dados acima (linha 1 = cabeçalho).
            start_col = rng.get("startColumnIndex", 0)
            end_col = rng.get("endColumnIndex", 10)
            if row_number >= 3:
                requests.append({
                    "copyPaste": {
                        "source": {
                            "sheetId": sheet_id,
                            "startRowIndex": row_number - 2, "endRowIndex": row_number - 1,
                            "startColumnIndex": start_col, "endColumnIndex": end_col,
                        },
                        "destination": {
                            "sheetId": sheet_id,
                            "startRowIndex": row_number - 1, "endRowIndex": row_number,
                            "startColumnIndex": start_col, "endColumnIndex": end_col,
                        },
                        "pasteType": "PASTE_FORMAT",
                    }
                })
            if requests:
                service.spreadsheets().batchUpdate(
                    spreadsheetId=spreadsheet_id,
                    body={"requests": requests},
                ).execute()
            return


async def append_payment_receipt(
    patient_name: str,
    phone: str,
    doctor_name: str,
    appointment_dt: str,
    amount: str,
    drive_link: str,
    payment_type: str = "",
    payment_method_override: str = "",
    receipt_filename: str = "",
) -> None:
    """Append a payment receipt row to the Pagamentos sheet.
    Does nothing if GOOGLE_SHEETS_PAYMENTS_ID is not configured.
    Columns: Data do Pagamento | Paciente | Médico | Data da Consulta | Valor | Telefone | Tipo | Forma de Pagamento | Comprovante | Conferência Humana

    receipt_filename: the final name the receipt file has in Drive, as returned by
    app.google_drive.rename_file — it includes the real extension (jpg/pdf), which
    is only known after the rename. Passing it through keeps the comprovante
    hyperlink text identical to the actual filename. When omitted (one-off scripts,
    or a rename that failed) the canonical stem from build_receipt_filename is used
    instead — same name minus the extension, never an invented one.
    """
    spreadsheet_id = os.environ.get("GOOGLE_SHEETS_PAYMENTS_ID")
    if not spreadsheet_id:
        logger.error("GOOGLE_SHEETS_PAYMENTS_ID not set — payment receipt NOT recorded in spreadsheet")
        return

    now = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    phone_clean = phone.replace("@s.whatsapp.net", "")

    # Determine payment method for the Forma de Pagamento column
    if payment_method_override:
        payment_method = payment_method_override
    else:
        payment_method = "Link" if "link" in payment_type.lower() else "PIX"

    # Build filename for the comprovante hyperlink. Whoever opens the sheet looks the
    # file up in Drive by this text, so it must be the file's real name — prefer the
    # name resolved by the Drive rename, and otherwise the same shared helper the
    # rename itself uses.
    comprovante_formula_args: tuple[str, str] | None = None
    if drive_link:
        from app.google_drive import build_receipt_filename

        drive_link = drive_link.strip()
        filename = receipt_filename.strip() or build_receipt_filename(
            patient_name, appointment_dt, amount
        )
        comprovante_formula_args = (drive_link, filename)

    # Write the row with an empty comprovante column (column I).
    # The HYPERLINK formula is applied in a separate batchUpdate call below,
    # which uses formulaValue (locale-independent) to avoid the USER_ENTERED
    # formula parsing issue that caused the comprovante to shift into column H.
    row = [now, patient_name, doctor_name, appointment_dt, amount, phone_clean, payment_type, payment_method, "", ""]

    creds = _credentials()
    service = build("sheets", "v4", credentials=creds)
    loop = asyncio.get_running_loop()
    updated_range = await loop.run_in_executor(None, _append_row_payments, service, spreadsheet_id, row)
    logger.info("append_payment_receipt: row written at range=%r patient=%s", updated_range, patient_name)

    # Now set the HYPERLINK formula in column I of the newly appended row.
    # Isolated in its own try/except: a hyperlink failure must NOT roll back the row write.
    if comprovante_formula_args and updated_range:
        try:
            await loop.run_in_executor(
                None, _set_hyperlink_cell, service, spreadsheet_id,
                updated_range, comprovante_formula_args[0], comprovante_formula_args[1],
            )
            logger.info("append_payment_receipt: hyperlink set at range=%r", updated_range)
        except Exception:
            logger.exception(
                "append_payment_receipt: hyperlink FAILED (row was written) "
                "range=%r drive_link=%r filename=%r",
                updated_range, comprovante_formula_args[0], comprovante_formula_args[1],
            )

    # Estica a Tabela nativa para que a linha nova já nasça dentro dela (formatação
    # listrada + dropdown de Conferência Humana), em vez de esperar alguém abrir a
    # planilha no navegador. Isolado em try/except: nunca desfaz a gravação da linha.
    if updated_range:
        try:
            await loop.run_in_executor(
                None, _extend_table_to_row, service, spreadsheet_id, updated_range,
            )
        except Exception:
            logger.exception(
                "append_payment_receipt: extend_table FAILED (row was written) range=%r",
                updated_range,
            )


def _read_payment_grid(service, spreadsheet_id: str) -> dict:
    return service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        includeGridData=True,
        ranges=[_PAYMENTS_SHEET_RANGE],
        fields="sheets(data(rowData(values(formattedValue,textFormatRuns))))",
    ).execute()


async def read_payment_rows() -> list[dict]:
    """Lê a aba Pagamentos (sem o cabeçalho) com o texto das colunas e o link da coluna I.

    Retorna dicts com row (1-based), paciente, medico, data_consulta, valor,
    telefone e comprovante_uri (format.link.uri do primeiro textFormatRuns da
    coluna I, ou "" quando não há link). Sem GOOGLE_SHEETS_PAYMENTS_ID, loga e
    devolve lista vazia.
    """
    spreadsheet_id = os.environ.get("GOOGLE_SHEETS_PAYMENTS_ID")
    if not spreadsheet_id:
        logger.error("GOOGLE_SHEETS_PAYMENTS_ID not set — cannot read payments sheet")
        return []

    service = build("sheets", "v4", credentials=_credentials())
    loop = asyncio.get_running_loop()
    grid = await loop.run_in_executor(None, _read_payment_grid, service, spreadsheet_id)

    sheets = grid.get("sheets") or [{}]
    data = (sheets[0].get("data") or [{}])[0]
    row_data = data.get("rowData") or []

    def text(values: list, idx: int) -> str:
        if idx >= len(values):
            return ""
        return values[idx].get("formattedValue") or ""

    out: list[dict] = []
    for i, row in enumerate(row_data):
        if i == 0:
            continue  # cabeçalho
        values = row.get("values") or []
        uri = ""
        if len(values) > 8:
            runs = values[8].get("textFormatRuns") or []
            if runs:
                uri = (runs[0].get("format") or {}).get("link", {}).get("uri") or ""
        out.append({
            "row": i + 1,
            "paciente": text(values, 1),
            "medico": text(values, 2),
            "data_consulta": text(values, 3),
            "valor": text(values, 4),
            "telefone": text(values, 5),
            "comprovante_uri": uri,
        })
    return out


async def update_payment_row(
    row: int,
    *,
    paciente: str | None = None,
    medico: str | None = None,
    data_consulta: str | None = None,
    comprovante: tuple[str, str] | None = None,
) -> None:
    """Corrige células de uma linha existente da aba Pagamentos (row é 1-based).

    Só escreve os campos não-None: B (Paciente), C (Médico), D (Data da Consulta)
    via values().update, e I (Comprovante) via _set_hyperlink_cell, que preserva
    o hyperlink. A coluna I nunca é escrita por values().update.
    """
    spreadsheet_id = os.environ.get("GOOGLE_SHEETS_PAYMENTS_ID")
    if not spreadsheet_id:
        logger.error("GOOGLE_SHEETS_PAYMENTS_ID not set — cannot update payments sheet")
        return

    cells = [
        (f"Pagamentos!B{row}", paciente),
        (f"Pagamentos!C{row}", medico),
        (f"Pagamentos!D{row}", data_consulta),
    ]
    cells = [(rng, val) for rng, val in cells if val is not None]
    if not cells and comprovante is None:
        return

    service = build("sheets", "v4", credentials=_credentials())
    loop = asyncio.get_running_loop()

    def _write_cell(rng: str, value: str) -> None:
        service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=rng,
            valueInputOption="USER_ENTERED",
            body={"values": [[value]]},
        ).execute()

    for rng, val in cells:
        await loop.run_in_executor(None, _write_cell, rng, val)

    if comprovante is not None:
        drive_link, filename = comprovante
        await loop.run_in_executor(
            None, _set_hyperlink_cell, service, spreadsheet_id,
            f"Pagamentos!I{row}:I{row}", drive_link, filename,
        )


async def append_refund_request(
    patient_name: str,
    phone: str,
    doctor_name: str,
    appointment_dt: str,
    amount: str,
    reason: str = "",
) -> None:
    """Append a refund request row to the Pagamentos sheet.
    Columns: Data do Pagamento | Paciente | Médico | Data da Consulta | Valor | Telefone | Tipo | Forma de Pagamento | Comprovante | Conferência Humana
    """
    spreadsheet_id = os.environ.get("GOOGLE_SHEETS_PAYMENTS_ID")
    if not spreadsheet_id:
        logger.error("GOOGLE_SHEETS_PAYMENTS_ID not set — refund request NOT recorded in spreadsheet")
        return

    now = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    phone_clean = phone.replace("@s.whatsapp.net", "")
    obs = f"Motivo: {reason}" if reason else ""

    amount_clean = amount.strip().lstrip("-")
    row = [now, patient_name, doctor_name, appointment_dt, f"-{amount_clean}", phone_clean, "Reembolso - Taxa de Reserva", "—", obs, ""]

    creds = _credentials()
    service = build("sheets", "v4", credentials=creds)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _append_row_payments, service, spreadsheet_id, row)


async def append_document_request(
    patient_name: str,
    patient_age: int | None,
    phone: str,
    patient_email: str,
    document_type: str,
    medication_note: str = "",
    doctor_name: str = "",
    patient_cpf: str = "",
    financial_name: str = "",
    financial_cpf: str = "",
    financial_email: str = "",
) -> None:
    """Append a document request row to the Google Sheets spreadsheet.
    Does nothing if GOOGLE_SHEETS_DOC_ID is not configured.
    Columns: Data | Nome | Idade | Telefone | E-mail | Tipo | Observação | Médico | CPF | Status
    Para nota_fiscal, substitui nome/cpf/e-mail pelos dados do responsável financeiro se informados.
    """
    spreadsheet_id = os.environ.get("GOOGLE_SHEETS_DOC_ID")
    if not spreadsheet_id:
        logger.error("GOOGLE_SHEETS_DOC_ID not set — document request NOT recorded in spreadsheet")
        return

    now = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    age_str = str(patient_age) if patient_age else "—"
    phone_clean = phone.replace("@s.whatsapp.net", "")

    # Para nota fiscal, usa dados financeiros no lugar dos dados do paciente
    if document_type == "nota_fiscal":
        name_row = financial_name or patient_name
        cpf_row = financial_cpf or patient_cpf
        email_row = financial_email or patient_email
        # Se responsável financeiro é diferente do paciente, anota referência na observação
        if financial_name and financial_name != patient_name:
            obs = f"Referente à consulta do paciente {patient_name}"
            if medication_note:
                obs = f"{obs}. {medication_note}"
        else:
            obs = medication_note
        # A coluna E-mail mostra só o e-mail do financeiro. Quando o e-mail do
        # cadastro é outro, a Eva promete ao paciente "envio para X, com cópia
        # para Y" — sem esta anotação o X sumia do registro e a clínica mandava
        # a nota só para o financeiro (incidente de 04/12/2026).
        _p_email = (patient_email or "").strip()
        _f_email = (financial_email or "").strip()
        if _p_email and _f_email and _p_email.lower() != _f_email.lower():
            _envio = f"Enviar a nota para {_p_email}, com cópia para {_f_email}"
            obs = f"{obs}. {_envio}" if obs else _envio
    else:
        name_row = patient_name
        cpf_row = patient_cpf
        email_row = patient_email
        obs = medication_note

    # A linha vai com USER_ENTERED: um CPF só de dígitos viraria número e a
    # planilha comeria o zero da frente. O apóstrofo inicial força texto e não
    # aparece na célula.
    cpf_row = (cpf_row or "").strip()
    if cpf_row.isdigit():
        cpf_row = f"'{cpf_row}"

    row = [now, name_row, age_str, phone_clean, email_row, document_type, obs, doctor_name, cpf_row, ""]

    creds = _credentials()
    service = build("sheets", "v4", credentials=creds)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _append_row, service, spreadsheet_id, row)
