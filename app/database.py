import asyncio
import logging

# _strip_phone: uso interno (3 chamadas).
from app.phone import _strip_phone
from app.supabase_client import get_supabase

logger = logging.getLogger(__name__)

# A API legada de `users` daqui é um adaptador sobre o modelo de
# patients/contacts. get_patients_by_contact saiu da lista: era re-export puro,
# sem uso interno — quem precisa importa de app.patients.
#
# From-import (binding estático) porque os testes destes 4 fazem
# patch("app.database.X"): eles stubam a fronteira database->patients. Os nomes
# do bloco abaixo usam o estilo oposto, por stubarem a camada patients inteira.
from app.patients import (
    get_contact_by_phone,
    link_patient_contact,
    upsert_contact,
    upsert_patient,
)

# Acesso via objeto de módulo, não `from app.patients import X`: garante que as
# chamadas que database.py faz a patients resolvam em tempo de chamada, para
# que patch("app.patients.X") consiga interceptá-las. As auto-chamadas que
# patients.py faz a si mesmo (patients.py:149 e :324) já resolvem pelos globals
# do próprio módulo patients, independente do estilo de import usado aqui —
# não são elas que dependem disto.
# Trocar por from-import quebra 14 patches (7 testes) em tests/test_database_shim.py.
from app import patients

# ── Doctor ID map (from doctors table) ───────────────────────────────────────

DOCTOR_IDS: dict[str, str] = {
    "julio": "d5baa58b-a788-4f40-b8c0-512c189150be",
    "bruna": "18b01f87-eacd-4905-bd4a-a8293991e6fd",
}

DOCTOR_NAMES: dict[str, str] = {v: k for k, v in DOCTOR_IDS.items()}

# ── User helpers ──────────────────────────────────────────────────────────────

# Campos copiados de `patients` para o dict legado (formato antigo de `users`).
_PATIENT_COPY_FIELDS = (
    "email", "birth_date", "age", "doctor_id", "is_returning_patient",
    "patient_cpf", "consultation_reason", "referral_professional",
    "modality_restriction", "age_exception", "custom_price",
    "booking_fee_waived", "financial_name", "financial_cpf", "financial_email",
    "social_name",
)

# Campos copiados de `contacts` para o dict legado.
_CONTACT_COPY_FIELDS = (
    "active", "manual_hold", "deactivated_at", "price_adjustment_notified_at",
)


def _legacy_user_dict(contact: dict, patient: dict, is_self: bool,
                      relationship: str | None) -> dict:
    """Reconstrói o formato ANTIGO de `users` a partir de contact + patient.

    `name` é o nome do CONTATO; `patient_name` é o nome do PACIENTE.
    Quando is_self é False, o contato é o responsável (guardian_*).
    """
    # contacts.name pode ficar nulo em cadastros feitos fora do fluxo de chat
    # (import em lote, script). Quando o contato NÃO é o paciente, financial_name
    # é garantidamente o nome do responsável (diferente do patient_name), então
    # serve de fallback seguro para o nome do contato.
    _contact_name = contact.get("name") or (
        patient.get("financial_name") if not is_self else None
    )
    u: dict = {
        "id": patient["id"],
        "_contact_id": contact["id"],
        "number": contact.get("phone"),
        "name": _contact_name,
        "patient_name": patient.get("name"),
        "is_patient": bool(is_self),
    }
    for f in _PATIENT_COPY_FIELDS:
        u[f] = patient.get(f)
    for f in _CONTACT_COPY_FIELDS:
        u[f] = contact.get(f)
    if is_self:
        u["guardian_name"] = None
        u["guardian_cpf"] = None
        u["guardian_relationship"] = None
    else:
        u["guardian_name"] = _contact_name
        u["guardian_cpf"] = contact.get("cpf")
        u["guardian_relationship"] = relationship
    return u


