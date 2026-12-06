"""
Payment reminder and auto-cancellation script.
Runs every 30 minutes via GitHub Actions.

Regras:
- Só executa entre 8h e 21h (horário de Recife). Fora desse intervalo, encerra sem fazer nada.
- 2h após o agendamento (se não pago): envia lembrete de pagamento via WhatsApp.
  O lembrete é enviado a TODOS os contatos com role 'financeiro' vinculados ao paciente.
  Se o envio falhar, não marca como enviado (a próxima execução tentará de novo).
- 2h após o lembrete (se ainda não pago): tenta enviar aviso de cancelamento.
  O cancelamento SÓ ocorre se o aviso for entregue com sucesso via WhatsApp.
  Se o envio falhar, a consulta NÃO é cancelada e a próxima execução tentará de novo.

Both messages are saved to the LangGraph checkpoint so the LLM has full
conversation context when the patient replies.

Requires in Supabase:
  ALTER TABLE appointments ADD COLUMN IF NOT EXISTS paid_at timestamptz;
  ALTER TABLE appointments ADD COLUMN IF NOT EXISTS payment_reminder_sent_at timestamptz;
"""
import asyncio
import os
import re
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

from app.graph.prompts import get_pix_key as _get_pix_key
from app.patients import get_contact_by_id

TZ = ZoneInfo("America/Recife")

# Janela de envio: lembretes e cancelamentos automáticos só saem entre estas
# horas (horário de Recife). Fora dela o job encerra sem cobrar nem cancelar,
# para não acionar ninguém de madrugada.
WINDOW_START = 8
WINDOW_END = 21


def _within_send_window(now: datetime) -> bool:
    """True se `now` (timezone-aware, horário de Recife) está na janela de envio."""
    return WINDOW_START <= now.astimezone(TZ).hour < WINDOW_END


DOCTOR_LABELS = {
    "d5baa58b-a788-4f40-b8c0-512c189150be": "Dr. Júlio",
    "18b01f87-eacd-4905-bd4a-a8293991e6fd": "Dra. Bruna",
}
DOCTOR_KEYS = {
    "d5baa58b-a788-4f40-b8c0-512c189150be": "julio",
    "18b01f87-eacd-4905-bd4a-a8293991e6fd": "bruna",
}

# Templates aprovados no Meta (UTILITY, pt_BR) usados fora da janela de 24h.
# Params posicionais: {{1}} contato · {{2}} referência da consulta · {{3}} médico · {{4}} data/hora
TEMPLATE_REMINDER = "taxa_reserva_lembrete"
TEMPLATE_CANCEL = "taxa_reserva_cancelamento"

# Janela de atendimento do WhatsApp: fora dela, só template é entregável.
WHATSAPP_WINDOW_HOURS = 24

# Tag embutida na mensagem de comprovante com o link do arquivo no Drive:
# "[imagem]: ... [drive_link:URL]". É a mesma chave que o evento
# payment_receipt_registered guarda em metadata.drive_link, então serve para casar
# a mensagem com o registro e saber se aquele comprovante já foi tratado.
_DRIVE_LINK_RE = re.compile(r"\[drive_link:(\S+?)\]")


def payment_reminder_message(contact_first_name: str, doctor_label: str, date_str: str, patient_first_name: str | None = None) -> str:
    consulta = f"a consulta de *{patient_first_name}*" if patient_first_name else "sua consulta"
    return (
        f"Olá, {contact_first_name}! 😊 Só passando para lembrar que {consulta} com "
        f"*{doctor_label}* no dia *{date_str}* ainda aguarda o pagamento da taxa "
        f"de reserva de R$ 100,00.\n\n"
        f"💳 PIX: {_get_pix_key()}\n\n"
        f"Assim que o pagamento for realizado, a vaga estará garantida! "
        f"Precisa de alguma ajuda ou tem alguma dúvida sobre o pagamento? É só me chamar aqui. 🙏"
    )


def payment_cancel_message(contact_first_name: str, doctor_label: str, date_str: str, patient_first_name: str | None = None) -> str:
    if patient_first_name:
        consulta_ref = f"da consulta de *{patient_first_name}* com *{doctor_label}* no dia *{date_str}*"
    else:
        consulta_ref = f"da sua consulta com *{doctor_label}* no dia *{date_str}*"
    return (
        f"Olá, {contact_first_name}. Infelizmente, como não recebemos o pagamento da taxa "
        f"de reserva {consulta_ref} dentro "
        f"do prazo de 4 horas, precisamos liberar a vaga. 😔\n\n"
        f"Caso queira reagendar, é só nos chamar aqui! "
        f"Ficaremos felizes em atendê-lo(a). 💙"
    )


