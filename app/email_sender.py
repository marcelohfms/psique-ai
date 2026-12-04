import asyncio
import os
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Recife")

_DOCTOR_LABELS = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}
_DOCUMENT_LABELS = {
    "nota_fiscal": "Nota Fiscal",
    "laudo": "Laudo",
    "exame": "Exame",
    "relatorio": "Relatório",
    "receita": "Receita",
    "declaracao": "Declaração",
    "requisicao": "Requisição",
}


def _send_email(
    smtp_host: str,
    smtp_port: int,
    smtp_user: str,
    smtp_password: str,
    to_email: str,
    subject: str,
    body: str,
    html_body: str | None = None,
) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = to_email
    # Ordem importa no multipart/alternative: o cliente prefere a última parte
    # suportada, então o texto vem primeiro (fallback) e o HTML por último.
    msg.attach(MIMEText(body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL(smtp_host, smtp_port) as server:
        server.login(smtp_user, smtp_password)
        server.sendmail(smtp_user, to_email, msg.as_string())


async def send_clinic_notification_email(subject: str, body: str) -> None:
    """Send a notification email to the clinic address (CLINIC_NOTIFY_EMAIL).

    Raises RuntimeError if SMTP credentials or CLINIC_NOTIFY_EMAIL are missing.
    Um serviço sem SMTP configurado é indistinguível de um e-mail entregue se
    isso retornar em silêncio — foi assim que a clínica deixou de ser avisada de
    pagamentos registrados pelo dashboard em 27/07/2026. Todos os chamadores já
    capturam a exceção; quem captura é responsável por logar e registrar o
    evento `clinic_email_failed`.
    """
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    to_email = os.environ.get("CLINIC_NOTIFY_EMAIL")

    missing = [
        name for name, value in (
            ("SMTP_HOST", smtp_host), ("SMTP_USER", smtp_user),
            ("SMTP_PASSWORD", smtp_password), ("CLINIC_NOTIFY_EMAIL", to_email),
        ) if not value
    ]
    if missing:
        raise RuntimeError(
            f"E-mail à clínica NÃO enviado ({subject!r}) — variáveis ausentes: "
            f"{', '.join(missing)}"
        )

    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None,
        _send_email,
        smtp_host,
        smtp_port,
        smtp_user,
        smtp_password,
        to_email,
        subject,
        body,
    )



async def send_report_email(subject: str, body: str, to_email: str,
                            html_body: str | None = None) -> None:
    """Envia um e-mail de relatório para um destinatário EXPLÍCITO (não usa
    CLINIC_NOTIFY_EMAIL). Usado pelo relatório de funil, que por ora vai só para
    a dona. Falha explícito se faltar SMTP ou o destinatário."""
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")

    missing = [
        name for name, value in (
            ("SMTP_HOST", smtp_host), ("SMTP_USER", smtp_user),
            ("SMTP_PASSWORD", smtp_password), ("destinatário", to_email),
        ) if not value
    ]
    if missing:
        raise RuntimeError(
            f"E-mail de relatório NÃO enviado ({subject!r}) — faltando: {', '.join(missing)}"
        )

    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None, _send_email, smtp_host, smtp_port, smtp_user, smtp_password,
        to_email, subject, body, html_body,
    )


async def send_document_nudge_email(
    doctor_key: str,
    doctor_email: str,
    patient_name: str,
    patient_age: int | None,
    phone: str,
    patient_email: str,
    document_type: str,
    patient_message: str,
    requested_at: str,
) -> None:
    """Send an urgency nudge email to the doctor when a patient follows up on a pending document."""
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    to_email = doctor_email

    if not all([smtp_host, smtp_user, smtp_password, to_email]):
        return

    doctor_label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
    doc_label = _DOCUMENT_LABELS.get(document_type, document_type)
    phone_clean = phone.replace("@s.whatsapp.net", "")
    age_str = f"{patient_age} anos" if patient_age else "não informada"
    now = datetime.now(TZ).strftime("%d/%m/%Y às %H:%M")

    subject = f"⚠️ Cobrança de paciente — {doc_label} pendente — {patient_name}"
    body = (
        f"{doctor_label},\n\n"
        f"O(a) paciente {patient_name} está aguardando a emissão de {doc_label} "
        f"solicitado(a) em {requested_at} e enviou a seguinte mensagem agora ({now}):\n\n"
        f"  \"{patient_message}\"\n\n"
        f"Dados do paciente:\n"
        f"  Nome: {patient_name}\n"
        f"  Idade: {age_str}\n"
        f"  Telefone: {phone_clean}\n"
        f"  E-mail para envio: {patient_email}\n"
        f"  Tipo de documento: {doc_label}\n\n"
        f"Por favor, providencie a emissão e envie ao paciente no e-mail acima.\n\n"
        f"— Eva, assistente virtual Psique"
    )

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        _send_email,
        smtp_host,
        smtp_port,
        smtp_user,
        smtp_password,
        to_email,
        subject,
        body,
    )