async def get_users_by_phone(phone: str) -> list[dict]:
    """[shim] Retorna um dict 'estilo user' (formato antigo de `users`) por
    paciente vinculado a este número.

    Reconstrói fielmente o formato legado a partir de `contacts` +
    `patient_contacts` (is_self/relationship) + `patients`. id = patient_id.
    Mantido para compatibilidade; novo código deve usar
    app.patients.resolve_active_patient.
    """
    contact = await get_contact_by_phone(phone)
    if not contact:
        return []

    client = await get_supabase()
    resp = await (
        client.from_("patient_contacts")
        .select("is_self, relationship, role, patients(*)")
        .eq("contact_id", contact["id"])
        .execute()
    )
    pc_rows = resp.data or []

    seen: dict[str, dict] = {}
    for row in pc_rows:
        patient = row.get("patients")
        if not patient:
            continue
        pid = patient.get("id")
        if pid in seen:
            continue
        seen[pid] = _legacy_user_dict(
            contact, patient,
            is_self=bool(row.get("is_self")),
            relationship=row.get("relationship"),
        )
    return list(seen.values())


async def get_user_by_phone(phone: str) -> dict | None:
    """Return the users row for this phone number, or None if not found.
    When multiple patients share a phone, returns the active one (or first found).
    """
    rows = await get_users_by_phone(phone)
    if not rows:
        return None
    active = next((r for r in rows if r.get("active")), None)
    return active or rows[0]


# Campos que pertencem ao CONTATO (o resto vai para o paciente).
_CONTACT_FIELDS = {
    "active", "manual_hold", "deactivated_at",
    "price_adjustment_notified_at", "name",
}


async def upsert_user(phone: str, data: dict, user_id: str | None = None) -> str | None:
    """[shim] Roteia campos para patients/contacts e devolve o patient_id."""
    # extrai campos de guardião antes de separar patient/contact
    guardian_cpf = data.get("guardian_cpf")
    guardian_name = data.get("guardian_name")
    guardian_relationship = data.get("guardian_relationship")

    contact_data = {k: v for k, v in data.items() if k in _CONTACT_FIELDS}
    patient_data = {
        k: v for k, v in data.items()
        if k not in _CONTACT_FIELDS
        and k not in ("guardian_cpf", "guardian_name", "guardian_relationship")
    }

    # 'name' é ambíguo: nome do contato; nome do paciente é patient_name.
    if "patient_name" in patient_data:
        patient_data["name"] = patient_data.pop("patient_name")
        # patients.name é NOT NULL. Apagar o nome (o collect_info faz isso quando
        # descobre que a consulta é para outra pessoa) derrubava o save inteiro:
        # is_patient=False e o responsável nunca chegavam ao banco, e o vínculo
        # ficava is_self=False com relationship vazio (casos de 27/09/2026).
        if patient_data["name"] is None:
            patient_data.pop("name")
    elif "name" in data and user_id is None:
        # Esta cópia implícita (contato → paciente, para quem agenda para si) é
        # o que transformava UM nome ruim em DOIS prontuários errados. O texto
        # de um comprovante virou nome do contato e do paciente de uma vez só
        # (5581991812399). Um nome explícito continua passando sem filtro — a
        # validação de quem informou é responsabilidade de quem chama.
        from app.utils import looks_like_name
        if looks_like_name(data["name"]):
            patient_data.setdefault("name", data["name"])
        else:
            import logging as _log
            _log.getLogger(__name__).warning(
                "NOME_NAO_PROPAGADO: nome do contato não parece nome, "
                "não copiado para o paciente phone=%s valor=%r",
                phone, str(data["name"])[:120],
            )
    patient_data.pop("is_patient", None)

    # roteia dados do responsável para o contato
    if guardian_cpf is not None:
        contact_data["cpf"] = guardian_cpf
    if guardian_name is not None:
        contact_data.setdefault("name", guardian_name)

    # Only fall back to a bare {"name": ...} payload when a name was actually
    # provided — otherwise this would overwrite an existing contact's name with
    # NULL on every partial update that doesn't touch contact fields (e.g. a
    # patient-only field like email or patient_name).
    contact_data = contact_data or ({"name": data["name"]} if data.get("name") else {})
    contact_id = await upsert_contact(phone, contact_data)

    # Resolve patient_id via phone lookup when not supplied, to avoid blind INSERT
    resolved_id = user_id
    if patient_data and not resolved_id:
        resolved = await patients.resolve_active_patient(phone)
        patient = resolved.get("patient")
        if patient:
            resolved_id = patient.get("id")

    # Quem afirma que JÁ está em acompanhamento pode estar cadastrado sob OUTRO
    # telefone (caso Maria José, 5581982131153, 10/08/2026: contato novo agendou
    # para paciente cadastrada sob o número da nora, e um segundo prontuário foi
    # criado). Resolver só por telefone nunca acha esse cadastro — reconcilia por
    # nome normalizado + data de nascimento antes de gravar.
    if data.get("is_returning_patient") is True:
        try:
            resolved_id = await _reconcile_returning_patient(phone, patient_data, resolved_id)
        except Exception:
            import logging as _log
            _log.getLogger(__name__).exception(
                "RECONCILIACAO_RETORNANTE falhou phone=%s — seguindo com o fluxo normal",
                phone,
            )

    patient_id = (
        await upsert_patient(patient_data, patient_id=resolved_id)
        if patient_data else resolved_id
    )

    if patient_id and contact_id:
        is_self = data.get("is_patient")
        rel = guardian_relationship or ("self" if is_self else None)
        # Only write is_self/relationship when is_patient is explicitly provided —
        # partial saves (e.g. only email) must not overwrite an existing is_self=True.
        if "is_patient" in data or guardian_name is not None or guardian_cpf is not None:
            for role in ("agendamento", "financeiro", "consulta"):
                await link_patient_contact(
                    patient_id, contact_id, role,
                    is_self=bool(is_self) if is_self is not None else False,
                    relationship=rel,
                )
        else:
            # Ensure the link exists without touching is_self/relationship
            for role in ("agendamento", "financeiro", "consulta"):
                await link_patient_contact(
                    patient_id, contact_id, role,
                    is_self=None,
                    relationship=None,
                )
    return patient_id