async def send_whatsapp(phone: str, text: str) -> None:
    from app.whatsapp import send_text
    phone_fmt = f"{phone}@s.whatsapp.net" if "@" not in phone else phone
    await send_text(phone_fmt, text)


def _consulta_ref(kind: str, patient_first: str | None) -> str:
    """Frase que vira o param {{2}} do template, espelhando os builders de texto
    livre. patient_first é None quando o contato é o próprio paciente."""
    if kind == "reminder":
        return f"a consulta de {patient_first}" if patient_first else "sua consulta"
    return f"da consulta de {patient_first}" if patient_first else "da sua consulta"


async def _send_template(phone: str, template_name: str, body_params: dict, content: str) -> None:
    """Envia um template aprovado via Chatwoot (entregável fora da janela de 24h).
    Espelha scripts/send_appointment_reminders.py::send_reminder_template."""
    from app.chatwoot import find_or_create_conversation, send_template_message
    phone_wpp = phone if "@s.whatsapp.net" in phone else f"{phone}@s.whatsapp.net"
    conv_id = await find_or_create_conversation(phone_wpp)
    await send_template_message(
        conv_id,
        template_name=template_name,
        language="pt_BR",
        category="UTILITY",
        body_params=body_params,
        content=content,
    )


async def _notify(client, phone: str, *, kind: str, free_text: str,
                  contact_first: str, patient_first: str | None,
                  doctor_label: str, date_str: str, now: datetime) -> bool:
    """Notifica um contato: texto livre dentro da janela de 24h, template
    aprovado fora dela. Retorna True se o envio teve sucesso.

    kind='reminder' | 'cancel'. free_text é a mensagem livre já montada pelo
    builder correspondente (usada dentro da janela e como `content` do template)."""
    if kind not in ("reminder", "cancel"):
        raise ValueError(f"kind inválido: {kind!r}")
    template_name = TEMPLATE_REMINDER if kind == "reminder" else TEMPLATE_CANCEL
    body_params = {
        "1": contact_first,
        "2": _consulta_ref(kind, patient_first),
        "3": doctor_label,
        "4": date_str,
    }
    tag = "payment_reminder" if kind == "reminder" else "payment_cancel"
    try:
        if await _window_open(client, phone, now):
            await send_whatsapp(phone, free_text)
        else:
            await _send_template(phone, template_name, body_params, free_text)
        print(f"  [{tag}] enviado para {phone}")
        return True
    except Exception as e:
        # str(e) vem vazio em algumas exceções (ex.: timeouts do httpx) — sem o tipo
        # e o traceback, a causa real do envio falho nunca aparece no log do cron.
        print(f"  [{tag}] FALHOU para {phone}: {type(e).__name__}: {e}")
        traceback.print_exc()
        return False


async def get_financial_contacts(client, patient_id: str) -> list[dict]:
    """Return all contacts with role 'financeiro' for a patient (phone + name).

    Pula contatos em manual_hold: a Eva foi desligada em definitivo para eles."""
    result = await (
        client.from_("patient_contacts")
        .select("role, contacts(phone, name, manual_hold)")
        .eq("patient_id", patient_id)
        .eq("role", "financeiro")
        .execute()
    )
    contacts = []
    for row in result.data or []:
        c = row.get("contacts") or {}
        if c.get("manual_hold"):
            continue
        if c.get("phone"):
            contacts.append({"phone": c["phone"], "name": c.get("name", "")})
    return contacts


async def _reminder_recipients(appt: dict, financial_contacts: list[dict]) -> list[dict]:
    """Destinatários do lembrete/cancelamento de taxa: só o contato que fez a
    reserva (appointments.contact_id). Fallback para os contatos financeiros
    quando o agendamento não gravou contact_id (linhas antigas/remarcações).

    NÃO usar para a guarda de comprovante nem para o e-mail à clínica — esses
    continuam sobre TODOS os contatos financeiros.
    """
    booking = await get_contact_by_id(appt.get("contact_id"))
    if booking and booking.get("phone") and not booking.get("manual_hold"):
        return [{"phone": booking["phone"], "name": booking.get("name")}]
    return financial_contacts