async def send_document_request_email(
    doctor_key: str,
    doctor_email: str,
    patient_name: str,
    patient_age: int | None,
    phone: str,
    patient_email: str,
    document_type: str,
    financial_name: str = "",
    financial_cpf: str = "",
    financial_email: str = "",
    observation: str = "",
) -> None:
    """Send an email to the responsible doctor notifying a document request.
    Does nothing if SMTP credentials or doctor email are not configured.
    doctor_email: fetched from doctors.agenda_id in Supabase.
    """
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    to_email = doctor_email

    if not all([smtp_host, smtp_user, smtp_password, to_email]):
        return

    doctor_label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
    doc_label = _DOCUMENT_LABELS.get(document_type, document_type)
    phone_clean = phone.replace("@s.whatsapp.net", "")
    age_str = f"{patient_age} anos" if patient_age else "não informada"
    now = datetime.now(TZ).strftime("%d/%m/%Y às %H:%M")

    # Para nota fiscal, usa dados do responsável financeiro no lugar dos dados do paciente
    if document_type == "nota_fiscal":
        billing_name = financial_name or patient_name
        billing_email = financial_email or patient_email
        billing_cpf = financial_cpf or ""
    else:
        billing_name = patient_name
        billing_email = patient_email
        billing_cpf = ""

    subject = f"Solicitação de {doc_label} — {patient_name}"
    cpf_line = f"  CPF: {billing_cpf}\n" if billing_cpf else ""
    referencia_line = (
        f"  Observação: Referente à consulta do paciente {patient_name}\n"
        if document_type == "nota_fiscal" and financial_name and financial_name != patient_name
        else ""
    )
    # Observação do pedido (para quem, de quê, período, a qual consulta se refere).
    # Sem ela o médico recebia só "o paciente pediu um laudo" e precisava reler o chat.
    if (observation or "").strip():
        referencia_line += f"  Detalhes do pedido: {observation.strip()}\n"
    body = (
        f"{doctor_label},\n\n"
        f"Um paciente solicitou a emissão de {doc_label} via WhatsApp.\n\n"
        f"Dados do paciente:\n"
        f"  Nome: {patient_name}\n"
        f"  Idade: {age_str}\n"
        f"  Telefone: {phone_clean}\n"
        f"  Tipo de documento: {doc_label}\n"
        f"  Data da solicitação: {now}\n\n"
        f"Dados para emissão:\n"
        f"  Nome: {billing_name}\n"
        f"{cpf_line}"
        f"  E-mail para envio: {billing_email}\n"
        f"{referencia_line}\n"
        f"Por favor, providencie a emissão e envie no e-mail acima.\n\n"
        f"— Eva, assistente virtual Psique"
    )

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        _send_email,
        smtp_host,
        smtp_port,
        smtp_user,
        smtp_password,
        to_email,
        subject,
        body,
    )


async def send_external_contact_request_email(
    doctor_key: str,
    doctor_email: str,
    patient_name: str,
    contact_name: str,
    contact_email: str,
    contact_relationship: str,
    contact_phone: str,
    patient_age: int | None,
    patient_phone: str,
) -> None:
    """Send an email to the doctor requesting contact information for an external contact.
    Does nothing if SMTP credentials or doctor email are not configured.
    """
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    to_email = doctor_email

    if not all([smtp_host, smtp_user, smtp_password, to_email]):
        return

    doctor_label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
    patient_phone_clean = patient_phone.replace("@s.whatsapp.net", "")
    contact_phone_clean = contact_phone.replace("@s.whatsapp.net", "")
    age_str = f"{patient_age} anos" if patient_age else "não informada"
    now = datetime.now(TZ).strftime("%d/%m/%Y às %H:%M")

    subject = f"Solicitação de contato externo — {patient_name}"
    body = (
        f"{doctor_label},\n\n"
        f"O(a) paciente {patient_name} solicitou o contato de uma pessoa via WhatsApp.\n\n"
        f"Dados do paciente:\n"
        f"  Nome: {patient_name}\n"
        f"  Idade: {age_str}\n"
        f"  Telefone: {patient_phone_clean}\n\n"
        f"Contato solicitado:\n"
        f"  Nome: {contact_name}\n"
        f"  Relacionamento: {contact_relationship}\n"
        f"  Telefone: {contact_phone_clean}\n"
        f"  E-mail: {contact_email}\n"
        f"  Data da solicitação: {now}\n\n"
        f"Por favor, confirme se podemos compartilhar este contato com o(a) paciente.\n\n"
        f"— Eva, assistente virtual Psique"
    )

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        _send_email,
        smtp_host,
        smtp_port,
        smtp_user,
        smtp_password,
        to_email,
        subject,
        body,
    )


async def send_external_contact_nudge_email(
    doctor_key: str,
    doctor_email: str,
    patient_name: str,
    contact_name: str,
    contact_relationship: str,
    contact_phone: str,
    patient_age: int | None,
    patient_phone: str,
    requested_at: str,
) -> None:
    """Send a nudge email to the doctor when a patient follows up on a pending external contact request."""
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    to_email = doctor_email

    if not all([smtp_host, smtp_user, smtp_password, to_email]):
        return

    doctor_label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
    patient_phone_clean = patient_phone.replace("@s.whatsapp.net", "")
    contact_phone_clean = contact_phone.replace("@s.whatsapp.net", "")
    age_str = f"{patient_age} anos" if patient_age else "não informada"
    now = datetime.now(TZ).strftime("%d/%m/%Y às %H:%M")

    subject = f"⚠️ Acompanhamento de contato externo — {patient_name}"
    body = (
        f"{doctor_label},\n\n"
        f"O(a) paciente {patient_name} está acompanhando a solicitação de contato "
        f"realizada em {requested_at}.\n\n"
        f"Dados do paciente:\n"
        f"  Nome: {patient_name}\n"
        f"  Idade: {age_str}\n"
        f"  Telefone: {patient_phone_clean}\n"
        f"  Acompanhamento em: {now}\n\n"
        f"Contato solicitado:\n"
        f"  Nome: {contact_name}\n"
        f"  Relacionamento: {contact_relationship}\n"
        f"  Telefone: {contact_phone_clean}\n\n"
        f"Por favor, confirme se podemos compartilhar este contato com o(a) paciente.\n\n"
        f"— Eva, assistente virtual Psique"
    )

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        _send_email,
        smtp_host,
        smtp_port,
        smtp_user,
        smtp_password,
        to_email,
        subject,
        body,
    )