async def _reconcile_returning_patient(
    phone: str, patient_data: dict, resolved_id: str | None,
) -> str | None:
    """Devolve o patient_id certo quando o usuário afirma já ser da clínica.

    Busca em `patients` por nome normalizado + data de nascimento (igualdade de
    nascimento obrigatória — proteção contra homônimos; match múltiplo é ambíguo
    e não vincula). Dois desfechos possíveis:

    - resolved_id é None (telefone não resolve ninguém): usa o paciente
      existente direto — o vínculo do contato é criado por quem chamou.
    - resolved_id aponta para um paciente (no fluxo do chat, o duplicado criado
      no passo do nome, antes de sabermos is_returning_patient): mescla o
      duplicado no existente. merge_duplicate_patient é self-healing — migra a
      consulta do duplicado para o cadastro real mesmo que ela já esteja
      agendada (caso Catarina, 19/08/2026), consolidando num único prontuário.
    """
    current = await patients.get_patient_by_id(resolved_id) if resolved_id else None
    name = patient_data.get("name") or (current or {}).get("name")
    birth_date = patient_data.get("birth_date") or (current or {}).get("birth_date")
    if not name or not birth_date:
        return resolved_id

    candidate = await patients.find_patient_by_name_birth(name, birth_date, exclude_id=resolved_id)
    if not candidate:
        return resolved_id

    import logging as _log
    if resolved_id is None:
        _log.getLogger(__name__).info(
            "RETORNANTE_VINCULADO: phone=%s vinculado ao paciente existente %s "
            "(nome+nascimento)", phone, candidate["id"],
        )
        return candidate["id"]
    if await patients.merge_duplicate_patient(resolved_id, candidate["id"]):
        _log.getLogger(__name__).info(
            "RETORNANTE_MESCLADO: phone=%s duplicado %s mesclado no paciente "
            "existente %s", phone, resolved_id, candidate["id"],
        )
        return candidate["id"]
    return resolved_id