async def save_to_checkpoint(graph, phone: str, message: str, patient_name: str, doctor_key: str) -> None:
    """Inject the message into the LangGraph checkpoint for this contact."""
    from langchain_core.messages import AIMessage

    thread_phone = f"{phone}@s.whatsapp.net"
    config = {"configurable": {"thread_id": thread_phone, "phone": thread_phone}}

    snapshot = await graph.aget_state(config)
    update: dict = {"messages": [AIMessage(content=message)]}

    if not snapshot.values:
        update.update({
            "phone": thread_phone,
            "stage": "patient_agent",
            "user_name": patient_name,
            "patient_name": patient_name,
            "is_patient": True,
            "preferred_doctor": doctor_key,
        })

    await graph.aupdate_state(config, update, as_node="patient_agent")


async def cancel_calendar_event(appointment_id: str, doctor_id: str, supabase_client) -> None:
    """Cancel the Google Calendar event for this appointment."""
    try:
        result = await (
            supabase_client.from_("doctors")
            .select("agenda_id")
            .eq("doctor_id", doctor_id)
            .single()
            .execute()
        )
        calendar_id = result.data.get("agenda_id") if result.data else None
        if not calendar_id:
            print(f"  No calendar_id for doctor {doctor_id}, skipping Calendar cancel.")
            return

        from app.google_calendar import cancel_event
        await cancel_event(calendar_id, appointment_id)
        print(f"  Calendar event {appointment_id} canceled.")
    except Exception as e:
        print(f"  Calendar cancel failed (non-fatal): {e}")


async def _window_open(client, phone: str, now: datetime) -> bool:
    """True se o contato mandou alguma mensagem (role='user') nas últimas
    WHATSAPP_WINDOW_HOURS. Fora dessa janela, o Meta só entrega template aprovado
    — mensagem livre é aceita pelo Chatwoot mas descartada silenciosamente.

    Reaproveita a normalização de telefone de find_receipt_in_conversation
    (contacts.phone e messages.phone divergem no 9º dígito). Erro na consulta =>
    'fechada' (fail-safe: força o caminho de template, que é entregável)."""
    from app.phone import _phone_variants

    cutoff = (now - timedelta(hours=WHATSAPP_WINDOW_HOURS)).astimezone(timezone.utc).isoformat()
    variants = _phone_variants(phone)
    try:
        res = await (
            client.from_("messages")
            .select("created_at")
            .in_("phone", variants)
            .eq("role", "user")
            .gte("created_at", cutoff)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as e:
        print(f"  [window] lookup falhou para {variants}: {e} — assumindo janela fechada")
        return False
    return bool(res.data)


async def _registered_drive_links(client, all_variants: list[str], since_iso: str) -> set[str]:
    """drive_links dos pagamentos já registrados (evento payment_receipt_registered)
    desde `since_iso`, para esses telefones. Usado para reconhecer, na conversa, um
    comprovante que já foi lançado e não deve travar a cobrança.

    Best-effort: erro na consulta devolve set() — na dúvida, NÃO pula nada (mantém a
    trava conservadora, bloqueando como antes)."""
    if not all_variants:
        return set()
    try:
        res = await (
            client.from_("events")
            .select("metadata")
            .in_("phone", all_variants)
            .eq("event_type", "payment_receipt_registered")
            .gte("created_at", since_iso)
            .execute()
        )
    except Exception as e:
        print(f"  [payment_guard] Registered-receipt lookup FAILED for {all_variants}: {e}")
        return set()
    links: set[str] = set()
    for row in res.data or []:
        link = (row.get("metadata") or {}).get("drive_link")
        if link:
            links.add(link)
    return links


async def find_receipt_in_conversation(client, phones: list[str], since_iso: str) -> dict | None:
    """Return the most recent payment-receipt message sent by any of `phones`
    after `since_iso`, or None.

    Last line of defense before an auto-cancellation: the booking fee lives in
    `appointments.booking_fee_paid_at`, but the receipt itself lives in the
    conversation. When Eva fails to call register_payment the two disagree, and
    this job would otherwise cancel a consultation the patient already paid for (caso
    Bernardo Lima Beltrão Teixeira, 5581987415206, 2026-07-31).
    """
    from app.media import RECEIPT_PREFIX, is_payment_receipt_message
    from app.phone import _phone_variants

    all_variants: list[str] = []
    for phone in phones:
        all_variants.extend(_phone_variants(phone))

    # Comprovantes JÁ REGISTRADOS não são comprovantes pendentes: a trava existe só
    # para pegar comprovante que a Eva não lançou (booking_fee_paid_at ficou NULL).
    # Um pagamento já registrado deixa um evento payment_receipt_registered com o
    # drive_link do arquivo; se o drive_link do comprovante da conversa está entre
    # eles, ele já foi tratado — pode ser de outra consulta ou da consulta em si
    # (não da taxa). Sem isto, o comprovante de R$750 da consulta antiga, lançado
    # pela atendente logo depois de uma consulta nova ser criada, travava a cobrança
    # da taxa nova para sempre (caso Davi/Maria José, 26/11/2026).
    registered_links = await _registered_drive_links(client, all_variants, since_iso)

    for phone in phones:
        # `contacts.phone` and `messages.phone` disagree on the 9th digit for a
        # large slice of the base (46 contatos em 1000 na auditoria de 31/07/2026):
        # the contact is stored as 5581999999999 while the receipt was saved under
        # 558199999999. An exact match makes this guard silently blind for exactly
        # the patients it exists to protect, so query both variants.
        variants = _phone_variants(phone)
        try:
            result = await (
                client.from_("messages")
                .select("phone, content, created_at")
                .in_("phone", variants)
                .eq("role", "user")
                .ilike("content", f"%{RECEIPT_PREFIX}%")
                .gte("created_at", since_iso)
                .order("created_at", desc=True)
                .limit(20)
                .execute()
            )
        except Exception as e:
            # Never let a lookup failure turn into a cancellation: treat an error
            # as "cannot prove there is no receipt" and block the cancel.
            print(f"  [payment_cancel] Receipt lookup FAILED for {variants}: {e}")
            return {"phone": variants[0], "content": "", "created_at": "", "lookup_failed": True}
        # The ilike above is only a cheap DB prefilter — it also matches a patient
        # who merely TYPED "segue o comprovante de pagamento" with no image
        # attached. Blocking on that would hold the slot forever with nothing for
        # the clinic to check, so the actual decision uses the same detector the
        # graph routes on.
        for row in result.data or []:
            content = row.get("content") or ""
            if not is_payment_receipt_message(content):
                continue
            link_m = _DRIVE_LINK_RE.search(content)
            if link_m and link_m.group(1) in registered_links:
                # Comprovante já lançado (outra consulta / a própria consulta): não
                # é a taxa pendente desta consulta. Segue procurando um não tratado.
                continue
            return row

    # Sinal alternativo, independente da tabela messages: um evento
    # payment_receipt_unreadable = comprovante recebido mas com valor ILEGÍVEL,
    # aguardando a atendente lançar (register_payment o grava em app/graph/tools.py).
    # A linha "[imagem]:" nem sempre é persistida em messages (caso Fernanda
    # Danielle 5587996373892, 01/09/2026: o comprovante chegou e virou evento, mas
    # não ficou em messages) — sem esta checagem o cron cancelaria a consulta de um
    # paciente que já mandou o comprovante. Bloqueia igual, até a baixa manual.
    if all_variants:
        try:
            ev = await (
                client.from_("events")
                .select("phone, created_at")
                .in_("phone", all_variants)
                .eq("event_type", "payment_receipt_unreadable")
                .gte("created_at", since_iso)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
        except Exception as e:
            # Mesma postura da busca em messages: erro nunca vira cancelamento.
            print(f"  [payment_cancel] Unreadable-event lookup FAILED for {all_variants}: {e}")
            return {"phone": all_variants[0], "content": "", "created_at": "", "lookup_failed": True}
        if ev.data:
            row = ev.data[0]
            return {
                "phone": row.get("phone", all_variants[0]),
                "content": "[comprovante recebido — valor ilegível, aguardando baixa manual]",
                "created_at": row.get("created_at", ""),
            }

        dropped = await _dropped_payment_alert(client, all_variants, since_iso)
        if dropped:
            return dropped
    return None


async def _dropped_payment_alert(client, all_variants: list[str], since_iso: str) -> dict | None:
    """Terceiro sinal: a rede de reconciliação (app/receipt_reconciliation.py) achou no
    Chatwoot um comprovante que nunca entrou no nosso banco, avisou a clínica e gravou
    `receipt_drop_alerted` com kind=payment. Sem esta checagem o cron cancelava a
    consulta de quem já pagou (caso de 06/12/2026:
    Pix às 08:03, alerta às 08:23, cancelamento às 10:30).

    Alerta de documento (kind=document) não conta. Alerta seguido de um pagamento
    registrado para o mesmo contato já foi tratado pela clínica e também não conta,
    senão um comprovante lançado em outra consulta travaria esta taxa para sempre.
    Erro na consulta bloqueia, como nos outros sinais: dúvida nunca vira cancelamento.
    """
    try:
        ev = await (
            client.from_("events")
            .select("phone, created_at")
            .in_("phone", all_variants)
            .eq("event_type", "receipt_drop_alerted")
            .contains("metadata", {"kind": "payment"})
            .gte("created_at", since_iso)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as e:
        print(f"  [payment_cancel] Dropped-receipt lookup FAILED for {all_variants}: {e}")
        return {"phone": all_variants[0], "content": "", "created_at": "", "lookup_failed": True}
    if not ev.data:
        return None
    alert = ev.data[0]
    alert_at = alert.get("created_at") or ""

    try:
        reg = await (
            client.from_("events")
            .select("created_at")
            .in_("phone", all_variants)
            .eq("event_type", "payment_receipt_registered")
            .gte("created_at", alert_at or since_iso)
            .limit(1)
            .execute()
        )
        handled = bool(reg.data)
    except Exception as e:
        print(f"  [payment_cancel] Registered-after-drop lookup FAILED for {all_variants}: {e}")
        handled = False
    if handled:
        return None
    return {
        "phone": alert.get("phone", all_variants[0]),
        "content": "[comprovante recebido no Chatwoot mas não lido pela Eva — aguardando baixa manual]",
        "created_at": alert_at,
    }


async def _block_cancel_receipt_found(client, appt: dict, receipt: dict,
                                      patient_name: str, doctor_label: str,
                                      date_str: str, phones: list[str],
                                      *, action: str = "cancel") -> None:
    """Skip the cancellation (or the reminder, action="reminder") and ask the
    clinic to check the receipt by hand.
    Emails only once per appointment — this job runs every 30 minutes."""
    from app.database import log_event

    if action == "reminder":
        _tag = "payment_reminder"
        _event_type = "payment_reminder_blocked_receipt_found"
        _subject = f"⚠️ Cobrança automática bloqueada — {patient_name}"
        _headline = "O lembrete de cobrança da taxa de reserva abaixo NÃO foi enviado."
        _action_verb = "Lembrete não enviado"
    else:
        _tag = "payment_cancel"
        _event_type = "payment_cancel_blocked_receipt_found"
        _subject = f"⚠️ Cancelamento automático bloqueado — {patient_name}"
        _headline = "A consulta abaixo NÃO foi cancelada por falta de pagamento."
        _action_verb = "Cancelamento não executado"

    appointment_id = appt["appointment_id"]
    print(f"  [{_tag}] BLOQUEADO — comprovante encontrado na conversa de {patient_name} "
          f"({receipt.get('created_at')}). {_action_verb}.")

    already_flagged = False
    try:
        # Filter by appointment_id in the DB, not in Python. The previous version
        # selected only "id" and then read a column named "data" — but log_event
        # writes to "metadata" (events has no "data" column at all), so the check
        # was always False and the clinic got this same email every 30 minutes for
        # as long as the pendência stayed open.
        existing = await (
            client.from_("events")
            .select("id")
            .eq("event_type", _event_type)
            .contains("metadata", {"appointment_id": appointment_id})
            .limit(1)
            .execute()
        )
        already_flagged = bool(existing.data)
    except Exception as e:
        # Fail loud-ish: an unnoticed failure here silently restores the spam.
        print(f"  [{_tag}] flag lookup failed (email may repeat): {e}")

    if already_flagged:
        # Already registered and already emailed on an earlier run — logging again
        # would just add one row per contact every 30 minutes to `events`.
        return

    for phone in phones:
        try:
            await log_event(_event_type, phone, {
                "appointment_id": appointment_id,
                "start_time": appt["start_time"],
                "receipt_at": receipt.get("created_at"),
                "lookup_failed": receipt.get("lookup_failed", False),
            })
        except Exception as e:
            print(f"  [{_tag}] log_event failed for {phone}: {e}")

    try:
        from app.email_sender import send_clinic_notification_email
        reason = (
            "A busca pelo comprovante falhou, então o cancelamento foi bloqueado por precaução."
            if receipt.get("lookup_failed")
            else f"O paciente enviou um comprovante em {receipt.get('created_at')}, "
                 "mas a taxa não consta como paga no sistema."
        )
        await send_clinic_notification_email(
            _subject,
            f"{_headline}\n\n"
            f"Paciente: {patient_name}\n"
            f"Médico(a): {doctor_label}\n"
            f"Data/hora: {date_str}\n"
            f"Contatos: {', '.join(phones)}\n\n"
            f"{reason}\n\n"
            f"⚠️ Confira o comprovante na conversa e registre o pagamento manualmente "
            f"(ou cancele a consulta, se o comprovante não for válido).",
        )
        print(f"  [{_tag}] Clinic notification email sent ({action} blocked).")
    except Exception as e:
        print(f"  [{_tag}] Clinic email ({action} blocked) failed: {e}")


def _is_courtesy(appt: dict) -> bool:
    """Cortesia não deve taxa nenhuma: a desta consulta (appointments.is_courtesy,
    marcada pelo painel) ou a da ficha (patients.custom_price == 0). A cortesia não
    deveria nem ser cobrada nem auto-cancelada por falta de pagamento —
    independentemente de como o agendamento foi criado (bot, dashboard ou
    atendente). Caso Lucas Raphael (contato Silvana, 5581973460726, 11/08/2026).
    Diferente de booking_fee_waived, que isenta só a taxa de reserva de uma
    consulta que ainda tem preço."""
    if appt.get("is_courtesy"):
        return True
    return (appt.get("patients") or {}).get("custom_price") == 0


async def _send_payment_reminder(client, appt: dict, graph, now: datetime) -> None:
    """Send the 2h booking-fee reminder to the financial contacts of a single
    appointment — unless a payment receipt already exists in the conversation.

    Guarda do comprovante (caso Isadora de Sousa Costa, 5581988417858,
    07/08/2026): a paciente enviou o comprovante às 15:01, Eva não chamou
    register_payment, e às 17:04 este cron cobrou a taxa que já tinha sido paga
    ("De novo?"). Comprovante na conversa → não cobrar, avisar a clínica."""
    appointment_id = appt["appointment_id"]
    patient_id = appt.get("patient_id")
    if not patient_id:
        print(f"  [payment_reminder] Skipping {appointment_id} — no patient_id")
        return

    if _is_courtesy(appt):
        print(f"  [payment_reminder] Skipping {appointment_id} — paciente cortesia (custom_price=0)")
        return

    start_dt = datetime.fromisoformat(appt["start_time"]).astimezone(TZ)
    date_str = start_dt.strftime("%d/%m/%Y às %H:%M")
    doctor_label = DOCTOR_LABELS.get(appt.get("doctor_id", ""), "médico(a)")
    doctor_key = DOCTOR_KEYS.get(appt.get("doctor_id", ""), "")
    patient_name = (appt.get("patients") or {}).get("name", "paciente")

    financial_contacts = await get_financial_contacts(client, patient_id)
    if not financial_contacts:
        print(f"  [payment_reminder] No financial contacts for patient_id={patient_id}")
        return

    _contact_phones = [c["phone"] for c in financial_contacts]
    _receipt = await find_receipt_in_conversation(
        client, _contact_phones, appt.get("created_at") or appt["start_time"],
    )
    if _receipt:
        if _receipt.get("lookup_failed"):
            # Diferente do cancelamento, adiar uma cobrança em 30 minutos é
            # inofensivo — sem e-mail, a próxima execução tenta de novo.
            print(f"  [payment_reminder] Busca do comprovante falhou — lembrete adiado para {appointment_id}")
            return
        await _block_cancel_receipt_found(
            client, appt, _receipt, patient_name, doctor_label, date_str,
            _contact_phones, action="reminder",
        )
        return

    recipients = await _reminder_recipients(appt, financial_contacts)

    any_sent = False
    for contact in recipients:
        phone = contact["phone"]
        from app.utils import display_name as _dn
        contact_first = _dn(contact["name"] or patient_name)
        # Show patient name separately only when contact and patient differ
        patient_first = _dn(patient_name) if contact["name"] and contact["name"] != patient_name else None
        message = payment_reminder_message(contact_first, doctor_label, date_str, patient_first)
        sent = await _notify(client, phone, kind="reminder", free_text=message,
                             contact_first=contact_first, patient_first=patient_first,
                             doctor_label=doctor_label, date_str=date_str, now=now)
        any_sent = any_sent or sent
        if graph and sent:
            try:
                await save_to_checkpoint(graph, phone, message, patient_name, doctor_key)
            except Exception as e:
                print(f"  [payment_reminder] save_to_checkpoint failed (non-fatal): {e}")

    if any_sent:
        try:
            await client.from_("appointments").update({
                "payment_reminder_sent_at": now.isoformat(),
            }).eq("appointment_id", appointment_id).execute()
        except Exception as e:
            print(f"  [payment_reminder] DB update failed for {appointment_id}: {e}")


async def _cancel_unpaid_appointment(client, appt: dict, graph, now: datetime) -> None:
    """Notify financial contacts, then cancel a single appointment whose booking fee
    was never paid within 2h of the payment reminder. Cancellation only proceeds if
    at least one contact was successfully notified (texto livre dentro da janela de
    24h, ou template aprovado fora dela)."""
    appointment_id = appt["appointment_id"]
    patient_id = appt.get("patient_id")
    if not patient_id:
        print(f"  [payment_cancel] Skipping {appointment_id} — no patient_id")
        return

    if _is_courtesy(appt):
        print(f"  [payment_cancel] Skipping {appointment_id} — paciente cortesia (custom_price=0)")
        return

    start_dt = datetime.fromisoformat(appt["start_time"]).astimezone(TZ)
    date_str = start_dt.strftime("%d/%m/%Y às %H:%M")
    doctor_label = DOCTOR_LABELS.get(appt.get("doctor_id", ""), "médico(a)")
    doctor_key = DOCTOR_KEYS.get(appt.get("doctor_id", ""), "")
    doctor_id = appt.get("doctor_id", "")
    patient_name = (appt.get("patients") or {}).get("name", "paciente")

    financial_contacts = await get_financial_contacts(client, patient_id)
    if not financial_contacts:
        print(f"  [payment_cancel] No financial contacts for patient_id={patient_id}")
        return

    # ── Guarda: nunca cancelar por cima de um comprovante ─────────────────────
    # Roda ANTES de qualquer notificação: avisar "sua vaga foi liberada" e depois
    # não cancelar deixaria o paciente sem saber em que ficou (foi exatamente o que
    # aconteceu com a mãe do Bernardo em 31/07/2026).
    _contact_phones = [c["phone"] for c in financial_contacts]
    _receipt = await find_receipt_in_conversation(
        client, _contact_phones, appt.get("created_at") or appt["start_time"],
    )
    if _receipt:
        await _block_cancel_receipt_found(
            client, appt, _receipt, patient_name, doctor_label, date_str, _contact_phones,
        )
        return

    # Must notify at least one contact before canceling
    recipients = await _reminder_recipients(appt, financial_contacts)

    any_notified = False
    notified_phones = []
    for contact in recipients:
        phone = contact["phone"]
        from app.utils import display_name as _dn
        contact_first = _dn(contact["name"] or patient_name)
        patient_first = _dn(patient_name) if contact["name"] and contact["name"] != patient_name else None
        message = payment_cancel_message(contact_first, doctor_label, date_str, patient_first)
        sent = await _notify(client, phone, kind="cancel", free_text=message,
                             contact_first=contact_first, patient_first=patient_first,
                             doctor_label=doctor_label, date_str=date_str, now=now)
        if sent:
            any_notified = True
            notified_phones.append(phone)
        if graph and sent:
            try:
                await save_to_checkpoint(graph, phone, message, patient_name, doctor_key)
            except Exception as e:
                print(f"  [payment_cancel] save_to_checkpoint failed (non-fatal): {e}")

    if not any_notified:
        print(f"  [payment_cancel] Nenhum contato notificado — cancelamento adiado para {appointment_id}")
        return

    # Cancel Google Calendar event
    await cancel_calendar_event(appointment_id, doctor_id, client)

    # Update DB status
    try:
        await client.from_("appointments").update({
            "status": "canceled",
            "updated_at": now.isoformat(),
        }).eq("appointment_id", appointment_id).execute()
    except Exception as e:
        print(f"  [payment_cancel] DB update failed for {appointment_id}: {e}")

    # Audit trail — every other cancellation path (cancel_appointment in
    # app/graph/tools.py) logs this event; this auto-cancel job was the one
    # exception, which left no trace in `events` of what happened to the
    # appointment (caso João Pedro Lins Da Costa Gomes, 5581992349207,
    # 2026-07-30: investigating the cancellation required cross-referencing
    # Chatwoot and Google Calendar by hand instead of reading `events`).
    from app.database import log_event
    for phone in notified_phones:
        try:
            await log_event("appointment_canceled", phone, {
                "appointment_id": appointment_id,
                "reason": "unpaid_booking_fee",
                "start_time": appt["start_time"],
                "doctor_id": doctor_id,
            })
        except Exception as e:
            print(f"  [payment_cancel] log_event failed for {phone}: {e}")

    # Notify clinic by email
    try:
        from app.email_sender import send_clinic_notification_email
        import asyncio as _asyncio
        subject = f"Consulta cancelada por falta de pagamento — {patient_name}"
        body = (
            f"A consulta abaixo foi cancelada automaticamente por falta de pagamento da taxa de reserva.\n\n"
            f"Paciente: {patient_name}\n"
            f"Médico(a): {doctor_label}\n"
            f"Data/hora: {date_str}\n"
            f"Contatos notificados: {', '.join(notified_phones)}\n\n"
            f"A vaga foi liberada no Google Calendar."
        )
        for attempt in range(1, 3):
            try:
                await send_clinic_notification_email(subject, body)
                print(f"  [payment_cancel] Clinic notification email sent (attempt {attempt}).")
                break
            except Exception as e:
                print(f"  [payment_cancel] Clinic email attempt {attempt} failed: {e}")
                if attempt < 2:
                    await _asyncio.sleep(5)
    except Exception as e:
        print(f"  [payment_cancel] Clinic email setup failed: {e}")

    print(f"  [payment_cancel] Canceled {'and notified' if any_notified else '(WhatsApp FAILED)'} — {patient_name}")


def _reminder_due(appt: dict, now: datetime) -> bool:
    """1º lembrete da taxa: 2h após o agendamento ou, se a Eva prorrogou, no prazo
    combinado (payment_deadline_at). O cancelamento segue 2h após o lembrete.
    O prazo combinado nunca passa de 24h antes da consulta, nem quando a consulta
    é remarcada para mais perto depois da prorrogação."""
    deadline = appt.get("payment_deadline_at")
    if deadline:
        limit = datetime.fromisoformat(appt["start_time"]) - timedelta(hours=24)
        return min(datetime.fromisoformat(deadline), limit) <= now
    return datetime.fromisoformat(appt["created_at"]) <= now - timedelta(hours=2)


async def main():
    from supabase import acreate_client

    client = await acreate_client(
        os.environ["SUPABASE_URL"],
        os.environ["SUPABASE_KEY"],
    )

    now = datetime.now(TZ)

    # ── Janela de envio: apenas entre 8h e 21h (horário de Recife) ────────────
    if not _within_send_window(now):
        print(f"Fora da janela de envio ({WINDOW_START}h–{WINDOW_END}h). Encerrando.")
        return

    two_hours_ago = (now - timedelta(hours=2)).isoformat()

    _appt_select = (
        "appointment_id, start_time, doctor_id, created_at, payment_reminder_sent_at, payment_deadline_at, "
        "contact_id, patient_id, is_courtesy, patients(name, custom_price)"
    )

    # ── Step 1: 1st reminder (booked >= 2h ago, or extended deadline reached) ──
    reminder_result = await (
        client.from_("appointments")
        .select(_appt_select)
        .eq("status", "scheduled")
        .eq("booking_fee_waived", False)
        .is_("booking_fee_paid_at", "null")
        .is_("payment_reminder_sent_at", "null")
        .gte("start_time", now.isoformat())
        .execute()
    )
    reminder_appts = [a for a in (reminder_result.data or []) if _reminder_due(a, now)]
    print(f"Appointments needing payment reminder: {len(reminder_appts)}")

    # ── Step 2: cancellation (reminder sent >= 2h ago, still unpaid) ──────────
    cancel_result = await (
        client.from_("appointments")
        .select(_appt_select)
        .eq("status", "scheduled")
        .eq("booking_fee_waived", False)
        .is_("booking_fee_paid_at", "null")
        .not_.is_("payment_reminder_sent_at", "null")
        .lte("payment_reminder_sent_at", two_hours_ago)
        .gte("start_time", now.isoformat())
        .execute()
    )
    cancel_appts = cancel_result.data or []
    print(f"Appointments to auto-cancel (unpaid 2h after reminder): {len(cancel_appts)}")

    # Set up LangGraph checkpointer
    conn_string = os.environ.get("SUPABASE_CONNECTION_STRING")
    graph = None
    pg_conn = None
    if conn_string:
        from psycopg import AsyncConnection
        from psycopg.rows import dict_row
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from app.graph.graph import build_graph
        pg_conn = await AsyncConnection.connect(
            conn_string,
            autocommit=True,
            prepare_threshold=None,
            row_factory=dict_row,
        )
        checkpointer = AsyncPostgresSaver(pg_conn)
        graph = build_graph(checkpointer=checkpointer)
    else:
        print("SUPABASE_CONNECTION_STRING not set — messages won't be saved to LangGraph checkpoint.")

    try:
        # ── Process 2h reminders ──────────────────────────────────────────────
        for appt in reminder_appts:
            await _send_payment_reminder(client, appt, graph, now)

        # ── Process 4h cancellations ──────────────────────────────────────────
        for appt in cancel_appts:
            await _cancel_unpaid_appointment(client, appt, graph, now)

    finally:
        if pg_conn:
            await pg_conn.close()


if __name__ == "__main__":
    asyncio.run(main())