# ── Event tracking ────────────────────────────────────────────────────────────

async def log_event(event_type: str, phone: str, metadata: dict | None = None) -> None:
    """Insert a tracking event. Fire-and-forget — errors are swallowed."""
    try:
        client = await get_supabase()
        await client.from_("events").insert({
            "event_type": event_type,
            "phone": _strip_phone(phone),
            "metadata": metadata or {},
        }).execute()
    except Exception:
        pass  # never let tracking break the main flow


async def get_events_by_type(phone: str, event_type: str, limit: int = 50) -> list[dict]:
    """Read side of log_event: recent events of one type for a phone, newest first.

    Phone is stripped the same way log_event strips it, so the JID form
    (…@s.whatsapp.net) and the bare-digits form both match the stored rows. Returns
    [] on any error — leitura best-effort, nunca quebra o fluxo principal."""
    try:
        client = await get_supabase()
        resp = (
            await client.from_("events")
            .select("event_type, phone, metadata, created_at")
            .eq("phone", _strip_phone(phone))
            .eq("event_type", event_type)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return resp.data or []
    except Exception:
        return []


# ── Registration completeness check ──────────────────────────────────────────

def is_registration_complete(user: dict) -> bool:
    """Return True only when the user record has all fields required to proceed
    to scheduling. Thin wrapper over missing_registration_field() — see there for
    the full list of required fields and the rules per profile."""
    return missing_registration_field(user) is None


def missing_registration_field(user: dict) -> str | None:
    """Return the name of the FIRST required registration field still missing,
    or None when the registration is complete.

    Single source of truth for registration completeness: collect_info uses the
    returned field name to ask a deterministic question for it, so the
    conversation can never get pinned in collect_info with nobody asking for the
    missing field (caso Bernardo Lima Beltrão Teixeira, 5581987415206,
    2026-07-31: the LLM reported is_complete=True with guardian_relationship
    empty, this check disagreed, and _route_entry sent every following turn back
    to collect_info — a node with no tools — so the payment receipt the mother
    sent was never registered and the slot was auto-canceled).

    Required for ALL patients:
    - name          (contact name — used to address the person in chat)
    - email         (for documents and termo de compromisso)
    - birth_date    (to determine age / consultation type)
    - doctor_id     (preferred doctor)
    - is_patient    (True/False, not None)

    Required ONLY for minors (age < 18) of Dr. Júlio:
    - is_returning_patient (True/False, not None) — only here does it change the
      consultation (first visit split into 2 moments + differentiated price). For
      everyone else it does not matter whether it is the first visit, so it is
      not required.

    Additional requirements for MINORS (age < 18) — only when a THIRD PARTY
    (a guardian, is_patient=False) is the one messaging. A minor messaging
    about themselves (is_patient=True) has no guardian contact linked, so
    these fields can never be filled and are not required:
    - guardian_name         (required for ALL minors with a guardian messaging)
    - guardian_relationship (required for ALL minors with a guardian messaging)
    - guardian_cpf          (required ONLY for new patients, is_returning_patient is False;
                             returning patients already have the guardian's CPF on file)

    Note: when is_patient=False the contact is NOT the patient.
    In that case `name` is the contact's name and `patient_name` is the patient's.
    Both must be present and different.
    """
    if not user:
        return "name"

    # Universal required fields
    required = ["name", "email", "birth_date", "doctor_id"]
    for field in required:
        if not user.get(field):
            return field

    if user.get("is_patient") is None:
        return "is_patient"

    # is_returning_patient só é obrigatório para menores do Dr. Júlio — é o único
    # caso em que muda o atendimento (1ª consulta em 2 momentos + preço). Para os
    # demais (adultos, e menores da Dra. Bruna) o campo é irrelevante.
    age = user.get("age")
    _is_julio_minor = (
        age is not None and age < 18
        and user.get("doctor_id") == DOCTOR_IDS.get("julio")
    )
    if _is_julio_minor and user.get("is_returning_patient") is None:
        return "is_returning_patient"

    # When contact ≠ patient, patient_name must be explicitly set
    if user.get("is_patient") is False:
        if not user.get("patient_name"):
            return "patient_name"

    # Minor-specific requirements — only apply when a THIRD PARTY (a guardian)
    # is the one messaging (is_patient=False). A minor messaging about
    # themselves (is_patient=True) has no guardian contact linked, so these
    # fields can never be filled.
    if age is not None and age < 18 and user.get("is_patient") is False:
        # guardian_name e guardian_relationship são obrigatórios para todo menor
        # com um terceiro conversando. guardian_cpf é obrigatório apenas para
        # pacientes NOVOS — pacientes que já são da clínica já têm o CPF do
        # responsável no cadastro.
        required_minor = ["guardian_name", "guardian_relationship"]
        if user.get("is_returning_patient") is False:
            required_minor.append("guardian_cpf")
        for field in required_minor:
            if not user.get(field):
                return field

    return None


# ── Appointment helpers ───────────────────────────────────────────────────────

async def get_upcoming_appointments(phone: str) -> list[dict]:
    """Return scheduled/ongoing/recent/unpaid-past appointments for a user, ordered by start_time.

    Includes:
    - Future appointments (end_time >= now)
    - Appointments that ended in the last 48 h but are still marked 'scheduled'
      (complete_appointments script hasn't run yet) — flagged with 'recently_ended'
    - Completed appointments still owing a balance (paid_at is null) — flagged with
      'already_occurred', regardless of how long ago, so the LLM never talks about
      settling the balance "no dia da consulta" as if it were still upcoming.
    - pending_reschedule appointments whose original end_time is already outside the
      48h "recent" window — flagged with 'stale_reschedule', regardless of how long
      ago, so the LLM never loses track of a pending reschedule just because the
      patient took weeks to come back.
    """
    client = await get_supabase()
    # Consider ALL patients linked to this contact — a contact may manage several
    # patients (e.g. Daniela books for Daniela, Flávia e Silvia). Using a single
    # arbitrary patient (get_user_by_phone) made appointments of the other patients
    # invisible to Eva (caso Silvia/Daniela, 10/07/2026).
    users = await get_users_by_phone(phone)
    if not users:
        return []
    patient_ids = [u["id"] for u in users]
    name_by_id = {u["id"]: (u.get("patient_name") or u.get("name") or "") for u in users}
    # Parentesco do paciente com o contato (ex.: "pai", "mãe", "filho(a)"); None
    # quando o próprio contato é o paciente (is_self). Serve para a Eva ligar uma
    # frase como "a consulta é pro meu pai" ao paciente da consulta e confirmar que
    # já está certo, em vez de oferecer transferir/reagendar (caso Helder, 02/12/2026
    # — pai e filho homônimos no mesmo número).
    relationship_by_id = {u["id"]: (u.get("guardian_relationship") or None) for u in users}
    # Nascimento e preço especial do paciente: o chamador precisa deles para
    # calcular o saldo real de cada consulta (esperado - já pago).
    _pricing_by_id = {
        u["id"]: {
            "patient_birth_date": u.get("birth_date"),
            "patient_custom_price": u.get("custom_price"),
        }
        for u in users
    }
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    cutoff_recent = (now - timedelta(hours=48)).isoformat()

    _appt_fields = "appointment_id, patient_id, start_time, end_time, status, reschedule_requested_at, booking_fee_paid_at, booking_fee_waived, paid_at, modality, is_courtesy, amount_paid, doctor_id, consultation_type"

    # Future + ongoing (end_time has not yet passed)
    future_result = (
        await client.from_("appointments")
        .select(_appt_fields)
        .in_("status", ["scheduled", "pending_reschedule"])
        .in_("patient_id", patient_ids)
        .gte("end_time", now_iso)
        .order("start_time")
        .execute()
    )

    # Recently ended but not yet marked as completed (end_time in last 48 h)
    recent_result = (
        await client.from_("appointments")
        .select(_appt_fields)
        .in_("status", ["scheduled", "pending_reschedule"])
        .in_("patient_id", patient_ids)
        .lt("end_time", now_iso)
        .gte("end_time", cutoff_recent)
        .order("start_time")
        .execute()
    )

    # Completed appointments still owing a balance (any age — a patient who owes
    # money from weeks ago must never be discussed as if the payment date is
    # still ahead of us).
    unpaid_past_result = (
        await client.from_("appointments")
        .select(_appt_fields)
        .eq("status", "completed")
        .in_("patient_id", patient_ids)
        .is_("paid_at", "null")
        .order("start_time")
        .execute()
    )

    # pending_reschedule older than the "recent" window — its original start_time
    # recedes into the past the longer the patient waits to rebook, but the
    # reschedule is still pending. Without this bucket the row is invisible to the
    # LLM once end_time < cutoff_recent (caso Heitor/Ludmilla, 5581996937559,
    # 21/07/2026), and Eva treats a returning patient as a brand-new booking.
    stale_reschedule_result = (
        await client.from_("appointments")
        .select(_appt_fields)
        .eq("status", "pending_reschedule")
        .in_("patient_id", patient_ids)
        .lt("end_time", cutoff_recent)
        .order("start_time")
        .execute()
    )

    # Auto-canceled for unpaid booking fee (payment_reminder_sent_at set,
    # booking_fee_paid_at null — the slot was genuinely released, not held like a
    # pending_reschedule). Without this the LLM has no signal that a previous slot
    # exists to check availability against, and falls back to freelancing a
    # rebooking from scratch — including confirming one without ever calling a tool
    # (caso João Pedro Lins Da Costa Gomes, 5581992349207, 2026-07-30).
    canceled_unpaid_result = (
        await client.from_("appointments")
        .select(_appt_fields)
        .eq("status", "canceled")
        .in_("patient_id", patient_ids)
        .not_.is_("payment_reminder_sent_at", "null")
        .is_("booking_fee_paid_at", "null")
        .order("start_time", desc=True)
        .execute()
    )

    # Attach patient_name to each row so the caller can attribute the appointment
    # to the correct patient when the contact manages more than one.
    def _attach(r: dict) -> dict:
        return dict(
            r,
            patient_relationship=relationship_by_id.get(r.get("patient_id")),
            **_pricing_by_id.get(r.get("patient_id"), {}),
        )

    future_result.data = [_attach(r) for r in (future_result.data or [])]
    recent_result.data = [_attach(r) for r in (recent_result.data or [])]
    unpaid_past_result.data = [_attach(r) for r in (unpaid_past_result.data or [])]
    stale_reschedule_result.data = [_attach(r) for r in (stale_reschedule_result.data or [])]
    canceled_unpaid_result.data = [_attach(r) for r in (canceled_unpaid_result.data or [])]

    future = [dict(r, patient_name=name_by_id.get(r.get("patient_id"), "")) for r in (future_result.data or [])]
    recent = [dict(r, recently_ended=True, patient_name=name_by_id.get(r.get("patient_id"), "")) for r in (recent_result.data or [])]
    unpaid_past = [
        dict(r, already_occurred=True, patient_name=name_by_id.get(r.get("patient_id"), ""))
        for r in (unpaid_past_result.data or [])
    ]
    stale_reschedule = [
        dict(r, stale_reschedule=True, patient_name=name_by_id.get(r.get("patient_id"), ""))
        for r in (stale_reschedule_result.data or [])
    ]

    # Only surface the most recent non-payment cancellation per patient, and only
    # when the patient has no other active/pending appointment already — otherwise
    # a stale cancellation would show up alongside a slot that already replaced it.
    _active_patient_ids = {r.get("patient_id") for r in future + recent + stale_reschedule}
    canceled_unpaid = []
    _seen_canceled_patient_ids = set()
    for r in (canceled_unpaid_result.data or []):
        pid = r.get("patient_id")
        if pid in _active_patient_ids or pid in _seen_canceled_patient_ids:
            continue
        _seen_canceled_patient_ids.add(pid)
        canceled_unpaid.append(dict(r, canceled_unpaid=True, patient_name=name_by_id.get(pid, "")))

    return future + recent + unpaid_past + stale_reschedule + canceled_unpaid


# ── Message persistence ───────────────────────────────────────────────────────

# Backoff entre tentativas de save_message. Curto de propósito: isto roda dentro
# do handler do webhook (app/main.py), logo antes de despachar para o grafo, então
# não pode segurar o fluxo por muito tempo — mas uma falha transitória de rede/DB
# some com o comprovante para sempre se não houver retry.
_SAVE_MESSAGE_RETRY_DELAYS = (0.5, 1.5)  # 3 tentativas no total


async def save_message(phone: str, role: str, content: str) -> None:
    """Persiste uma mensagem do chat. NUNCA propaga exceção (uma falha de escrita
    não pode quebrar o fluxo principal) — mas também NÃO é silenciosa: reintenta a
    falha transitória e loga a falha final.

    Este é o ÚNICO ponto que grava a mensagem do PACIENTE em `messages`: o grafo só
    grava as respostas da Eva. Quando este insert falhava e a exceção era engolida
    com `except Exception: pass`, o comprovante recém-enviado sumia da tabela sem
    deixar rastro — nem retry, nem log — enquanto o upload ao Drive (feito antes, na
    leitura da imagem) e o evento payment_receipt_registered (gravado depois, no
    grafo) persistiam normalmente. Daí o comprovante aparecer em `messages` só "às
    vezes", cegando as guardas que leem essa tabela (find_receipt_in_conversation
    no cron de cobrança). Caso Fernanda 5587996373892 (01/09/2026)."""
    row = {
        "phone": _strip_phone(phone),
        "role": role,
        "content": content,
    }
    for attempt in range(len(_SAVE_MESSAGE_RETRY_DELAYS) + 1):
        try:
            client = await get_supabase()
            await client.from_("messages").insert(row).execute()
            return
        except Exception:
            if attempt < len(_SAVE_MESSAGE_RETRY_DELAYS):
                await asyncio.sleep(_SAVE_MESSAGE_RETRY_DELAYS[attempt])
                continue
            logger.exception(
                "SAVE_MESSAGE_FAILED phone=%s role=%s após %d tentativas — "
                "mensagem NÃO persistida em `messages`: %.80s",
                row["phone"], role, attempt + 1, content,
            )


async def get_last_user_message(phone: str) -> str | None:
    """Return the content of the most recent 'user' message for this phone, or None.

    Used by the eva-ativa replay path to decide whether a comprovante it is about to
    reprocess is already persisted in `messages` (the replay re-runs Vision and mints a
    fresh drive_link each time, so exact-text comparison is useless — the robust signal
    is "the last saved user message is itself a receipt")."""
    try:
        client = await get_supabase()
        result = (
            await client.from_("messages")
            .select("content")
            .eq("phone", _strip_phone(phone))
            .eq("role", "user")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if result.data:
            return result.data[0].get("content")
    except Exception:
        pass
    return None


async def get_last_assistant_message_time(phone: str):
    """Return the created_at datetime of the most recent assistant message, or None."""
    try:
        client = await get_supabase()
        result = (
            await client.from_("messages")
            .select("created_at")
            .eq("phone", _strip_phone(phone))
            .eq("role", "assistant")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if result.data:
            from datetime import datetime, timezone
            ts = result.data[0]["created_at"]
            if isinstance(ts, str):
                return datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return ts
    except Exception:
        pass
    return None


# ── LangGraph checkpointer ────────────────────────────────────────────────────
# AsyncPostgresSaver.from_conn_string is an async context manager in v3.x
# Use it directly in the FastAPI lifespan (see main.py)

