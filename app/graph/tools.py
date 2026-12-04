import asyncio
import os
import re
from datetime import datetime, timedelta, date
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from langchain_core.tools import tool
from langchain_core.runnables import RunnableConfig
from langgraph.prebuilt import InjectedState

import logging

from app.whatsapp import send_text
from app.database import get_supabase, log_event, upsert_user, get_user_by_phone, get_users_by_phone, DOCTOR_IDS, DOCTOR_NAMES
from app.dates import is_born_confirmed
from app.phone import _phone_variants
from app.chatwoot import get_conversation_id, unassign_agent_bot, add_label
from app.graph.prompts import CORRECT_PIX_KEY
from app.graph.schemas import _parse_birth_date
from app.patients import (
    get_contact_by_phone, link_patient_contact, upsert_patient, _compute_age,
)

logger = logging.getLogger(__name__)

TZ = ZoneInfo("America/Recife")

# Nome do índice único parcial que impede duas consultas scheduled no mesmo
# (patient_id, start_time) — ver supabase/migrations/20261105_appointments_unique_scheduled_slot.sql.
UNIQUE_SCHEDULED_SLOT_INDEX = "uniq_appointments_patient_slot_scheduled"


def _is_unique_violation(exc: Exception) -> bool:
    """True quando a exceção do Supabase/PostgREST é uma violação de unicidade
    (Postgres SQLSTATE 23505). A violação chega como postgrest.exceptions.APIError
    com .code == '23505'; caímos para o texto quando o atributo não existe."""
    code = getattr(exc, "code", None)
    if code == "23505":
        return True
    text = str(exc)
    return "23505" in text or "duplicate key value" in text or UNIQUE_SCHEDULED_SLOT_INDEX in text


async def _notify_clinic(message: str, phone: str = "", subject: str = "Notificação Eva") -> None:
    """Envia notificação para a clínica por e-mail.

    Nunca propaga a exceção — notificação não pode derrubar o fluxo do paciente —
    mas a falha fica auditável no log e no evento `clinic_email_failed`. Engolir
    em silêncio fazia um pagamento registrado parecer notificado (caso Arthur
    Tenório / Camila Brasileiro, 27/07/2026).
    """
    from app.email_sender import send_clinic_notification_email
    try:
        await send_clinic_notification_email(subject, message)
    except Exception as exc:
        logger.exception("CLINIC_EMAIL_FAILED subject=%r phone=%s", subject, phone)
        try:
            await log_event("clinic_email_failed", phone, {
                "subject": subject,
                "reason": str(exc),
                "origin": "bot",
            })
        except Exception:
            logger.exception("CLINIC_EMAIL_FAILED_LOG_EVENT_FAILED subject=%r", subject)


# ── Regex patterns for social name sanitization ──────────────────────────────

_SOCIAL_NAME_AGE_RE = re.compile(r"\s*,?\s*\d+\s*anos?\b", re.IGNORECASE)
_SOCIAL_NAME_PARENS_RE = re.compile(r"\([^)]*\)")


def _sanitize_social_name(raw: str | None) -> str:
    """Remove sufixos comuns que não fazem parte do nome (idade, parênteses)
    antes de salvar o nome social — camada em código além da instrução de
    prompt, que já falhou sozinha na prática para patient_name/user_name."""
    if not raw:
        return ""
    cleaned = _SOCIAL_NAME_PARENS_RE.sub("", raw)
    cleaned = _SOCIAL_NAME_AGE_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip(" ,.-")


def _build_registration_block(state: dict, phone: str = "") -> str:
    """Return a formatted registration summary for clinic notification emails."""
    lines = ["\n\n📋 CADASTRO DO PACIENTE:"]

    contact = state.get("user_name") or ""
    patient = state.get("patient_name") or contact
    is_patient = state.get("is_patient")

    if is_patient is False and contact and contact != patient:
        lines.append(f"  Responsável: {contact}")

    lines.append(f"  Nome: {patient or '—'}")
    lines.append(f"  Telefone: {phone.replace('@s.whatsapp.net', '') if phone else '—'}")
    lines.append(f"  Idade: {state.get('patient_age') or '—'}")
    lines.append(f"  Data de nascimento: {state.get('birth_date') or '—'}")
    lines.append(f"  CPF paciente: {state.get('patient_cpf') or '—'}")
    lines.append(f"  E-mail: {state.get('patient_email') or '—'}")

    guardian_name = state.get("guardian_name")
    guardian_cpf = state.get("guardian_cpf")
    if guardian_name:
        lines.append(f"  Responsável legal: {guardian_name}")
    if guardian_cpf:
        lines.append(f"  CPF responsável: {guardian_cpf}")

    reason = state.get("consultation_reason")
    referral = state.get("referral_professional")
    if reason:
        lines.append(f"  Motivo da consulta: {reason}")
    if referral:
        lines.append(f"  Encaminhado por: {referral}")

    return "\n".join(lines)


async def _resolve_doctor(state: dict, config: RunnableConfig) -> str:
    """Return preferred_doctor key, falling back to DB if not in state."""
    doctor = state.get("preferred_doctor") or ""
    if not doctor:
        user = await get_user_by_phone(config["configurable"]["phone"])
        if user and user.get("doctor_id"):
            doctor = DOCTOR_NAMES.get(user["doctor_id"], "")
    return doctor


def _exact_patient_match(all_users: list[dict], name: str) -> dict | None:
    """Ficha cujo nome civil, nome ou nome social casa EXATAMENTE com `name`
    (sem acento, sem caixa). Prefixo não casa: 'Fulano' ≠ 'Fulano Júnior'."""
    from app.patients import normalize_person_name
    target = normalize_person_name(name)
    if not target:
        return None
    for _u in all_users:
        for _field in ("patient_name", "name", "social_name"):
            if normalize_person_name(_u.get(_field)) == target:
                return _u
    return None


def _first_name_match(all_users: list[dict], name: str) -> dict | None:
    """Ficha cujo PRIMEIRO nome casa com `name`, quando isso singulariza UM paciente.

    Relaxamento seguro do guard de cadastro: quando a Eva manda só o primeiro nome
    ('Jonas') e a ficha é 'Jonas Leonardo da Silva Bezerra', isso casa. Mas só o
    token único (primeiro nome) casa — um prefixo de VÁRIAS palavras NÃO casa, para
    não tratar 'Helder Siqueira Maciel' (o pai, sem ficha) como o filho 'Helder
    Siqueira Maciel Júnior'. Ambiguidade (dois pacientes com o mesmo primeiro nome)
    devolve None. Olha só os campos do PACIENTE (patient_name, social_name), nunca o
    nome do contato/responsável ('name')."""
    from app.patients import normalize_person_name
    target = normalize_person_name(name)
    if not target or " " in target:
        return None
    hits: list[dict] = []
    for _u in all_users:
        for _field in ("patient_name", "social_name"):
            _full = normalize_person_name(_u.get(_field))
            if _full and _full.split(" ")[0] == target:
                hits.append(_u)
                break
    return hits[0] if len(hits) == 1 else None


def _match_patient_by_name(all_users: list[dict], target: str) -> dict | None:
    """Match a patient record by name among a contact's patients.

    Passes, in order: exact civil name, exact social name, substring civil name.
    Returns None when the target does not single out exactly one patient — the
    caller then falls back to get_user_by_phone, which prefers the ACTIVE patient.

    Desde o #131 esta busca decide também o guard de consulta duplicada, não só o
    insert: um match errado passou a poder bloquear ou liberar o irmão errado. São
    23 contatos com mais de um paciente (famílias que dividem um telefone),
    incluindo o caso Daniela/Silvia Passos (5581981179458, 3 pacientes).
    """
    target = (target or "").strip().lower()
    if not target:
        return None
    # Comparações exatas com a mesma dobra de acento/caixa de _exact_patient_match.
    from app.patients import normalize_person_name
    _target_norm = normalize_person_name(target)
    for _u in all_users:
        _pname = normalize_person_name(_u.get("patient_name") or _u.get("name") or "")
        if _pname and _pname == _target_norm:
            return _u
    for _u in all_users:
        _sname = normalize_person_name(_u.get("social_name") or "")
        if _sname and _sname == _target_norm:
            return _u
    # Substring com limite de palavra: sem \b, "Ana" casava com "Mariana Silva" e
    # anexava a consulta ao irmão errado. \b usa \w, que em str Python já inclui
    # letras acentuadas — "Araújo" não quebra o limite.
    _pattern = re.compile(rf"\b{re.escape(target)}\b")
    _hits = [
        _u for _u in all_users
        if _pattern.search((_u.get("patient_name") or _u.get("name") or "").strip().lower())
    ]
    if len(_hits) == 1:
        return _hits[0]
    if len(_hits) > 1:
        # Antes devolvia o primeiro da lista — ou seja, a ordem em que o Supabase
        # respondeu decidia qual irmã era agendada. Sem critério para desempatar,
        # desistir é melhor que chutar: quem chama cai no get_user_by_phone, que
        # ao menos prefere o paciente ATIVO, uma regra definida.
        logger.warning(
            "MATCH_PACIENTE_AMBIGUO: %r casa com %d pacientes do mesmo contato (%s) — "
            "sem desempate, deixando para o get_user_by_phone",
            target, len(_hits), [_u.get("id") for _u in _hits],
        )
    return None


async def _resolve_patient_for_booking(
    phone: str,
    state: dict,
    patient_name_override: str = "",
) -> dict | None:
    """Resolve WHICH patient record a booking refers to, from the contact's phone.

    Single source of truth for confirm_appointment: both the "patient already has an
    appointment" guard and the appointments insert MUST call this, so they can never
    disagree about who is being booked.

    They used to resolve independently — the guard read state["user_db_id"] while the
    insert resolved by phone. state["user_db_id"] is only refreshed by collect_info_node,
    which stops running once stage == "patient_agent", so it freezes at whatever it held
    when registration closed. After the users→patients migration those frozen ids stopped
    matching patients.id (101 of 491 threads em 03/08/2026: 83 apontando para
    patients.legacy_user_id, 18 para ids inexistentes). The guard's .eq("patient_id", <id
    órfão>) then returned nothing, so it never fired, while the insert resolved the right
    patient by phone and created a SECOND active appointment (caso Dione/Pedro Lins De
    Araújo, 5581999578203, 30/07/2026: agendamento de 10/08 ficou órfão, recebeu cobrança
    de taxa e foi auto-cancelado, disparando aviso indevido de "vaga liberada").

    Resolution order (phone first, user_db_id only as a tiebreaker):
      - contact with a single patient (1351 de 1374 contatos): resolved purely by phone,
        so a stale/orphan user_db_id cannot affect it;
      - contact with several patients (23 contatos — famílias que usam um telefone só):
        attendant override → state["user_db_id"] → patient_name. Blocking on ANY of the
        contact's patients would break booking for a sibling (caso Daniela/Silvia Passos,
        5581981179458, onde 3 pacientes dividem o telefone).
    """
    all_users = await get_users_by_phone(phone)
    user = None
    if len(all_users) > 1:
        if patient_name_override.strip():
            # Attendant explicitly named a different patient than the one in
            # conversation context — honor the override.
            user = _match_patient_by_name(all_users, patient_name_override)
        if user is None:
            # Prefer the patient already resolved for this conversation
            # (state["user_db_id"]) over re-deriving from patient_name — patient_name
            # is a plain string that can go stale independently of user_db_id (caso
            # Renata Monteiro / Laila+Suzi Viana, 5581996962165, 08/07/2026: a stale
            # patient_name silently overwrote by app/main.py's DB-sync made this
            # matching attach a new appointment to the wrong twin's patient_id).
            _uid = state.get("user_db_id")
            if _uid:
                user = next((_u for _u in all_users if _u["id"] == _uid), None)
        if user is None:
            _name = state.get("patient_name") or state.get("user_name") or ""
            user = _match_patient_by_name(all_users, _name)
    if user is None:
        # Single-patient contact (or no match above): get_user_by_phone is authoritative.
        user = await get_user_by_phone(phone)
    return user


async def _get_doctor_calendar_id(preferred_doctor: str) -> str | None:
    """Fetch agenda_id (Google Calendar ID) for a doctor from Supabase."""
    doctor_id = DOCTOR_IDS.get(preferred_doctor)
    if not doctor_id:
        return None
    client = await get_supabase()
    result = await client.from_("doctors").select("agenda_id").eq("doctor_id", doctor_id).single().execute()
    return result.data.get("agenda_id") if result.data else None


_WEEKDAY_LABELS_PT = {
    0: "segunda-feira", 1: "terça-feira", 2: "quarta-feira",
    3: "quinta-feira",  4: "sexta-feira",  5: "sábado", 6: "domingo",
}

_MOD_LABELS = {
    "online": "apenas online",
    "escolha": "online ou presencial — paciente escolhe livremente",
    "presencial_sob_consulta": "online ou presencial",
}


def _times_with_modality(slots: list[tuple[datetime, str]]) -> str:
    """"HH:MM [modalidade], HH:MM [modalidade]" — usado no resumo por turno.
    A etiqueta de modalidade NUNCA pode ser omitida: sem ela a Eva não tem como
    aplicar a regra de MODALIDADE DE ATENDIMENTO do prompt e passa a adivinhar
    (caso 5587996089614, 04/08/2026: um slot "escolha" virou "exclusivamente
    online" na fala da Eva)."""
    return ", ".join(
        f"{slot.strftime('%H:%M')} [{_MOD_LABELS.get(modality, modality)}]"
        for slot, modality in slots
    )


# Rótulo legível de cada turno para a fala da Eva. Os combinados NUNCA podem
# aparecer com o underscore cru ("tarde_noite") numa mensagem ao paciente.
_SHIFT_LABELS = {
    "manha": "manhã",
    "tarde": "tarde",
    "noite": "noite",
    "manha_tarde": "manhã ou tarde",
    "tarde_noite": "tarde ou noite",
}


def _shift_of_hour(hour: int) -> str:
    """Turno canônico (manha/tarde/noite) a que um horário pertence, pela hora de
    início. Usado para distribuir a amostra do dia entre os turnos."""
    if hour < 12:
        return "manha"
    if hour < 18:
        return "tarde"
    return "noite"


def _spread_across_shifts(
    slots: list[tuple[datetime, str]], max_n: int
) -> list[tuple[datetime, str]]:
    """Escolhe até `max_n` slots do dia garantindo que cada turno presente
    (manhã/tarde/noite) apareça ao menos uma vez, antes de completar com os mais
    cedo. Sem isso, mostrar "os N primeiros" enterra tarde/noite atrás da manhã —
    quem quer tarde/noite via só manhã (caso Havana/Luíza, 5581997763235)."""
    if len(slots) <= max_n:
        return list(slots)
    ordered = sorted(slots, key=lambda s: s[0])
    picked: list[tuple[datetime, str]] = []
    seen_shifts: set[str] = set()
    # 1ª passada: o primeiro slot de cada turno presente, em ordem cronológica.
    for slot in ordered:
        shift = _shift_of_hour(slot[0].hour)
        if shift not in seen_shifts:
            seen_shifts.add(shift)
            picked.append(slot)
            if len(picked) == max_n:
                return sorted(picked, key=lambda s: s[0])
    # 2ª passada: completa com os horários mais cedo ainda não escolhidos.
    for slot in ordered:
        if slot not in picked:
            picked.append(slot)
            if len(picked) == max_n:
                break
    return sorted(picked, key=lambda s: s[0])


_ANY_DAY_MAX_DAYS_CURRENT_WEEK = 3
_ANY_DAY_MIN_DISTINCT_DAYS = 2
_ANY_DAY_MAX_WEEKS = 8
# "quais dias tem disponíveis em <mês>?" → quantos dias do mês listar de uma vez.
_MONTH_MAX_DAYS_ANY_SHIFT = 5


def _week_range(offset_weeks: int) -> tuple[date, date]:
    """Retorna (início, fim) da janela de busca: offset_weeks=0 é "esta semana"
    (de hoje até domingo); offset_weeks>=1 é uma semana cheia (segunda a
    domingo), offset_weeks semanas após a atual."""
    today = datetime.now(TZ).date()
    if offset_weeks == 0:
        start = today
    else:
        next_monday = today + timedelta(days=7 - today.weekday())
        start = next_monday + timedelta(weeks=offset_weeks - 1)
    end = start + timedelta(days=6 - start.weekday())
    return start, end


def _business_days(start: date, end: date):
    """Percorre cada dia útil (segunda a sexta) de start a end, inclusive."""
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


def _week_offset_for(target: date) -> int:
    """Offset de semana (no esquema de _week_range) da semana que contém `target`.
    Usado para reancorar a varredura de dias úteis num piso de data futuro."""
    _, end0 = _week_range(0)
    if target <= end0:
        return 0
    next_monday = end0 + timedelta(days=1)
    return 1 + (target - next_monday).days // 7


async def _prefetch_supabase_busy(doctor: str, first_day: date, last_day: date):
    """Busca UMA vez as faixas ocupadas do Supabase para toda a varredura.

    Cada query custa ~260 ms. Sem isso, uma varredura de 8 semanas em 3 turnos faria
    120 queries — ~31 s de espera do paciente para ler sempre os mesmos dados. O
    horizonte inteiro cabe numa consulta só.

    Fail-open: qualquer erro devolve None, e cada dia volta a buscar por conta própria
    (ou segue só com o Calendar). Nunca derruba a busca de horários."""
    try:
        from app.google_calendar import fetch_supabase_busy
        start = datetime(first_day.year, first_day.month, first_day.day, 0, 0, tzinfo=TZ)
        end = datetime(last_day.year, last_day.month, last_day.day, 23, 59, 59, tzinfo=TZ)
        return await fetch_supabase_busy(doctor, start, end)
    except Exception:
        logging.getLogger(__name__).exception(
            "PREFETCH_SUPABASE_BUSY falhou doctor=%s", doctor
        )
        return None


async def _slots_for_any_day(
    day: date, calendar_id: str, doctor: str, preferred_shift: str,
    slot_duration_minutes: int, _get_slots, supabase_busy=None,
) -> dict:
    """Retorna {turno: slots} para o dia informado. Consulta apenas o turno
    pedido, ou os três turnos quando preferred_shift == "qualquer".

    `supabase_busy` é repassado adiante para que a varredura inteira use UMA busca
    ao Supabase — sem isso, os três turnos de cada dia repetiriam a mesma query."""
    if preferred_shift != "qualquer":
        slots = await _get_slots(
            calendar_id=calendar_id,
            preferred_day=day.isoformat(),
            preferred_shift=preferred_shift,
            slot_minutes=slot_duration_minutes,
            doctor_key=doctor,
            supabase_busy=supabase_busy,
        )
        return {preferred_shift: slots} if slots else {}
    result: dict = {}
    for shift_key in ("manha", "tarde", "noite"):
        slots = await _get_slots(
            calendar_id=calendar_id,
            preferred_day=day.isoformat(),
            preferred_shift=shift_key,
            slot_minutes=slot_duration_minutes,
            doctor_key=doctor,
            supabase_busy=supabase_busy,
        )
        if slots:
            result[shift_key] = slots
    return result


def _format_any_day_section(day: date, day_shifts: dict, preferred_shift: str) -> str:
    day_label = _WEEKDAY_LABELS_PT.get(day.weekday(), "")
    date_label = day.strftime("%d/%m")
    header = f"{day_label}, dia {date_label}" if day_label else date_label
    if preferred_shift == "qualquer":
        lines = [f"{header}:"]
        for shift_key, shift_label in [("manha", "manhã"), ("tarde", "tarde"), ("noite", "noite")]:
            slots = day_shifts.get(shift_key)
            if slots:
                lines.append(f"  - {shift_label.capitalize()}: {_times_with_modality(slots)}")
        return "\n".join(lines)
    slots = day_shifts.get(preferred_shift, [])
    lines = [f"{header} ({preferred_shift}):"]
    for i, (slot, modality) in enumerate(slots, 1):
        lines.append(f"  {i}. {slot.strftime('%H:%M')} [{_MOD_LABELS.get(modality, modality)}]")
    return "\n".join(lines)


async def _earliest_slot_dt(calendar_id: str, doctor: str, slot_duration_minutes: int) -> datetime | None:
    """Retorna o datetime do slot disponível mais cedo para o médico, varrendo os
    dias úteis futuros (até _ANY_DAY_MAX_WEEKS semanas). Como os dias são
    percorridos em ordem cronológica, o primeiro dia com vaga contém o slot mais
    cedo. None se nada for encontrado dentro do horizonte."""
    from app.google_calendar import get_available_slots as _get_slots

    _horizon_start, _ = _week_range(0)
    _, _horizon_end = _week_range(_ANY_DAY_MAX_WEEKS)
    _sb_busy = await _prefetch_supabase_busy(doctor, _horizon_start, _horizon_end)

    for offset in range(0, _ANY_DAY_MAX_WEEKS + 1):
        start, end = _week_range(offset)
        for day in _business_days(start, end):
            day_shifts = await _slots_for_any_day(
                day, calendar_id, doctor, "qualquer", slot_duration_minutes, _get_slots,
                supabase_busy=_sb_busy,
            )
            slots = [s[0] for lst in day_shifts.values() for s in lst]
            if slots:
                return min(slots)
    return None


async def _search_month_shift(
    calendar_id: str,
    doctor: str,
    preferred_month_str: str,
    preferred_shift: str,
    slot_duration_minutes: int,
    _get_slots,
) -> str:
    """Busca os primeiros dias de um mês com slots disponíveis.
    preferred_shift == "qualquer" → responde "quais dias tem em <mês>", listando
    os dias com vaga em qualquer turno.
    Se o texto pedir o FINAL do mês ("final de agosto"), busca só a última semana.
    Retorna formatado ou mensagem de indisponibilidade."""
    from app.google_calendar import (
        _month_end_window_start,
        _wants_month_end,
        month_and_year,
    )

    parsed_month = month_and_year(preferred_month_str)
    if parsed_month is None:
        return "Não entendi qual mês. Por favor informe (ex: 'agosto', 'setembro')."
    year, month_num = parsed_month
    today = datetime.now(TZ).date()
    any_shift = preferred_shift == "qualquer"

    # Iterate through all days of that month, collecting available slots.
    # "final de <mês>" = última semana do mês → only the last 7 calendar days.
    from calendar import monthrange
    _, days_in_month = monthrange(year, month_num)
    month_end_only = _wants_month_end(preferred_month_str)
    start_day = _month_end_window_start(year, month_num).day if month_end_only else 1

    # Sem turno definido a pergunta é "quais DIAS tem no mês" → vale a pena
    # mostrar mais dias (e menos horários por dia) do que numa busca por turno.
    # Turno combinado (tarde_noite/manha_tarde) precisa de mais vagas por dia e de
    # spread, senão só um dos dois turnos apareceria.
    is_combined = preferred_shift in ("manha_tarde", "tarde_noite")
    max_days = _MONTH_MAX_DAYS_ANY_SHIFT if any_shift else 3
    max_slots_per_day = 3 if (any_shift or is_combined) else 2

    _sb_busy = await _prefetch_supabase_busy(
        doctor, date(year, month_num, start_day), date(year, month_num, days_in_month)
    )

    slots_by_day = {}
    for day_num in range(start_day, days_in_month + 1):
        try_date = date(year, month_num, day_num)
        # Skip weekends and past dates
        if try_date.weekday() >= 5 or try_date < today:
            continue

        slots = await _get_slots(
            calendar_id=calendar_id,
            preferred_day=try_date.isoformat(),
            preferred_shift=preferred_shift,
            slot_minutes=slot_duration_minutes,
            doctor_key=doctor,
            supabase_busy=_sb_busy,
        )

        if slots:
            slots_by_day[try_date] = slots
            if len(slots_by_day) >= max_days:
                break

    month_name_pt = ["", "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
                     "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"][month_num]
    shift_label = _SHIFT_LABELS.get(preferred_shift, preferred_shift)
    shift_suffix = "" if any_shift else f" para o turno da {shift_label}"

    if not slots_by_day:
        if month_end_only:
            return (
                f"Não há horários disponíveis no final de {month_name_pt} "
                f"(última semana do mês){shift_suffix}. "
                "NÃO ofereça dias do início ou do meio do mês — o paciente pediu o final. "
                "Pergunte se prefere outro turno, o início do mês seguinte ou outro período."
            )
        return (
            f"Não há horários disponíveis em {month_name_pt}{shift_suffix}. "
            "Deseja tentar outro turno ou outro mês?"
        )

    # Format the response
    if month_end_only:
        header_line = f"Horários disponíveis no final de {month_name_pt} (última semana){shift_suffix}:"
    elif any_shift:
        header_line = f"Dias com horários disponíveis em {month_name_pt}:"
    else:
        header_line = f"Primeiros horários disponíveis em {shift_label}:"
    lines = [header_line]
    for day, day_slots in sorted(slots_by_day.items())[:max_days]:
        day_label = _WEEKDAY_LABELS_PT.get(day.weekday(), "")
        date_label = day.strftime("%d/%m")
        header = f"{day_label}, dia {date_label}" if day_label else date_label
        if any_shift:
            sample = _spread_across_shifts(day_slots, max_slots_per_day)
            times = _times_with_modality(sample)
            more = " (e outros)" if len(day_slots) > len(sample) else ""
            lines.append(f"- {header}: {times}{more}")
        else:
            sample = _spread_across_shifts(day_slots, max_slots_per_day) if is_combined else day_slots[:max_slots_per_day]
            for slot, modality in sample:
                lines.append(f"  {slot.strftime('%H:%M')} em {header} [{_MOD_LABELS.get(modality, modality)}]")

    if any_shift:
        lines.append(
            "\nEstes são os primeiros dias do mês com vaga (pode haver mais adiante). "
            "Pergunte qual dia o paciente prefere."
        )
    else:
        lines.append("\nQual horário o paciente prefere?")
    return "\n".join(lines)


async def pick_doctor_by_earliest_availability(
    candidates: list[str], slot_duration_minutes: int = 60,
) -> str | None:
    """Entre os médicos candidatos (já filtrados por idade), retorna o que tem o
    slot disponível mais cedo — a "agenda mais próxima". A Dra. Bruna sempre usa
    slots de 60min (mesmo em 1ª consulta de menor). Empate ou falha de agenda →
    primeiro candidato (fallback determinístico, nunca deixa sem médico)."""
    best_doctor: str | None = None
    best_dt: datetime | None = None
    for doctor in candidates:
        calendar_id = await _get_doctor_calendar_id(doctor)
        if not calendar_id:
            continue
        dur = 60 if doctor == "bruna" else slot_duration_minutes
        dt = await _earliest_slot_dt(calendar_id, doctor, dur)
        if dt is None:
            continue
        if best_dt is None or dt < best_dt:
            best_dt, best_doctor = dt, doctor
    return best_doctor or (candidates[0] if candidates else None)


async def _search_any_day(
    calendar_id: str, doctor: str, preferred_shift: str, slot_duration_minutes: int,
    not_before: date | None = None,
) -> str:
    """Busca dias úteis futuros (qualquer dia da semana) quando o paciente não
    tem preferência de dia (ex: "qualquer dia"). Busca primeiro a semana atual
    (até 3 dias distintos com vaga); se encontrar menos de 2 dias distintos,
    também busca a semana seguinte inteira; se ainda assim não achar nada,
    continua expandindo semana a semana (limite de segurança) até achar algo —
    nunca informa ao paciente que "não encontrou".

    not_before: piso de data ("a partir do dia X"). Reancora a varredura na semana
    que contém o piso e nunca oferta um dia anterior a ele."""
    from app.google_calendar import get_available_slots as _get_slots

    # Reancora a varredura: com piso futuro, a "semana base" é a do piso, não a atual.
    base_off = _week_offset_for(not_before) if not_before else 0

    def _after_floor(day: date) -> bool:
        return not_before is None or day >= not_before

    _horizon_start, _ = _week_range(base_off)
    _, _horizon_end = _week_range(base_off + _ANY_DAY_MAX_WEEKS)
    _sb_busy = await _prefetch_supabase_busy(doctor, _horizon_start, _horizon_end)

    found: list[tuple[date, dict]] = []

    start, end = _week_range(base_off)
    for day in _business_days(start, end):
        if not _after_floor(day):
            continue
        day_shifts = await _slots_for_any_day(
            day, calendar_id, doctor, preferred_shift, slot_duration_minutes, _get_slots,
            supabase_busy=_sb_busy,
        )
        if day_shifts:
            found.append((day, day_shifts))
            if len(found) >= _ANY_DAY_MAX_DAYS_CURRENT_WEEK:
                break

    extended = False
    if len(found) < _ANY_DAY_MIN_DISTINCT_DAYS:
        extended = True
        start, end = _week_range(base_off + 1)
        for day in _business_days(start, end):
            if not _after_floor(day):
                continue
            day_shifts = await _slots_for_any_day(
                day, calendar_id, doctor, preferred_shift, slot_duration_minutes, _get_slots,
                supabase_busy=_sb_busy,
            )
            if day_shifts:
                found.append((day, day_shifts))

    week_offset = base_off + 2
    while len(found) < _ANY_DAY_MIN_DISTINCT_DAYS and week_offset <= base_off + _ANY_DAY_MAX_WEEKS:
        extended = True
        start, end = _week_range(week_offset)
        for day in _business_days(start, end):
            if not _after_floor(day):
                continue
            day_shifts = await _slots_for_any_day(
                day, calendar_id, doctor, preferred_shift, slot_duration_minutes, _get_slots,
                supabase_busy=_sb_busy,
            )
            if day_shifts:
                found.append((day, day_shifts))
        week_offset += 1

    if not found:
        return (
            "Não encontrei horários disponíveis nas próximas semanas. "
            "Use transfer_to_human para encaminhar ao atendente humano verificar outras opções."
        )

    sections = [_format_any_day_section(day, day_shifts, preferred_shift) for day, day_shifts in found]
    prefix = (
        "Poucos horários disponíveis na semana atual — incluí também outras semanas:\n\n"
        if extended else ""
    )
    return prefix + "\n\n".join(sections)


async def _search_week(
    week_offset: int, calendar_id: str, doctor: str,
    preferred_shift: str, slot_duration_minutes: int,
    not_before: date | None = None,
) -> str:
    """Lista os horários de UMA semana específica (offset em relação à atual):
    week_offset=0 → dias úteis restantes desta semana; week_offset>=1 → seg–sex
    daquela semana. Diferente de _search_any_day, não há teto de dias — a semana
    já é um intervalo limitado. Se a semana alvo não tiver nenhuma vaga, delega a
    _search_any_day para oferecer os próximos dias com vaga.

    not_before: piso de data — nunca oferta um dia anterior a ele."""
    from app.google_calendar import get_available_slots as _get_slots

    start, end = _week_range(week_offset)
    _sb_busy = await _prefetch_supabase_busy(doctor, start, end)

    found: list[tuple[date, dict]] = []
    for day in _business_days(start, end):
        if not_before is not None and day < not_before:
            continue
        day_shifts = await _slots_for_any_day(
            day, calendar_id, doctor, preferred_shift, slot_duration_minutes, _get_slots,
            supabase_busy=_sb_busy,
        )
        if day_shifts:
            found.append((day, day_shifts))

    if not found:
        return await _search_any_day(
            calendar_id=calendar_id,
            doctor=doctor,
            preferred_shift=preferred_shift,
            slot_duration_minutes=slot_duration_minutes,
            not_before=not_before,
        )

    sections = [_format_any_day_section(day, day_shifts, preferred_shift) for day, day_shifts in found]
    return "\n\n".join(sections)


@tool
async def get_available_slots(
    preferred_day: str,
    preferred_shift: Literal["manha", "tarde", "noite", "manha_tarde", "tarde_noite", "qualquer"],
    slot_duration_minutes: Literal[60, 120],
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    earliest_date: str | None = None,
) -> str:
    """
    Busca horários disponíveis no Google Calendar para o médico do paciente.
    Se preferred_day for um dia da semana (ex: "quarta"), busca até 4 semanas à frente.

    earliest_date (PISO DE DATA, opcional, formato dd/mm): a partir de quando buscar.
    Preencha SEMPRE que o paciente pedir horários "a partir do dia X", "depois do dia
    X", "só a partir de tal data", "fora dessa semana" etc. Combine com preferred_day:
    para "qualquer dia depois do dia 13/11" → preferred_day="qualquer dia",
    earliest_date="13/11". A ferramenta não oferta nenhum dia anterior ao piso. NÃO
    embuta a expressão no preferred_day (ex: NÃO mande "qualquer dia depois do dia 15");
    use este campo. Deixe vazio quando não houver piso.

    NUNCA descreva ao paciente o funcionamento interno da busca (ex: "o sistema está
    entendendo 'próxima semana' como...", "não consigo forçar a busca depois do dia X").
    Se não conseguir montar a busca que o paciente pediu, peça com gentileza uma data
    exata em dd/mm e use-a no earliest_date — sem narrar a dificuldade técnica.

    FORMATO DE DATAS:
    - Data específica: sempre dd/mm (ex: "17/06"), NUNCA nome do dia da semana.
    - Com mês: inclua o mês (ex: "quinta de agosto").
    - "quais dias tem em <mês>?" / "disponibilidade de setembro": passe só o nome do
      mês (ex: "setembro") e preferred_shift="qualquer" — a ferramenta varre o mês e
      devolve os DIAS com vaga. Não converta o mês em uma data (isso responderia
      sobre um dia que o paciente não pediu).
    - "final de <mês>": passe a expressão completa (ex: "final de agosto"), não só o mês.
    - Dia + número juntos (ex: "sexta, dia 14"): use dd/mm (ex: "14/08").
    - "próxima semana": inclua com o dia (ex: "quarta-feira da próxima semana").

    NUNCA diga que uma data não tem horário sem antes chamar esta ferramenta com
    exatamente essa data em dd/mm e receber "não há horários" como resultado — não
    infira indisponibilidade a partir de uma busca por dia da semana que retornou
    outra data.

    slot_duration_minutes: 120 para primeira consulta <18 anos, 60 para outros casos.
    preferred_shift: "manha", "tarde" ou "noite" para um turno só. Quando o paciente
      pedir DOIS turnos, use o valor combinado numa chamada só, nunca duas chamadas
      nem "qualquer": "tarde e noite"/"tarde ou noite" → "tarde_noite"; "manhã e
      tarde"/"manhã ou tarde" → "manha_tarde". Use "qualquer" só quando o paciente
      não tiver preferência de turno (aí a ferramenta lista os DIAS com vaga).
      NUNCA afirme que não há tarde/noite (ou "só de manhã") sem ter chamado esta
      ferramenta pedindo exatamente esse turno e recebido "não há horários".
    """
    result = await _get_available_slots_impl(
        preferred_day, preferred_shift, slot_duration_minutes, state, config, earliest_date
    )
    # Rastreio de "pediu data e não continuou" (carrinho abandonado de consulta):
    # registra a oferta SÓ quando horários reais foram apresentados. O texto de uma
    # oferta sempre traz ao menos um HH:MM, enquanto mensagens de indisponibilidade,
    # erro ou restrição cadastral não — então servem de discriminador barato e
    # robusto a reformulações. Fire-and-forget: nunca deixa o rastreio quebrar o fluxo.
    try:
        if re.search(r"\b\d{1,2}:\d{2}\b", result):
            # Estende o debounce do buffer durante a escolha de dia/horário: o
            # paciente costuma responder em várias linhas curtas logo após a oferta.
            _phone = config["configurable"]["phone"]
            try:
                from app.buffer import mark_slots_offered
                mark_slots_offered(_phone)
            except Exception:
                logger.exception("Falha ao estender debounce pós-oferta (ignorada)")
            await log_event(
                "slots_offered",
                _phone,
                {
                    "doctor": await _resolve_doctor(state, config),
                    "preferred_day": preferred_day,
                    "preferred_shift": preferred_shift,
                    "slot_duration_minutes": slot_duration_minutes,
                    "earliest_date": earliest_date,
                },
            )
    except Exception:
        logger.exception("Falha ao registrar slots_offered (ignorada)")
    return result


async def _get_available_slots_impl(
    preferred_day: str,
    preferred_shift: Literal["manha", "tarde", "noite", "manha_tarde", "tarde_noite", "qualquer"],
    slot_duration_minutes: Literal[60, 120],
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    earliest_date: str | None = None,
) -> str:
    """Implementação de get_available_slots (sem o decorator @tool). Toda a lógica
    de busca e formatação de horários vive aqui; o wrapper público acima registra
    o evento slots_offered quando esta função devolve horários reais. O contrato
    voltado ao LLM está no docstring do wrapper."""
    from app.google_calendar import get_available_slots as _get_slots, _parse_day, DOCTOR_SCHEDULES, SHIFT_HOURS, _WEEKDAYS_PT

    # Piso de data ("a partir do dia X"): só vale se parsear e for futuro. Um piso no
    # passado ou ininteligível é ignorado (não restringe a busca) — ver caso Mateus.
    not_before = _parse_day(earliest_date) if earliest_date else None
    if not_before is not None and not_before <= datetime.now(TZ).date():
        not_before = None

    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    logger.info(
        "GET_SLOTS_CALL preferred_day=%r preferred_shift=%r duration=%s doctor=%s calendar_id=%s",
        preferred_day, preferred_shift, slot_duration_minutes, doctor, calendar_id,
    )
    if not calendar_id:
        return "Não foi possível identificar o calendário do médico."

    age_exception = state.get("age_exception")

    # Dra. Bruna only attends patients aged 12 or older
    if not age_exception and doctor == "bruna" and (state.get("patient_age") or 99) < 12:
        return (
            "Dra. Bruna atende apenas pacientes a partir de 12 anos. "
            "Este paciente tem menos de 12 anos e precisa ser atendido pelo Dr. Júlio. "
            "Por favor, informe o paciente e pergunte se deseja agendar com o Dr. Júlio."
        )

    # Dr. Júlio only attends patients up to 65 anos
    if not age_exception and doctor == "julio" and (state.get("patient_age") or 0) > 65:
        return (
            "Dr. Júlio atende pacientes até 65 anos. "
            "Este paciente tem mais de 65 anos e precisa ser atendido pela Dra. Bruna. "
            "Por favor, informe o paciente e pergunte se deseja agendar com a Dra. Bruna."
        )

    # Dra. Bruna always uses 1h slots regardless of patient age
    if doctor == "bruna":
        slot_duration_minutes = 60

    now = datetime.now(TZ)
    shift_norm = preferred_shift.lower().replace("ã", "a").replace("manhã", "manha").strip()
    shift_start_h, shift_end_h = SHIFT_HOURS.get(shift_norm, (8, 18))

    # ── Detect weekday name so the branches below only run for real day values ─
    preferred_day_norm = preferred_day.lower().strip()
    weekday_key = next(
        (wd for name, wd in _WEEKDAYS_PT.items() if name in preferred_day_norm),
        None,
    )

    # ── Mês inteiro, sem dia ("setembro", "final de agosto", "quais dias tem em
    # outubro") → varre o mês. Precisa vir ANTES dos ramos que chamam _parse_day:
    # um mês não é uma data, e _parse_day devolve None para ele de propósito ─────
    from app.google_calendar import is_month_only
    if weekday_key is None and is_month_only(preferred_day_norm):
        return await _search_month_shift(
            calendar_id=calendar_id,
            doctor=doctor,
            preferred_month_str=preferred_day,
            preferred_shift=preferred_shift,
            slot_duration_minutes=slot_duration_minutes,
            _get_slots=_get_slots,
        )

    # ── No day preference (e.g. "qualquer dia", "tanto faz") → search upcoming
    # business days regardless of weekday, expanding to later weeks if needed ──
    _no_day_pref_patterns = ("qualquer", "tanto faz")
    if weekday_key is None and any(p in preferred_day_norm for p in _no_day_pref_patterns):
        return await _search_any_day(
            calendar_id=calendar_id,
            doctor=doctor,
            preferred_shift=preferred_shift,
            slot_duration_minutes=slot_duration_minutes,
            not_before=not_before,
        )

    # ── Expressão de semana (sem dia específico) → oferece a relação da semana
    # em vez de perguntar o dia. Precisa vir ANTES do branch preferred_shift ==
    # "qualquer": para "próxima semana" + shift "qualquer", _parse_day devolve
    # None e aquele branch responderia "Não entendi a data". ──────────────────
    if weekday_key is None:
        _next_week_markers = ("xima semana", "semana que vem", "semana seguinte")
        _this_week_markers = ("essa semana", "esta semana", "dessa semana", "desta semana")
        if any(m in preferred_day_norm for m in _next_week_markers):
            return await _search_week(
                week_offset=1, calendar_id=calendar_id, doctor=doctor,
                preferred_shift=preferred_shift, slot_duration_minutes=slot_duration_minutes,
                not_before=not_before,
            )
        if any(m in preferred_day_norm for m in _this_week_markers):
            return await _search_week(
                week_offset=0, calendar_id=calendar_id, doctor=doctor,
                preferred_shift=preferred_shift, slot_duration_minutes=slot_duration_minutes,
                not_before=not_before,
            )
        # Catch-all deliberadamente amplo: qualquer menção a "semana" sem dia nomeado
        # (incl. "fim de semana") cai em "próximos dias com vaga" em vez de travar.
        if "em breve" in preferred_day_norm or "semana" in preferred_day_norm:
            return await _search_any_day(
                calendar_id=calendar_id, doctor=doctor,
                preferred_shift=preferred_shift, slot_duration_minutes=slot_duration_minutes,
                not_before=not_before,
            )

    # ── "qualquer" shift: check all shifts and return summary ─────────────────
    if preferred_shift == "qualquer":
        base_date_q = _parse_day(preferred_day)
        if base_date_q is None:
            return "Não entendi a data. Por favor informe um dia específico (ex: segunda, 19/05, amanhã)."

        # Piso de data: para nome de dia da semana, avança para a 1ª ocorrência >= piso.
        if not_before is not None and weekday_key is not None:
            while base_date_q < not_before:
                base_date_q += timedelta(weeks=1)

        # For weekday names: try up to 4 weeks until we find a date with slots.
        # For specific dates: single attempt only.
        max_weeks = 4 if weekday_key is not None else 1
        for week_offset in range(max_weeks):
            try_date = base_date_q + timedelta(weeks=week_offset)
            day_of_week = _WEEKDAY_LABELS_PT.get(try_date.weekday(), "")
            date_label = try_date.strftime("%d/%m")
            header = f"{day_of_week}, dia {date_label}" if day_of_week else date_label
            sections = []
            for shift_key, shift_label in [("manha", "manhã"), ("tarde", "tarde"), ("noite", "noite")]:
                slots = await _get_slots(
                    calendar_id=calendar_id,
                    preferred_day=try_date.isoformat(),
                    preferred_shift=shift_key,
                    slot_minutes=slot_duration_minutes,
                    doctor_key=doctor,
                )
                logger.info("GET_SLOTS_RESULT date=%s shift=%s slots=%s", try_date, shift_key, [s[0].strftime("%H:%M") for s in slots])
                if slots:
                    sections.append(f"- {shift_label.capitalize()}: {_times_with_modality(slots)}")
            if sections:
                return f"Horários disponíveis para {header}:\n" + "\n".join(sections)
            # No 2h blocks found — check if there are 1h slots (non-consecutive case)
            if slot_duration_minutes == 120:
                single_sections = []
                for shift_key, shift_label in [("manha", "manhã"), ("tarde", "tarde"), ("noite", "noite")]:
                    slots_1h = await _get_slots(
                        calendar_id=calendar_id,
                        preferred_day=try_date.isoformat(),
                        preferred_shift=shift_key,
                        slot_minutes=60,
                        doctor_key=doctor,
                    )
                    if slots_1h:
                        single_sections.append(f"- {shift_label.capitalize()}: {_times_with_modality(slots_1h)}")
                if single_sections:
                    return (
                        f"Há horários disponíveis em {header}, mas não em bloco de 2 horas seguidas:\n"
                        + "\n".join(single_sections)
                        + "\nInforme o paciente que não há 2 horas consecutivas disponíveis neste dia. "
                        "Pergunte se prefere verificar outro dia com 2 horas consecutivas disponíveis."
                    )
            # No slots at all this week — try the next occurrence (only for weekday names)
        return f"Não há horários disponíveis para {header}. Deseja tentar outro dia?"

    if weekday_key is not None:
        # Verify doctor works this weekday/shift at all before iterating
        day_windows = DOCTOR_SCHEDULES.get(doctor, {}).get(weekday_key, [])
        if not any(entry[0] < shift_end_h and entry[2] > shift_start_h for entry in day_windows):
            day_label = _WEEKDAY_LABELS_PT.get(weekday_key, preferred_day)
            return (
                f"O médico não atende no turno da {preferred_shift} na {day_label}. "
                "Deseja tentar outro turno ou outro dia?"
            )

        base_date = _parse_day(preferred_day)  # nearest future occurrence
        # Piso de data: avança para a 1ª ocorrência desse dia da semana >= piso.
        if not_before is not None:
            while base_date < not_before:
                base_date += timedelta(weeks=1)
        day_label = _WEEKDAY_LABELS_PT.get(weekday_key, preferred_day)

        for week_offset in range(4):
            try_date = base_date + timedelta(weeks=week_offset)
            slots = await _get_slots(
                calendar_id=calendar_id,
                preferred_day=try_date.isoformat(),
                preferred_shift=preferred_shift,
                slot_minutes=slot_duration_minutes,
                doctor_key=doctor,
            )
            if slots:
                date_str = try_date.strftime("%d/%m")
                lines = [f"Horários disponíveis para {day_label}, dia {date_str} ({preferred_shift}):"]
                for i, (slot, modality) in enumerate(slots, 1):
                    lines.append(f"{i}. {slot.strftime('%H:%M')} [{_MOD_LABELS.get(modality, modality)}]")
                return "\n".join(lines)
            # No 2h blocks found — check if there are 1h slots (non-consecutive case)
            if slot_duration_minutes == 120:
                slots_1h = await _get_slots(
                    calendar_id=calendar_id,
                    preferred_day=try_date.isoformat(),
                    preferred_shift=preferred_shift,
                    slot_minutes=60,
                    doctor_key=doctor,
                )
                if slots_1h:
                    date_str = try_date.strftime("%d/%m")
                    return (
                        f"Não há bloco de 2 horas seguidas disponível para {day_label}, dia {date_str} "
                        f"({preferred_shift}). "
                        "Informe o paciente e pergunte se prefere verificar outro dia com "
                        "2 horas consecutivas disponíveis."
                    )
            # No slots at all this week — silently try the next one

        return (
            f"Não encontrei horários disponíveis para {day_label} no turno da {preferred_shift} "
            "nas próximas 4 semanas. Deseja tentar outro turno ou outro dia?"
        )

    # ── Specific day (hoje, amanhã, ISO date): single attempt ─────────────────
    target_date = _parse_day(preferred_day)
    if target_date is None:
        # Data não reconhecida (ex: "esse mês", "sei lá"). Não invente um dia —
        # responder sobre uma data que o paciente não pediu é pior que perguntar.
        return (
            f"CLARIFICAÇÃO NECESSÁRIA: não consegui interpretar '{preferred_day}' como uma data. "
            "Se o paciente falou de um mês inteiro, chame get_available_slots de novo com o nome do mês "
            "(ex: 'setembro') e preferred_shift='qualquer'. Caso contrário, pergunte o dia desejado "
            "(ex: 'quarta', '19/05', 'amanhã')."
        )
    min_advance = now + timedelta(hours=4)

    slots = await _get_slots(
        calendar_id=calendar_id,
        preferred_day=preferred_day,
        preferred_shift=preferred_shift,
        slot_minutes=slot_duration_minutes,
        doctor_key=doctor,
    )

    if not slots:
        if target_date is not None and target_date == now.date():
            doctor_windows = DOCTOR_SCHEDULES.get(doctor, {}).get(target_date.weekday(), [])
            shift_has_windows = any(
                entry[0] < shift_end_h and entry[2] > shift_start_h
                for entry in doctor_windows
            )
            if shift_has_windows and min_advance.hour < shift_end_h:
                # Don't rely on the model to remember to call transfer_to_human on a
                # follow-up turn — it may just tell the patient it will transfer and
                # never actually invoke the tool, leaving the bot active and nobody
                # notified. Trigger the real handoff right here instead.
                handoff_message = await transfer_to_human.coroutine(
                    reason=(
                        "Paciente pediu agendamento hoje dentro das próximas 4 horas — "
                        "apenas a atendente pode verificar encaixes com tão pouca antecedência."
                    ),
                    state=state,
                    config=config,
                )
                return (
                    "Não é possível agendar com menos de 4 horas de antecedência. "
                    + handoff_message
                )
        # No 2h blocks — check if there are 1h slots (non-consecutive case)
        if slot_duration_minutes == 120:
            slots_1h = await _get_slots(
                calendar_id=calendar_id,
                preferred_day=preferred_day,
                preferred_shift=preferred_shift,
                slot_minutes=60,
                doctor_key=doctor,
            )
            if slots_1h:
                date_label = target_date.strftime("%d/%m") if target_date else preferred_day
                return (
                    f"Não há bloco de 2 horas seguidas disponível em {date_label} ({preferred_shift}). "
                    "Informe o paciente e pergunte se prefere verificar outro dia com "
                    "2 horas consecutivas disponíveis."
                )
        return f"Não há horários disponíveis para {preferred_day} no turno da {preferred_shift}. Deseja tentar outro dia ou turno?"

    day_of_week = _WEEKDAY_LABELS_PT.get(target_date.weekday(), "") if target_date else ""
    date_label = target_date.strftime("%d/%m") if target_date else preferred_day
    header = f"{day_of_week}, dia {date_label}" if day_of_week else date_label
    lines = [f"Horários disponíveis para {header} ({preferred_shift}):"]
    for i, (slot, modality) in enumerate(slots, 1):
        lines.append(f"{i}. {slot.strftime('%H:%M')} [{_MOD_LABELS.get(modality, modality)}]")

    return "\n".join(lines)


@tool
async def confirm_appointment(
    slot_datetime: str,
    slot_duration_minutes: Literal[60, 120],
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    session_note: str = "",
    modality: str = "",
    force_encaixe: bool = False,
    patient_name_override: str = "",
) -> str:
    """
    Confirma e cria o agendamento no Google Calendar.
    slot_datetime: ISO 8601 em horário local de Recife (ex: '2026-03-19T08:00:00').
      Não converta para UTC — feito internamente.
    session_note: para minores, identifique sessões separadas (ex: '1ª hora — responsáveis');
      deixe vazio para consultas normais.
    modality: "online" ou "presencial". Para "presencial requer confirmação", use
      transfer_to_human antes de chamar confirm_appointment.
    force_encaixe: apenas com solicitação explícita da atendente. NÃO usar se o paciente
      já tem consulta futura — use mark_reschedule_in_progress + reschedule_appointment.
    patient_name_override: para agendamentos com múltiplos pacientes no contato.
    """
    import logging as _log
    _logger = _log.getLogger(__name__)

    from app.google_calendar import create_event

    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    _logger.info("CONFIRM_DEBUG calendar_id=%s doctor=%s slot=%s duration=%s",
                 calendar_id, doctor, slot_datetime, slot_duration_minutes)
    if not calendar_id:
        return "Não foi possível identificar o calendário do médico."

    try:
        start = datetime.fromisoformat(slot_datetime).replace(tzinfo=TZ)
    except ValueError:
        return f"Formato de data inválido: {slot_datetime}. Use ISO 8601 (ex: 2026-03-19T09:00:00)."

    # force_encaixe is only allowed when the request comes from a human attendant
    # (silent_mode=True). Reject any attempt by the patient flow to use it.
    if force_encaixe and not state.get("silent_mode"):
        force_encaixe = False
        _logger.warning("confirm_appointment: force_encaixe=True rejected — not in silent_mode (attendant instruction)")

    # Encaixe da Dra. Bruna começando a :20 termina no topo da hora (40min) para
    # não bloquear o slot regular da hora seguinte no busy-check (ex: sexta 13:20 →
    # 14:00, mantém o slot das 14h agendável). Só vale para encaixe (force_encaixe).
    if force_encaixe and doctor == "bruna" and start.minute == 20:
        slot_duration_minutes = 40

    # Reject slots outside the doctor's schedule — skipped for encaixe
    if not force_encaixe:
        from app.google_calendar import grid_violation
        _code = grid_violation(doctor, start, slot_duration_minutes)
        if _code:
            _doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor, "médico(a)")
            _day = start.strftime("%d/%m/%Y")
            _retry = "Avise o paciente com empatia e chame get_available_slots para buscar outro horário disponível."
            _prefix = "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
            if _code == "dia_bloqueado":
                return f"{_prefix}{_doctor_label} não tem atendimento no dia {_day}. {_retry}"
            if _code == "fora_da_excecao":
                return f"{_prefix}Este horário não está dentro da disponibilidade de {_doctor_label} no dia {_day}. {_retry}"
            if _code == "dia_sem_atendimento":
                _day_name = {0: "segunda-feira", 1: "terça-feira", 2: "quarta-feira",
                             3: "quinta-feira", 4: "sexta-feira", 5: "sábado", 6: "domingo"}[start.weekday()]
                return f"{_prefix}{_doctor_label} não atende {_day_name}. {_retry}"
            if _code == "fora_da_grade":
                return (f"{_prefix}Este horário ({start.strftime('%H:%M')}) está fora da grade de "
                        f"atendimento de {_doctor_label}. {_retry}")
            _dur_h = slot_duration_minutes // 60
            return (
                f"{_prefix}Não há bloco de {_dur_h}h seguidas a partir das {start.strftime('%H:%M')} na grade de "
                f"{_doctor_label} no dia {_day} — o horário ultrapassaria o fim do expediente. "
                "Chame get_available_slots novamente para um horário que comporte a duração, ou ofereça "
                "agendar os dois momentos da 1ª consulta em sessões separadas de 1h."
            )

    # Guard 0: block if patient already has a future scheduled OR pending_reschedule
    # appointment (different slot). Forces Eva to use mark_reschedule_in_progress →
    # reschedule_appointment instead. pending_reschedule must be included here — otherwise
    # a mid-reschedule appointment (already marked pending_reschedule by
    # mark_reschedule_in_progress) becomes invisible to this guard, and confirm_appointment
    # can slip through and INSERT a brand-new appointment row instead of updating the
    # existing one, losing the already-paid booking fee (caso Tiago Perrelli, 03/07/2026).
    # Runs even when force_encaixe=True — encaixe only bypasses schedule-window/conflict
    # checks below, never the "patient already has an appointment" check (caso Gustavo
    # Lapenda, 06/07/2026: atendente pediu para "encaixar" um novo horário em vez de
    # remarcar, e o encaixe pulou esse guard, criando dois agendamentos ativos).
    #
    # A 1ª sessão da consulta dividida, quando o guard libera a 2ª (ver exceção abaixo).
    # Fica fora do try para o insert conseguir ler a taxa já paga mesmo se o guard falhar.
    # ── Rede de segurança multi-paciente ──────────────────────────────────────
    # Para contatos que administram vários pacientes (irmãos no mesmo telefone), só
    # prosseguir se patient_name_override singularizar UM paciente. Sem override único,
    # _resolve_patient_for_booking cairia no user_db_id/patient_name congelados e gravaria
    # o irmão errado (caso Renata/Laila+Suzi, 5581996962165, 14/08/2026: consulta pedida
    # para Laila nasceu sob Suzi). _match_patient_by_name devolve None para override vazio,
    # typo ou nome que casa com >1 irmão — em todos esses casos pedimos o nome completo em
    # vez de agendar no escuro. Fica ANTES do create_event/insert (nunca cria evento sob o
    # irmão errado) e usa as MESMAS funções de _resolve_patient_for_booking (paridade).
    _phone_sn = config["configurable"]["phone"].replace("@s.whatsapp.net", "")
    _fetch_ok = False
    try:
        _all_users_sn = await get_users_by_phone(_phone_sn)
        _fetch_ok = True
    except Exception:
        # Supabase indisponível: não dá para avaliar multi-paciente aqui. Segue o fluxo
        # normal, que trata a falha de resolução adiante com rollback do evento do Calendar.
        # Loga (como o guard abaixo) para deixar rastro se a degradação mascarar algo.
        _logger.warning(
            "confirm_appointment: rede multi-paciente não avaliada (get_users_by_phone falhou) phone=%s",
            _phone_sn, exc_info=True,
        )
        _all_users_sn = []
    # Trava de cadastro gerenciado: override que nomeia alguém sem ficha neste número
    # nunca pode cair na ficha existente (caso Helder pai x filho Júnior).
    # Só roda com a leitura de fichas bem-sucedida e vale para QUALQUER número de fichas
    # (uma ou várias), antes da rede multi-paciente. Com a leitura falha, _all_users_sn=[]
    # faria Eva tratar paciente existente como não cadastrado e o link re-vincularia a ficha
    # com is_self=False.
    if (
        _fetch_ok
        and (patient_name_override or "").strip()
        and _exact_patient_match(_all_users_sn, patient_name_override) is None
        and _first_name_match(_all_users_sn, patient_name_override) is None
    ):
        _logger.warning(
            "confirm_appointment: override sem ficha exata nem primeiro nome único — pedindo cadastro. phone=%s",
            _phone_sn,
        )
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] O paciente "
            f"'{patient_name_override.strip()}' ainda não "
            "tem cadastro neste número. NÃO agende na ficha existente. Se for paciente ADULTO, "
            "colete nome completo, data de nascimento, se já é paciente da clínica, CPF e e-mail "
            "e chame register_managed_patient; depois rechame confirm_appointment com esse nome "
            "em patient_name_override. Se for MENOR de 18, chame register_managed_patient mesmo "
            "assim — ela transfere para a atendente."
        )

    if len(_all_users_sn) > 1 and _match_patient_by_name(_all_users_sn, patient_name_override) is None:
        _names_sn = ", ".join(
            u.get("patient_name") or u.get("name") or "Paciente" for u in _all_users_sn
        )
        _logger.warning(
            "confirm_appointment: contato multi-paciente sem override único — pedindo nome. phone=%s",
            _phone_sn,
        )
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este contato administra mais de um "
            f"paciente ({_names_sn}) e não deu para identificar com segurança para qual a "
            "consulta é. Pergunte ao contato: 'Qual o nome completo do paciente para quem "
            "deseja agendar?' e rechame confirm_appointment com esse nome em "
            "patient_name_override."
        )

    _split_sibling: dict | None = None
    try:
        _supabase = await get_supabase()
        _phone = config["configurable"]["phone"]
        _phone_clean = _phone.replace("@s.whatsapp.net", "")
        from datetime import timezone as _tz
        _now_iso = datetime.now(_tz.utc).isoformat()

        # Resolve patient_ids via contacts → patient_contacts, then filter to CURRENT patient.
        # Guard should block only if THIS patient already has a future appointment, not if
        # another patient in the contact does (caso Daniela/Silvia: Silvia has appointment
        # on 20/07, but Daniela is free on 26/08 — must allow booking for Daniela).
        #
        # Resolves through the SAME helper the insert below uses. Reading
        # state["user_db_id"] directly here made the guard blind whenever that id was
        # stale, while the insert still resolved the patient correctly by phone — see
        # _resolve_patient_for_booking for the full failure mode.
        _patient = await _resolve_patient_for_booking(_phone_clean, state, patient_name_override)
        _patient_id = (_patient or {}).get("id")
        if _patient_id:
            _appts_r = await _supabase.from_("appointments").select(
                "appointment_id, start_time, status, consultation_type, "
                "booking_fee_paid_at, booking_fee_waived"
            ).eq("patient_id", _patient_id).in_("status", ["scheduled", "pending_reschedule"]).execute()
            # Filtro por data feito aqui (não com .gte na query) para diferenciar por status:
            #   - pending_reschedule bloqueia SEMPRE, independente da data. É o sinal durável
            #     "remarcação pendente, taxa já paga", e seu start_time é o do slot ANTIGO —
            #     que fica no passado quanto mais o paciente demora a voltar. Um .gte("start_time",
            #     now) tornava essa linha invisível e deixava confirm_appointment criar um
            #     agendamento novo com nova taxa (caso Heitor/Ludmilla, 5581996937559,
            #     pending_reschedule de 02/07 remarcado semanas depois).
            #   - scheduled só bloqueia se for FUTURO. Um scheduled no passado é consulta já
            #     atendida (ainda não marcada completed) e não deve travar um novo agendamento.
            _other_appts = []
            for _a in (_appts_r.data or []):
                if _a["start_time"] == start.isoformat():
                    continue  # mesmo slot sendo reconfirmado — não é conflito
                if _a.get("status") == "pending_reschedule":
                    _other_appts.append(_a)
                elif _a.get("status") == "scheduled" and _a["start_time"] >= _now_iso:
                    _other_appts.append(_a)
            # EXCEÇÃO — 2ª sessão da 1ª consulta de menor dividida em duas partes de 1h.
            # A Eva oferece explicitamente dividir a primeira consulta do menor com o
            # Dr. Júlio (1h com os responsáveis + 1h com o paciente), inclusive em dias
            # diferentes. Sem essa exceção o Guard 0 lê a 1ª sessão como "paciente já tem
            # consulta futura" e manda remarcar: a Eva chama reschedule_appointment, o
            # evento da 1ª sessão é apagado do Calendar e a MESMA linha é movida para a
            # data da 2ª — o paciente fica com metade da consulta que agendou (caso
            # Marcelo Rodrigues de Souza Brayner Filho, 5581999865181, 04/08/2026: a
            # sessão de 06/08 09:00 com os responsáveis sumiu da agenda do Dr. Júlio).
            #
            # Estreita de propósito, para não reabrir os buracos que o guard fecha:
            #   - session_note preenchido (é o único sinal explícito de "isto é uma das
            #     partes", e é o mesmo que já governa consultation_type no insert);
            #   - menor, primeira consulta, Dr. Júlio, sessão de 1h;
            #   - exatamente UMA consulta existente conflitando (a 1ª parte) — a consulta
            #     dividida tem duas partes, uma terceira volta a ser bloqueada;
            #   - essa consulta é `scheduled` e `primeira_consulta`. pending_reschedule
            #     nunca entra na exceção: é remarcação de verdade em curso, com taxa presa
            #     à linha, e criar uma linha nova perderia a taxa (caso Tiago Perrelli).
            if (
                session_note
                and _other_appts
                and len(_other_appts) == 1
                and slot_duration_minutes == 60
                and (state.get("patient_age") or 99) < 18
                and state.get("preferred_doctor") == "julio"
                and _other_appts[0].get("status") == "scheduled"
                and _other_appts[0].get("consultation_type") == "primeira_consulta"
            ):
                _split_sibling = _other_appts[0]
                _other_appts = []
                _logger.info(
                    "confirm_appointment: 2ª sessão da 1ª consulta dividida liberada — "
                    "patient=%s sibling=%s session_note=%s",
                    _patient_id, _split_sibling.get("appointment_id"), session_note,
                )

            if _other_appts:
                    from zoneinfo import ZoneInfo as _ZI
                    _TZ = _ZI("America/Recife")
                    _existing_dates = ", ".join(
                        datetime.fromisoformat(a["start_time"]).astimezone(_TZ).strftime("%d/%m/%Y às %H:%M")
                        + f" (ID: {a['appointment_id']})"
                        for a in _other_appts
                    )
                    _logger.warning("confirm_appointment: patient already has scheduled appt(s) — blocking phone=%s", _phone_clean)
                    # Menor em 1ª consulta dividida que chegou aqui SEM session_note: a
                    # instrução genérica abaixo ("remarque") é exatamente o caminho errado
                    # (caso Marcelo Filho). Diz antes como agendar a 2ª sessão direito.
                    _split_hint = ""
                    if (
                        not session_note
                        and slot_duration_minutes == 60
                        and (state.get("patient_age") or 99) < 18
                        and state.get("preferred_doctor") == "julio"
                        and any(a.get("consultation_type") == "primeira_consulta"
                                and a.get("status") == "scheduled" for a in _other_appts)
                    ):
                        _split_hint = (
                            "ATENÇÃO: se este agendamento é a 2ª parte da primeira consulta "
                            "dividida (1h com os responsáveis + 1h com o paciente), NÃO remarque — "
                            "chame confirm_appointment de novo com "
                            'session_note="2ª hora — paciente". '
                        )
                    # Encaixe (force_encaixe): a atendente já definiu o horário exato,
                    # inclusive fora da grade padrão. NÃO mande passar por
                    # get_available_slots — ele só conhece a grade e derruba o horário do
                    # encaixe, fazendo a Eva dizer "não há horários" e travar (caso Leticia
                    # Pimentel, 5581996332827, 24/08/2026). Manda remarcar DIRETO para o
                    # slot_datetime do encaixe, preservando force_encaixe no reschedule.
                    if force_encaixe:
                        _one_id = (
                            _other_appts[0]["appointment_id"] if len(_other_appts) == 1 else None
                        )
                        _id_hint = (
                            f"appointment_id='{_one_id}'" if _one_id
                            else "o appointment_id da consulta existente"
                        )
                        _mod_hint = (
                            f", modality='{modality}'" if modality in ("online", "presencial") else ""
                        )
                        return (
                            f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                            f"O paciente já tem consulta(s) agendada(s): {_existing_dates}. "
                            f"{_split_hint}"
                            "NÃO crie um novo agendamento — o encaixe pedido pela atendente "
                            "significa REMARCAR a consulta existente para o novo horário, não criar "
                            "uma segunda. Este horário é um ENCAIXE fora da grade: NÃO chame "
                            "get_available_slots (ele não lista horários de encaixe). OBRIGATÓRIO: "
                            f"chame mark_reschedule_in_progress com {_id_hint} e, em seguida, "
                            f"reschedule_appointment com new_slot_datetime='{slot_datetime}'"
                            f"{_mod_hint}, force_encaixe=True. Nunca retorne erro ao paciente por "
                            "causa disso."
                        )
                    return (
                        f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                        f"O paciente já tem consulta(s) agendada(s): {_existing_dates}. "
                        f"{_split_hint}"
                        "NÃO crie um novo agendamento, mesmo que a atendente tenha pedido para "
                        "'encaixar' um novo horário — isso significa remarcar a consulta existente, "
                        "não criar uma segunda. OBRIGATÓRIO: chame imediatamente "
                        "mark_reschedule_in_progress com o appointment_id da consulta existente, "
                        "depois get_available_slots, depois reschedule_appointment. "
                        "Nunca retorne erro ao paciente por causa disso."
                    )
    except Exception:
        # Non-fatal — proceed, but never silently. A swallowed error here means the
        # "patient already has an appointment" guard did not run at all, and the only
        # symptom is a duplicate appointment discovered days later. Deliberately NOT
        # fail-closed: a transient Supabase error must not block a legitimate booking.
        _logger.exception(
            "confirm_appointment: guard de agendamento existente FALHOU (seguindo sem bloquear) phone=%s",
            config["configurable"]["phone"],
        )

    # Double-check slot is still free before booking — skipped for encaixe
    if not force_encaixe:
        # Guard 1: check Supabase for an existing scheduled appointment for this patient
        # at the same time — catches race conditions where two messages trigger confirm_appointment
        # simultaneously before either Calendar event is visible.
        try:
            _supabase = await get_supabase()
            _phone = config["configurable"]["phone"]
            _pids = [u["id"] for u in await get_users_by_phone(_phone)]
            if _pids:
                _uid = ",".join(_pids)  # apenas para log
                _slot_end_check = start + timedelta(minutes=slot_duration_minutes)
                _dup = await _supabase.from_("appointments").select("appointment_id").in_("patient_id", _pids).eq("status", "scheduled").eq("start_time", start.isoformat()).execute()
                if _dup.data:
                    _logger.warning("confirm_appointment: duplicate guard fired for user=%s slot=%s", _uid, start.isoformat())
                    return (
                        f"A consulta das {start.strftime('%H:%M')} do dia {start.strftime('%d/%m/%Y')} "
                        "já está registrada. Não é necessário confirmar novamente."
                    )
        except Exception:
            pass  # Non-fatal — proceed to Calendar check

        # Guard 1b: same slot already held by ANOTHER patient of this doctor, per Supabase.
        # Guard 1 only catches the same patient; Guard 2 checks the Calendar, which is blind
        # to a `scheduled` row whose event is missing — exactly the fantasma slot that made
        # the clinic sell one 17h to two patients (caso Maria Clara). fetch_supabase_busy now
        # stops get_available_slots from OFFERING such a slot; this is the confirm-time
        # backstop for the one that slips through anyway (e.g. a stale link reused). Overlap
        # semantics (start < slot_end AND end > slot_start) mirror fetch_supabase_busy so a
        # longer appointment straddling the slot is caught too.
        try:
            _supabase = await get_supabase()
            _phone = config["configurable"]["phone"]
            _self_pids = {u["id"] for u in await get_users_by_phone(_phone)}
            _doctor_id = DOCTOR_IDS.get(doctor)
            _slot_end_check = start + timedelta(minutes=slot_duration_minutes)
            if _doctor_id:
                _clash = await _supabase.from_("appointments").select(
                    "appointment_id, patient_id"
                ).eq("doctor_id", _doctor_id).eq("status", "scheduled").lt(
                    "start_time", _slot_end_check.isoformat()
                ).gt("end_time", start.isoformat()).execute()
                _others = [r for r in (_clash.data or []) if r.get("patient_id") not in _self_pids]
                if _others:
                    _logger.warning(
                        "confirm_appointment: cross-patient slot clash doctor=%s slot=%s conflicting=%s",
                        doctor, start.isoformat(), [r.get("appointment_id") for r in _others],
                    )
                    return (
                        f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                        f"Este horário ({start.strftime('%d/%m/%Y às %H:%M')}) já está ocupado por outra consulta. "
                        "Avise o paciente com empatia que o horário foi preenchido e chame get_available_slots novamente para buscar outro horário disponível."
                    )
        except Exception:
            pass  # Non-fatal — proceed to Calendar check

        # Guard 2: check Google Calendar for conflicts
        from app.google_calendar import _get_busy, _credentials
        from googleapiclient.discovery import build as _build
        slot_end_check = start + timedelta(minutes=slot_duration_minutes)
        try:
            _creds = _credentials()
            _service = _build("calendar", "v3", credentials=_creds)
            loop = asyncio.get_running_loop()
            busy = await loop.run_in_executor(None, _get_busy, _service, calendar_id, start, slot_end_check)
            if busy:
                return (
                    f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                    f"Este horário ({start.strftime('%d/%m/%Y às %H:%M')}) acabou de ser ocupado. "
                    "Avise o paciente com empatia que o horário foi preenchido e chame get_available_slots novamente para buscar outro horário disponível."
                )
        except Exception:
            pass  # If check fails, proceed anyway — better to double-book than block

    # Enforce modality constraints from schedule
    from app.google_calendar import get_modality_for_slot
    slot_constraint = get_modality_for_slot(doctor, start)

    # Patient-level restriction overrides everything (except it cannot enable presencial on online-only slots)
    restriction = state.get("modality_restriction")
    if restriction in ("online", "presencial"):
        # If slot is online-only, restriction "presencial" cannot override it
        effective_modality = "online" if slot_constraint == "online" else restriction
    elif slot_constraint == "online":
        effective_modality = "online"
    else:
        effective_modality = modality if modality in ("online", "presencial") else ""

    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(
        doctor, "médico(a)"
    )
    patient_name = patient_name_override.strip() or state.get("patient_name") or state.get("user_name") or "Paciente"

    # Always use the canonical `patients.name` from the DB for the Calendar
    # event and clinic notification below — patient_name_override/state can
    # carry the attendant's raw wording (e.g. an ALL CAPS name copied from a
    # private note), and both must follow the standard format regardless of
    # how it arrived (caso João Pedro Lins Da Costa Gomes / Ednara de Morais
    # Lins, 5581992349207, 2026-07-27: nota da atendente em CAIXA ALTA foi
    # parar sem normalização no evento do Calendar e no e-mail da clínica).
    social_name = None
    try:
        _name_candidates = await get_users_by_phone(config["configurable"]["phone"])
        _canonical_user = None
        if len(_name_candidates) > 1:
            _target = patient_name.strip().lower()
            _canonical_user = next(
                (c for c in _name_candidates if (c.get("patient_name") or "").strip().lower() == _target), None
            ) or next(
                (c for c in _name_candidates if (c.get("social_name") or "").strip().lower() == _target), None
            ) or next(
                (c for c in _name_candidates if _target in (c.get("patient_name") or "").strip().lower()), None
            )
        elif _name_candidates:
            _canonical_user = _name_candidates[0]
        if _canonical_user and _canonical_user.get("patient_name"):
            patient_name = _canonical_user["patient_name"]
        if _canonical_user:
            social_name = _canonical_user.get("social_name")
    except Exception:
        _logger.exception("CONFIRM_DEBUG canonical name lookup failed, using raw patient_name=%s", patient_name)

    # Nome Civil (Nome Social): nome civil primeiro (casa com CPF/prontuário,
    # fica auditável), nome social entre parênteses avisa o médico como chamar
    # o paciente. Só para uso interno (Calendar, e-mail da clínica) — a Eva usa
    # só o nome social ao se dirigir ao paciente (ver app/graph/nodes.py).
    calendar_display_name = f"{patient_name} ({social_name})" if social_name else patient_name

    patient_age = state.get("patient_age") or 99
    # is_minor_first only applies to a single 2h block (no session_note)
    is_minor_first = (
        patient_age < 18
        and not state.get("is_patient", False)
        and state.get("preferred_doctor") == "julio"
        and not session_note
        and slot_duration_minutes == 120
    )

    _logger.info("CONFIRM_DEBUG2 patient=%s calendar=%s start=%s modality=%s", patient_name, calendar_id, start, effective_modality)

    try:
        event_id = await create_event(
            calendar_id=calendar_id,
            start=start,
            slot_minutes=slot_duration_minutes,
            patient_name=calendar_display_name,
            doctor_name=doctor_label,
            is_minor_first=is_minor_first,
            session_note=session_note,
            modality=effective_modality,
            patient_email=state.get("patient_email") or "",
            patient_number=config["configurable"]["phone"],
        )
    except Exception as e:
        _logger.error("CONFIRM_DEBUG create_event FAILED: %s", e, exc_info=True)
        return f"Erro ao criar evento no Google Calendar: {e}"

    phone = config["configurable"]["phone"]

    # Everything below persists the booking (Supabase). ANY failure in this block —
    # not just the final insert — must roll back the Calendar event created above.
    # Previously only the insert() call was guarded, so an exception raised while
    # resolving the patient (get_users_by_phone/_match_by_name, both hit Supabase)
    # left the Calendar event orphaned with no appointments row and no guard against
    # recreation, so retries kept creating duplicate events indefinitely (caso Silvia
    # De Souza Passos, 5581998483157, 5 eventos órfãos criados em ~3min30s no
    # calendário do Dr. Júlio em 10/07/2026, dia 24/07 11h, sem nenhuma linha
    # correspondente em appointments/events/messages).
    try:
        _weekday_name = _WEEKDAY_LABELS_PT.get(start.weekday(), "")
        formatted = f"{_weekday_name}, {start.strftime('%d/%m/%Y às %H:%M')}" if _weekday_name else start.strftime("%d/%m/%Y às %H:%M")

        end = start + timedelta(minutes=slot_duration_minutes)
        client = await get_supabase()

        # When the contact has multiple patients, resolve the correct patient record.
        # get_user_by_phone returns an arbitrary record — wrong when contact has e.g. parent + child.
        # Same helper the guard above uses: the two MUST agree on who is being booked.
        user = await _resolve_patient_for_booking(phone, state, patient_name_override)

        # Determine consultation_type for minor patients with Dr. Júlio.
        # Two signals are combined:
        # 1. state["is_returning_patient"]=True → guardian said the child is already a patient
        # 2. Patient has prior completed appointments in the DB (excluding split-session slots)
        # Either signal being True → "acompanhamento"; neither → "primeira_consulta".
        #
        # EXCEPTION — split primeira_consulta (session_note set, e.g. "1ª hora — responsáveis"):
        # Skip the prior_completed check entirely. When the 2nd split slot is booked after the
        # 1st slot has already been completed, the prior_completed check would wrongly tag it as
        # "acompanhamento", breaking the linked-payment logic in register_payment.
        consultation_type: str | None = None
        if patient_age < 18 and doctor == "julio":
            state_says_returning = bool(state.get("is_returning_patient"))
            _is_split_slot = bool(session_note)  # any session_note means it's a split primeira_consulta slot
            prior_completed = False
            if user and not _is_split_slot:
                try:
                    prior = await client.from_("appointments") \
                        .select("id") \
                        .eq("patient_id", user["id"]) \
                        .eq("status", "completed") \
                        .limit(1) \
                        .execute()
                    prior_completed = bool(prior.data)
                except Exception:
                    _logger.exception("CONSULTATION_TYPE_CHECK FAILED patient=%s", patient_name)
            consultation_type = "acompanhamento" if (state_says_returning or prior_completed) else "primeira_consulta"

        _bfw = bool((user or {}).get("booking_fee_waived", False))
        _bfp_at = datetime.now(TZ).isoformat() if _bfw else None

        # 2ª sessão da 1ª consulta dividida: a taxa de reserva é UMA só para a primeira
        # consulta inteira e já foi paga na 1ª sessão. Sem herdar o timestamp, a linha da
        # 2ª sessão nasce com booking_fee_paid_at nulo, send_payment_reminders cobra a
        # taxa de novo e acaba auto-cancelando um horário que está pago.
        if _split_sibling:
            _bfw = _bfw or bool(_split_sibling.get("booking_fee_waived"))
            _bfp_at = _split_sibling.get("booking_fee_paid_at") or _bfp_at

        _now = datetime.now(TZ)
        _born_confirmed = is_born_confirmed(start, _now)

        await client.from_("appointments").insert({
            "patient_id": user["id"] if user else None,
            "contact_id": user.get("_contact_id") if user else None,
            "doctor_id": DOCTOR_IDS.get(doctor),
            "appointment_id": event_id,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "status": "scheduled",
            "modality": effective_modality or None,
            "consultation_type": consultation_type,
            "booking_fee_waived": _bfw,
            "booking_fee_paid_at": _bfp_at,
            # Véspera ou mesmo dia → o paciente acabou de marcar, a presença já
            # está, na prática, confirmada. Nasce confirmada e pula o lembrete.
            "confirmed_at": _now.isoformat() if _born_confirmed else None,
        }).execute()
    except Exception as e:
        _logger.error("CONFIRM_DEBUG persist FAILED (rolling back calendar event): %s", e, exc_info=True)
        from app.google_calendar import cancel_event
        try:
            await cancel_event(calendar_id, event_id)
        except Exception:
            _logger.exception("CONFIRM_DEBUG cancel_event rollback ALSO FAILED event_id=%s", event_id)
        # Índice único parcial (patient_id, start_time) WHERE status='scheduled': se outra
        # rota já deixou a consulta scheduled no mesmo horário um instante antes — a corrida
        # entre confirm_appointment e a reativação do comprovante que duplicou o caso Dario
        # Gleison (5581998196655, 09/11/2026) — o banco recusa o INSERT (Postgres 23505). Não
        # é erro a pedir retry: a vaga JÁ está registrada. Trata igual à Guard 1 lá em cima,
        # sem alarmar nem mandar o paciente tentar de novo (o retry recriaria o laço).
        if _is_unique_violation(e):
            _logger.warning(
                "confirm_appointment: índice único barrou duplicata patient_slot=%s",
                start.isoformat(),
            )
            return (
                f"A consulta das {start.strftime('%H:%M')} do dia {start.strftime('%d/%m/%Y')} "
                "já está registrada. Não é necessário confirmar novamente."
            )
        return "Houve um erro ao salvar o agendamento. Por favor, tente novamente."

    await log_event("appointment_booked", phone, {
        "doctor": state.get("preferred_doctor"),
        "datetime": slot_datetime,
        "duration_minutes": slot_duration_minutes,
        "patient_name": patient_name,
        "session_note": session_note,
    })

    if _born_confirmed:
        await _apply_confirmation(client, calendar_id, event_id, phone, auto=True)

    session_label = f" ({session_note})" if session_note else ""
    modality_line = f"\nModalidade: {'Online' if effective_modality == 'online' else 'Presencial'}" if effective_modality else ""
    # Read email from DB in case save_patient_email was just called (state may not reflect it yet)
    patient_email = state.get("patient_email")
    if not patient_email:
        _user_for_email = await get_user_by_phone(phone)
        patient_email = (_user_for_email or {}).get("email") or "não informado"
    registration_block = _build_registration_block(state, phone=phone)
    asyncio.create_task(_notify_clinic(
        f"Agendamento realizado! ✅\n"
        f"Paciente: {calendar_display_name}{session_label}\n"
        f"Data e horário: {formatted}\n"
        f"Médico(a): {doctor_label}"
        f"{modality_line}\n\n"
        f"📋 LEMBRETE: enviar o Termo de Compromisso para o e-mail do paciente ({patient_email})."
        f"{registration_block}",
        phone=phone,
        subject=f"Agendamento realizado — {calendar_display_name}",
    ))

    from app.graph.prompts import get_pix_key
    pix_key = get_pix_key()
    _custom_price_ret = (user or {}).get("custom_price")
    _prefix = "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
    if _custom_price_ret == 0:
        return (
            f"{_prefix}AGENDAMENTO_CORTESIA\n"
            f"{doctor_label} — {formatted}{session_label}\nID: {event_id}"
        )
    elif _bfw:
        return (
            f"{_prefix}AGENDAMENTO_TAXA_DISPENSADA\n"
            f"{doctor_label} — {formatted}{session_label}\nID: {event_id}"
        )
    else:
        return (
            f"{_prefix}AGENDAMENTO_OK\n"
            f"{doctor_label} — {formatted}{session_label}\nID: {event_id}"
        )


async def _appt_belongs_to_sender(patient_id: str | None, phone: str) -> bool:
    """True se `patient_id` (dono de uma consulta) está vinculado ao telefone do
    remetente.

    Guarda de propriedade para as tools que agem sobre um appointment_id vindo do
    LLM/estado: sem isso, um ID de outro paciente leria/alteraria a consulta dele
    (defesa em profundidade contra exposição de dados de terceiros; ver caso Maria
    Gabriela, 5581999893449). O mesmo padrão já é usado inline por change_modality,
    reschedule_appointment, mark_reschedule_in_progress, keep_original_appointment e
    cancel_all_appointments."""
    if patient_id is None:
        return False
    _phone_clean = phone.replace("@s.whatsapp.net", "")
    _pids = {u["id"] for u in await get_users_by_phone(_phone_clean)}
    return patient_id in _pids


_ATTENDANT_NOTE_PREFIX = "[Instrução da atendente]:"
# Quantas mensagens humanas recentes olhar atrás da nota da atendente. A troca
# proposta pela clínica é respondida pelo paciente em 1-3 mensagens ("Confirmado",
# "sim"); uma nota mais antiga que isso já não está ligada à troca em curso.
_CLINIC_NOTE_LOOKBACK_HUMAN_MSGS = 6


def _has_recent_attendant_note(state: dict) -> bool:
    """True se há uma "[Instrução da atendente]" entre as últimas mensagens humanas.

    Valida o initiated_by="clinic" que a Eva passa FORA do silent_mode: quando a
    atendente/médico propõe uma troca por nota privada, quem confirma depois é o
    paciente, e a tool roda com silent_mode=False. Sem nota recente na conversa, o
    "clinic" é ignorado, para o paciente não conseguir se isentar da regra das 24h
    sozinho (caso Mariana Gadelha, 5581993062020, 27/09/2026)."""
    seen = 0
    for m in reversed(state.get("messages") or []):
        mtype = m.get("type") if isinstance(m, dict) else getattr(m, "type", None)
        if mtype != "human":
            continue
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if isinstance(content, str) and content.startswith(_ATTENDANT_NOTE_PREFIX):
            return True
        seen += 1
        if seen >= _CLINIC_NOTE_LOOKBACK_HUMAN_MSGS:
            return False
    return False


# Palavras que ligam uma nota da atendente a um pagamento ("PAGAMENTO CONFIRMADO
# Fulana R$ 650,00", "registre o pix de 600", "pagou no cartão"). Uma nota recente
# sobre outro assunto ("pode encaminhar os relatórios") não autoriza baixa.
_PAYMENT_NOTE_RE = re.compile(
    r"pag|pix|cart[aã]o|d[eé]bito|cr[eé]dito|dinheiro|esp[eé]cie|transfer|r\$|comprovante|quit|baixa|registr|lan[cç]",
    re.IGNORECASE,
)


def _attendant_authorized_payment(state: dict) -> bool:
    """True se uma "[Instrução da atendente]" recente fala de pagamento.

    Pagamento sem comprovante (link, cartão, dinheiro ou PIX sem imagem) só pode ser
    registrado por ordem da clínica. A palavra do paciente ("Pagamento efetuado,
    obrigada!") não basta: ninguém conferiu se o dinheiro caiu (caso Marília, mãe
    Maria Andrea, 5581991912704, 08/10/2026 — R$ 650 baixados pelo link sem
    PAGAMENTO CONFIRMADO da atendente)."""
    seen = 0
    for m in reversed(state.get("messages") or []):
        mtype = m.get("type") if isinstance(m, dict) else getattr(m, "type", None)
        if mtype != "human":
            continue
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if (
            isinstance(content, str)
            and content.startswith(_ATTENDANT_NOTE_PREFIX)
            and _PAYMENT_NOTE_RE.search(content[len(_ATTENDANT_NOTE_PREFIX):])
        ):
            return True
        seen += 1
        if seen >= _CLINIC_NOTE_LOOKBACK_HUMAN_MSGS:
            return False
    return False


PAYMENT_UNCONFIRMED_MARKER = "[PAGAMENTO_SEM_CONFIRMACAO]"


def _recent_receipt_image(state: dict) -> bool:
    """True se o paciente mandou imagem nas últimas mensagens humanas, mesmo sem a
    tag [drive_link:] (upload no Drive falhou, caso Rayssa 03/09/2026). Há um
    comprovante de verdade na conversa; o caminho do valor ilegível cuida dele."""
    seen = 0
    for m in reversed(state.get("messages") or []):
        mtype = m.get("type") if isinstance(m, dict) else getattr(m, "type", None)
        if mtype != "human":
            continue
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if isinstance(content, str) and "[imagem]:" in content:
            return True
        seen += 1
        if seen >= _CLINIC_NOTE_LOOKBACK_HUMAN_MSGS:
            return False
    return False


def _clinic_swap_confirmed(state: dict, initiated_by: str | None) -> bool:
    """Fora do silent_mode: o paciente está confirmando uma troca que a clínica
    propôs (initiated_by="clinic" + nota recente da atendente na conversa)."""
    return initiated_by == "clinic" and _has_recent_attendant_note(state)


_CLINIC_SWAP_HINT = (
    " EXCEÇÃO: se esta troca de horário foi proposta por \"[Instrução da atendente]\" "
    "por iniciativa da clínica/médico (e não a pedido do paciente), NÃO cancele nem "
    "cobre nova taxa — chame esta mesma ferramenta de novo com initiated_by=\"clinic\"; "
    "a taxa já paga é mantida."
)


@tool
async def cancel_appointment(
    appointment_id: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    preserve_fee: bool = False,
) -> str:
    """Cancela uma consulta agendada. appointment_id é o Google Calendar event ID.
    preserve_fee=True: libera o slot mas mantém a taxa de reserva para uso em remarcação futura
    (status → pending_reschedule). Use quando o cancelamento ocorre dentro do prazo permitido
    e a taxa já foi paga. preserve_fee=False (padrão): cancelamento definitivo (status → canceled).
    """
    from app.google_calendar import cancel_event

    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    if not calendar_id:
        return "Não foi possível identificar o calendário do médico."

    # Fetch appointment data before canceling for the notification
    client = await get_supabase()
    appt_result = await client.from_("appointments").select("start_time, booking_fee_paid_at, patient_id").eq("appointment_id", appointment_id).maybe_single().execute()
    old_start_time = (appt_result.data or {}).get("start_time")
    fee_was_paid = bool((appt_result.data or {}).get("booking_fee_paid_at"))
    _this_patient_id = (appt_result.data or {}).get("patient_id")

    # Guarda de propriedade: nunca cancela consulta de um paciente que não pertence
    # a este contato. Vem ANTES do cancel_event para não liberar a vaga de terceiro.
    phone = config["configurable"]["phone"]
    if not await _appt_belongs_to_sender(_this_patient_id, phone):
        return "Este agendamento não pertence a este paciente."

    # Cancel in Google Calendar (frees the slot in both cases)
    await cancel_event(calendar_id, appointment_id)

    # Update status in DB
    new_status = "pending_reschedule" if (preserve_fee and fee_was_paid) else "canceled"
    await client.from_("appointments").update({
        "status": new_status,
        "updated_at": datetime.now(TZ).isoformat(),
    }).eq("appointment_id", appointment_id).execute()

    phone = config["configurable"]["phone"]
    await log_event("appointment_canceled", phone, {"appointment_id": appointment_id, "preserve_fee": preserve_fee})

    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor, "médico(a)")
    patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"
    if old_start_time:
        old_dt = datetime.fromisoformat(old_start_time).astimezone(TZ)
        formatted_old = old_dt.strftime("%d/%m/%Y às %H:%M")
    else:
        formatted_old = "horário não disponível"

    # ── Aviso de consultas irmãs ainda ativas ────────────────────────────────
    # A primeira consulta infantil é dividida em DOIS agendamentos que coexistem
    # (responsáveis + paciente), ambos com o MESMO patient_id. Quando o pedido é
    # "cancelar as consultas", a Eva precisa cancelar os dois — mas o LLM pode
    # anunciar cancelar todos e emitir só uma chamada, reportando ambos como
    # canceladas (caso Marcelo Brayner, 5581999865181, 13/08/2026: cancelou a de
    # 17/08 mas deixou a de 24/08 scheduled). Aqui a própria tool que rodou avisa,
    # via instrução interna, que ainda há consulta(s) ativa(s) DO MESMO PACIENTE.
    # Escopado por patient_id de propósito: um contato pode gerenciar vários
    # pacientes (mãe que marca para si, o filho e a filha) e cancelar a consulta
    # de um NÃO deve sinalizar as consultas dos outros como "pendentes de cancelar".
    sibling_note = ""
    try:
        if _this_patient_id is not None:
            _others_res = await client.from_("appointments").select(
                "appointment_id, start_time"
            ).eq("patient_id", _this_patient_id).in_(
                "status", ["scheduled", "pending_reschedule"]
            ).execute()
            _remaining = [
                a for a in (_others_res.data or [])
                if a.get("appointment_id") != appointment_id
            ]
            if _remaining:
                _lines = []
                for _o in _remaining:
                    _st = _o.get("start_time")
                    _fmt = (
                        datetime.fromisoformat(_st).astimezone(TZ).strftime("%d/%m/%Y às %H:%M")
                        if _st else "horário não disponível"
                    )
                    _lines.append(f"- {_fmt} (ID: {_o.get('appointment_id')})")
                sibling_note = (
                    "\n\n[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este paciente/contato "
                    f"ainda tem {len(_remaining)} consulta(s) ATIVA(S):\n" + "\n".join(_lines) +
                    "\nSe o pedido foi cancelar MAIS DE UMA consulta (ex: primeira consulta "
                    "infantil dividida em duas partes — dois agendamentos que coexistem), chame "
                    "cancel_appointment para CADA uma dessas antes de responder. NÃO diga que "
                    "'as consultas foram canceladas' enquanto ainda houver consulta ativa listada acima."
                )
    except Exception:
        # Nunca falhar o cancelamento por causa do aviso auxiliar.
        logging.getLogger(__name__).exception("cancel_appointment: falha ao checar consultas irmãs")

    if new_status == "pending_reschedule":
        await _notify_clinic(
            f"Consulta liberada para remarcação 🔄\n"
            f"Paciente: {patient_name}\n"
            f"Data e horário liberados: {formatted_old}\n"
            f"Médico(a): {doctor_label}\n"
            f"Taxa de reserva preservada para nova data.",
            phone=phone,
            subject=f"Consulta liberada para remarcação — {patient_name}",
        )
        return "FEE_PRESERVED\nSlot liberado e taxa de reserva preservada para remarcação futura. ✅" + sibling_note
    else:
        await _notify_clinic(
            f"Agendamento cancelado! ❌\n"
            f"Paciente: {patient_name}\n"
            f"Data e horário: {formatted_old}\n"
            f"Médico(a): {doctor_label}",
            phone=phone,
            subject=f"Agendamento cancelado — {patient_name}",
        )
        return "Consulta cancelada com sucesso. ✅" + sibling_note


@tool
async def cancel_all_appointments(
    appointment_id: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    preserve_fee: bool = False,
) -> str:
    """Cancela DE UMA VEZ as duas partes da primeira consulta de UM paciente. Passe o appointment_id
    de QUALQUER uma das consultas do paciente — a ferramenta cancela todas as consultas ativas
    (scheduled/pending_reschedule) que compartilham o MESMO paciente.

    Use quando o paciente pede para cancelar/desmarcar TODAS as consultas dele e há mais de uma ativa —
    tipicamente a primeira consulta infantil, dividida em duas partes (responsáveis + paciente), que
    são dois agendamentos que coexistem. Assim você não corre o risco de cancelar só uma e deixar a
    outra ativa. Se houver apenas UMA consulta ativa, prefira cancel_appointment.

    IMPORTANTE: escopo é por PACIENTE, não pelo contato. Se o contato gerencia vários pacientes e
    quer cancelar as consultas de mais de um, chame esta ferramenta uma vez para cada paciente (com
    um appointment_id de cada). Nunca presuma que "cancelar tudo" inclui outros pacientes.

    preserve_fee=True: mantém a taxa já paga para remarcação futura (status → pending_reschedule);
    preserve_fee=False (padrão): cancelamento definitivo (status → canceled). O reembolso, quando
    cabível, continua sendo tratado à parte (register_refund_request), igual a cancel_appointment.
    """
    from app.google_calendar import cancel_event

    client = await get_supabase()
    phone = config["configurable"]["phone"]
    users = await get_users_by_phone(phone)
    contact_patient_ids = [u["id"] for u in users]
    name_by_id = {
        u["id"]: (u.get("patient_name") or u.get("name") or "Paciente") for u in users
    }

    # Resolve o paciente a partir do appointment_id informado e valida que pertence
    # a este contato (impede cancelar consulta de outro número).
    ref = await client.from_("appointments").select(
        "patient_id"
    ).eq("appointment_id", appointment_id).maybe_single().execute()
    target_patient_id = (ref.data or {}).get("patient_id")
    if target_patient_id is None or target_patient_id not in contact_patient_ids:
        return "ID de agendamento inválido para este contato."

    res = await client.from_("appointments").select(
        "appointment_id, start_time, booking_fee_paid_at, doctor_id, patient_id, status"
    ).eq("patient_id", target_patient_id).in_(
        "status", ["scheduled", "pending_reschedule"]
    ).order("start_time").execute()
    appts = res.data or []
    if not appts:
        return "Não há consultas ativas para cancelar."

    canceled = []
    for a in appts:
        aid = a["appointment_id"]
        doctor_key = DOCTOR_NAMES.get(a.get("doctor_id"))
        calendar_id = await _get_doctor_calendar_id(doctor_key) if doctor_key else None
        # Libera o slot no Calendar (quando o médico é conhecido)
        if calendar_id:
            await cancel_event(calendar_id, aid)
        fee_was_paid = bool(a.get("booking_fee_paid_at"))
        new_status = "pending_reschedule" if (preserve_fee and fee_was_paid) else "canceled"
        await client.from_("appointments").update({
            "status": new_status,
            "updated_at": datetime.now(TZ).isoformat(),
        }).eq("appointment_id", aid).execute()
        await log_event(
            "appointment_canceled", phone,
            {"appointment_id": aid, "preserve_fee": preserve_fee, "batch": True},
        )
        st = a.get("start_time")
        fmt = (
            datetime.fromisoformat(st).astimezone(TZ).strftime("%d/%m/%Y às %H:%M")
            if st else "horário não disponível"
        )
        doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")
        canceled.append({
            "patient": name_by_id.get(a.get("patient_id"), "Paciente"),
            "when": fmt,
            "doctor": doctor_label,
            "status": new_status,
        })

    # Notifica a clínica uma única vez, com o resumo do lote
    lines = "\n".join(f"- {c['patient']} — {c['when']} — {c['doctor']}" for c in canceled)
    any_preserved = any(c["status"] == "pending_reschedule" for c in canceled)
    await _notify_clinic(
        f"Cancelamento em lote ❌ ({len(canceled)} consulta(s)):\n{lines}"
        + ("\nTaxa(s) de reserva preservada(s) para remarcação futura." if any_preserved else ""),
        phone=phone,
        subject=f"Cancelamento em lote — {canceled[0]['patient']}",
    )

    body = "\n".join(f"- {c['when']} ({c['doctor']})" for c in canceled)
    if any_preserved:
        return (
            f"FEE_PRESERVED\n{len(canceled)} consulta(s) liberada(s), taxa preservada para "
            f"remarcação futura. ✅\n{body}"
        )
    return f"{len(canceled)} consulta(s) cancelada(s) com sucesso. ✅\n{body}"


# ── Lote com mark_reschedule_in_progress + reschedule_appointment ─────────────
# O ToolNode roda as tool calls de uma mesma resposta em paralelo. Quando a Eva
# chama as duas juntas, reschedule_appointment lia a consulta como "scheduled"
# antes de o mark terminar, ia pelo caminho de "atualizar o evento existente" e
# movia para a nova data um evento que o mark acabara de apagar. A consulta
# ficava ativa no banco apontando para um evento cancelado, sem aparecer no
# Google Calendar (caso Maria Augusta, 5587996056531, 29/09/2026: 01/10 → 05/10).
# A trava: o reschedule do mesmo lote espera o mark terminar antes de ler o banco.
_MARK_DONE: dict[str, asyncio.Future] = {}
_MARK_WAIT_SECONDS = 30


def _sibling_mark_call_id(state: dict, appointment_id: str) -> str | None:
    """id da tool call de mark_reschedule_in_progress para esta consulta, quando ela
    divide o lote (a última AIMessage) com reschedule_appointment. None caso contrário."""
    msgs = (state or {}).get("messages") or []
    last = msgs[-1] if msgs else None
    tcs = getattr(last, "tool_calls", None) or []
    names = {tc.get("name") for tc in tcs}
    if not {"mark_reschedule_in_progress", "reschedule_appointment"} <= names:
        return None
    for tc in tcs:
        if (
            tc.get("name") == "mark_reschedule_in_progress"
            and (tc.get("args") or {}).get("appointment_id") == appointment_id
        ):
            return tc.get("id")
    return None


def _mark_done_future(key: str) -> asyncio.Future:
    fut = _MARK_DONE.get(key)
    if fut is None:
        fut = asyncio.get_running_loop().create_future()
        _MARK_DONE[key] = fut
    return fut


@tool
async def mark_reschedule_in_progress(
    appointment_id: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    initiated_by: Literal["patient", "clinic"] | None = None,
) -> str:
    """Marca que um reagendamento está em andamento para esta consulta.
    Chame ANTES de get_available_slots quando o paciente pedir para remarcar uma consulta existente.
    Isso registra o timestamp de início para que o sistema possa liberar o slot automaticamente
    caso o paciente não confirme o novo horário em 1 hora.

    initiated_by: só relevante quando a instrução vem de nota privada da atendente (silent_mode).
      Use "patient" se a nota deixar claro que é a pedido do paciente (ex: paciente ligou pedindo
      para remarcar); use "clinic" se for por iniciativa da clínica/médico (ex: médico precisou
      ajustar a agenda). Se a nota da atendente não deixar isso claro, NÃO chame esta ferramenta
      ainda — pergunte antes, em nota privada, qual dos dois casos se aplica. Fora do silent_mode
      (paciente conversando diretamente), só informe initiated_by="clinic" quando o paciente
      estiver respondendo a uma troca de horário que a atendente/médico propôs por
      "[Instrução da atendente]" nesta conversa; nos demais casos, não informe este parâmetro.
    """
    # Se reschedule_appointment veio no mesmo lote de tool calls, ele espera este
    # aviso para só ler a consulta depois que o evento antigo foi apagado.
    sibling_key = _sibling_mark_call_id(state, appointment_id)
    try:
        return await _mark_reschedule_in_progress_impl(appointment_id, state, config, initiated_by)
    finally:
        if sibling_key:
            fut = _mark_done_future(sibling_key)
            if not fut.done():
                fut.set_result(None)


async def _mark_reschedule_in_progress_impl(
    appointment_id: str,
    state: dict,
    config: RunnableConfig,
    initiated_by: Literal["patient", "clinic"] | None,
) -> str:
    client = await get_supabase()
    phone = config["configurable"]["phone"]
    now = datetime.now(TZ)

    # Valida que o appointment pertence a este paciente
    users = await get_users_by_phone(phone)
    user_ids = [u["id"] for u in users]
    appt = await client.from_("appointments").select(
        "appointment_id, status, patient_id, start_time, booking_fee_paid_at, booking_fee_waived"
    ).eq("appointment_id", appointment_id).maybe_single().execute()

    if not appt.data or appt.data.get("patient_id") not in user_ids:
        return "ID de agendamento inválido para este paciente."

    appt_status = appt.data.get("status")
    if appt_status not in ("scheduled", "pending_reschedule"):
        if appt_status == "canceled":
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Esta consulta já foi CANCELADA — "
                "a vaga já foi liberada, não está mais reservada nem pendente de pagamento. "
                "NÃO diga ao paciente que a consulta \"ainda está reservada\" ou qualquer coisa "
                "parecida — isso seria falso. Informe que essa consulta não está mais ativa e "
                "ofereça um NOVO agendamento: chame get_available_slots e, ao confirmar o novo "
                "horário, confirm_appointment (nova consulta, nova taxa de reserva de R$ 100,00)."
            )
        return (
            f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Esta consulta está com status "
            f"\"{appt_status}\" e não permite reagendamento. NÃO afirme que a consulta ainda "
            "está reservada ou pendente de pagamento se isso não corresponder à realidade. "
            "Informe o paciente da situação real desta consulta e oriente o próximo passo "
            "adequado (ex: se \"completed\", a consulta já ocorreu — ofereça um novo "
            "agendamento se for o caso)."
        )

    # Quando a instrução vem de nota privada da atendente, é preciso saber se a
    # remarcação é a pedido do paciente ou por iniciativa da clínica/médico —
    # isso decide se ela conta como a remarcação gratuita do paciente. Sem essa
    # informação, pergunte antes de prosseguir em vez de assumir um lado.
    if state.get("silent_mode"):
        if initiated_by is None:
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Antes de prosseguir, pergunte à "
                "atendente, em nota privada, se esta remarcação é \"a pedido do paciente\" ou "
                "\"pela clínica/médico\", e chame mark_reschedule_in_progress novamente informando "
                "initiated_by. Explique que: \"a pedido do paciente\" conta como a remarcação do "
                "paciente (pode gerar cobrança de nova taxa se ele já tiver remarcado antes); "
                "\"pela clínica\" não conta como remarcação do paciente e não gera cobrança."
            )
        effective_initiated_by = initiated_by
    elif _clinic_swap_confirmed(state, initiated_by):
        effective_initiated_by = "clinic"
    else:
        effective_initiated_by = "patient"
    # Isenção da clínica: nota privada em curso OU paciente confirmando a troca que a
    # clínica propôs. Não conta como a remarcação do paciente nem recolhe a taxa.
    clinic_exempt = bool(state.get("silent_mode")) or effective_initiated_by == "clinic"

    # Regra das 24h precede a regra do primeiro reagendamento: mesmo sendo a
    # primeira remarcação do paciente, se faltam MENOS de 24h para a consulta e a
    # taxa já foi paga, a taxa é recolhida e uma nova é cobrada — não se aplica o
    # benefício de remarcação gratuita.
    # O prazo é 24h REAIS antes do horário da consulta. A fórmula antiga usava
    # "19h do dia anterior", que para consultas de manhã é bem mais frouxa que 24h
    # (uma consulta 10:00 remarcada às 18:00 do dia anterior — 16h antes — passava
    # como se estivesse no prazo e reaproveitava a taxa: caso Benjamim/Kédma,
    # 5581996535274, 09/09/2026).
    if not clinic_exempt and appt.data.get("start_time"):
        fee_paid = bool(appt.data.get("booking_fee_paid_at") or appt.data.get("booking_fee_waived"))
        appt_start = datetime.fromisoformat(appt.data["start_time"]).astimezone(TZ)
        deadline = appt_start - timedelta(hours=24)
        if fee_paid and now >= deadline:
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este reagendamento está sendo "
                "solicitado fora do prazo (menos de 24h de antecedência, ou no dia da consulta) "
                "e a taxa de reserva já foi paga. NÃO chame mark_reschedule_in_progress/"
                "reschedule_appointment para este caso, mesmo que seja a primeira remarcação do "
                "paciente. Avise o paciente que a taxa anterior será recolhida e uma nova taxa de "
                "reserva de R$ 100,00 será cobrada para a nova data. Em seguida chame "
                "get_available_slots e, ao confirmar o novo horário, chame cancel_appointment "
                "(para esta consulta) e confirm_appointment (para a nova data)."
                + (_CLINIC_SWAP_HINT if _has_recent_attendant_note(state) else "")
            )

    # Política de reagendamento: cada CONSULTA pode ser reagendada apenas 1x
    # (a taxa transfere uma vez por consulta, não por paciente/telefone).
    # A partir do 2º reagendamento iniciado pelo paciente, é necessário
    # solicitar uma nova consulta com nova taxa de reserva.
    # Reagendamentos iniciados pela atendente/médico (silent_mode ou troca proposta
    # pela clínica e confirmada pelo paciente) são isentos.
    patient_reschedule_count = 0
    if not clinic_exempt:
        # Conta por CONSULTA (metadata.appointment_id), não por telefone: a remarcação
        # de OUTRA consulta do mesmo paciente não consome esta (caso Diego Pita).
        # Reagendamentos marcados como iniciativa da clínica (reschedule_initiated_by
        # = "clinic") não contam aqui — eventos antigos sem essa marcação são
        # tratados como remarcação do paciente (era o único fluxo antes desta mudança).
        # fee_paid=false também não conta: trocar a data antes de pagar a taxa não
        # transfere nada, então não consome a remarcação (caso Maria Luiza,
        # 5581988788701). Eventos antigos sem fee_paid (nulo) continuam contando como
        # antes desta mudança, para não liberar remarcações extras sem querer.
        count_res = await client.from_("events").select("id", count="exact") \
            .eq("metadata->>appointment_id", appointment_id).eq("event_type", "appointment_rescheduled") \
            .or_("metadata->>initiated_by.is.null,metadata->>initiated_by.eq.patient") \
            .or_("metadata->>fee_paid.is.null,metadata->>fee_paid.eq.true").execute()
        patient_reschedule_count = count_res.count or 0
        if patient_reschedule_count >= 1:
            return (
                "POLÍTICA DE REAGENDAMENTO: este paciente já utilizou o reagendamento disponível. "
                "De acordo com nossa política, a taxa de reserva é transferida apenas uma vez. "
                "Para uma nova consulta, é necessário fazer um novo agendamento e pagar uma nova "
                "taxa de reserva. Informe o paciente e oriente-o a solicitar um novo agendamento."
            )

    # Delete the event from Google Calendar since the appointment is being rescheduled
    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    if calendar_id:
        from app.google_calendar import cancel_event
        try:
            await cancel_event(calendar_id, appointment_id)
        except Exception as e:
            # Log but don't fail — the appointment is already marked for rescheduling
            logger.warning("Failed to delete calendar event %s during reschedule: %s", appointment_id, e)

    # Mark the appointment as pending_reschedule so reschedule_appointment knows to create a new event
    await client.from_("appointments").update({
        "reschedule_requested_at": now.isoformat(),
        "status": "pending_reschedule",
        "reschedule_initiated_by": effective_initiated_by,
    }).eq("appointment_id", appointment_id).execute()

    await log_event("reschedule_requested", phone, {"appointment_id": appointment_id})

    first_reschedule_notice = ""
    if not clinic_exempt and patient_reschedule_count == 0:
        first_reschedule_notice = (
            " IMPORTANTE: informe ao paciente que este é o único reagendamento permitido sem "
            "perda da taxa de reserva. A partir de um segundo reagendamento, será necessário "
            "solicitar uma nova consulta e pagar uma nova taxa de reserva."
        )
    return f"Reagendamento marcado como em andamento. Prossiga com get_available_slots para buscar novos horários.{first_reschedule_notice}"


@tool
async def keep_original_appointment(
    appointment_id: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Reverte uma remarcação em andamento quando o paciente DESISTE de remarcar e quer
    MANTER a consulta no horário original. appointment_id é o Google Calendar event ID da
    consulta marcada com remarcação pendente (status pending_reschedule).
    Verifica se o horário original ainda está livre no Calendar: se estiver, recria o evento
    e reativa a consulta (status volta para scheduled, taxa de reserva já paga preservada);
    se o horário já tiver sido ocupado por outro paciente, retorna instrução para oferecer
    novos horários. NUNCA diga ao paciente que a consulta "está mantida" sem antes chamar
    esta ferramenta — sem ela o slot continua liberado e à venda para outros pacientes.
    """
    client = await get_supabase()
    phone = config["configurable"]["phone"]

    users = await get_users_by_phone(phone)
    user_ids = [u["id"] for u in users]
    appt = await client.from_("appointments").select(
        "appointment_id, status, patient_id, start_time, end_time, modality, patients(name, email)"
    ).eq("appointment_id", appointment_id).maybe_single().execute()

    if not appt.data or appt.data.get("patient_id") not in user_ids:
        return "ID de agendamento inválido para este paciente."

    appt_status = appt.data.get("status")
    if appt_status == "scheduled":
        return (
            "A consulta já está ativa no horário original — não há remarcação pendente a "
            "reverter. Pode confirmar ao paciente que está tudo certo com o agendamento."
        )
    if appt_status != "pending_reschedule":
        if appt_status == "canceled":
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Esta consulta já foi CANCELADA — "
                "a vaga foi liberada e não é possível \"mantê-la\". NÃO diga ao paciente que a "
                "consulta foi mantida. Informe que ela não está mais ativa e ofereça um NOVO "
                "agendamento: get_available_slots e, ao confirmar o horário, confirm_appointment "
                "(nova taxa de reserva de R$ 100,00)."
            )
        return (
            f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Esta consulta está com status "
            f"\"{appt_status}\" e não há remarcação pendente a reverter. NÃO afirme que a "
            "consulta foi mantida — informe o paciente da situação real e oriente o próximo "
            "passo adequado."
        )

    start_time_str = appt.data.get("start_time")
    if not start_time_str:
        return "Não foi possível obter a data e hora da consulta original."
    # start_time vem do banco em UTC — .astimezone(TZ) converte para o horário real de Recife.
    start = datetime.fromisoformat(start_time_str).astimezone(TZ)
    if start <= datetime.now(TZ):
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] O horário original desta consulta "
            f"({start.strftime('%d/%m/%Y às %H:%M')}) já passou — não é possível mantê-lo. "
            "Avise o paciente com empatia e siga o fluxo de remarcação: get_available_slots "
            "para buscar novos horários e reschedule_appointment ao confirmar (a taxa já "
            "registrada segue preservada)."
        )

    slot_minutes = 60
    if appt.data.get("end_time"):
        end = datetime.fromisoformat(appt.data["end_time"]).astimezone(TZ)
        slot_minutes = int((end - start).total_seconds() / 60)

    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    if not calendar_id:
        return "Não foi possível identificar o calendário do médico."

    # O evento original foi apagado quando a remarcação começou — o slot pode ter sido
    # vendido a outro paciente nesse meio-tempo. Confere no Calendar antes de recriar.
    from app.google_calendar import _get_busy, _credentials, create_event
    from googleapiclient.discovery import build as _build
    try:
        _creds = _credentials()
        _service = _build("calendar", "v3", credentials=_creds)
        loop = asyncio.get_running_loop()
        busy = await loop.run_in_executor(None, _get_busy, _service, calendar_id, start, start + timedelta(minutes=slot_minutes))
    except Exception:
        busy = []  # If check fails, proceed — create_event will fail anyway if the API is down
    if busy:
        return (
            f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] O horário original "
            f"({start.strftime('%d/%m/%Y às %H:%M')}) já foi ocupado por outro agendamento — "
            "NÃO diga ao paciente que a consulta foi mantida. Avise com empatia que o horário "
            "foi preenchido nesse meio-tempo e chame get_available_slots para oferecer novos "
            "horários (a remarcação segue pendente e a taxa já registrada segue preservada)."
        )

    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor, "médico(a)")
    _appt_patient = appt.data.get("patients") or {}
    patient_name = _appt_patient.get("name") or state.get("patient_name") or state.get("user_name") or "Paciente"
    patient_email = _appt_patient.get("email") or state.get("patient_email") or ""
    patient_age = state.get("patient_age") or 99
    is_minor_first = patient_age < 18 and not state.get("is_patient", False)

    try:
        new_event_id = await create_event(
            calendar_id=calendar_id,
            start=start,
            slot_minutes=slot_minutes,
            patient_name=patient_name,
            doctor_name=doctor_label,
            is_minor_first=is_minor_first,
            modality=appt.data.get("modality") or "",
            patient_email=patient_email,
            patient_number=phone,
        )
    except Exception as e:
        logger.error("KEEP_ORIGINAL create_event FAILED appt=%s error=%s", appointment_id, e, exc_info=True)
        return f"Não foi possível recriar o evento no Google Calendar. Erro: {e}"

    # Só status/evento/flags de remarcação mudam — booking_fee_paid_at/paid_at ficam intactos.
    _now = datetime.now(TZ)
    _born_confirmed = is_born_confirmed(start, _now)
    _keep_update = {
        "appointment_id": new_event_id,
        "status": "scheduled",
        "reschedule_requested_at": None,
        "updated_at": _now.isoformat(),
    }
    if _born_confirmed:
        # Horário original na véspera/mesmo dia: nasce confirmada ao ser revertida.
        _keep_update["confirmed_at"] = _now.isoformat()
    await client.from_("appointments").update(_keep_update).eq("appointment_id", appointment_id).execute()

    if _born_confirmed:
        await _apply_confirmation(client, calendar_id, new_event_id, phone, auto=True)

    await log_event("reschedule_reverted", phone, {
        "appointment_id": appointment_id,
        "new_event_id": new_event_id,
    })

    _weekday = _WEEKDAY_LABELS_PT.get(start.weekday(), "")
    formatted = f"{_weekday}, {start.strftime('%d/%m/%Y às %H:%M')}" if _weekday else start.strftime("%d/%m/%Y às %H:%M")

    await _notify_clinic(
        f"Remarcação desfeita — consulta mantida ✅\n"
        f"Paciente: {patient_name}\n"
        f"Horário mantido: {formatted}\n"
        f"Médico(a): {doctor_label}",
        phone=phone,
        subject=f"Remarcação desfeita — {patient_name}",
    )

    return (
        f"Consulta mantida no horário original! ✅\n"
        f"{doctor_label} — {formatted}\nID: {new_event_id}"
    )


@tool
async def change_modality(
    appointment_id: str,
    new_modality: Literal["online", "presencial"],
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """
    Altera apenas a modalidade (online ou presencial) de uma consulta existente,
    mantendo a mesma data e hora. appointment_id é o Google Calendar event ID.
    """
    from app.google_calendar import update_event

    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    if not calendar_id:
        return "Não foi possível identificar o calendário do médico."

    # Fetch appointment data
    client = await get_supabase()
    phone = config["configurable"]["phone"]
    appt_result = await client.from_("appointments").select(
        "start_time, end_time, patient_id, modality, confirmed_at, patients(name, email)"
    ).eq("appointment_id", appointment_id).maybe_single().execute()

    if not appt_result.data:
        return "Agendamento não encontrado."

    # Validate that this appointment belongs to this phone number
    _phone_clean = phone.replace("@s.whatsapp.net", "")
    _phone_pids = [u["id"] for u in await get_users_by_phone(_phone_clean)]
    _appt_patient_id = appt_result.data.get("patient_id")
    if _appt_patient_id is None or _appt_patient_id not in _phone_pids:
        return "Este agendamento não pertence a este paciente."

    # Check if modality is actually changing
    current_modality = appt_result.data.get("modality")
    if current_modality == new_modality:
        modality_label = "online" if new_modality == "online" else "presencial"
        return f"A consulta já está marcada como {modality_label}. Nenhuma alteração necessária."

    # Get start time and patient info
    start_time_str = appt_result.data.get("start_time")
    if not start_time_str:
        return "Não foi possível obter a data e hora da consulta."

    # start_time vem do banco em UTC — .astimezone(TZ) converte, .replace(tzinfo=TZ)
    # reescreveria o evento 3h adiante do horário real da consulta.
    start = datetime.fromisoformat(start_time_str).astimezone(TZ)
    slot_duration = 60  # Assume 1 hour by default
    if appt_result.data.get("end_time"):
        end = datetime.fromisoformat(appt_result.data["end_time"]).astimezone(TZ)
        slot_duration = int((end - start).total_seconds() / 60)

    # Mesma precedência de confirm_appointment/reschedule_appointment: restrição
    # cadastral e grade do médico valem mais que a preferência do momento.
    from app.google_calendar import get_modality_for_slot
    restriction = state.get("modality_restriction")
    if restriction in ("online", "presencial") and restriction != new_modality:
        return (
            f"Conforme o cadastro, as consultas deste paciente são {restriction}. "
            "Não é possível alterar a modalidade por aqui — transfira para a atendente se o paciente insistir."
        )
    if get_modality_for_slot(doctor, start) == "online" and new_modality == "presencial":
        return (
            "Este horário é exclusivamente online na agenda do médico — não é possível "
            "torná-lo presencial. Ofereça manter online ou remarcar para um horário presencial."
        )

    _appt_patient = appt_result.data.get("patients") or {}
    patient_name = _appt_patient.get("name") or state.get("patient_name") or state.get("user_name") or "Paciente"
    patient_email = _appt_patient.get("email") or state.get("patient_email") or ""

    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor, "médico(a)")
    patient_age = state.get("patient_age") or 99
    is_minor_first = patient_age < 18 and not state.get("is_patient", False)

    # A data não muda aqui, então a confirmação de presença segue valendo: se a
    # consulta já estava confirmada, o update_event precisa de confirmed=True para
    # não apagar a marca ✅/verde do evento ao reescrever o título.
    _keep_confirmation = bool(appt_result.data.get("confirmed_at"))

    # Update Google Calendar event
    try:
        await update_event(
            calendar_id=calendar_id,
            event_id=appointment_id,
            new_start=start,
            slot_minutes=slot_duration,
            patient_name=patient_name,
            doctor_name=doctor_label,
            is_minor_first=is_minor_first,
            modality=new_modality,
            patient_email=patient_email,
            patient_number=config["configurable"]["phone"],
            confirmed=_keep_confirmation,
        )
    except Exception as e:
        _logger.error("CHANGE_MODALITY update_event FAILED appt=%s error=%s", appointment_id, e, exc_info=True)
        return f"Não foi possível atualizar o evento no Google Calendar. Erro: {e}"

    # Update DB record
    await client.from_("appointments").update({
        "modality": new_modality,
        "updated_at": datetime.now(TZ).isoformat(),
    }).eq("appointment_id", appointment_id).execute()

    await log_event("modality_changed", phone, {
        "appointment_id": appointment_id,
        "new_modality": new_modality,
    })

    formatted_date = start.strftime("%d/%m/%Y às %H:%M")
    modality_label = "online" if new_modality == "online" else "presencial"

    await _notify_clinic(
        f"Modalidade alterada! 🔄\n"
        f"Paciente: {patient_name}\n"
        f"Data e horário: {formatted_date}\n"
        f"Nova modalidade: {modality_label}\n"
        f"Médico(a): {doctor_label}",
        phone=phone,
        subject=f"Modalidade alterada — {patient_name}",
    )

    return f"Modalidade alterada com sucesso! ✅\nSua consulta de {formatted_date} agora é {modality_label}."


@tool
async def reschedule_appointment(
    appointment_id: str,
    new_slot_datetime: str,
    slot_duration_minutes: Literal[60, 120],
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    modality: str = "",
    confirmed_by_patient: bool = True,
    force_encaixe: bool = False,
    initiated_by: Literal["patient", "clinic"] | None = None,
) -> str:
    """
    Remarca uma consulta existente para um novo horário.
    appointment_id é o Google Calendar event ID.
    force_encaixe: apenas com solicitação explícita da atendente (silent_mode). Use quando
      o encaixe pedido cai sobre um paciente que já tem consulta — a instrução interna do
      confirm_appointment manda remarcar direto para o horário do encaixe. Pula o busy-check
      (encaixe pode sobrepor de propósito) e aplica a regra de duração do encaixe da Bruna.
    new_slot_datetime deve estar no formato ISO 8601 em HORÁRIO LOCAL DE RECIFE (UTC-3),
    exatamente como exibido ao paciente — NUNCA converta para UTC antes de passar.
    modality: modalidade do novo horário — "online" ou "presencial" (se aplicável).
    NÃO defina confirmed_by_patient — deixe o valor padrão (True). Só chame esta ferramenta
      quando a nova data/horário já for definitiva (seja porque o paciente escolheu no chat,
      seja porque a atendente definiu via instrução/nota privada). Este parâmetro é reservado
      para scripts administrativos internos, nunca para uso pela Eva.
    Se a data/hora da consulta NÃO for mudar e o paciente só quiser trocar entre
      online e presencial, use change_modality em vez desta ferramenta — reschedule_appointment
      conta como o reagendamento gratuito do paciente (política de 1 remarcação), então usá-la
      só para trocar a modalidade consome esse benefício indevidamente.
    initiated_by: passe "clinic" quando o paciente estiver confirmando uma troca de horário
      que a atendente/médico propôs por "[Instrução da atendente]" nesta conversa (ex: "oferte
      o horário das 14h e, se ela confirmar, realize a troca"). Uma troca da clínica mantém a
      taxa já paga mesmo a menos de 24h e não conta como a remarcação do paciente. Se o
      pedido partiu do paciente, não informe este parâmetro.
    """
    from app.google_calendar import update_event

    # Mesmo lote que mark_reschedule_in_progress: espera o mark terminar (ele apaga
    # o evento antigo e marca pending_reschedule) antes de ler a consulta.
    _mark_key = _sibling_mark_call_id(state, appointment_id)
    if _mark_key:
        try:
            await asyncio.wait_for(asyncio.shield(_mark_done_future(_mark_key)), _MARK_WAIT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("reschedule_appointment: mark_reschedule_in_progress do lote não terminou em %ss (appt=%s)",
                           _MARK_WAIT_SECONDS, appointment_id)
        finally:
            _MARK_DONE.pop(_mark_key, None)

    doctor = await _resolve_doctor(state, config)
    calendar_id = await _get_doctor_calendar_id(doctor)
    if not calendar_id:
        return "Não foi possível identificar o calendário do médico."

    try:
        new_start = datetime.fromisoformat(new_slot_datetime).replace(tzinfo=TZ)
    except ValueError:
        return f"Formato de data inválido: {new_slot_datetime}. Use ISO 8601 (ex: 2026-03-19T09:00:00)."

    # force_encaixe só vale por instrução da atendente (silent_mode). Fora dele, ignora —
    # o paciente não pode se auto-encaixar num horário fora da grade (espelha confirm_appointment).
    if force_encaixe and not state.get("silent_mode"):
        force_encaixe = False
        logger.warning("reschedule_appointment: force_encaixe=True rejeitado — fora do silent_mode")

    # Encaixe da Dra. Bruna começando a :20 termina no topo da hora (40min), pra não
    # bloquear o slot regular da hora seguinte (mesma regra do confirm_appointment).
    if force_encaixe and doctor == "bruna" and new_start.minute == 20:
        slot_duration_minutes = 40

    # Reject slots on exception days (e.g. doctor on leave)
    from app.google_calendar import _day_override
    _date_key_r = new_start.date().isoformat()
    _day_wins_r = _day_override(doctor, _date_key_r)
    if _day_wins_r is not None:
        if not _day_wins_r:
            return (
                f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                f"O médico não tem atendimento no dia {new_start.strftime('%d/%m/%Y')}. "
                "Avise o paciente com empatia e chame get_available_slots para buscar outro horário disponível."
            )
        _slot_min_r = new_start.hour * 60 + new_start.minute
        if not any((sh * 60 + sm) <= _slot_min_r < (eh * 60 + em) for sh, sm, eh, em, _ in _day_wins_r):
            return (
                f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                f"Este horário não está dentro da disponibilidade do médico no dia {new_start.strftime('%d/%m/%Y')}. "
                "Avise o paciente com empatia e chame get_available_slots para buscar outro horário disponível."
            )

    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor, "médico(a)")
    patient_age = state.get("patient_age") or 99
    is_minor_first = patient_age < 18 and not state.get("is_patient", False)

    # Fetch old start_time and the actual patient name from the appointment's user record.
    # This avoids using the conversation state's patient_name (which may be the guardian/contact,
    # not the actual patient — e.g. when the phone has multiple patients like parent + child).
    client = await get_supabase()
    phone = config["configurable"]["phone"]
    appt_result = await client.from_("appointments").select("start_time, patient_id, patients(name), reschedule_initiated_by, booking_fee_paid_at, booking_fee_waived, confirmed_at").eq("appointment_id", appointment_id).maybe_single().execute()

    # Validate that this appointment actually belongs to this phone number
    _phone_clean = phone.replace("@s.whatsapp.net", "")
    _phone_pids = [u["id"] for u in await get_users_by_phone(_phone_clean)]
    if appt_result.data:
        _appt_patient_id = appt_result.data.get("patient_id")
        if _appt_patient_id is None or _appt_patient_id not in _phone_pids:
            logger.error(
                "RESCHEDULE_VALIDATION FAILED: appointment %s does not belong to phone %s (patient %s)",
                appointment_id, _phone_clean, _appt_patient_id or "unknown",
            )
            # Fetch the correct appointment_id for this phone to help the LLM recover
            _correct = await client.from_("appointments").select(
                "appointment_id, start_time"
            ).in_("patient_id", _phone_pids).eq(
                "status", "scheduled"
            ).order("start_time").limit(1).execute()
            if _correct.data:
                _cid = _correct.data[0]["appointment_id"]
                _cdt = datetime.fromisoformat(_correct.data[0]["start_time"]).astimezone(TZ).strftime("%d/%m/%Y às %H:%M")
                return (
                    f"ID de agendamento inválido para este paciente. "
                    f"O agendamento correto é: {_cdt} (ID: {_cid}). "
                    f"Chame reschedule_appointment novamente com o ID correto."
                )
            return "ID de agendamento inválido para este paciente. Verifique o ID correto nas consultas agendadas."

    old_start_time = appt_result.data.get("start_time") if appt_result.data else None
    if appt_result.data:
        _appt_patient = appt_result.data.get("patients") or {}
        patient_name = _appt_patient.get("name") or state.get("patient_name") or state.get("user_name") or "Paciente"
    else:
        patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"

    # Enforce modality constraints
    from app.google_calendar import get_modality_for_slot
    slot_constraint = get_modality_for_slot(doctor, new_start)
    restriction = state.get("modality_restriction")
    if restriction in ("online", "presencial"):
        effective_modality = "online" if slot_constraint == "online" else restriction
    else:
        effective_modality = "online" if slot_constraint == "online" else (modality if modality in ("online", "presencial") else "")

    # Verifica se o appointment está em pending_reschedule (slot já foi liberado no Calendar).
    # Nesse caso cria um novo evento em vez de atualizar o antigo (que foi cancelado).
    appt_status_result = await client.from_("appointments").select("status").eq("appointment_id", appointment_id).maybe_single().execute()
    is_pending_reschedule = (appt_status_result.data or {}).get("status") == "pending_reschedule"

    # O mark do mesmo lote recusou (política de 1 remarcação, prazo de 24h, consulta
    # cancelada…): a consulta não foi liberada, então não remarca por cima da recusa.
    # A Eva segue a instrução que o mark devolveu.
    if _mark_key and not is_pending_reschedule:
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] mark_reschedule_in_progress não "
            "liberou esta consulta para remarcação, então ela NÃO foi remarcada. Siga a "
            "instrução devolvida por mark_reschedule_in_progress e não diga ao paciente que "
            "a consulta foi remarcada."
        )

    old_dt = None
    if old_start_time:
        try:
            old_dt = datetime.fromisoformat(old_start_time).astimezone(TZ)
        except ValueError:
            old_dt = None

    # Troca de modalidade por engano: a Eva chamou reschedule_appointment em vez de
    # change_modality e a data/hora NÃO muda (old_dt == new_start). Como a data
    # continua a mesma, a confirmação de presença segue válida — não zeramos
    # confirmed_at nem tiramos a marca ✅/verde do evento no Calendar. Só a
    # remarcação de verdade (data nova) invalida a confirmação (caso Isaac 13/09).
    _is_modality_only = old_dt is not None and old_dt == new_start
    _existing_confirmed_at = (appt_result.data or {}).get("confirmed_at")
    _keep_confirmation = bool(_is_modality_only and _existing_confirmed_at)

    # ── Trava determinística da regra das 24h (taxa já paga) ─────────────────
    # Backstop da mesma regra aplicada em mark_reschedule_in_progress: se o
    # paciente pede para remarcar com MENOS de 24h de antecedência e a taxa de
    # reserva já foi paga, a taxa NÃO é reaproveitada — é recolhida e uma nova é
    # cobrada. Sem esta trava, a Eva podia pular o aviso do
    # mark_reschedule_in_progress e chamar reschedule_appointment direto, que
    # atualiza a mesma linha preservando booking_fee_paid_at (caso Benjamim/Kédma,
    # 5581996535274, 09/09/2026: consulta 10/09 10:00 remarcada às 17:54 do dia
    # anterior — 16h antes — e a taxa foi indevidamente aproveitada "sem custo").
    # Escopo: só paciente (silent_mode/clínica é isento), só movimento real de
    # horário (troca de modalidade tem old_dt == new_start) e só com a consulta
    # ainda "scheduled" — em pending_reschedule o mark já validou o prazo e o
    # evento antigo já foi removido do Calendar, então recusar aqui deixaria a
    # consulta sem evento.
    # Troca proposta pela clínica e confirmada pelo paciente também é isenta: a
    # nota da atendente roda em silent_mode, mas a confirmação ("Confirmado") chega
    # como mensagem do paciente. Sem isso a Eva cancelava a consulta paga e cobrava
    # outra taxa (caso Mariana Gadelha, 5581993062020, 27/09/2026: Dr. Júlio pediu
    # a troca 16h→14h do mesmo dia).
    clinic_swap = _clinic_swap_confirmed(state, initiated_by)
    if (
        not state.get("silent_mode")
        and not clinic_swap
        and not is_pending_reschedule
        and old_dt is not None
        and old_dt != new_start
        and appt_result.data
    ):
        _fee_paid = bool(
            appt_result.data.get("booking_fee_paid_at")
            or appt_result.data.get("booking_fee_waived")
        )
        if _fee_paid and datetime.now(TZ) >= old_dt - timedelta(hours=24):
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este reagendamento está "
                "sendo solicitado com MENOS de 24h de antecedência e a taxa de reserva "
                "já foi paga. A taxa anterior é recolhida e NÃO é reaproveitada. NÃO "
                "remarque por aqui: avise o paciente que será necessária uma nova taxa "
                "de reserva de R$ 100,00 para garantir a nova data e, ao confirmar o "
                "novo horário, chame cancel_appointment (para esta consulta) e "
                "confirm_appointment (para a nova data)."
                + (_CLINIC_SWAP_HINT if _has_recent_attendant_note(state) else "")
            )

    # ── Backstop determinístico da política de 1 remarcação ──────────────────
    # Espelha a trava das 24h acima. A regra "a taxa de reserva é aproveitada só
    # uma vez; a partir da 2ª remarcação do paciente, a antiga é recolhida e uma
    # nova é cobrada" vivia só como aviso ao LLM em mark_reschedule_in_progress e
    # como a trava de mesmo lote (_mark_key). Quando a Eva chamava
    # reschedule_appointment num turno à parte, com a consulta ainda "scheduled",
    # a linha era atualizada carregando o booking_fee_paid_at antigo e o R$100 novo
    # caía como "Pagamento Parcial" em vez de "Taxa de Reserva" (caso Diego Pita,
    # 03/11/2026). Mesmo escopo da trava das 24h: só paciente (silent_mode/clínica
    # isentos), só movimento real de horário e só com a consulta ainda scheduled
    # (em pending_reschedule o mark já validou a política). A contagem usa o mesmo
    # filtro do mark (linha ~2180): remarcações do paciente com a taxa paga, escopo
    # por CONSULTA (metadata.appointment_id), não por telefone.
    if (
        not state.get("silent_mode")
        and not clinic_swap
        and not is_pending_reschedule
        and old_dt is not None
        and old_dt != new_start
        and appt_result.data
        and bool(appt_result.data.get("booking_fee_paid_at") or appt_result.data.get("booking_fee_waived"))
    ):
        _prev_resched = await client.from_("events").select("id", count="exact") \
            .eq("metadata->>appointment_id", appointment_id).eq("event_type", "appointment_rescheduled") \
            .or_("metadata->>initiated_by.is.null,metadata->>initiated_by.eq.patient") \
            .or_("metadata->>fee_paid.is.null,metadata->>fee_paid.eq.true").execute()
        if (_prev_resched.count or 0) >= 1:
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este paciente já utilizou o "
                "reagendamento que aproveita a taxa de reserva. Pela política, a taxa anterior "
                "é recolhida e NÃO é reaproveitada — é necessária uma NOVA taxa de reserva de "
                "R$ 100,00 para garantir a nova data. NÃO remarque por aqui: avise o paciente e, "
                "ao confirmar o novo horário, chame cancel_appointment (para esta consulta) e "
                "confirm_appointment (para a nova data)."
                + (_CLINIC_SWAP_HINT if _has_recent_attendant_note(state) else "")
            )

    # Guard: check Google Calendar for conflicts on the NEW slot before writing it.
    # confirm_appointment already had this check, but reschedule_appointment didn't —
    # a stale slot offer confirmed after someone else took that time slipped through
    # and double-booked the doctor (caso Raynner/Bernardo, 23/07/2026 19h, Dr. Júlio).
    # Skipped when old_dt == new_start (pure modality change, no time actually moves —
    # the appointment's own event already occupies that slot).
    # Skipped também no encaixe (force_encaixe): a atendente pediu explicitamente para
    # encaixar sobre um horário fora da grade, que pode sobrepor de propósito.
    if confirmed_by_patient and old_dt != new_start and not force_encaixe:
        from app.google_calendar import _get_busy, _credentials
        from googleapiclient.discovery import build as _build
        new_end_check = new_start + timedelta(minutes=slot_duration_minutes)
        try:
            _creds = _credentials()
            _service = _build("calendar", "v3", credentials=_creds)
            loop = asyncio.get_running_loop()
            busy = await loop.run_in_executor(None, _get_busy, _service, calendar_id, new_start, new_end_check)
            if busy:
                return (
                    f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] "
                    f"Este horário ({new_start.strftime('%d/%m/%Y às %H:%M')}) já está ocupado por outro agendamento. "
                    "Avise o paciente com empatia e chame get_available_slots para buscar outro horário disponível."
                )
        except Exception:
            pass  # If check fails, proceed anyway — better to double-book than block

    # Only create/update Google Calendar event if patient confirmed
    if confirmed_by_patient:
        from app.google_calendar import create_event
        if is_pending_reschedule:
            # Cria novo evento (o antigo já foi removido do Calendar quando o slot foi liberado)
            try:
                new_event_id = await create_event(
                    calendar_id=calendar_id,
                    start=new_start,
                    slot_minutes=slot_duration_minutes,
                    patient_name=patient_name,
                    doctor_name=doctor_label,
                    modality=effective_modality,
                    patient_email=state.get("patient_email") or "",
                    patient_number=config["configurable"]["phone"],
                )
                # Atualiza o appointment_id no banco com o novo event_id
                await client.from_("appointments").update({"appointment_id": new_event_id}).eq("appointment_id", appointment_id).execute()
                appointment_id = new_event_id
            except Exception as e:
                _logger.error("RESCHEDULE_DEBUG create_event FAILED appt=%s error=%s", appointment_id, e, exc_info=True)
                return f"Não foi possível criar novo evento no Google Calendar. Erro: {e}"
        else:
            # Update Google Calendar event (same event_id, new time)
            try:
                await update_event(
                    calendar_id=calendar_id,
                    event_id=appointment_id,
                    new_start=new_start,
                    slot_minutes=slot_duration_minutes,
                    patient_name=patient_name,
                    doctor_name=doctor_label,
                    is_minor_first=is_minor_first,
                    modality=effective_modality,
                    patient_email=state.get("patient_email") or "",
                    patient_number=config["configurable"]["phone"],
                    confirmed=_keep_confirmation,
                )
            except Exception as e:
                _logger.error("RESCHEDULE_DEBUG update_event FAILED appt=%s error=%s", appointment_id, e, exc_info=True)
                return (
                    f"Não foi possível atualizar o evento no Google Calendar (ID: {appointment_id}). "
                    f"Erro: {e}. Verifique se o ID do agendamento está correto e tente novamente."
                )

    # Update DB record
    new_end = new_start + timedelta(minutes=slot_duration_minutes)
    # A nova data nasce confirmada quando o paciente confirma a remarcação E a
    # data realmente mudou E ela cai na véspera/mesmo dia. Caso contrário,
    # confirmed_at é zerado: a confirmação da data antiga não vale para a nova
    # (caso Isaac 13/09) e, longe da data, o lembrete de véspera pede a confirmação.
    _now = datetime.now(TZ)
    _date_changed = old_dt is None or old_dt != new_start
    _born_confirmed = confirmed_by_patient and _date_changed and is_born_confirmed(new_start, _now)
    reschedule_update: dict = {
        "start_time": new_start.isoformat(),
        "end_time": new_end.isoformat(),
        "updated_at": _now.isoformat(),
        "reminder_day_before_sent_at": None,
        "reminder_day_of_sent_at": None,
        # A confirmação de presença vale para uma DATA específica.
        # - Troca de modalidade por engano (mesma data/hora, _is_modality_only):
        #   a data não mudou, então a confirmação continua valendo — preservamos o
        #   confirmed_at atual (e o update_event mantém o ✅/verde no Calendar).
        # - Remarcação de verdade (data nova): a confirmação da data antiga deixa de
        #   valer (caso Isaac 13/09). A nova data nasce confirmada quando cai na
        #   véspera/mesmo dia (_born_confirmed); senão zera e o lembrete de véspera
        #   pede a confirmação.
        "confirmed_at": (
            _existing_confirmed_at if _is_modality_only
            else (_now.isoformat() if _born_confirmed else None)
        ),
    }

    # Only mark as scheduled and clear reschedule flag if patient confirmed
    if confirmed_by_patient:
        reschedule_update["status"] = "scheduled"
        reschedule_update["reschedule_requested_at"] = None
    else:
        # Keep as pending_reschedule if this is just an admin adjustment
        reschedule_update["status"] = "pending_reschedule"

    if effective_modality:
        reschedule_update["modality"] = effective_modality
    if clinic_swap:
        reschedule_update["reschedule_initiated_by"] = "clinic"
    await client.from_("appointments").update(reschedule_update).eq("appointment_id", appointment_id).execute()
    if _born_confirmed:
        await _apply_confirmation(client, calendar_id, appointment_id, phone, auto=True)

    _weekday_new = _WEEKDAY_LABELS_PT.get(new_start.weekday(), "")
    formatted_new = f"{_weekday_new}, {new_start.strftime('%d/%m/%Y às %H:%M')}" if _weekday_new else new_start.strftime("%d/%m/%Y às %H:%M")

    if old_dt is not None:
        formatted_old = old_dt.strftime("%d/%m/%Y às %H:%M")
    else:
        formatted_old = "horário não disponível"

    # Se a data/hora não mudou, isto é uma troca de modalidade (ex: chamada por
    # engano em vez de change_modality) — não conta como o reagendamento gratuito
    # do paciente, senão consome a política de "1 remarcação" sem o paciente ter
    # de fato remarcado nada.
    if old_dt is not None and old_dt == new_start:
        await log_event("modality_changed", phone, {
            "appointment_id": appointment_id,
            "new_modality": effective_modality,
        })
    else:
        # fee_paid registra se a taxa de reserva JÁ ESTAVA PAGA no momento desta
        # remarcação. A política de "1 remarcação" (mark_reschedule_in_progress) só
        # conta trocas com taxa paga: mudar a data antes de pagar não tem taxa para
        # transferir e não consome o benefício (caso Maria Luiza, 5581988788701,
        # 03/09/2026: trocou 02/10→25/09 antes de pagar a taxa).
        _fee_paid_now = bool(
            (appt_result.data or {}).get("booking_fee_paid_at")
            or (appt_result.data or {}).get("booking_fee_waived")
        )
        await log_event("appointment_rescheduled", phone, {
            "appointment_id": appointment_id,
            "new_datetime": new_slot_datetime,
            "initiated_by": "clinic" if clinic_swap else (
                (appt_result.data or {}).get("reschedule_initiated_by")
                or ("clinic" if state.get("silent_mode") else "patient")
            ),
            "fee_paid": _fee_paid_now,
        })

    await _notify_clinic(
        f"Agendamento alterado! 🔄\n"
        f"Paciente: {patient_name}\n"
        f"Horário anterior: {formatted_old}\n"
        f"Novo horário: {formatted_new}\n"
        f"Médico(a): {doctor_label}",
        phone=phone,
        subject=f"Agendamento alterado — {patient_name}",
    )

    return f"Consulta remarcada com sucesso! ✅\n{doctor_label} — {formatted_new}"


# Janela de dedup para request_document. Duas mensagens do paciente em poucos
# segundos disparam dois request_document, gerando linha duplicada em
# documents/planilha e 2 e-mails ao médico (caso Bernardo Lima Beltrão Teixeira,
# 5581987415206, 24/08/2026 — 25s de intervalo). Re-pedidos LEGÍTIMOS do mesmo
# tipo acontecem horas/dias depois (caso Ian Vittor, 4,5h), então a janela é curta.
_DOC_DEDUP_WINDOW_MINUTES = 3

# Janela em que nudge_doctor_document não cobra o médico porque um pedido ou
# aviso de documento acabou de sair (ver a guarda dentro da tool).
_DOC_NUDGE_COOLDOWN_MINUTES = 10


# Janela em que um guard NÃO reinjeta request_document só porque a Eva voltou a
# citar o documento ("o recibo será enviado para...") depois de um pedido já
# registrado. Caso Luiz Roberto (5581982273830, 04/12/2026): 42 minutos depois do
# pedido, o paciente só agradeceu, a Eva respondeu "o recibo será enviado" e o
# GUARD_DOC_PROMISE registrou o mesmo recibo de novo (linha duplicada na planilha).
_DOC_PROMISE_DEDUP_HOURS = 24

# Tipos em que a observação é ESSENCIAL para a clínica emitir o documento: para
# quem é, de quê, para quê e (atestado) de quando a quando. O paciente sempre diz
# isso na conversa; sem a observação a linha da planilha chega vazia e a clínica
# precisa reler o chat.
_DOC_TYPES_OBSERVATION_REQUIRED = {"laudo", "atestado", "declaracao", "relatorio"}

_DOC_OBSERVATION_DETAILS = {
    "atestado": "o período do atestado (de quando a quando) e a finalidade (trabalho, escola etc.)",
    "laudo": "para quem ou para onde é o laudo, sobre o quê e para qual finalidade",
    "relatorio": "para quem ou para onde é o relatório, sobre o quê e para qual finalidade",
    "declaracao": "o que deve ser declarado (ex.: comparecimento, e de qual data) e para quem ou onde será entregue",
}

# Tipos que comprovam o pagamento de uma consulta: a observação precisa dizer a
# QUAL consulta se referem.
_DOC_TYPES_CONSULTA_REFERENCE = {"nota_fiscal", "recibo"}

_OBS_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")


def _document_observation_missing_message(document_type: str) -> str:
    details = _DOC_OBSERVATION_DETAILS.get(document_type, "os detalhes do pedido")
    return (
        "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] NADA foi registrado: falta a "
        f"observação do pedido de {document_type}. A clínica precisa saber {details}. "
        "Se o paciente JÁ disse isso na conversa, chame request_document DE NOVO agora, "
        "com os mesmos dados e observation=[resumo fiel do que ele disse]. Se ele ainda "
        "não disse, pergunte de forma simples e só então chame a ferramenta. NUNCA "
        "invente a observação e NUNCA diga que o documento foi solicitado antes de "
        "request_document retornar sucesso."
    )


def _format_consulta_reference(appt: dict) -> str:
    """'11/11/2026 com Dra. Bruna, R$ 650,00 pagos' a partir de uma linha de appointments."""
    raw = str(appt.get("start_time") or "")
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    dt = dt.astimezone(TZ)
    text = dt.strftime("%d/%m/%Y")
    label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(
        DOCTOR_NAMES.get(appt.get("doctor_id") or "", ""), "")
    if label:
        text += f" com {label}"
    try:
        amount = float(appt.get("amount_paid") or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount > 0:
        brl = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        text += f", R$ {brl} pagos"
    return text


def _pick_consulta_reference(appts: list[dict], observation: str) -> str:
    """Texto que amarra o recibo/nota fiscal a uma consulta do cadastro.

    appts: consultas já ocorridas do paciente, da mais recente para a mais antiga.
    - O paciente citou uma data que casa com uma consulta → devolve os dados dela.
    - Citou uma data que não casa com nenhuma → devolve '' (vale o que ele disse).
    - Não citou data → devolve a ÚLTIMA consulta, avisando que ele não informou."""
    if not appts:
        return ""

    def _local(a: dict) -> datetime | None:
        try:
            dt = datetime.fromisoformat(str(a.get("start_time") or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(TZ)

    dated = [(a, _local(a)) for a in appts]
    dated = [(a, d) for a, d in dated if d is not None]
    if not dated:
        return ""
    mentioned = _OBS_DATE_RE.findall(observation or "")
    if mentioned:
        for day, month, year in mentioned:
            for a, d in dated:
                if d.day != int(day) or d.month != int(month):
                    continue
                if year and d.year % 100 != int(year) % 100:
                    continue
                return f"Consulta no cadastro: {_format_consulta_reference(a)}"
        return ""
    return (
        "Paciente não informou a consulta; última consulta: "
        f"{_format_consulta_reference(dated[0][0])}"
    )


async def _document_consulta_reference(client, patient_id: str | None, observation: str) -> str:
    """Busca as consultas já ocorridas do paciente e monta a referência para a
    observação de recibo/nota fiscal. Nunca derruba o registro: em erro devolve ''."""
    if not patient_id:
        return ""
    try:
        from datetime import timezone as _tz
        res = await client.from_("appointments").select(
            "start_time, doctor_id, amount_paid, status"
        ).eq("patient_id", patient_id).in_("status", ["completed", "scheduled"]) \
            .lte("start_time", datetime.now(_tz.utc).isoformat()) \
            .order("start_time", desc=True).limit(30).execute()
        appts = res.data if isinstance(res.data, list) else []
        return _pick_consulta_reference([a for a in appts if isinstance(a, dict)], observation)
    except Exception:
        logging.getLogger(__name__).exception(
            "DOC_CONSULTA_REFERENCE falhou patient_id=%s", patient_id)
        return ""


async def has_recent_document_request(phone: str, document_type: str, minutes: int) -> bool:
    """True se já existe um document_requested do MESMO tipo para este telefone nos
    últimos `minutes`. Em erro devolve False (na dúvida, registra)."""
    try:
        from datetime import timezone as _tz
        client = await get_supabase()
        cutoff = (datetime.now(_tz.utc) - timedelta(minutes=minutes)).isoformat()
        res = await client.from_("events").select("id") \
            .eq("event_type", "document_requested") \
            .eq("metadata->>document_type", document_type) \
            .in_("phone", _phone_variants(phone)) \
            .gte("created_at", cutoff) \
            .limit(1).execute()
        return bool(isinstance(res.data, list) and res.data)
    except Exception:
        logging.getLogger(__name__).exception(
            "has_recent_document_request falhou phone=%s type=%s", phone, document_type)
        return False


def _document_success_message(document_type: str, is_controlled: bool) -> str:
    """Mensagem de sucesso do request_document, compartilhada entre o registro
    normal e o short-circuit de dedup (idempotência)."""
    if is_controlled:
        return (
            "Solicitação registrada! ✅\n"
            "O medicamento solicitado requer receita física. Assim que estiver disponível, "
            "nossa atendente entrará em contato para informar sobre a retirada presencial na clínica."
        )
    return (
        f"Solicitação de {document_type} registrada com sucesso! ✅\n"
        f"Já encaminhamos para o setor responsável e em breve será enviado para você."
    )


def _document_patient_disambiguation_message(self_patient_name: str | None) -> str:
    """Retorno de request_document quando o contato tem vários pacientes e não dá
    para saber de QUAL deles é o documento.

    PRIVACIDADE: nunca lista nem cita o nome de OUTRO paciente do contato. Soltar os
    nomes completos de todos os pacientes vinculados a um número expõe dado de
    terceiros a quem escreveu — caso Natalia (558196332827, 02/12/2026): ao pedir
    uma receita, a Eva devolvia "Natalia, Leticia ou Leonardo?" com os nomes
    inteiros. Em vez disso:
      - quando quem escreve também é paciente (self_patient_name preenchido), a Eva
        oferece "é pra você mesma?" e, se for pra outra pessoa, pede o nome completo
        sem citar ninguém;
      - quando quem escreve não é paciente (só cuida de outros), a Eva pede direto o
        nome completo do paciente, sem lista.
    O único nome que aparece aqui é o do PRÓPRIO contato (self_patient_name), que
    pode ser dito a ele; nunca o de um terceiro. Espelha o cuidado que
    register_payment já tem (_payment_disambiguation_prompt/_payment_need_fullname_prompt).

    Caso que motivou a resolução por paciente: o pai Leandro (5581999734009) pediu a
    nota fiscal da consulta da filha Catarina 09 e 14/10/2026 e as duas saíram no
    nome DELE — por isso a tool pede singularizar antes de gravar."""
    base_tail = (
        "NADA foi registrado. Assim que o paciente responder, chame request_document "
        "DE NOVO com patient_name_override=[nome completo do paciente], mantendo "
        "document_type, patient_email e os dados do responsável financeiro. NUNCA "
        "cite nem liste o nome de outro paciente deste contato. NUNCA diga que o "
        "documento foi solicitado/registrado antes de uma chamada de request_document "
        "retornar sucesso."
    )
    if self_patient_name:
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este contato é paciente e "
            "também cuida de outros pacientes. Pergunte se o documento é para ela "
            "mesma (ofereça 'é pra você mesma?') ou para outro paciente. Se for para "
            f"ela mesma, chame com patient_name_override=\"{self_patient_name}\". Se "
            "for para outro paciente, peça o NOME COMPLETO dele, sem citar nomes. "
            + base_tail
        )
    return (
        "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este contato cuida de mais de um "
        "paciente. Pergunte para QUAL paciente é o documento e peça o NOME COMPLETO, "
        "sem citar nem listar nomes. " + base_tail
    )


@tool
async def request_document(
    document_type: Literal["nota_fiscal", "recibo", "laudo", "exame", "relatorio", "receita", "declaracao", "requisicao", "atestado"],
    patient_email: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    medication_note: str = "",
    financial_name: str = "",
    financial_cpf: str = "",
    financial_email: str = "",
    patient_name_override: str = "",
    observation: str = "",
) -> str:
    """Registra uma solicitação de documento médico para o paciente.
    patient_email: e-mail informado pelo paciente para recebimento do documento.
    medication_note: obrigatório quando document_type='receita' — medicação(ões) solicitada(s).
    observation: resumo fiel, em uma ou duas frases, do que o paciente disse sobre o
      pedido. É o que a clínica lê para emitir o documento. NUNCA invente.
      - laudo / relatorio / declaracao: OBRIGATÓRIO — para quem ou para onde é, sobre
        o quê e para qual finalidade (ex.: "Laudo para a escola, com o diagnóstico de
        TDAH, para pedir tempo extra nas provas").
      - atestado: OBRIGATÓRIO — período (de quando a quando) e finalidade (ex.:
        "Atestado de 01/12 a 05/12/2026 para o trabalho").
      - nota_fiscal / recibo: a qual consulta se refere, se o paciente disse (data
        e/ou valor, ex.: "Consulta de 11/11/2026, R$ 650,00"). Se ele NÃO disse,
        deixe vazio e NÃO pergunte: o sistema preenche com a última consulta dele.
      - demais tipos: preencha sempre que o paciente der algum detalhe.
    financial_name/financial_cpf/financial_email: obrigatórios quando document_type='nota_fiscal' e o responsável financeiro for diferente do paciente.
    patient_name_override: nome completo do PACIENTE de quem é o documento, quando o
      contato tem mais de um paciente (ex.: o pai pede a nota fiscal da consulta da
      filha). Sem isso, num contato multi-paciente a tool NÃO grava e pede o nome.
      Não confundir com o responsável financeiro (financial_name): na nota fiscal, o
      paciente é de quem foi a consulta e o financeiro é quem pagou.
    Mapeamento de termos: 'recibo saúde' ou 'recibo para plano de saúde' → nota_fiscal.
    'recibo' simples (de consulta, de pagamento) → recibo.
    """
    return await register_document_request(
        document_type,
        patient_email,
        state,
        config,
        medication_note=medication_note,
        financial_name=financial_name,
        financial_cpf=financial_cpf,
        financial_email=financial_email,
        patient_name_override=patient_name_override,
        observation=observation,
    )


async def register_document_request(
    document_type: str,
    patient_email: str,
    state: dict,
    config: RunnableConfig,
    medication_note: str = "",
    financial_name: str = "",
    financial_cpf: str = "",
    financial_email: str = "",
    patient_name_override: str = "",
    observation: str = "",
) -> str:
    """Miolo de request_document: registra a solicitação de documento (documents +
    evento + planilha + e-mails) e devolve a mensagem de sucesso/instrução.

    Fatorado para fora da tool para que um guard possa registrar o documento por
    baixo (em silêncio) sem passar pela LLM — ver GUARD_DOC_EMISSION_SILENT em
    app/graph/nodes.py. O comportamento da tool request_document é idêntico ao de
    antes: ela só delega para cá."""
    import logging as _log
    _log.getLogger(__name__).warning("REQUEST_DOC_CALLED type=%s email=%s", document_type, patient_email)

    # Fall back to state if LLM didn't pass medication_note explicitly
    if not medication_note.strip():
        medication_note = state.get("medication_note") or ""

    if document_type == "receita" and not medication_note.strip():
        return "Qual medicação você precisa na receita?"

    observation = (observation or "").strip()

    from app.google_sheets import append_document_request, CONTROLLED_MEDICATIONS
    from app.email_sender import send_document_request_email

    # Check if medication requires physical prescription
    is_controlled = False
    if document_type == "receita" and medication_note:
        med_lower = medication_note.lower()
        if any(med in med_lower for med in CONTROLLED_MEDICATIONS):
            is_controlled = True

    phone = config["configurable"]["phone"]
    patient_name = state.get("patient_name") or state.get("user_name") or ""
    patient_age = state.get("patient_age")
    patient_cpf = state.get("patient_cpf") or ""
    doctor_key = state.get("preferred_doctor", "")

    # ── Resolve DE QUAL paciente é o documento ─────────────────────────────────
    # state["patient_name"] é uma string que, num contato com vários pacientes,
    # costuma ser o próprio contato (is_self) e não o paciente da consulta — foi
    # o que fez a nota fiscal da filha sair no nome do pai (caso Leandro/Catarina,
    # 5581999734009, 09 e 14/10/2026). get_users_by_phone traz só os pacientes
    # DESTE contato, então é a fonte segura para mirar o paciente certo. Espelha
    # o patient_name_override que register_payment/confirm_appointment já usam.
    all_users = await get_users_by_phone(phone)
    resolved = None
    if len(all_users) > 1:
        if patient_name_override.strip():
            resolved = _match_patient_by_name(all_users, patient_name_override)
        if resolved is None:
            # Multi-paciente sem conseguir singularizar um: não adivinha (gravaria
            # no contato por padrão). Pede o nome e não registra nada. PRIVACIDADE:
            # não lista os nomes dos pacientes (vazaria dado de terceiro a quem
            # escreveu). Só passa o nome do PRÓPRIO contato, quando ele é paciente
            # (is_patient), para a Eva oferecer "é pra você mesma?".
            _self = next((u for u in all_users if u.get("is_patient")), None)
            _self_name = (
                (_self.get("patient_name") or _self.get("name")) if _self else None
            )
            return _document_patient_disambiguation_message(_self_name)
    elif len(all_users) == 1:
        resolved = all_users[0]

    if resolved is not None:
        from app.patients import _compute_age
        patient_name = resolved.get("patient_name") or resolved.get("name") or patient_name
        _age = _compute_age(resolved.get("birth_date"))
        if _age is None:
            _age = resolved.get("age")
        if _age is not None:
            patient_age = _age
        if resolved.get("patient_cpf"):
            patient_cpf = resolved["patient_cpf"]
        _rkey = DOCTOR_NAMES.get(resolved.get("doctor_id") or "")
        if _rkey:
            doctor_key = _rkey

    if not patient_name:
        _u = await get_user_by_phone(phone)
        patient_name = (_u or {}).get("patient_name") or (_u or {}).get("name") or "Paciente"
    doctor_id = DOCTOR_IDS.get(doctor_key)

    # Fallback: use state values if not passed explicitly
    if not financial_name:
        financial_name = state.get("financial_name") or ""
    if not financial_cpf:
        financial_cpf = state.get("financial_cpf") or ""
    if not financial_email:
        financial_email = state.get("financial_email") or ""

    # Persist financial data to DB so future requests don't need to ask again
    if document_type == "nota_fiscal" and (financial_name or financial_cpf or financial_email):
        from app.database import upsert_user
        _fin_data: dict = {}
        if financial_name:
            _fin_data["financial_name"] = financial_name
        if financial_cpf:
            _fin_data["financial_cpf"] = financial_cpf
        if financial_email:
            _fin_data["financial_email"] = financial_email
        try:
            await upsert_user(phone, _fin_data, user_id=state.get("user_db_id"))
        except Exception:
            import logging as _log
            _log.getLogger(__name__).exception("Failed to persist financial data for %s", phone)

    client = await get_supabase()

    # Dedup: se já houve uma solicitação DO MESMO TIPO para este telefone nos
    # últimos minutos, este é o 2º disparo da mesma mensagem dupla — não registra
    # de novo (evita linha duplicada em documents/planilha e 2º e-mail ao médico).
    from datetime import timezone as _tz
    _dedup_cutoff = (datetime.now(_tz.utc) - timedelta(minutes=_DOC_DEDUP_WINDOW_MINUTES)).isoformat()
    _recent_doc = await client.from_("events").select("id") \
        .eq("event_type", "document_requested") \
        .eq("metadata->>document_type", document_type) \
        .in_("phone", _phone_variants(phone)) \
        .gte("created_at", _dedup_cutoff) \
        .limit(1).execute()
    if _recent_doc.data:
        _log.getLogger(__name__).warning(
            "REQUEST_DOC_DEDUP skip duplicate type=%s phone=%s", document_type, phone)
        return _document_success_message(document_type, is_controlled)

    # Depois do dedup de propósito: o 2º disparo de uma mensagem dupla chega sem
    # observação e precisa cair no sucesso idempotente acima, não aqui.
    if document_type in _DOC_TYPES_OBSERVATION_REQUIRED and not observation:
        return _document_observation_missing_message(document_type)

    # ── Observação do pedido ──────────────────────────────────────────────────
    # Vai para documents.metadata.note, para a coluna Observação da planilha, para
    # o e-mail do médico e para o aviso da clínica. Receita: a medicação. Recibo e
    # nota fiscal: a qual consulta se referem (o que o paciente disse + o que está
    # no cadastro; sem data informada, a última consulta dele).
    _note_parts = [p.strip().rstrip(".") for p in (medication_note, observation) if p and p.strip()]
    if document_type in _DOC_TYPES_CONSULTA_REFERENCE:
        _ref = await _document_consulta_reference(
            client, (resolved or {}).get("id") or state.get("user_db_id"), observation)
        if _ref:
            _note_parts.append(_ref)
    doc_note = ". ".join(dict.fromkeys(_note_parts))

    # Fetch doctor email from doctors table (agenda_id = email)
    doctor_email = ""
    if doctor_id:
        result = await client.from_("doctors").select("agenda_id").eq("doctor_id", doctor_id).single().execute()
        doctor_email = result.data.get("agenda_id", "") if result.data else ""

    await client.from_("documents").insert({
        "content": f"Solicitação de {document_type}",
        "metadata": {
            "type": document_type,
            "patient_name": patient_name,
            "patient_email": patient_email,
            "doctor_id": doctor_id,
            "phone": phone,
            "financial_name": financial_name or None,
            "financial_cpf": financial_cpf or None,
            "financial_email": financial_email or None,
            "note": doc_note or None,
        },
    }).execute()

    await log_event("document_requested", phone, {
        "document_type": document_type,
        "patient_name": patient_name,
    })

    # Register in spreadsheet and notify doctor — fire-and-forget
    import logging as _log
    _doc_logger = _log.getLogger(__name__)
    _doc_logger.warning("DOC_SHEETS_ATTEMPT patient=%s type=%s", patient_name, document_type)
    try:
        doctor_key = state.get("preferred_doctor", "")
        doctor_label_doc = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "")
        patient_cpf_doc = patient_cpf
        await append_document_request(patient_name, patient_age, phone, patient_email, document_type, doc_note, doctor_name=doctor_label_doc, patient_cpf=patient_cpf_doc, financial_name=financial_name, financial_cpf=financial_cpf, financial_email=financial_email)
        _doc_logger.warning("DOC_SHEETS_OK patient=%s", patient_name)
    except Exception:
        _doc_logger.exception("DOC_SHEETS_FAILED patient=%s type=%s", patient_name, document_type)

    try:
        await send_document_request_email(doctor_key, doctor_email, patient_name, patient_age, phone, patient_email, document_type, financial_name=financial_name, financial_cpf=financial_cpf, financial_email=financial_email, observation=doc_note)
    except Exception:
        pass

    doc_labels = {
        "nota_fiscal": "Nota Fiscal", "recibo": "Recibo", "laudo": "Laudo", "exame": "Exame",
        "relatorio": "Relatório", "receita": "Receita", "declaracao": "Declaração",
        "requisicao": "Requisição", "atestado": "Atestado",
    }
    doc_label = doc_labels.get(document_type, document_type)
    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")
    phone_clean = phone.replace("@s.whatsapp.net", "")
    notify_msg = (
        f"📄 Solicitação de {doc_label}\n"
        f"Paciente: {patient_name}\n"
        f"Médico(a): {doctor_label}\n"
        f"E-mail: {patient_email}\n"
        f"WhatsApp: {phone_clean}"
    )
    if doc_note:
        _note_label = "Medicação" if document_type == "receita" else "Observação"
        notify_msg += f"\n{_note_label}: {doc_note}"
    if is_controlled:
        notify_msg += "\n\n⚠️ RECEITA FÍSICA — o paciente deverá retirar presencialmente na clínica."
    await _notify_clinic(notify_msg, subject=f"Solicitação de {doc_label} — {patient_name}")

    return _document_success_message(document_type, is_controlled)


@tool
async def nudge_doctor_document(
    patient_message: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    document_type: Literal["", "nota_fiscal", "recibo", "laudo", "exame", "relatorio", "receita", "declaracao", "requisicao", "atestado"] = "",
) -> str:
    """Notifica o médico por e-mail quando o paciente cobra sobre um DOCUMENTO pendente
    (laudo, declaração, atestado, receita) que já foi solicitado anteriormente.
    Chame SOMENTE quando o paciente perguntar sobre o status de um documento já solicitado
    (ex: 'alguma novidade sobre o laudo?', 'já enviaram o atestado?', 'preciso urgente do documento').
    NÃO use para questões clínicas, dúvidas sobre medicação, sintomas ou qualquer outro assunto
    que não seja um documento físico pendente. Para esses casos, oriente o paciente a entrar em
    contato diretamente com o médico pelo e-mail ou telefone da clínica.
    patient_message: texto exato ou resumo do que o paciente disse.
    document_type: o documento cobrado (ex.: 'laudo'). Se nunca houve pedido registrado
    dele, a tool registra o pedido agora em vez de só cobrar.
    """
    from app.email_sender import send_document_nudge_email
    from app.database import DOCTOR_IDS

    phone = config["configurable"]["phone"]
    patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"
    patient_age = state.get("patient_age")
    patient_email = state.get("patient_email") or ""
    doctor_key = state.get("preferred_doctor", "")
    doctor_id = DOCTOR_IDS.get(doctor_key)

    client = await get_supabase()

    # Logo após um pedido (ou aviso) de documento, não é cobrança: é o paciente
    # completando o pedido em mensagens picadas ("Atenta 60", "Fico no aguardo")
    # que caem num 2º turno. Sem esta guarda o médico recebia o e-mail do pedido e,
    # segundos depois, um e-mail de cobrança do mesmo documento (caso Soraia
    # Martins, 5587988258374, 05/10/2026 — 24s de intervalo). Cobrança real vem
    # horas/dias depois, então a janela é curta.
    from datetime import timezone as _tz
    _nudge_cutoff = (datetime.now(_tz.utc) - timedelta(minutes=_DOC_NUDGE_COOLDOWN_MINUTES)).isoformat()
    _recent = await client.from_("events").select("id") \
        .in_("event_type", ["document_requested", "document_nudge_sent"]) \
        .in_("phone", _phone_variants(phone)) \
        .gte("created_at", _nudge_cutoff) \
        .limit(1).execute()
    if _recent.data:
        logger.warning("NUDGE_DOC_SKIP_RECENT phone=%s", phone)
        return (
            "NUDGE_SKIPPED_RECENT: o pedido deste documento acabou de ser registrado "
            "e o médico já foi avisado há poucos minutos. NÃO diga que reforçou, cobrou "
            "ou avisou o médico de novo. Apenas confirme ao paciente, em uma frase curta, "
            "que o pedido já está registrado e que o documento será enviado para o "
            "e-mail assim que for emitido."
        )

    # Find most recent pending document for this patient. Os 8 últimos dígitos
    # são comuns às duas grafias do número (com e sem o 9).
    phone_clean = phone.replace("@s.whatsapp.net", "")
    docs_q = client.from_("documents").select("*").filter(
        "metadata->>phone", "ilike", f"%{phone_clean[-8:]}%"
    )
    if document_type:
        docs_q = docs_q.filter("metadata->>type", "eq", document_type)
    docs = await docs_q.order("id", desc=True).limit(1).execute()

    # Cobrança de documento que nunca foi pedido: não há o que cobrar. Antes o
    # médico recebia um e-mail de cobrança com tipo padrão "declaracao" e "data
    # não registrada", o pedido nunca entrava em documents nem na planilha, e a
    # Eva dizia ao paciente que tinha avisado o médico (caso João de Almeida
    # Lima, mãe Valdete, 5581991748135, 03/10 e 13/10/2026 — laudo). Agora o
    # pedido é registrado de verdade pelo request_document.
    if not docs.data:
        logger.warning("NUDGE_DOC_NO_REQUEST phone=%s type=%s", phone, document_type)
        if not document_type:
            return (
                "NUDGE_NO_REQUEST: não existe nenhum pedido de documento registrado para "
                "este paciente, então o médico NÃO foi avisado. NÃO diga que avisou ou "
                "cobrou o médico. Pergunte ao paciente qual documento ele precisa e, com "
                "a resposta, chame request_document para registrar o pedido."
            )
        if not patient_email:
            return (
                f"NUDGE_NO_REQUEST: não existe pedido de {document_type} registrado para "
                "este paciente, então o médico NÃO foi avisado. NÃO diga que avisou ou "
                "cobrou o médico. Peça o e-mail para envio do documento e chame "
                f"request_document com document_type='{document_type}'."
            )
        result = await request_document.coroutine(
            document_type=document_type,
            patient_email=patient_email,
            state=state,
            config=config,
            # Não havia pedido para consultar: a fala do paciente é o único
            # contexto disponível, e laudo/atestado/declaração exigem observação.
            observation=f"Paciente cobrou um documento sem pedido registrado: {patient_message.strip()}",
        )
        return (
            f"NUDGE_REGISTERED_NOW: não havia pedido de {document_type} registrado para "
            "este paciente. O pedido foi registrado agora e o médico recebeu a "
            f"solicitação ({result.splitlines()[0]}). NÃO diga que já tinha sido pedido "
            "antes nem que apenas lembrou o médico. Diga ao paciente, em frases curtas, "
            "que o pedido foi registrado agora e que o documento será enviado para o "
            f"e-mail {patient_email} assim que for emitido."
        )

    doc = docs.data[0]
    document_type = (doc.get("metadata") or {}).get("type") or document_type or "declaracao"
    # Use document id as proxy for creation order — no created_at column
    requested_at = f"solicitação nº {doc['id']}"

    # Fetch doctor email
    doctor_email = ""
    if doctor_id:
        res = await client.from_("doctors").select("agenda_id").eq("doctor_id", doctor_id).single().execute()
        doctor_email = res.data.get("agenda_id", "") if res.data else ""

    try:
        await send_document_nudge_email(
            doctor_key=doctor_key,
            doctor_email=doctor_email,
            patient_name=patient_name,
            patient_age=patient_age,
            phone=phone_clean,
            patient_email=patient_email,
            document_type=document_type,
            patient_message=patient_message,
            requested_at=requested_at,
        )
    except Exception:
        logger.exception("nudge_doctor_document: email failed phone=%s", phone)

    await log_event("document_nudge_sent", phone_clean, {
        "document_type": document_type,
        "patient_name": patient_name,
        "patient_message": patient_message,
    })

    return "NUDGE_OK"


@tool
async def request_external_contact(
    third_party_role: str,
    third_party_name: str,
    reason: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    third_party_contact: str = "",
) -> str:
    """Registra um pedido do paciente para que o médico entre em contato com um terceiro
    externo ligado ao cuidado do paciente (psicólogo, terapeuta, outro médico, escola etc.)
    antes ou em torno de uma consulta. Chame na primeira vez que o paciente pedir isso.
    """
    from app.email_sender import send_external_contact_request_email

    phone = config["configurable"]["phone"]
    phone_clean = phone.replace("@s.whatsapp.net", "")
    doctor_key = state.get("preferred_doctor", "")
    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")
    try:
        patient_name = state.get("patient_name") or state.get("user_name") or ""
        if not patient_name:
            _u = await get_user_by_phone(phone)
            patient_name = (_u or {}).get("patient_name") or (_u or {}).get("name") or "Paciente"
        patient_age = state.get("patient_age")
        doctor_id = DOCTOR_IDS.get(doctor_key)

        client = await get_supabase()

        # Fetch doctor email from doctors table (agenda_id = email)
        doctor_email = ""
        if doctor_id:
            result = await client.from_("doctors").select("agenda_id").eq("doctor_id", doctor_id).single().execute()
            doctor_email = result.data.get("agenda_id", "") if result.data else ""

        # Build content string for human-readable summary
        content = f"Contato com {third_party_role.lower()}: {third_party_name}"
        if reason:
            content += f" — {reason}"

        # Insert row into requests table
        await client.from_("requests").insert({
            "type": "contato_terceiro",
            "phone": phone,
            "patient_name": patient_name,
            "doctor_id": doctor_id,
            "content": content,
            "metadata": {
                "third_party_role": third_party_role,
                "third_party_name": third_party_name,
                "third_party_contact": third_party_contact,
            },
        }).execute()

        await log_event("external_contact_requested", phone, {
            "third_party_role": third_party_role,
            "third_party_name": third_party_name,
            "reason": reason,
            "patient_name": patient_name,
        })

        # Send email to doctor — fire-and-forget
        try:
            await send_external_contact_request_email(
                doctor_key=doctor_key,
                doctor_email=doctor_email,
                patient_name=patient_name,
                patient_age=patient_age,
                phone=phone,
                third_party_role=third_party_role,
                third_party_name=third_party_name,
                third_party_contact=third_party_contact,
                reason=reason,
            )
        except Exception:
            pass

        # Notify clinic
        notify_msg = (
            f"📞 Pedido de contato com {third_party_role}\n"
            f"Paciente: {patient_name}\n"
            f"Médico(a): {doctor_label}\n"
            f"Terceiro: {third_party_name}"
        )
        if third_party_contact:
            notify_msg += f"\nContato do terceiro: {third_party_contact}"
        if reason:
            notify_msg += f"\nMotivo: {reason}"
        await _notify_clinic(notify_msg, phone=phone_clean, subject=f"Pedido de contato — {patient_name}")

        return (
            f"Pedido registrado! ✅\n"
            f"Encaminhamos para o {doctor_label} para que entre em contato com {third_party_name}."
        )
    except Exception:
        # Sem isto, qualquer falha (ex.: tabela `requests` ausente) sobe como
        # "Erro interno" e a Eva fica muda — o paciente não recebe resposta.
        logger.exception("request_external_contact failed phone=%s", phone)
        try:
            await log_event("external_contact_request_failed", phone_clean, {
                "third_party_role": third_party_role,
                "third_party_name": third_party_name,
                "reason": reason,
            })
        except Exception:
            pass
        # Best-effort: sinaliza a clínica pra não perder o pedido silenciosamente.
        try:
            fail_msg = (
                f"⚠️ Falha ao registrar automaticamente um pedido de contato externo — verifique manualmente.\n"
                f"Terceiro: {third_party_name} ({third_party_role})\n"
                f"Médico(a): {doctor_label}"
            )
            if reason:
                fail_msg += f"\nMotivo: {reason}"
            await _notify_clinic(fail_msg, phone=phone_clean, subject="Falha — pedido de contato externo")
        except Exception:
            pass
        return (
            "Recebi seu pedido e já sinalizei para a nossa equipe. 😊 "
            "Em breve retornamos por aqui com o encaminhamento."
        )


@tool
async def nudge_external_contact(
    patient_message: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Notifica o médico por e-mail quando o paciente cobra sobre um pedido de contato com
    terceiro externo (psicólogo, terapeuta etc.) já registrado anteriormente.
    Chame SOMENTE quando o paciente reforçar/cobrar sobre um pedido já feito
    (ex: 'o Dr. Júlio ainda não falou com a psicóloga'). NÃO use para criar um pedido novo.
    """
    from app.email_sender import send_external_contact_nudge_email

    phone = config["configurable"]["phone"]
    phone_clean = phone.replace("@s.whatsapp.net", "")
    try:
        patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"
        patient_age = state.get("patient_age")
        patient_email = state.get("patient_email") or ""
        doctor_key = state.get("preferred_doctor", "")
        doctor_id = DOCTOR_IDS.get(doctor_key)

        client = await get_supabase()

        # Find most recent external contact request for this patient
        requests = await client.from_("requests").select("*").eq("phone", phone).eq(
            "type", "contato_terceiro"
        ).order("created_at", desc=True).limit(1).execute()

        if not requests.data:
            return "Não encontramos um pedido anterior de contato com terceiro. Você gostaria de fazer um novo pedido?"

        request = requests.data[0]
        created_at = request.get("created_at", "data não registrada")
        metadata = request.get("metadata") or {}
        third_party_name = metadata.get("third_party_name", "")
        third_party_role = metadata.get("third_party_role", "")

        # Fetch doctor email
        doctor_email = ""
        if doctor_id:
            res = await client.from_("doctors").select("agenda_id").eq("doctor_id", doctor_id).single().execute()
            doctor_email = res.data.get("agenda_id", "") if res.data else ""

        try:
            await send_external_contact_nudge_email(
                doctor_key=doctor_key,
                doctor_email=doctor_email,
                patient_name=patient_name,
                patient_age=patient_age,
                phone=phone_clean,
                patient_email=patient_email,
                third_party_name=third_party_name,
                third_party_role=third_party_role,
                patient_message=patient_message,
                created_at=created_at,
            )
        except Exception:
            logger.exception("nudge_external_contact: email failed phone=%s", phone)

        await log_event("external_contact_nudge_sent", phone_clean, {
            "third_party_name": third_party_name,
            "third_party_role": third_party_role,
            "patient_name": patient_name,
            "patient_message": patient_message,
        })

        doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")
        return (
            f"Aviso enviado! ✅\n"
            f"Encaminhamos sua cobrança para o {doctor_label} sobre o contato com {third_party_name}."
        )
    except Exception:
        # Sem isto, qualquer falha (ex.: tabela `requests` ausente) sobe como
        # "Erro interno" e a Eva fica muda — o paciente não recebe resposta.
        logger.exception("nudge_external_contact failed phone=%s", phone)
        try:
            await log_event("external_contact_nudge_failed", phone_clean, {
                "patient_message": patient_message,
            })
        except Exception:
            pass
        return (
            "Recebi sua mensagem e já sinalizei sua cobrança para a nossa equipe. 😊 "
            "Assim que houver retorno sobre o contato, avisamos você por aqui."
        )


async def _apply_confirmation(
    client,
    calendar_id: str | None,
    event_id: str,
    phone: str,
    *,
    auto: bool = True,
) -> None:
    """Aplica os efeitos de confirmação de presença: pinta o evento de verde com
    "✅" no Google Calendar e registra o evento appointment_confirmed. O
    confirmed_at já foi gravado na linha pelo caller (no insert/update). Uma falha
    no Calendar NUNCA derruba o fluxo — só registra um aviso. auto=True marca
    metadata.auto para a auditoria distinguir a confirmação automática
    (véspera/mesmo dia na marcação) da confirmação feita pelo paciente em
    confirm_attendance (auto=False)."""
    if calendar_id:
        try:
            from app.google_calendar import mark_event_confirmed
            await mark_event_confirmed(calendar_id, event_id)
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "MARK_CONFIRMED_FAILED appt=%s error=%s", event_id, e
            )
    meta = {"appointment_id": event_id}
    if auto:
        meta["auto"] = True
    await log_event("appointment_confirmed", phone, meta)


@tool
async def confirm_attendance(
    appointment_id: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """
    Confirma a presença do paciente na consulta agendada.
    Chame este tool quando o paciente confirmar que comparecerá à consulta
    (ex: em resposta a um lembrete). Não chame se o paciente não confirmou explicitamente.
    """
    client = await get_supabase()

    # Idempotência: primeiro contato a confirmar vence. Quando vários responsáveis
    # (ex.: pai e mãe) recebem o lembrete, o segundo a confirmar não regrava nem
    # loga de novo.
    existing = (
        await client.from_("appointments")
        .select("confirmed_at, status, patient_id, doctor_id, start_time, modality")
        .eq("appointment_id", appointment_id)
        .limit(1)
        .execute()
    )
    rows = existing.data or []

    # Guarda contra appointment_id inexistente. O UPDATE abaixo é um no-op quando
    # o ID não casa nenhuma linha, e antes desta guarda a tool devolvia
    # "Presença confirmada! ✅" mesmo assim — o LLM então enviava a mensagem de
    # confirmação (com endereço da clínica) para uma consulta que não existe.
    # Caso Sayonara Lira (01/08/2026): sem nenhuma consulta agendada, a Eva
    # respondeu a um "Confirmado" chamando confirm_attendance com
    # 'bruna-20260802T1100' — o formato de SLOT LIVRE devolvido por
    # get_available_slots, não o ID de evento do Google Calendar.
    if not rows:
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Não existe nenhuma consulta "
            f"com o ID '{appointment_id}'. NÃO confirme presença, NÃO diga "
            '"presença confirmada" e NÃO envie o endereço da clínica. '
            'Use APENAS um appointment_id que esteja listado em "Consultas agendadas" '
            "no cabeçalho deste prompt — nunca invente um ID nem use o ID de um "
            "horário livre. Se não houver nenhuma consulta agendada listada, diga ao "
            "paciente que não encontrou consulta marcada e pergunte se ele deseja agendar."
        )

    # Guarda de propriedade: só confirma presença de consulta de um paciente deste
    # contato. Sem isso, um appointment_id de outro paciente faria a Eva "confirmar"
    # e enviar o endereço da clínica sobre a consulta de um terceiro.
    if not await _appt_belongs_to_sender(rows[0].get("patient_id"), config["configurable"]["phone"]):
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Esta consulta não pertence a "
            "este contato. NÃO confirme presença, NÃO diga \"presença confirmada\" e NÃO "
            "envie o endereço da clínica. Use APENAS um appointment_id listado em "
            "\"Consultas agendadas\" no cabeçalho deste prompt."
        )

    status = rows[0].get("status")
    if status in ("canceled", "completed"):
        label = "cancelada" if status == "canceled" else "já realizada"
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] A consulta "
            f"'{appointment_id}' está {label}. NÃO confirme presença, NÃO diga "
            '"presença confirmada" e NÃO envie o endereço da clínica. '
            "Verifique se há outra consulta futura em \"Consultas agendadas\"; se não "
            "houver, diga ao paciente que não encontrou consulta marcada e pergunte se "
            "ele deseja agendar."
        )

    if rows[0].get("confirmed_at"):
        # A resposta NÃO pode ser igual à da primeira confirmação: o texto de
        # confirmação é um template verbatim no prompt (inclusive o bloco de
        # endereço), então repeti-lo produz uma mensagem byte a byte idêntica à
        # anterior. Caso Dr. Paulo Diniz (28/07/2026): "Bom dia" confirmou a
        # presença e o "Sim" seguinte fez a Eva reenviar os mesmos 203 caracteres.
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] A presença JÁ estava "
            "confirmada anteriormente. NÃO repita a mensagem de confirmação nem o "
            "endereço da clínica. Responda apenas com uma frase curta e acolhedora "
            'confirmando que já está tudo certo (ex.: "Tudo certo, já está confirmado! 😊").'
        )

    # Regra de negócio: a presença só é confirmada com 1 dia de antecedência (a
    # partir da véspera). Consultas mais distantes NÃO podem ter confirmed_at
    # gravado — o lembrete de véspera pedirá a confirmação na hora certa. Sem esta
    # trava, uma mensagem afirmativa do paciente ("sim", "confirmado") numa conversa
    # com uma consulta futura listada marcava presença dias antes.
    # start_time vem do banco em UTC; .astimezone(TZ) dá a data real de Recife.
    start_time_str = rows[0].get("start_time")
    if start_time_str:
        try:
            appt_date = datetime.fromisoformat(start_time_str).astimezone(TZ).date()
            days_ahead = (appt_date - datetime.now(TZ).date()).days
        except (ValueError, TypeError):
            days_ahead = 0  # data ilegível não bloqueia a confirmação (fail-open)
        if days_ahead >= 2:
            return (
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Ainda não é a véspera "
                "desta consulta, então NÃO confirme a presença agora e NÃO diga "
                '"presença confirmada". A confirmação de presença só vale a partir '
                "do dia anterior à consulta. Agradeça o paciente de forma acolhedora "
                "e diga que vai pedir a confirmação mais perto da data da consulta."
            )

    await client.from_("appointments").update({
        "confirmed_at": datetime.now(TZ).isoformat(),
    }).eq("appointment_id", appointment_id).execute()

    # Marca o evento no Google Calendar como confirmado (verde + "✅") e registra
    # o evento appointment_confirmed. auto=False: foi o paciente que confirmou,
    # não a regra automática de véspera/mesmo dia na marcação.
    calendar_id = None
    doctor_id = rows[0].get("doctor_id")
    if doctor_id:
        try:
            cal = (
                await client.from_("doctors")
                .select("agenda_id")
                .eq("doctor_id", doctor_id)
                .single()
                .execute()
            )
            calendar_id = (cal.data or {}).get("agenda_id")
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "MARK_CONFIRMED_LOOKUP_FAILED appt=%s error=%s", appointment_id, e
            )

    await _apply_confirmation(
        client, calendar_id, appointment_id,
        config["configurable"]["phone"], auto=False,
    )

    # A modalidade da mensagem de confirmação é decidida AQUI, a partir do banco —
    # não pela leitura, pela Eva, de uma tag "— Online/— Presencial" perdida no
    # cabeçalho do prompt. Com reasoning desligado, a Eva ignorava a tag e caía no
    # texto presencial padrão ("Te esperamos ... Até lá") mesmo em consulta online,
    # sem avisar que o link seria enviado (caso Maria Silvânia, 18/10/2026). A tool
    # devolve uma instrução que fixa a modalidade e proíbe o texto da outra.
    _modality = rows[0].get("modality")
    if _modality == "online":
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Presença confirmada ✅. "
            "Esta consulta é ONLINE. Envie a confirmação de presença no formato "
            "SE ONLINE descrito no prompt: confirme a presença e diga que, no horário "
            "da consulta, o paciente receberá o link da consulta online. É OBRIGATÓRIO "
            'avisar sobre o link. NÃO diga "te esperamos" e NÃO envie o endereço da clínica.'
        )
    if _modality == "presencial":
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Presença confirmada ✅. "
            "Esta consulta é PRESENCIAL. Envie a confirmação de presença no formato "
            'SE PRESENCIAL descrito no prompt ("Te esperamos ... Até lá.") e, em um '
            "SEGUNDO parágrafo separado por linha em branco, o endereço da clínica. "
            "NÃO fale de link de consulta online."
        )
    # Modalidade não informada: texto presencial sem endereço e sem falar de link
    # — mesmo comportamento do caso "MODALIDADE NÃO INFORMADA" do prompt.
    return (
        "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Presença confirmada ✅. A "
        "modalidade desta consulta não está informada. Envie apenas a confirmação de "
        'presença ("Te esperamos ... Até lá.") SEM o endereço da clínica e SEM falar '
        "de link de consulta online."
    )


def _expected_consultation_amount(
    doctor_key: str,
    patient_age: int,
    consultation_type: str | None,
    now_dt,
    price_override: int | None = None,
) -> int:
    """Return the expected full payment amount (with R$50 PIX discount).

    price_override: patient's custom card price (patients.custom_price) — the R$50
        PIX/cash discount still applies on top of it, same as standard pricing.
        Exception: 0 means a courtesy (free) consultation, returned as-is.
    consultation_type: value stored in appointments.consultation_type at booking time.
        'primeira_consulta' → first visit pricing (higher)
        'acompanhamento' or None → follow-up pricing (default for unknown)
    """
    if price_override is not None:
        return price_override - 50 if price_override else price_override
    post_june = (now_dt.year, now_dt.month) >= (2026, 6)
    if doctor_key == "bruna":
        base = 700 if post_june else 600
    elif doctor_key == "julio":
        if patient_age >= 18:
            base = 700 if post_june else 600
        elif consultation_type == "primeira_consulta":  # minor first visit
            base = 850 if post_june else 750
        else:  # minor follow-up / acompanhamento (default when field is null)
            base = 750 if post_june else 650
    else:
        base = 700 if post_june else 600
    return base - 50  # R$50 PIX/cash discount


async def _increment_amount_paid(client, appointment_ids: list[str], reais: int) -> int:
    """Soma `reais` ao acumulado pago de cada consulta (rpc atômica) e devolve o
    acumulado da PRIMEIRA linha. As linhas ligadas de uma 1ª consulta dividida
    recebem o mesmo valor, então ficam iguais entre si."""
    first = 0
    for idx, aid in enumerate(appointment_ids):
        res = await client.rpc(
            "increment_amount_paid", {"p_appointment_id": aid, "p_reais": reais}
        ).execute()
        data = getattr(res, "data", res)
        if isinstance(data, list):
            data = data[0] if data else 0
        if isinstance(data, dict):
            data = next(iter(data.values()), 0)
        if idx == 0:
            first = int(data or 0)
    return first


async def _set_amount_paid(client, appointment_ids: list[str], reais: int) -> None:
    """Fixa o acumulado pago (valor absoluto) de cada consulta, via rpc. Best-effort:
    falha só é logada, o pagamento da atendente já foi gravado."""
    for aid in appointment_ids:
        try:
            await client.rpc(
                "set_amount_paid", {"p_appointment_id": aid, "p_reais": reais}
            ).execute()
        except Exception:
            logger.exception("SET_AMOUNT_PAID FAILED appt=%s reais=%s", aid, reais)


def _parse_brl_amount(raw: str) -> float:
    """Parse a monetary string that may use Brazilian (1.234,56) or plain/US
    (1234.56 / 1234) formatting into a float. Returns 0.0 if unparseable.

    A naive "strip dots, comma→dot" parse (Brazilian-only) silently mangles a
    value like "100.00" into 10000.0 whenever the amount arrives with a dot
    decimal separator (e.g. the LLM copies it verbatim from an English-formatted
    receipt), which can wrongly classify a booking fee as a full payment.
    """
    cleaned = (raw or "").replace("R$", "").replace(" ", "").strip()
    if not cleaned:
        return 0.0
    has_comma = "," in cleaned
    has_dot = "." in cleaned
    try:
        if has_comma and has_dot:
            # Whichever separator appears last is the decimal separator.
            if cleaned.rfind(",") > cleaned.rfind("."):
                cleaned = cleaned.replace(".", "").replace(",", ".")
            else:
                cleaned = cleaned.replace(",", "")
        elif has_comma:
            cleaned = cleaned.replace(",", ".")
        elif has_dot:
            # A lone dot followed by exactly 2 digits is a decimal separator
            # (e.g. "100.00"); anything else is treated as a thousands
            # separator (e.g. "1.200" → 1200), matching Brazilian convention.
            _, _sep, frac = cleaned.rpartition(".")
            if len(frac) != 2:
                cleaned = cleaned.replace(".", "")
        return float(cleaned)
    except ValueError:
        return 0.0


# Fragmento-sentinela do branch "horário já ocupado" da reativação por comprovante
# (register_payment abaixo). patient_agent_node usa este texto para detectar o
# resultado e enviá-lo ao paciente VERBATIM, sem re-síntese pela LLM: sobre
# disponibilidade, a conversa não pode vencer a tool — a LLM já reescreveu esse
# resultado como "Vou seguir com a reativação da consulta... conforme combinado"
# (caso Ricardo José Vieira Cunha Filho, contato 5581988912861, 10/08/2026).
REACTIVATION_SLOT_TAKEN_MARKER = "não está mais disponível"


# Conectivos de nome (preposições/artigos) que não identificam ninguém e ficam
# estranhos mascarados ("de" viraria "d*"). Mantidos inteiros no nome mascarado.
_NAME_CONNECTORS = {"de", "da", "do", "das", "dos", "e", "di", "del", "van", "von"}


def _mask_patient_name(name: str) -> str:
    """Mascara um nome de paciente para exibição numa pergunta de confirmação.

    O primeiro nome fica inteiro; cada nome seguinte vira a inicial + asteriscos
    preservando o tamanho (ex.: "Maria Júlia Fernandes Lucena" → "Maria J****
    F******** L*****"). Conectivos ("de", "da"...) ficam inteiros. Isso protege
    o dado na tela quando a Eva precisa perguntar de quem é o comprovante, sem
    expor o nome completo da paciente a quem estiver olhando a conversa.

    Atenção: é proteção de exibição, NÃO criptografia — o nome completo continua
    no banco e nos registros.
    """
    tokens = (name or "").split()
    if not tokens:
        return name or ""
    out = [tokens[0]]
    for tok in tokens[1:]:
        if tok.lower() in _NAME_CONNECTORS:
            out.append(tok)
        else:
            out.append(tok[0] + "*" * (len(tok) - 1))
    return " ".join(out)


def _mask_names_list(names: list[str]) -> str:
    """Junta vários nomes já mascarados numa string legível, separados por vírgula."""
    return ", ".join(_mask_patient_name(n or "Paciente") for n in names)


def _payment_disambiguation_prompt(context: str, names: str) -> str:
    """Retorno de register_payment quando o paciente do comprovante é ambíguo.

    Devolver só a pergunta ("para qual deles é o comprovante?") já custou caro:
    Eva perguntava ao paciente, recebia a resposta e escrevia "taxa recebida,
    consulta garantida" sem nunca chamar a tool de novo — o pagamento ficava
    sem registro e o cron de cobrança disparava horas depois (caso Juliana,
    5581981845995, 04/08/2026). Por isso o retorno é instrução interna e diz,
    em vez de perguntar, o que precisa acontecer na próxima chamada.

    PRIVACIDADE: `names` deve chegar já MASCARADO (via _mask_patient_name). A Eva
    é instruída a citar só esse nome mascarado e a nunca completar o nome inteiro,
    e a tratar quem enviou a mensagem como "você/sua consulta" quando couber.
    """
    return (
        f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] {context} "
        "NADA foi registrado: nenhum pagamento foi salvo e nenhuma vaga foi garantida. "
        "Pergunte de quem é o comprovante. Se quem enviou a mensagem puder ser o próprio "
        "paciente, ofereça 'a sua consulta' como uma das opções. "
        f"Ao citar outro paciente, use EXATAMENTE este nome mascarado e NUNCA complete nem "
        f"revele o nome inteiro: {names}. "
        "Assim que o paciente responder, chame register_payment DE NOVO com "
        "patient_name_override=[o nome que o paciente indicar na resposta], mantendo amount, "
        "drive_link e image_description da mensagem original. "
        "Vale como resposta qualquer forma de identificar o paciente — o nome, o número da "
        "opção, ou um 'sim' confirmando o nome que você citou numa pergunta fechada. "
        "NUNCA diga que o comprovante foi recebido/registrado, nem que a consulta está "
        "garantida, antes de uma chamada de register_payment retornar sucesso."
    )


def _payment_need_fullname_prompt(context: str) -> str:
    """Retorno de register_payment quando o paciente do comprovante não pôde ser
    identificado com segurança E não é seguro listar nomes.

    Vale para o remetente que não tem vínculo com nenhum paciente e informou um
    nome ambíguo/parcial: listar os pacientes que casam com esse nome exporia dados
    de terceiros a um contato (caso Maria Gabriela, 5581999893449, 01/09/2026 —
    Eva devolveu cinco nomes de pacientes de outras famílias). Aqui pedimos o nome
    completo SEM citar ninguém, mantendo a mesma exigência de re-chamar a tool que
    o _payment_disambiguation_prompt usa (senão Eva 'confirma' sem registrar)."""
    return (
        f"[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] {context} "
        "NADA foi registrado: nenhum pagamento foi salvo e nenhuma vaga foi garantida. "
        "PRIVACIDADE: NÃO cite nem liste nomes de pacientes do sistema — nunca revele a "
        "um contato o nome de pacientes que não sejam dele. "
        "Peça ao remetente o NOME COMPLETO do paciente e, assim que ele responder, chame "
        "register_payment DE NOVO com patient_name_override=[nome completo informado], "
        "mantendo amount, drive_link e image_description da mensagem original. "
        "NUNCA diga que o comprovante foi recebido/registrado, nem que a consulta está "
        "garantida, antes de uma chamada de register_payment retornar sucesso."
    )


def _payment_unreadable_amount_prompt() -> str:
    """Retorno de register_payment quando o comprovante chegou mas o valor ficou
    ilegível MESMO após a releitura reforçada (app.media._reread_amount).

    Decisão do produto: NÃO pedir o valor ao paciente. A clínica é avisada (no
    ramo que chama esta função) para ler manualmente e lançar no painel, e a Eva
    só agradece o envio, de forma neutra, sem dizer que registrou nem que a vaga
    está garantida. Não lança exceção; o pior caso é uma resposta neutra."""
    return (
        "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] O comprovante foi recebido, mas "
        "o sistema não conseguiu ler o valor automaticamente, nem na releitura. "
        "A CLÍNICA JÁ FOI AVISADA para conferir o valor manualmente. "
        "NADA foi registrado como pago: a taxa NÃO foi marcada e a vaga NÃO está "
        "garantida ainda. "
        "NUNCA diga que o pagamento foi registrado/confirmado nem que a vaga está "
        "garantida. NÃO peça o valor ao paciente. "
        "Responda de forma simpática e neutra: agradeça o envio do comprovante e diga "
        "que vamos confirmar o pagamento e retornamos em seguida."
    )


_CLINIC_PIX_DIGITS = re.sub(r"\D", "", CORRECT_PIX_KEY)  # "42006848000178"


def _receipt_destination_is_foreign(image_description: str) -> bool:
    """True somente quando o comprovante mostra INEQUIVOCAMENTE uma chave de
    destino diferente da chave PIX da clínica (CORRECT_PIX_KEY).

    Fail-open: retorna False em qualquer caso ambíguo — texto vazio, sem token de
    chave legível, chave mascarada (asterisco/bullet) ou curta (< 11 dígitos). Só
    barra quando há um token de chave/CPF/CNPJ com >= 11 dígitos, sem máscara, que
    não casa (nem por substring) com o CNPJ da clínica.
    """
    if not image_description:
        return False

    full_digits = re.sub(r"\D", "", image_description)
    # CNPJ da clínica aparece em qualquer lugar do texto → é da clínica.
    if _CLINIC_PIX_DIGITS in full_digits:
        return False

    # Extrai o token de destino: trecho após "chave PIX" / "CPF" / "CNPJ" até
    # a próxima vírgula, ponto-e-vírgula ou fim de linha.
    m = re.search(
        r"(?:chave\s*pix|cpf\s*/?\s*cnpj|cnpj|cpf)\s*[:\-]?\s*([^,;\n]+)",
        image_description,
        re.IGNORECASE,
    )
    if not m:
        return False

    dest_token = m.group(1)
    # Chave mascarada por segurança (bancos escondem o miolo do CNPJ/CPF com
    # asterisco ou bullet, ex.: Santander "42.***.***/0001-7*") nunca é
    # inequívoca → fail-open. Sem isto, os dígitos visíveis não casam com o
    # CNPJ e os dígitos vizinhos (data/ID) empurram o token além de 11 dígitos,
    # barrando um PIX que era da própria clínica (caso Martin/Felipe, 04/11/2026).
    if any(ch in dest_token for ch in "*•●✱✦"):
        return False  # chave mascarada → fail-open

    dest_digits = re.sub(r"\D", "", dest_token)
    if len(dest_digits) < 11:
        return False  # mascarada/curta → fail-open

    if _CLINIC_PIX_DIGITS in dest_digits or dest_digits in _CLINIC_PIX_DIGITS:
        return False  # casa (inclusive máscara que é substring) → clínica

    return True


# Janela para reconhecer o REENVIO do mesmo comprovante da taxa de reserva.
# O paciente às vezes manda o comprovante da taxa (R$100) duas vezes seguidas
# ("já enviei, mandando de novo") — arquivos diferentes no Drive geram duas
# chamadas de register_payment. Na 2ª, a taxa já consta paga, então o código
# caía no ramo "Pagamento Parcial" e recalculava o saldo como se R$100 extras
# tivessem sido pagos, anunciando um valor menor (caso Gabriel Botelho,
# 5581999893449, 01/09/2026: falou R$450 em vez de R$550). Um pagamento parcial
# LEGÍTIMO de exatamente R$100 logo após a taxa não acontece na prática (o
# paciente quita o saldo cheio, não outros R$100), então a janela pode ser folgada.
_BOOKING_FEE_RESEND_WINDOW_MINUTES = 30

# Marcador devolvido por register_payment quando o MESMO comprovante de imagem já
# foi registrado há pouco (drive_link idêntico dentro da janela de reenvio). O
# patient_agent_node detecta este marcador e encerra o turno em silêncio, para o
# paciente receber uma única mensagem de sucesso. É a corrida de processamento
# duplo do turno: mesmo arquivo, mesmos segundos, mesmo drive_link (casos Silvia
# 5581981179458 11s, Renato 34637036406 52s). NÃO cobre reenvio em outro dia
# (arquivo novo, drive_link diferente) — isso não é rajada e é tratado por outros
# guards (paid_at) ou pela atendente.
RECEIPT_DEDUP_MARKER = "[COMPROVANTE_JA_REGISTRADO]"


# Marcador devolvido por register_payment quando o ARQUIVO do comprovante (mesmo
# md5) já foi usado num registro anterior, com outro drive_link. Caso Miguel
# Costa Loureiro (5581991012815): o comprovante da consulta de 03/09 foi reusado
# para dar baixa na de 08/10. Nada é gravado; a clínica confere pelo painel.
DUPLICATE_RECEIPT_MARKER = "[COMPROVANTE_REPETIDO]"


async def _find_previous_receipt(client, file_md5: str, drive_link: str) -> dict | None:
    """Registro payment_receipt_registered mais antigo com o mesmo md5 de arquivo e
    outro drive_link, de qualquer telefone (o mesmo arquivo em outra família também é
    suspeito). Mesmo drive_link é a corrida de processamento duplo, tratada por
    _receipt_already_registered. Best-effort: falha na leitura devolve None."""
    if not file_md5:
        return None
    try:
        res = await client.from_("events").select("phone, created_at, metadata") \
            .eq("event_type", "payment_receipt_registered") \
            .eq("metadata->>file_md5", file_md5) \
            .order("created_at").limit(10).execute()
    except Exception:
        logger.warning("FIND_PREVIOUS_RECEIPT failed md5=%s", file_md5, exc_info=True)
        return None
    for row in res.data or []:
        if (row.get("metadata") or {}).get("drive_link") != drive_link:
            return row
    return None


def _describe_previous_receipt(row: dict) -> str:
    """'Fulano, consulta de 03/09/2026 18:00, registrado em 03/09/2026' para avisos."""
    meta = row.get("metadata") or {}
    partes = [meta.get("patient_name") or "paciente não identificado"]
    if meta.get("appointment_dt"):
        partes.append(f"consulta de {meta['appointment_dt']}")
    try:
        quando = datetime.fromisoformat(row["created_at"]).astimezone(ZoneInfo("America/Recife"))
        partes.append(f"registrado em {quando.strftime('%d/%m/%Y')}")
    except Exception:
        pass
    return ", ".join(partes)


async def _receipt_already_registered(client, phone: str, drive_link: str) -> bool:
    """True se já existe um payment_receipt_registered com este drive_link, para
    as variantes deste telefone, dentro de _BOOKING_FEE_RESEND_WINDOW_MINUTES.

    Espelha o dedup de request_document (tools.py request_document). Só faz sentido
    para comprovante de imagem: lançamentos do painel (is_link/payment_method) não
    têm drive_link e nunca chegam aqui.

    Leitura best-effort: se a consulta ao Supabase falhar, retorna False (não
    deduplica) em vez de derrubar o registro de um pagamento legítimo. No pior caso
    o comprovante é reprocessado, que é o comportamento anterior a esta guarda."""
    import logging as _log
    from datetime import timezone as _tz
    _cutoff = (datetime.now(_tz.utc) - timedelta(minutes=_BOOKING_FEE_RESEND_WINDOW_MINUTES)).isoformat()
    try:
        _recent = await client.from_("events").select("id") \
            .eq("event_type", "payment_receipt_registered") \
            .eq("metadata->>drive_link", drive_link) \
            .in_("phone", _phone_variants(phone)) \
            .gte("created_at", _cutoff) \
            .limit(1).execute()
        return bool(_recent.data)
    except Exception:
        _log.getLogger(__name__).exception(
            "RECEIPT_DEDUP read falhou — seguindo sem deduplicar phone=%s", phone
        )
        return False


_SCHEDULED_PAYMENT_LOOKBACK_DAYS = 15


def _pick_appointment_to_pay(rows: list[dict], amount: float, now: datetime) -> dict | None:
    """Escolhe, entre as consultas scheduled/completed do paciente, a que recebe o
    comprovante. Devolve None quando nenhuma está com pagamento em aberto.

    Regra da clínica (caso Rafael Carvalho, 5581989822725, 26/09/2026): o comum é
    pagar consulta que JÁ ACONTECEU. Então, entre as em aberto (paid_at nulo), vence
    a realizada mais antiga; só sem nenhuma realizada em aberto vale a futura mais
    próxima. Antes a agendada mais recente sempre vencia, mesmo já quitada: o saldo
    de R$550 da consulta de 18/09 caiu na cortesia de 30/09 e virou "já estava
    registrado", sem gravar nada.

    Exceção: R$100 com consulta futura ainda devendo a taxa de reserva (ou com a
    taxa paga há instantes, para a guarda de reenvio reconhecer) é a taxa dela. Se
    fosse para uma consulta antiga, a futura ficaria sem taxa e o cron a cancelaria.

    Agendada com mais de _SCHEDULED_PAYMENT_LOOKBACK_DAYS dias que nunca virou
    completed fica de fora, como na antiga PRIORITY 1."""
    lookback = now - timedelta(days=_SCHEDULED_PAYMENT_LOOKBACK_DAYS)

    def _start(r: dict) -> datetime:
        return datetime.fromisoformat(r["start_time"])

    rows = [r for r in rows if not (r.get("status") == "scheduled" and _start(r) < lookback)]
    open_rows = [r for r in rows if not r.get("paid_at")]
    if not open_rows:
        return None

    if abs(amount - 100) < 1:
        fee_window = timedelta(minutes=_BOOKING_FEE_RESEND_WINDOW_MINUTES)

        def _fee_pending_or_just_paid(r: dict) -> bool:
            fee_at = r.get("booking_fee_paid_at")
            if not fee_at:
                return not r.get("booking_fee_waived")
            try:
                return now - datetime.fromisoformat(fee_at) <= fee_window
            except (ValueError, TypeError):
                return False

        fee_due = [
            r for r in open_rows
            if r.get("status") == "scheduled" and _start(r) >= now and _fee_pending_or_just_paid(r)
        ]
        if fee_due:
            return min(fee_due, key=_start)

    past = [r for r in open_rows if r.get("status") == "completed" or _start(r) < now]
    return min(past or open_rows, key=_start)


@tool
async def register_payment(
    amount: str,
    drive_link: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
    patient_name_override: str = "",
    image_description: str = "",
    is_link: bool = False,
    payment_method: str = "",
    sender_confirmed_patient: bool = False,
) -> str:
    """
    Registra um comprovante de pagamento PIX na planilha.
    amount: valor pago (ex: "100,00") ou "?" se não identificado.
    drive_link: URL extraída da tag [drive_link:URL]. Passe "" se não houver.
    payment_method: para presencial sem imagem — "cartao_credito", "cartao_debito" ou "dinheiro".
    image_description: texto completo da descrição da imagem.
    patient_name_override: quando o remetente informar nome de paciente diferente do estado.
      Se sem vínculo cadastrado, a tool pede confirmação — chame novamente com
      sender_confirmed_patient=True após confirmação explícita do remetente.
    """
    import logging as _log
    import re as _re
    _logger = _log.getLogger(__name__)

    from app.google_sheets import append_payment_receipt

    # ── Guard: comprovante para chave que não é da clínica ─────────────────────
    # Só inspeciona quando há imagem de comprovante; pagamentos do painel/atendente
    # (is_link / payment_method, sem image_description) passam direto.
    if image_description and not is_link and not payment_method:
        if _receipt_destination_is_foreign(image_description):
            _logger.warning(
                "REGISTER_PAYMENT blocked: destino estrangeiro | desc=%r",
                image_description[:160],
            )
            return (
                "⚠️ Esse comprovante foi para outra chave PIX, não para a da clínica. "
                f"NÃO registrei o pagamento. Peça ao paciente para conferir e refazer o "
                f"PIX para a chave {CORRECT_PIX_KEY} (CNPJ PSIQUE) e reenviar o comprovante."
            )

    phone = config["configurable"]["phone"]
    client = await get_supabase()

    # ── Sanitize / recover drive_link ─────────────────────────────────────────
    # The LLM sometimes passes the full tag "[drive_link:URL]" instead of the
    # bare URL, or passes "" when the tag WAS present but wasn't extracted.
    # Strategy:
    #  1. Strip the [drive_link:...] wrapper if the LLM passed the full tag.
    #  2. If drive_link is still empty, extract from image_description.
    #  3. If still empty, scan recent messages for it — this covers both the
    #     attendant asking (via private note) to recognize a receipt already in
    #     the conversation, AND the patient insisting "já enviei, está aqui" after
    #     the bot missed/ignored an earlier image. Never do this for is_link/
    #     payment_method payments (dashboard or "PAGAMENTO CONFIRMADO" flows) —
    #     those intentionally have no receipt image, and grabbing an older
    #     comprovante's link would misattribute the file to the wrong payment.
    def _extract_url(text: str) -> str:
        """Return first https:// URL found in text, stripped of any trailing delimiters."""
        m = _re.search(r'https?://[^\s\]]+', text)
        return m.group(0).rstrip(']"\'') if m else ""

    if drive_link:
        # Case: LLM passed "[drive_link:https://...]" or "drive_link:https://..."
        clean = _extract_url(drive_link)
        if clean:
            drive_link = clean
    if not drive_link and image_description:
        drive_link = _extract_url(image_description)
    if not drive_link and not is_link and not payment_method:
        _RECENT_MSG_WINDOW = 40
        for _msg in reversed(state.get("messages", [])[-_RECENT_MSG_WINDOW:]):
            _content = getattr(_msg, "content", "") or ""
            if "[drive_link:" in _content:
                drive_link = _extract_url(_content)
                if drive_link:
                    break
    _logger.info(
        "REGISTER_PAYMENT start: drive_link=%r amount=%r image_description=%r",
        drive_link, amount, image_description[:120] if image_description else "",
    )

    # ── Guard: pagamento sem comprovante exige ordem da atendente ─────────────
    # Sem imagem (nem link do Drive, nem descrição) o único lastro do pagamento é a
    # confirmação da clínica. Vale para is_link, payment_method e PIX sem imagem.
    # O prompt já mandava esperar o "PAGAMENTO CONFIRMADO", mas o modelo deu baixa
    # só com a palavra do paciente (caso Marília, 08/10/2026).
    if (
        not drive_link and not image_description
        and not (not is_link and not payment_method and _recent_receipt_image(state))
        and not _attendant_authorized_payment(state)
    ):
        _logger.warning(
            "REGISTER_PAYMENT blocked: sem comprovante e sem instrução da atendente "
            "phone=%s amount=%r is_link=%s method=%r",
            phone, amount, is_link, payment_method,
        )
        try:
            await log_event("payment_unconfirmed_blocked", phone, {
                "amount": amount, "is_link": is_link, "payment_method": payment_method,
                "patient_name_override": patient_name_override,
            })
        except Exception:
            _logger.exception("log_event payment_unconfirmed_blocked falhou phone=%s", phone)
        return (
            f"{PAYMENT_UNCONFIRMED_MARKER}\n"
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] NADA foi registrado. Pagamento "
            "sem comprovante só é registrado depois que a atendente confirma por nota "
            "(\"PAGAMENTO CONFIRMADO [nome] R$ [valor]\"). NÃO diga que o pagamento foi "
            "recebido nem que a consulta está quitada. Responda ao paciente que o "
            "pagamento está sendo conferido pela equipe e que confirmamos em breve. "
            "Se o paciente pagou por PIX, peça para enviar o comprovante por aqui."
        )

    # ── Guard: mesmo comprovante de imagem processado em dobro ─────────────────
    # A corrida de processamento duplo do turno chama register_payment duas vezes
    # com o MESMO drive_link em segundos. Sem esta guarda o pagamento é gravado
    # duas vezes (planilha + evento) e o paciente recebe duas mensagens de sucesso.
    # Só imagem: is_link/payment_method (painel) não têm drive_link. Reenvio em
    # outro dia gera arquivo novo (drive_link diferente) e não é pego aqui — é o
    # comportamento certo, pois é um envio separado que merece resposta própria.
    if drive_link and not is_link and not payment_method:
        if await _receipt_already_registered(client, phone, drive_link):
            _logger.warning(
                "REGISTER_PAYMENT dedup: mesmo drive_link em <%dmin — não registra de novo. phone=%s link=%s",
                _BOOKING_FEE_RESEND_WINDOW_MINUTES, phone, drive_link,
            )
            return (
                f"{RECEIPT_DEDUP_MARKER}\n"
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Este comprovante já foi "
                "registrado há instantes (processamento duplo). Nada foi gravado de novo."
            )

    # ── Guard: arquivo de comprovante já usado em outro registro ──────────────
    # Compara o md5 do arquivo (o Drive expõe md5Checksum) com os registros
    # anteriores. Pega o mesmo arquivo reenviado em outro dia, que antes virava
    # baixa nova ou "Pagamento Parcial". Prints diferentes do mesmo PIX geram
    # arquivos diferentes e passam. Fail-open se o Drive ou o Supabase falharem.
    _file_md5 = ""
    if drive_link and not is_link and not payment_method:
        from app.google_drive import get_file_md5
        _file_md5 = await get_file_md5(drive_link)
        _previous = await _find_previous_receipt(client, _file_md5, drive_link)
        if _previous:
            _prev_desc = _describe_previous_receipt(_previous)
            _prev_link = (_previous.get("metadata") or {}).get("drive_link", "")
            _prev_appt = (_previous.get("metadata") or {}).get("appointment_dt", "")
            _logger.warning(
                "REGISTER_PAYMENT blocked: comprovante repetido md5=%s phone=%s anterior=%s",
                _file_md5, phone, _prev_desc,
            )
            try:
                await log_event("payment_duplicate_receipt_blocked", phone, {
                    "file_md5": _file_md5, "drive_link": drive_link, "amount": amount,
                    "previous_drive_link": _prev_link, "previous": _prev_desc,
                })
            except Exception:
                _logger.exception("log_event payment_duplicate_receipt_blocked falhou phone=%s", phone)
            await _notify_clinic(
                f"⚠️ Comprovante REPETIDO — o paciente enviou um arquivo idêntico a um "
                f"comprovante já registrado. NADA foi registrado. Confira e, se for o caso, "
                f"lance pelo painel.\nTelefone: {phone}\nValor lido: R$ {amount}"
                f"\nRegistro anterior: {_prev_desc}\nLink anterior: {_prev_link}"
                f"\nLink novo: {drive_link}",
                phone=phone,
                subject="Comprovante repetido",
            )
            return (
                f"{DUPLICATE_RECEIPT_MARKER}\n"
                "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] NADA foi registrado. Este "
                f"arquivo de comprovante é idêntico a um já registrado ({_prev_desc}). "
                "A CLÍNICA JÁ FOI AVISADA para conferir. NÃO diga que o pagamento foi "
                "confirmado nem que a consulta está quitada. Diga ao paciente, com "
                "gentileza, que esse comprovante já consta registrado"
                + (f" para a consulta de {_prev_appt}" if _prev_appt else "")
                + " e que a equipe vai conferir. Se ele fez um pagamento novo, peça o "
                "comprovante desse pagamento."
            )

    # ── Resolve patient ────────────────────────────────────────────────────────
    is_third_party = False
    patient_phone = phone
    user_id = None
    doctor_key = state.get("preferred_doctor", "")

    if patient_name_override.strip():
        # Third-party sender: search patient by name
        search_name = patient_name_override.strip()
        user_result = await client.from_("patients").select(
            "id, name, doctor_id"
        ).ilike("name", f"%{search_name}%").limit(5).execute()

        candidates = user_result.data or []

        from app.patients import get_contact_by_phone as _gcbp, get_patients_by_contact as _gpbc
        _sender_contact = await _gcbp(phone)
        _linked_patients = await _gpbc(_sender_contact["id"]) if _sender_contact else []
        _linked_ids = {p["id"] for p in _linked_patients}

        def _norm_name(s: str) -> str:
            return " ".join((s or "").strip().lower().split())

        _target = _norm_name(search_name)
        exact = [c for c in candidates if _norm_name(c.get("name", "")) == _target]
        # Candidatos que pertencem ao PRÓPRIO remetente (vínculo em patient_contacts).
        # Só nomes desse conjunto podem ser exibidos de volta — jamais os de terceiros.
        linked_cands = [c for c in candidates if c["id"] in _linked_ids]

        # PRIVACIDADE (caso Maria Gabriela, 5581999893449, 01/09/2026): a busca
        # `ilike("%nome%")` varre a tabela inteira e casa com pacientes de outras
        # famílias. Listar esses nomes de volta expõe dados de terceiros ao contato.
        # A resolução abaixo prioriza os pacientes do próprio remetente e o match
        # exato; quando resta ambiguidade entre pacientes NÃO vinculados, pede o
        # nome completo sem citar ninguém.
        if len(linked_cands) == 1:
            matched = linked_cands[0]
        elif len(linked_cands) > 1:
            # Vários pacientes DO PRÓPRIO remetente batem com o nome (família no
            # mesmo telefone). Tente afunilar pelo nome exato; senão, é seguro
            # listar — são pacientes que o remetente já conhece.
            _lex = [c for c in linked_cands if _norm_name(c.get("name", "")) == _target]
            if len(_lex) == 1:
                matched = _lex[0]
            else:
                names = _mask_names_list([c.get("name", "Paciente") for c in linked_cands])
                return _payment_disambiguation_prompt(
                    f"Neste contato há mais de um paciente com nome parecido a '{search_name}'.",
                    names,
                )
        elif len(exact) == 1:
            # Terceiro genuíno com nome COMPLETO exato — segue para a confirmação
            # abaixo (o único nome citado é o que o próprio remetente digitou).
            matched = exact[0]
        elif len(_linked_ids) == 1:
            # Remetente tem um único paciente cadastrado; o comprovante é dele,
            # mesmo que a busca por nome não o tenha trazido (top-5 entre homônimos).
            matched = _linked_patients[0]
        else:
            # Terceiro com nome ambíguo/parcial: nunca revele candidatos.
            return _payment_need_fullname_prompt(
                f"Não consegui identificar com segurança o paciente pelo nome '{search_name}'."
            )

        patient_name = matched.get("name", "Paciente")
        user_id = matched["id"]

        # Safeguard: a unique/exact name match is not proof of identity — the sender
        # could type a name that happens to match a different patient's registration.
        # Without a known patient_contacts link, require explicit confirmation before
        # filing the payment under this patient, to avoid silently misattributing it.
        if user_id not in _linked_ids and not sender_confirmed_patient:
            return (
                f"Encontrei o paciente '{patient_name}' pelo nome informado, mas este número "
                f"não está cadastrado como contato dele. Confirme com quem enviou que o "
                f"comprovante é realmente para '{patient_name}' antes de eu registrar o pagamento."
            )
        # Telefone do paciente vem dos contatos (consulta, ou agendamento como fallback).
        from app.patients import get_contacts_for_patient as _gcfp
        _pcontacts = await _gcfp(user_id, "consulta") or await _gcfp(user_id, "agendamento")
        if not _pcontacts:
            return (
                f"Encontrei o paciente '{patient_name}', mas não há contato cadastrado para ele. "
                "Pode confirmar o número de contato?"
            )
        patient_phone = _pcontacts[0]["phone"] + "@s.whatsapp.net"
        doctor_key = DOCTOR_NAMES.get(matched.get("doctor_id", ""), "")
        is_third_party = True
    else:
        # Query appointments directly (source of truth), joining users to get patient data.
        # A phone number may have multiple patients — the appointment tells us which one
        # actually has an open slot, and provides patient_name via the linked user row.
        all_users = await get_users_by_phone(phone)
        if not all_users:
            return "Para qual paciente é este comprovante? Por favor, informe o nome completo."

        # Vários pacientes no telefone NÃO é motivo para perguntar de cara. A âncora
        # é a consulta em aberto: a query de agendamentos abaixo diz quais pacientes
        # têm consulta (scheduled/completed). Se só um tiver, o comprovante é dele e
        # a Eva registra sem perguntar nada (caso Juliana, 5581981845995: só a filha
        # tinha consulta e a Eva ainda perguntou, expondo o nome completo das duas).
        # Só quando dois ou mais têm consulta — ou nenhum — é que a dúvida é real, e
        # aí a pergunta sai com o nome MASCARADO.
        user_ids = [u["id"] for u in all_users]

        # No date window: the patient may settle the saldo of a consultation that
        # happened weeks/months ago. A now-15d lower bound hid that completed appt,
        # leaving seen_users empty so Eva asked "Para qual paciente é este
        # comprovante?" for a phone with a single, unambiguous patient (caso Danniela,
        # 5581991950147 — same root as the override-path double booking fee). The
        # window was never needed for disambiguation: multiple patients on one phone
        # are already caught above from get_users_by_phone, before this query runs.
        appts_result = await client.from_("appointments").select(
            "appointment_id, start_time, doctor_id, status, patients(id, name)"
        ).in_("patient_id", user_ids).in_(
            "status", ["scheduled", "completed"]
        ).order("start_time", desc=True).execute()

        active_appts = appts_result.data or []

        # Deduplicate by patient (keep only most-recent appointment per patient)
        seen_users: dict[str, dict] = {}
        for a in active_appts:
            u = a.get("patients") or {}
            uid = u.get("id")
            if uid and uid not in seen_users:
                seen_users[uid] = a

        if not seen_users:
            # ── Caso 1: consulta cancelada recente com data futura e taxa pendente ──
            now_iso = datetime.now(TZ).isoformat()
            canceled_result = await client.from_("appointments").select(
                "appointment_id, start_time, end_time, doctor_id, status, patients(id, name, birth_date)"
            ).in_("patient_id", user_ids).eq("status", "canceled").is_(
                "booking_fee_paid_at", "null"
            ).gt("start_time", now_iso).order("updated_at", desc=True).limit(3).execute()

            if canceled_result.data:
                a = canceled_result.data[0]
                u = a.get("patients") or {}
                _pname = u.get("name", "Paciente")
                _dt = datetime.fromisoformat(a["start_time"]).astimezone(TZ).strftime("%d/%m/%Y às %H:%M")
                _doc = {"d5baa58b-a788-4f40-b8c0-512c189150be": "Dr. Júlio", "18b01f87-eacd-4905-bd4a-a8293991e6fd": "Dra. Bruna"}.get(a.get("doctor_id", ""), "médico(a)")

                # Check if slot is still free using only Supabase appointments (bot-created).
                # Ignores manual Calendar events added by attendants, which are not tracked here.
                _slot_dt = datetime.fromisoformat(a["start_time"]).astimezone(TZ)
                _slot_end_dt = datetime.fromisoformat(a["end_time"]).astimezone(TZ)
                _conflict = await client.from_("appointments").select("id").eq(
                    "doctor_id", a.get("doctor_id", "")
                ).eq("status", "scheduled").lt("start_time", _slot_end_dt.isoformat()).gt(
                    "end_time", _slot_dt.isoformat()
                ).neq("appointment_id", a["appointment_id"]).limit(1).execute()
                _slot_free = not _conflict.data

                if _slot_free:
                    return (
                        f"CONSULTA_CANCELADA_REATIVAVEL: {_pname} tinha uma consulta cancelada em {_dt} com {_doc} "
                        f"com taxa de reserva pendente. O horário ainda está livre no calendário. "
                        f"appointment_id={a['appointment_id']} user_id={u.get('id')} "
                        f"Confirme com o contato se deseja reativar esta consulta antes de registrar o pagamento."
                    )
                else:
                    return (
                        f"CONSULTA_CANCELADA_SEM_SLOT: {_pname} tinha uma consulta cancelada em {_dt} com {_doc} "
                        f"com taxa de reserva pendente, mas o horário já está ocupado. "
                        f"appointment_id={a['appointment_id']} user_id={u.get('id')} "
                        f"Confirme com o contato se quer agendar uma nova data. "
                        f"Se confirmar, mude o status para pending_reschedule."
                    )

            # Multi-paciente sem nenhuma consulta em aberto: não dá pra adivinhar de
            # quem é. Pergunta, mas com o nome MASCARADO (nunca o nome completo).
            if len(all_users) > 1:
                names = _mask_names_list(
                    [u.get("patient_name") or u.get("name", "Paciente") for u in all_users]
                )
                return _payment_disambiguation_prompt(
                    "Este número tem mais de um paciente e nenhum com consulta em aberto agora.",
                    names,
                )
            return "Para qual paciente é este comprovante? Por favor, informe o nome completo."

        if len(seen_users) > 1:
            names = _mask_names_list(
                [(a.get("patients") or {}).get("name", "Paciente") for a in seen_users.values()]
            )
            return _payment_disambiguation_prompt(
                "Encontrei mais de um paciente com consulta agendada neste número.",
                names,
            )

        appt_ref = next(iter(seen_users.values()))
        appt_user = appt_ref.get("patients") or {}
        patient_name = appt_user.get("name", "Paciente")
        user_id = appt_user.get("id")
        # doctor_key from appointment row (will be overridden again below once full appt is fetched)
        doctor_key = DOCTOR_NAMES.get(appt_ref.get("doctor_id", ""), "")

    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")

    # ── Fetch scheduled appointment or try to reactivate canceled one ─────────
    appointment_dt = "—"
    confirmation_msg = "Comprovante recebido e registrado com sucesso! ✅"
    appt_id_to_pay: str | None = None
    apt_start: datetime | None = None
    appt_already_occurred = False  # True when the consultation has already happened
    booker_contact_id: str | None = None  # quem agendou a consulta paga (contact_id)

    # Appointment resolution order (critical — must follow this exact priority):
    #   1. An appointment with payment still OPEN (paid_at null), chosen by
    #      _pick_appointment_to_pay: oldest already-occurred one first, R$100 goes
    #      to the booking fee of a future one that still owes it.
    #   2. Nothing open but an active SCHEDULED appointment exists: use the most
    #      recent one (the paid_at guard below answers "já estava registrado").
    #      Never fall through to a canceled slot while a scheduled one exists —
    #      that applied payments to the wrong (canceled) appointment and wrongly
    #      auto-canceled the active one.
    #   3. No scheduled appointment: try to reactivate a future canceled one
    #      (patient paid after the slot was auto-canceled).
    #   4. Only then the most recent completed appointment (already settled → guard).
    now_iso = datetime.now(TZ).isoformat()
    _appt_fields = (
        "appointment_id, contact_id, start_time, end_time, doctor_id, paid_at, "
        "booking_fee_paid_at, status, consultation_type, booking_fee_waived, is_courtesy, "
        "amount_paid"
    )

    # No start_time window in the query: a patient may settle the saldo weeks or
    # months after the consultation. Bounding completed appointments to a recent
    # lookback hid the one carrying booking_fee_paid_at, so Eva stopped recognizing
    # the already-paid R$100 fee and charged it twice (caso Danniela Azevedo,
    # 5581991950147, 2026-08-12). The stale-scheduled cutoff lives in the picker.
    _candidates_raw = await client.from_("appointments").select(_appt_fields).eq(
        "patient_id", user_id
    ).in_("status", ["scheduled", "completed"]).order("start_time").execute()
    _candidates = _candidates_raw.data or []
    _now_dt = datetime.now(TZ)
    _open_pick = _pick_appointment_to_pay(_candidates, _parse_brl_amount(amount), _now_dt)
    _lookback_dt = _now_dt - timedelta(days=_SCHEDULED_PAYMENT_LOOKBACK_DAYS)
    _recent_scheduled = [
        a for a in _candidates
        if a.get("status") == "scheduled"
        and datetime.fromisoformat(a["start_time"]) >= _lookback_dt
    ]

    # Future canceled appointment still owing the booking fee (PRIORITY 3).
    _future_canceled_unpaid: list[dict] = []
    if not _open_pick:
        future_canceled = await client.from_("appointments").select(
            "appointment_id, start_time, end_time, doctor_id, booking_fee_paid_at, booking_fee_waived"
        ).eq("patient_id", user_id).eq("status", "canceled").eq("booking_fee_waived", False).is_(
            "booking_fee_paid_at", "null"
        ).gte("start_time", now_iso).order("start_time").limit(1).execute()
        _future_canceled_unpaid = future_canceled.data or []

    # R$100 with every scheduled appointment already settled is the fee of the one
    # the cron just canceled, not a repeat payment. Stopping at the paid scheduled
    # one answered "já consta como registrado" and recorded nothing (caso Marcia
    # Zamorano, 5581996566872, 09/10/2026: cancelada às 12h26, PIX às 12h28).
    _fee_for_canceled = (
        bool(_future_canceled_unpaid) and abs(_parse_brl_amount(amount) - 100) < 1
    )

    if _open_pick:
        appt_result_data = [_open_pick]
    elif _recent_scheduled and not _fee_for_canceled:
        appt_result_data = [max(_recent_scheduled, key=lambda a: datetime.fromisoformat(a["start_time"]))]
    else:
        if _future_canceled_unpaid:
            # Defer to the reactivation branch below by returning no active appointment.
            appt_result_data = []
        else:
            # PRIORITY 4: most recent completed appointment. Every one is already
            # settled here (otherwise _pick_appointment_to_pay would have chosen it),
            # so the paid_at guard below answers "já estava registrado".
            _completed = [a for a in _candidates if a.get("status") == "completed"]
            appt_result_data = (
                [max(_completed, key=lambda a: datetime.fromisoformat(a["start_time"]))]
                if _completed else []
            )

    # Wrap in a simple object so the rest of the function works unchanged
    class _ApptResult:
        def __init__(self, data): self.data = data
    appt_result = _ApptResult(appt_result_data)

    # IDs of all appointments that should be updated together on payment.
    # For split primeira_consulta (two 1h slots), both get paid_at/booking_fee_paid_at at once.
    linked_appt_ids: list[str] = []

    if appt_result.data:
        apt_start = datetime.fromisoformat(appt_result.data[0]["start_time"]).astimezone(TZ)
        appointment_dt = apt_start.strftime("%d/%m/%Y %H:%M")
        # Override doctor from the appointment itself — more reliable than user record or state.
        appt_doctor_id = appt_result.data[0].get("doctor_id", "")
        if appt_doctor_id:
            _appt_doctor_key = DOCTOR_NAMES.get(appt_doctor_id, "")
            if _appt_doctor_key:
                doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(_appt_doctor_key, doctor_label)
        # Guard against duplicate calls: only block if full payment already registered.
        # booking_fee_paid_at alone should NOT block — patient may still owe the remaining saldo.
        if appt_result.data[0].get("paid_at"):
            _logger.warning("REGISTER_PAYMENT duplicate call — already paid patient=%s", patient_name)
            return f"Pagamento de {patient_name} para {appointment_dt} já estava registrado anteriormente. ✅"
        appt_id_to_pay = appt_result.data[0]["appointment_id"]
        booker_contact_id = appt_result.data[0].get("contact_id")
        # Determine if the consultation has already taken place
        appt_already_occurred = (
            appt_result.data[0].get("status") == "completed"
            or apt_start < datetime.now(TZ)
        )
        # For split primeira_consulta, collect all linked appointment IDs so every
        # slot is updated together when payment is registered.
        # Also fetch start_time to use the earliest slot's date for pricing
        # (price reajuste applies from June — a bundle that started in May keeps May pricing).
        if appt_result.data[0].get("consultation_type") == "primeira_consulta":
            linked_res = await client.from_("appointments").select(
                "appointment_id, start_time"
            ).eq("patient_id", user_id).eq("consultation_type", "primeira_consulta").in_(
                "status", ["scheduled", "completed"]
            ).execute()
            linked_appt_ids = [a["appointment_id"] for a in (linked_res.data or [])]
            # Use the earliest slot's date as the pricing reference date
            if linked_res.data:
                earliest_start = min(
                    datetime.fromisoformat(a["start_time"]) for a in linked_res.data
                )
                apt_start = earliest_start.astimezone(TZ)
        if not linked_appt_ids:
            linked_appt_ids = [appt_id_to_pay]
    else:
        # No scheduled appointment — try to reactivate the most recent canceled one
        canceled_result = await client.from_("appointments").select(
            "appointment_id, start_time, end_time, doctor_id, modality"
        ).eq("patient_id", user_id).eq("status", "canceled").order("updated_at", desc=True).limit(1).execute()

        if canceled_result.data:
            canceled_appt = canceled_result.data[0]
            try:
                from app.google_calendar import get_available_slots, create_event
                slot_start   = datetime.fromisoformat(canceled_appt["start_time"]).astimezone(TZ)
                slot_end     = datetime.fromisoformat(canceled_appt["end_time"]).astimezone(TZ)
                slot_minutes = int((slot_end - slot_start).total_seconds() / 60)
                apt_start    = slot_start

                canceled_doctor_id    = canceled_appt.get("doctor_id", "")
                canceled_doctor_key   = {v: k for k, v in DOCTOR_IDS.items()}.get(canceled_doctor_id, "")
                canceled_doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(canceled_doctor_key, "médico(a)")

                doc_result  = await client.from_("doctors").select("agenda_id").eq("doctor_id", canceled_doctor_id).single().execute()
                calendar_id = doc_result.data.get("agenda_id") if doc_result.data else None

                slot_available = False
                if calendar_id:
                    # Check directly for conflicts in the calendar without applying
                    # schedule restrictions — the original booking may have been an
                    # encaixe outside normal hours, and we must honour that.
                    from app.google_calendar import _credentials, _get_busy
                    from googleapiclient.discovery import build as _build
                    _creds = _credentials()
                    _svc   = _build("calendar", "v3", credentials=_creds)
                    loop   = asyncio.get_running_loop()
                    busy_raw = await loop.run_in_executor(
                        None, _get_busy, _svc, calendar_id, slot_start, slot_end
                    )
                    # No bot-created events in this window → slot is free
                    slot_available = len(busy_raw) == 0

                if slot_available and calendar_id:
                    # Slot still free — recreate event and reactivate
                    new_event_id = await create_event(
                        calendar_id, slot_start, slot_minutes, patient_name,
                        canceled_doctor_label.replace("Dr. ", "").replace("Dra. ", ""),
                        modality=canceled_appt.get("modality") or "",
                        patient_email=state.get("patient_email") or "",
                        patient_number=patient_phone,
                    )
                    _now = datetime.now(TZ)
                    _born_confirmed = is_born_confirmed(slot_start, _now)
                    _react_update = {
                        "status": "scheduled",
                        "booking_fee_paid_at": _now.isoformat(),
                        "appointment_id": new_event_id,
                        "updated_at": _now.isoformat(),
                    }
                    if _born_confirmed:
                        # Horário reativado na véspera/mesmo dia: nasce confirmada.
                        _react_update["confirmed_at"] = _now.isoformat()
                    appointment_dt = slot_start.strftime("%d/%m/%Y %H:%M")
                    try:
                        await client.from_("appointments").update(_react_update).eq("appointment_id", canceled_appt["appointment_id"]).execute()
                        _reactivated = True
                    except Exception as _react_exc:
                        if not _is_unique_violation(_react_exc):
                            raise
                        # Outro caminho (o INSERT do confirm_appointment) venceu a corrida e
                        # já deixou uma linha scheduled neste (patient_id, start_time); o índice
                        # único recusou a reativação. Em vez de pagar a linha cancelada (que
                        # auto-cancelaria a consulta ativa), roteamos o pagamento para a linha
                        # que venceu e descartamos o evento órfão que acabamos de criar.
                        _reactivated = False
                        _logger.warning(
                            "REACTIVATE_CANCELED_APPT: índice único barrou reativação, "
                            "roteando pagamento para a linha scheduled vencedora slot=%s",
                            slot_start.isoformat(),
                        )
                        from app.google_calendar import cancel_event as _cancel_orphan
                        try:
                            await _cancel_orphan(calendar_id, new_event_id)
                        except Exception:
                            _logger.exception("REACTIVATE orphan cancel falhou event_id=%s", new_event_id)
                        _winner = await client.from_("appointments").select(
                            "appointment_id"
                        ).eq("patient_id", user_id).eq("status", "scheduled").eq(
                            "start_time", canceled_appt["start_time"]
                        ).limit(1).execute()
                        if _winner.data:
                            appt_id_to_pay = _winner.data[0]["appointment_id"]
                        else:
                            appt_id_to_pay = canceled_appt["appointment_id"]
                    if _reactivated and _born_confirmed:
                        await _apply_confirmation(client, calendar_id, new_event_id, patient_phone, auto=True)
                    if _reactivated:
                        appt_id_to_pay = None  # already paid above via _react_update
                    confirmation_msg = (
                        f"Comprovante recebido e registrado com sucesso! ✅\n"
                        f"Sua consulta com *{canceled_doctor_label}* no dia *{appointment_dt}* "
                        f"está reagendada e sua vaga está garantida! 🎉"
                    )
                else:
                    # Slot taken — mark booking fee as paid, set pending_reschedule
                    # so the patient can choose a new time without losing payment info.
                    appointment_dt = slot_start.strftime("%d/%m/%Y %H:%M")
                    await client.from_("appointments").update({
                        "status": "pending_reschedule",
                        "booking_fee_paid_at": datetime.now(TZ).isoformat(),
                        "updated_at": datetime.now(TZ).isoformat(),
                    }).eq("appointment_id", canceled_appt["appointment_id"]).execute()
                    appt_id_to_pay = None  # booking fee already registered above
                    confirmation_msg = (
                        f"Comprovante recebido e registrado! ✅\n"
                        f"Infelizmente o horário original ({appointment_dt} com {canceled_doctor_label}) "
                        f"{REACTIVATION_SLOT_TAKEN_MARKER}. Vou verificar os próximos horários disponíveis "
                        f"para remarcar sua consulta — sua taxa de reserva já está registrada e "
                        f"não precisará ser paga novamente. 🙏"
                    )
            except Exception:
                _logger.exception("REACTIVATE_CANCELED_APPT FAILED patient=%s", patient_name)
                if canceled_result.data:
                    apt_start      = datetime.fromisoformat(canceled_result.data[0]["start_time"]).astimezone(TZ)
                    appointment_dt = apt_start.strftime("%d/%m/%Y %H:%M")
                    appt_id_to_pay = canceled_result.data[0]["appointment_id"]

    # ── Rename Drive file ──────────────────────────────────────────────────────
    # new_filename is passed WITHOUT an extension — rename_file preserves whatever
    # extension the file was actually uploaded with (jpg or pdf), instead of the
    # previous hardcoded ".jpg" that mislabeled every PDF receipt. It returns the
    # resolved name (extension included), which is then handed to
    # append_payment_receipt so the comprovante link in the Pagamentos sheet displays
    # exactly the name the file has in Drive.
    _drive_rename_failed = False
    _receipt_filename = ""
    if drive_link:
        try:
            from app.google_drive import build_receipt_filename, rename_file
            # Support both /d/{id}/... and ?id={id} URL formats
            _fid_match = _re.search(r'/d/([^/?&#\s]+)', drive_link) or \
                         _re.search(r'[?&]id=([^?&#\s]+)', drive_link)
            if not _fid_match:
                raise ValueError(f"Cannot extract file_id from drive_link: {drive_link!r}")
            file_id = _fid_match.group(1)
            new_filename = build_receipt_filename(patient_name, appointment_dt, amount)
            _receipt_filename = await rename_file(file_id, new_filename)
            _logger.info("DRIVE_RENAME OK file_id=%s new_name=%s", file_id, _receipt_filename)
        except Exception:
            _logger.exception("DRIVE_RENAME FAILED drive_link=%r", drive_link)
            _drive_rename_failed = True
            _receipt_filename = ""
    # The webViewLink is keyed by file ID, not filename, so the link the clinic
    # receives below still opens the right file even if the rename below failed —
    # only the friendly filename in Drive is affected. Still worth flagging: the
    # patient-name lookup used for the file's *initial* upload name is based on the
    # message sender's phone (see app/media.py::_get_patient_name), which can differ
    # from the actual patient once register_payment resolves it here — if the
    # rename that fixes that up silently fails, nobody would otherwise notice.
    _rename_warning = (
        "\n⚠️ O arquivo no Drive não pôde ser renomeado automaticamente — "
        "confira se o nome do arquivo corresponde a este paciente/pagamento."
    ) if _drive_rename_failed else ""

    # ── Classify payment and update DB fields ─────────────────────────────────
    amount_float = _parse_brl_amount(amount)

    now_dt = datetime.now(TZ)
    _age = state.get("patient_age") or 99

    # consultation_type is stored at booking time ('primeira_consulta' or 'acompanhamento').
    # For appointments created before this field existed, it will be None → defaults to
    # acompanhamento pricing (safer/cheaper for the patient).
    _consultation_type = (
        appt_result.data[0].get("consultation_type")
        if appt_result and appt_result.data
        else None
    )
    # For pricing, use the date of the first appointment in the bundle.
    # A split primeira_consulta that started in May keeps May pricing even if payment
    # arrives in June (after the price reajuste). apt_start was already set to the
    # earliest slot when linked appointments were fetched.
    pricing_dt = apt_start if apt_start else now_dt
    # If the booking fee was already paid, the remaining balance to settle is expected - 100.
    # This prevents Eva from treating the saldo payment as "partial" and charging R$ 100 again.
    booking_fee_already_paid = bool(
        appt_result.data and appt_result.data[0].get("booking_fee_paid_at")
    ) if appt_result and appt_result.data else False

    # booking_fee_waived: the fee was never owed — don't deduct R$100 from expected_remaining
    _appt_bfw = bool(
        appt_result.data[0].get("booking_fee_waived", False)
    ) if appt_result and appt_result.data else False

    # custom_price from patient record (overrides standard formula in _expected_consultation_amount)
    custom_price: int | None = None
    if user_id:
        try:
            _user_cp = await client.from_("patients").select("custom_price").eq(
                "id", user_id
            ).maybe_single().execute()
            custom_price = (_user_cp.data or {}).get("custom_price")
        except Exception:
            pass

    # Cortesia por consulta (painel): vale como preço zero só para esta consulta.
    if appt_result and appt_result.data and appt_result.data[0].get("is_courtesy"):
        custom_price = 0

    expected = _expected_consultation_amount(
        doctor_key, _age, _consultation_type, pricing_dt, price_override=custom_price
    )

    async def _update_appts(fields: dict) -> None:
        """Apply a payment field update to all linked appointment IDs."""
        ids = linked_appt_ids if linked_appt_ids else ([appt_id_to_pay] if appt_id_to_pay else [])
        for aid in ids:
            try:
                await client.from_("appointments").update(fields).eq("appointment_id", aid).execute()
            except Exception:
                _logger.exception("APPT UPDATE FAILED appt=%s patient=%s", aid, patient_name)

    async def _set_acc_full() -> None:
        """Quitação por autoridade da atendente: acumulado = valor esperado."""
        ids = linked_appt_ids if linked_appt_ids else ([appt_id_to_pay] if appt_id_to_pay else [])
        await _set_amount_paid(client, ids, int(round(expected)))

    # ── Courtesy (custom_price == 0) — always QUITADA ────────────────────────
    if custom_price == 0:
        if appt_id_to_pay:
            await _update_appts({
                "paid_at": now_dt.isoformat(),
                "booking_fee_paid_at": now_dt.isoformat(),
            })
            await _set_acc_full()
        _sheets_append_failed = False
        try:
            await append_payment_receipt(
                patient_name, patient_phone, doctor_label, appointment_dt,
                amount, drive_link, payment_type="Consulta", payment_method_override="",
                receipt_filename=_receipt_filename,
            )
        except Exception:
            _logger.exception("SHEETS_APPEND FAILED patient=%s", patient_name)
            _sheets_append_failed = True
        _sheets_warning = (
            "\n⚠️ O pagamento NÃO foi registrado na planilha Pagamentos — "
            "registre manualmente."
        ) if _sheets_append_failed else ""
        await _notify_clinic(
            f"💰 Comprovante recebido!\nPaciente: {patient_name}\nValor: R$ {amount}"
            f"\nTipo: Consulta (cortesia)\nConsulta: {appointment_dt}\nLink: {drive_link}"
            f"{_rename_warning}{_sheets_warning}",
            subject=f"Comprovante recebido — {patient_name}",
        )
        _appt_id = appt_result.data[0]["appointment_id"] if appt_result.data else None
        await log_event("payment_receipt_registered", phone, {
            "patient_name": patient_name, "amount": amount,
            "payment_type": "Consulta", "drive_link": drive_link,
            "appointment_dt": appointment_dt, **({"file_md5": _file_md5} if _file_md5 else {}),
            **({"appointment_id": _appt_id} if _appt_id else {}),
        })
        return f"{confirmation_msg}\n\nConsulta QUITADA (cortesia). ✅ Nenhum valor adicional será cobrado."

    # ── Reenvio do mesmo comprovante da taxa de reserva ─────────────────────────
    # Segundo envio de um comprovante de R$100 logo após a taxa já ter sido paga:
    # é o MESMO pagamento chegando de novo, não um pagamento parcial novo. Sem esta
    # guarda, o R$100 caía no ramo "Pagamento Parcial" e a Eva anunciava um saldo
    # menor (expected-200) do que o real (expected-100). Reconfirma o saldo correto
    # e NÃO grava uma 2ª linha na planilha nem um 2º evento. Só para comprovante de
    # imagem (não is_link/payment_method) e quando a taxa foi paga há pouco.
    if (
        not is_link and not payment_method
        and booking_fee_already_paid
        and abs(amount_float - 100) < 1
    ):
        _fee_paid_raw = appt_result.data[0].get("booking_fee_paid_at") if appt_result and appt_result.data else None
        _fee_recent = False
        if _fee_paid_raw:
            try:
                _fee_paid_dt = datetime.fromisoformat(_fee_paid_raw)
                _fee_recent = (now_dt - _fee_paid_dt) <= timedelta(minutes=_BOOKING_FEE_RESEND_WINDOW_MINUTES)
            except (ValueError, TypeError):
                _fee_recent = False
        if _fee_recent:
            _logger.warning(
                "REGISTER_PAYMENT dedup: reenvio da taxa de reserva patient=%s phone=%s",
                patient_name, phone,
            )
            _saldo = expected - 100
            if appt_already_occurred:
                _saldo_note = (
                    f"A taxa de reserva de R$ 100,00 do {patient_name} já estava registrada. ✅ "
                    f"A consulta já ocorreu — o saldo restante de R$ {_saldo:.0f},00 (com desconto PIX) "
                    f"já pode ser quitado agora."
                )
            else:
                _saldo_note = (
                    f"A taxa de reserva de R$ 100,00 do {patient_name} já estava registrada. ✅ "
                    f"Saldo restante para quitação no dia da consulta: R$ {_saldo:.0f},00 (com desconto PIX)."
                )
            return _saldo_note

    _sheets_payment_method: str = ""  # populated below, passed to append_payment_receipt
    if is_link or payment_method:
        # Attendant-confirmed payment (link, presencial cartão/dinheiro) — no PIX discount applies
        _method_labels = {
            "cartao_credito": "Cartão de Crédito",
            "cartao_debito": "Cartão de Débito",
            "dinheiro": "Dinheiro",
        }
        if payment_method:
            _sheets_payment_method = _method_labels.get(payment_method, payment_method)
            payment_note = f"Valor pago: R$ {amount} — {_sheets_payment_method} (presencial). Consulta QUITADA."
        else:
            _sheets_payment_method = "Link"
            payment_note = f"Valor pago: R$ {amount} — pagamento via link. Consulta QUITADA."
        payment_type = "Consulta"
        if appt_id_to_pay:
            await _update_appts({"paid_at": now_dt.isoformat(), "booking_fee_paid_at": now_dt.isoformat()})
            await _set_acc_full()
    elif amount_float <= 0:
        # Valor ilegível mesmo após a releitura reforçada (app.media._reread_amount).
        # NÃO grava planilha nem marca taxa (fazer isso com "?" dava falsa impressão
        # de pago e o cron cancelava) e NÃO pergunta o valor ao paciente. Avisa a
        # clínica para ler manualmente e lançar no painel, e devolve instrução interna
        # para a Eva só agradecer, de forma neutra. Retorno antecipado (o rename do
        # Drive já rodou acima); tudo em try/except, sem exceção que trave o fluxo.
        # Sem link do Drive (upload falhou ou não rodou, caso Rayssa 03/09/2026): o
        # arquivo não ficou salvo em lugar nenhum acessível pela clínica. Manda buscar
        # o comprovante direto na conversa do paciente, senão a atendente registra às
        # cegas. Com link, mostra o link normalmente.
        _arquivo_linha = (
            f"\nLink: {drive_link}" if drive_link
            else "\n⚠️ O arquivo do comprovante NÃO ficou salvo no Drive — abra a "
                 "conversa do paciente no WhatsApp para ver o comprovante enviado."
        )
        try:
            await _notify_clinic(
                f"⚠️ Comprovante recebido, mas o VALOR ficou ILEGÍVEL — confira e lance "
                f"manualmente no painel.\nPaciente: {patient_name}\nConsulta: {appointment_dt}"
                f"{_arquivo_linha}",
                subject=f"Comprovante ilegível — {patient_name}",
            )
        except Exception:
            _logger.exception("NOTIFY_CLINIC FAILED (unreadable amount) patient=%s", patient_name)
        try:
            await log_event("payment_receipt_unreadable", phone, {
                "patient_name": patient_name,
                "drive_link": drive_link,
                "appointment_dt": appointment_dt,
            })
        except Exception:
            _logger.exception("LOG_EVENT_FAILED (unreadable amount) patient=%s", patient_name)
        return _payment_unreadable_amount_prompt()
    else:
        # Comprovante PIX: soma a parcela no acumulado da consulta e decide o tipo
        # pelo acumulado real contra o valor rígido da tabela (expected).
        _reais = int(round(amount_float))
        _ids = linked_appt_ids if linked_appt_ids else ([appt_id_to_pay] if appt_id_to_pay else [])
        if _ids:
            try:
                _acc = await _increment_amount_paid(client, _ids, _reais)
            except Exception:
                _logger.exception("INCREMENT_AMOUNT_PAID FAILED patient=%s", patient_name)
                # Fallback: lê o acumulado real (o select inclui amount_paid) e
                # PERSISTE o novo valor por update direto. Sem persistir, a próxima
                # parcela recalcularia a partir do valor velho e perderia esta.
                try:
                    _prev = int(appt_result.data[0].get("amount_paid") or 0)
                except Exception:
                    _prev = 0
                _acc = _prev + _reais
                _persisted = True
                try:
                    for _aid in _ids:
                        await client.from_("appointments").update(
                            {"amount_paid": _acc}
                        ).eq("appointment_id", _aid).execute()
                except Exception:
                    _persisted = False
                    _logger.exception("AMOUNT_PAID PERSIST FAILED patient=%s", patient_name)
                if not _persisted:
                    # Degrada com segurança: não quita nem anuncia QUITADA por palpite.
                    try:
                        await _notify_clinic(
                            f"⚠️ Comprovante recebido, mas NÃO foi possível somar no "
                            f"acumulado da consulta (falha no banco). Confira e lance "
                            f"manualmente no painel.\nPaciente: {patient_name}"
                            f"\nValor: R$ {amount}\nConsulta: {appointment_dt}"
                            f"\nLink: {drive_link}",
                            subject=f"Comprovante sem registro de saldo — {patient_name}",
                        )
                    except Exception:
                        _logger.exception("NOTIFY_CLINIC FAILED (persist) patient=%s", patient_name)
                    try:
                        await log_event("payment_accumulate_failed", phone, {
                            "patient_name": patient_name, "amount": amount,
                            "drive_link": drive_link, "appointment_dt": appointment_dt,
                        })
                    except Exception:
                        _logger.exception("LOG_EVENT_FAILED (persist) patient=%s", patient_name)
                    return (
                        "Recebemos o comprovante, mas o registro do pagamento ainda está "
                        "sendo confirmado pela equipe. NÃO diga que a consulta está quitada "
                        "nem cobre valor; avise que a clínica confirma em breve."
                    )
        else:
            _acc = _reais
        _acc_reais = _acc
        saldo = max(0, expected - _acc_reais)

        if abs(amount_float - 100) < 1 and not booking_fee_already_paid:
            # Taxa de reserva (only when not yet paid)
            payment_type = "Taxa de Reserva"
            if appt_id_to_pay:
                await _update_appts({"booking_fee_paid_at": now_dt.isoformat()})
            if appt_already_occurred:
                payment_note = (
                    f"Valor pago: R$ {amount} — taxa de reserva registrada. "
                    f"A consulta já ocorreu — o saldo restante de R$ {saldo:.0f},00 (com desconto PIX) "
                    f"já pode ser quitado agora."
                )
            else:
                payment_note = (
                    f"Valor pago: R$ {amount} — taxa de reserva registrada. "
                    f"Saldo restante para quitação no dia da consulta: R$ {saldo:.0f},00 (com desconto PIX)."
                )
        elif _acc_reais >= expected:
            # O acumulado atinge o valor rígido: quita a consulta
            payment_type = "Consulta"
            if appt_id_to_pay:
                await _update_appts({"paid_at": now_dt.isoformat(), "booking_fee_paid_at": now_dt.isoformat()})
            payment_note = f"Valor pago: R$ {amount} — consulta QUITADA. Nenhum valor adicional será cobrado."
            if _acc_reais > expected:
                _excedente = _acc_reais - expected
                try:
                    await _notify_clinic(
                        f"⚠️ Pagamento acima do valor da consulta.\nPaciente: {patient_name}"
                        f"\nConsulta: {appointment_dt}\nExcedente: R$ {_excedente:.2f}"
                        f"\nNenhum valor foi movido nem creditado; avalie a devolução."
                        f"\nLink: {drive_link}",
                        subject=f"Pagamento a mais — {patient_name}",
                    )
                except Exception:
                    _logger.exception("NOTIFY_CLINIC FAILED (overpayment) patient=%s", patient_name)
        else:
            # Parcela intermediária — ainda deve saldo
            payment_type = "Pagamento Parcial"
            if appt_id_to_pay:
                await _update_appts({"booking_fee_paid_at": now_dt.isoformat()})
            if custom_price is not None:
                payment_note = (
                    f"Valor pago: R$ {amount}. Consulta ainda NÃO quitada. "
                    f"Saldo restante: R$ {saldo:.2f} (valor especial do paciente: R$ {expected:.0f},00)."
                )
            else:
                payment_note = (
                    f"Valor pago: R$ {amount}. Consulta ainda NÃO quitada. "
                    f"Saldo restante: R$ {saldo:.2f} (valor total com desconto PIX: R$ {expected:.0f},00)."
                )

    # ── Record in Google Sheets ────────────────────────────────────────────────
    _sheets_append_failed = False
    try:
        await append_payment_receipt(patient_name, patient_phone, doctor_label, appointment_dt, amount, drive_link, payment_type=payment_type, payment_method_override=_sheets_payment_method, receipt_filename=_receipt_filename)
    except Exception:
        _logger.exception("SHEETS_APPEND FAILED patient=%s", patient_name)
        _sheets_append_failed = True
    _sheets_warning = (
        "\n⚠️ O pagamento NÃO foi registrado na planilha Pagamentos — "
        "registre manualmente."
    ) if _sheets_append_failed else ""

    await _notify_clinic(
        f"💰 Comprovante recebido!\nPaciente: {patient_name}\nValor: R$ {amount}\nTipo: {payment_type}\nConsulta: {appointment_dt}\nLink: {drive_link}"
        f"{_rename_warning}{_sheets_warning}",
        subject=f"Comprovante recebido — {patient_name}",
    )

    _appt_id = appt_result.data[0]["appointment_id"] if appt_result.data else None
    await log_event("payment_receipt_registered", phone, {
        "patient_name": patient_name,
        "amount": amount,
        "payment_type": payment_type,
        "drive_link": drive_link,
        "appointment_dt": appointment_dt,
        **({"file_md5": _file_md5} if _file_md5 else {}),
        **({"appointment_id": _appt_id} if _appt_id else {}),
    })

    # ── Notify original patient number if third-party sender ──────────────────
    if is_third_party:
        try:
            # Destino: SEMPRE quem agendou a consulta paga (appointments.contact_id),
            # não o primeiro contato de role "consulta" (get_contacts_for_patient[0]),
            # que não tem ordem garantida. Caso Bento (05/10/2026): a mãe agendou e
            # pagou, mas o aviso ia para o pai só por ser o primeiro da lista.
            # Fallback para patient_phone quando o booker não está mais vinculado.
            confirm_phone = patient_phone
            if booker_contact_id:
                from app.patients import get_contact_by_id as _gcbi
                _booker = await _gcbi(booker_contact_id)
                if _booker and _booker.get("phone"):
                    confirm_phone = _booker["phone"] + "@s.whatsapp.net"
            if appt_already_occurred:
                patient_msg = (
                    f"Olá, {patient_name}! 👋 Recebemos o comprovante de pagamento da sua consulta"
                    + (f" com {doctor_label}" if doctor_label != "médico(a)" else "")
                    + ". Obrigado! ✅"
                )
            else:
                patient_msg = (
                    f"Olá, {patient_name}! 👋 Recebemos o comprovante de pagamento da sua consulta"
                    + (f" com {doctor_label}" if doctor_label != "médico(a)" else "")
                    + ". Sua vaga está garantida! ✅"
                )
            await send_text(confirm_phone, patient_msg)
        except Exception:
            _logger.exception("PATIENT_CONFIRM FAILED phone=%s", patient_phone)

    # Adjust main confirmation message based on whether the consultation already occurred
    if appt_already_occurred and "garantida" in confirmation_msg:
        confirmation_msg = confirmation_msg.replace(" Sua vaga está garantida.", "").replace("Sua vaga está garantida.", "")

    return (
        f"{confirmation_msg}\n\n"
        f"{payment_note}"
    )


@tool
async def save_patient_email(
    email: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Salva o e-mail do paciente no cadastro e no estado da conversa.
    Use quando o paciente informar o e-mail e ele ainda não estiver registrado.
    Deve ser chamado ANTES de confirm_appointment quando patient_email não estiver registrado.
    """
    phone = config["configurable"]["phone"]
    await upsert_user(phone, {"email": email}, user_id=state.get("user_db_id"))
    await log_event("patient_email_saved", phone, {"email": email})
    return f"E-mail {email} registrado com sucesso. Agora pode prosseguir com o agendamento."


@tool
async def set_social_name(
    social_name: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Registra o nome social do paciente — o nome pelo qual ele prefere ser
    chamado, quando diferente do nome civil. Use SOMENTE quando o paciente ou
    contato mencionar espontaneamente essa preferência (ex: "pode me chamar de
    Malu", "meu nome social é..."). NUNCA pergunte isso de forma proativa.
    """
    phone = config["configurable"]["phone"]
    cleaned = _sanitize_social_name(social_name)
    if not cleaned:
        return "Não entendi o nome social informado. Pode repetir?"
    await upsert_user(phone, {"social_name": cleaned}, user_id=state.get("user_db_id"))
    await log_event("social_name_set", phone, {"social_name": cleaned})
    return f"Nome social '{cleaned}' registrado com sucesso. A partir de agora vou te chamar assim."


@tool
async def update_preferred_doctor(
    doctor: Literal["julio", "bruna"],
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Atualiza o médico preferido do paciente no cadastro.
    Use quando o paciente informar que o médico cadastrado está incorreto ou quando
    ele escolher um médico pela primeira vez.
    """
    phone = config["configurable"]["phone"]
    # Normalize: strip accents so "júlio" → "julio" in case the LLM adds one
    doctor_normalized = doctor.lower().replace("ú", "u").replace("ü", "u")
    doctor_key = doctor_normalized if doctor_normalized in DOCTOR_IDS else doctor
    doctor_id = DOCTOR_IDS.get(doctor_key)
    if not doctor_id:
        return f"Médico '{doctor}' não reconhecido. Use 'julio' ou 'bruna'."
    await upsert_user(phone, {"doctor_id": doctor_id}, user_id=state.get("user_db_id"))
    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, doctor_key)
    await log_event("doctor_updated", phone, {"doctor": doctor_key})
    return f"Médico atualizado para {doctor_label}! Pode continuar."


@tool
async def request_registration_update(
    field: str,
    new_value: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Registra uma solicitação de alteração de dados cadastrais do paciente.
    Use SOMENTE quando o paciente solicitar explicitamente a correção ou atualização
    de um dado já existente (e-mail, CPF, nome, data de nascimento, etc.).
    NÃO use durante o fluxo normal de coleta de dados para agendamento.
    Para e-mail: atualiza o banco imediatamente. Para qualquer campo: notifica a equipe por e-mail.
    """
    phone = config["configurable"]["phone"]
    patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"
    now_str = datetime.now(TZ).strftime("%d/%m/%Y %H:%M")
    phone_clean = phone.replace("@s.whatsapp.net", "")
    field_norm = field.lower().strip()

    # If the field is email, update the DB directly
    applied_directly = False
    if field_norm in ("email", "e-mail"):
        await upsert_user(phone, {"email": new_value}, user_id=state.get("user_db_id"))
        applied_directly = True
    elif "nome" in field_norm and "paciente" in field_norm and state.get("is_patient") is False:
        # Safety net for the "patient_name still unknown/wrong" bug: when the contact
        # is NOT the patient and patient_name is missing or was defaulted to the
        # contact's own name (never a real answer), this isn't a "correction" of an
        # established value — it's filling in data collect_info should have asked
        # for. Apply immediately instead of queueing a manual review.
        _stale = not state.get("patient_name") or state.get("patient_name") == state.get("user_name")
        if _stale:
            await upsert_user(phone, {"patient_name": new_value}, user_id=state.get("user_db_id"))
            applied_directly = True

    # Notify the attendant regardless of field type
    subject = f"Solicitação de alteração cadastral — {patient_name}"
    body = (
        f"Paciente solicitou alteração cadastral.\n\n"
        f"Nome: {patient_name}\n"
        f"Telefone: {phone_clean}\n"
        f"Campo: {field}\n"
        f"Novo valor: {new_value}\n"
        f"Data/hora: {now_str}\n"
        + ("(Aplicado automaticamente ao cadastro)\n" if applied_directly else "")
    )
    await _notify_clinic(body, phone=phone, subject=subject)

    if applied_directly:
        return f"{field} atualizado com sucesso para {new_value}."
    return f"Pedido de alteração de {field} registrado. A equipe irá processar em breve."


# Attendant working hours (weekday → list of (start_h, end_h) ranges)
_ATTENDANT_HOURS: dict[int, list[tuple[int, int]]] = {
    0: [(8, 12), (13, 18)],  # Segunda
    1: [(8, 12), (13, 18)],  # Terça
    2: [(8, 12), (13, 18)],  # Quarta
    3: [(8, 12), (13, 18)],  # Quinta
    4: [(8, 12), (13, 17)],  # Sexta
    # Sábado e Domingo: sem atendimento
}

_ATTENDANT_HOURS_MSG = (
    "de *segunda a quinta*, das 8h às 12h e das 13h às 18h, "
    "e na *sexta*, das 8h às 12h e das 13h às 17h."
)

# Datas de recesso da atendente (formato: date(YYYY, MM, DD))
_ATTENDANT_RECESS_DAYS: list[tuple[int, int, int]] = [
    (2026, 6, 23),  # Recesso São João
    (2026, 6, 24),  # Recesso São João
]

_ATTENDANT_RECESS_MSG: dict[tuple[int, int, int], str] = {
    (2026, 6, 23): "em *recesso de São João* nos dias 23 e 24/06",
    (2026, 6, 24): "em *recesso de São João* nos dias 23 e 24/06",
}


def _get_recess_message(now: datetime) -> str | None:
    """Return a recess message if today is a recess day, otherwise None."""
    key = (now.year, now.month, now.day)
    return _ATTENDANT_RECESS_MSG.get(key)


def _is_attendant_available() -> bool:
    """Return True if current time (Recife) is within attendant working hours."""
    now = datetime.now(TZ)
    if (now.year, now.month, now.day) in _ATTENDANT_RECESS_DAYS:
        return False
    ranges = _ATTENDANT_HOURS.get(now.weekday(), [])
    current_minutes = now.hour * 60 + now.minute
    return any(sh * 60 <= current_minutes < eh * 60 for sh, eh in ranges)


@tool
async def register_refund_request(
    appointment_id: str,
    amount: str,
    reason: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Registra uma solicitação de reembolso na tabela de agendamentos e sinaliza para a atendente humana.
    Deve ser chamada quando o paciente solicita reembolso da taxa de reserva (cancelamento com >= 24h de antecedência).
    NÃO registra na planilha ainda — isso só ocorre após a atendente confirmar que o reembolso foi realizado.
    amount: valor a ser reembolsado (ex: '100,00' ou 'R$ 100,00').
    """
    phone = config["configurable"]["phone"]
    client = await get_supabase()

    patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"
    doctor_key = state.get("preferred_doctor", "")
    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")

    # Fetch appointment date
    appt_result = await client.from_("appointments").select("start_time, patient_id").eq("appointment_id", appointment_id).maybe_single().execute()

    # Guarda de propriedade: só registra reembolso de consulta deste contato.
    if not await _appt_belongs_to_sender((appt_result.data or {}).get("patient_id"), phone):
        return "Este agendamento não pertence a este paciente."

    appointment_dt = "—"
    if appt_result.data and appt_result.data.get("start_time"):
        start_dt = datetime.fromisoformat(appt_result.data["start_time"]).astimezone(TZ)
        appointment_dt = start_dt.strftime("%d/%m/%Y às %H:%M")

    # Mark refund_requested_at in DB
    now_iso = datetime.now(TZ).isoformat()
    await client.from_("appointments").update({
        "refund_requested_at": now_iso,
        "updated_at": now_iso,
    }).eq("appointment_id", appointment_id).execute()

    # Register in Solicitações spreadsheet
    from app.google_sheets import append_document_request as _append_doc
    try:
        patient_age = state.get("patient_age")
        patient_email = state.get("patient_email") or ""
        patient_cpf = state.get("patient_cpf") or ""
        await _append_doc(
            patient_name=patient_name,
            patient_age=patient_age,
            phone=phone,
            patient_email=patient_email,
            document_type="Solicitação de Reembolso",
            medication_note=f"Valor: R$ {amount} | Consulta: {appointment_dt} | Motivo: {reason}",
            doctor_name=doctor_label,
            patient_cpf=patient_cpf,
        )
    except Exception:
        logger.exception("Failed to append refund request to Solicitações spreadsheet")

    await log_event("refund_requested", phone, {"appointment_id": appointment_id, "amount": amount, "reason": reason})

    return (
        f"Solicitação de reembolso de R$ {amount} registrada para {patient_name} "
        f"(consulta {appointment_dt}). Aguardando confirmação da atendente para finalizar."
    )


@tool
async def confirm_refund_completed(
    appointment_id: str,
    amount: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Confirma que a atendente realizou o reembolso: registra na planilha de pagamentos,
    marca refund_completed_at na tabela de agendamentos e retorna mensagem de confirmação ao paciente.
    Chamar somente quando a atendente enviar nota privada confirmando que o estorno foi realizado.
    amount: valor reembolsado (ex: '100,00').
    """
    from app.google_sheets import append_refund_request as _append_refund

    phone = config["configurable"]["phone"]
    client = await get_supabase()

    patient_name = state.get("patient_name") or state.get("user_name") or "Paciente"
    doctor_key = state.get("preferred_doctor", "")
    doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor_key, "médico(a)")

    # Fetch appointment date
    appt_result = await client.from_("appointments").select("start_time, patient_id").eq("appointment_id", appointment_id).maybe_single().execute()

    # Guarda de propriedade: só confirma estorno de consulta deste contato.
    if not await _appt_belongs_to_sender((appt_result.data or {}).get("patient_id"), phone):
        return "Este agendamento não pertence a este paciente."

    appointment_dt = "—"
    if appt_result.data and appt_result.data.get("start_time"):
        start_dt = datetime.fromisoformat(appt_result.data["start_time"]).astimezone(TZ)
        appointment_dt = start_dt.strftime("%d/%m/%Y às %H:%M")

    # Mark refund_completed_at in DB
    now_iso = datetime.now(TZ).isoformat()
    await client.from_("appointments").update({
        "refund_completed_at": now_iso,
        "updated_at": now_iso,
    }).eq("appointment_id", appointment_id).execute()

    # Append to payments spreadsheet
    try:
        await _append_refund(
            patient_name=patient_name,
            phone=phone,
            doctor_name=doctor_label,
            appointment_dt=appointment_dt,
            amount=amount,
            reason="Reembolso confirmado pela atendente",
        )
    except Exception:
        logger.exception("Failed to append refund confirmation to spreadsheet")

    await log_event("refund_completed", phone, {"appointment_id": appointment_id, "amount": amount})

    return f"Reembolso de R$ {amount} confirmado e registrado para {patient_name}."


@tool
async def transfer_to_human(
    reason: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Transfere a conversa para um atendente humano quando o bot não consegue ajudar."""
    from app.chatwoot import add_private_note, find_or_create_conversation, set_labels

    # In silent_mode (attendant instruction), never transfer — that would re-disable the bot
    # and create an infinite loop. Return the error so the attendant sees it as a private note.
    if state.get("silent_mode"):
        return f"ERRO EM MODO SILENCIOSO: não foi possível executar a instrução. Motivo: {reason}"

    phone = config["configurable"]["phone"]

    # Disable bot for this user
    await upsert_user(phone, {"active": False, "deactivated_at": datetime.now(TZ).isoformat()})

    # Resolve conv_id — fall back to Chatwoot API if not in memory cache (e.g. after server restart)
    conv_id = get_conversation_id(phone)
    if conv_id is None:
        try:
            conv_id = await find_or_create_conversation(phone)
        except Exception:
            logger.warning("Could not resolve Chatwoot conversation for %s", phone)

    if conv_id is not None:
        # Add private note with context for the human agent.
        # Always prefer the DB record over state.patient_name, which may contain
        # raw conversation text (e.g. "Ainda não é paciente, mas o nome dele é...").
        patient_name = state.get("patient_name") or state.get("user_name") or "Não informado"
        # Rótulo "Paciente" só quando há paciente de fato (registro no banco pelo
        # número). Um contato comercial ou outro não-paciente transferido não pode
        # ser anunciado como "Paciente" na nota (achado 6 da auditoria).
        _is_known_patient = False
        try:
            from app.database import get_user_by_phone as _get_user_by_phone
            _fb = await _get_user_by_phone(phone)
            if _fb:
                patient_name = _fb.get("patient_name") or _fb.get("name") or patient_name
                _is_known_patient = True
        except Exception:
            pass
        _contact_label = "Paciente" if _is_known_patient else "Contato"
        doctor = state.get("preferred_doctor", "")
        doctor_label = {"julio": "Dr. Júlio", "bruna": "Dra. Bruna"}.get(doctor, "Não informado")
        number = phone.replace("@s.whatsapp.net", "")
        note_lines = [
            "📋 *Transferido pelo bot*",
            f"👤 {_contact_label}: {patient_name}",
            f"📞 Número: {number}",
            f"🩺 Médico: {doctor_label}",
        ]
        if reason:
            note_lines.append(f"💬 Motivo: {reason}")
        note_lines += [
            "",
            "———",
            "💡 *Para devolver o controle à Eva após resolver:*",
            f"Escreva uma nota privada com a instrução completa. Exemplo:",
            f'_"Eva, pode agendar {patient_name} para DD/MM às HH:MM com {doctor_label}, modalidade online/presencial."_',
        ]
        try:
            await add_private_note(conv_id, "\n".join(note_lines))
        except Exception:
            logger.exception("Failed to add private note to Chatwoot conv %s", conv_id)

        try:
            await unassign_agent_bot(conv_id)
        except Exception:
            logger.exception("Failed to unassign Chatwoot agent bot for conv %s", conv_id)

        try:
            await set_labels(conv_id, add=["eva-inativa"], remove=["eva-ativa"])
        except Exception:
            logger.exception("Failed to update eva labels on Chatwoot conv %s", conv_id)

    await log_event("human_transfer", phone, {"reason": reason})

    if _is_attendant_available():
        return "👤 Vou transferir você para um de nossos atendentes. Um momento, por favor!"
    else:
        now = datetime.now(TZ)
        recess_msg = _get_recess_message(now)
        if recess_msg:
            return (
                f"👤 Vou encaminhar você para um de nossos atendentes, mas nossa equipe está {recess_msg}.\n\n"
                "Retornaremos na *quarta-feira, 25/06*, no horário normal de atendimento.\n\n"
                "Assim que voltarmos, sua mensagem será respondida. Pedimos desculpas pelo transtorno! 🙏"
            )
        return (
            "👤 Vou encaminhar você para um de nossos atendentes, mas no momento estamos *fora do horário de atendimento*.\n\n"
            "Nossa equipe funciona " + _ATTENDANT_HOURS_MSG + "\n\n"
            "Assim que retornarmos, sua mensagem será respondida. Pedimos desculpas pelo transtorno! 🙏"
        )


@tool
async def consultar_data(data: str) -> str:
    """Retorna o dia da semana e a relação com hoje (hoje/amanhã/em N dias) de uma
    data. Use SEMPRE que precisar mencionar o dia da semana de uma data que NÃO
    esteja no CALENDÁRIO DE REFERÊNCIA do prompt (ou seja, mais de 35 dias à
    frente). Aceita 'dd/mm' ou 'dd/mm/aaaa'. Nunca calcule o dia da semana você
    mesmo — chame esta ferramenta."""
    from app.dates import weekday_pt, relative_label

    today = datetime.now(TZ).date()
    raw = (data or "").strip()

    parsed = None
    # Full date first; then dd/mm with year inference.
    try:
        parsed = datetime.strptime(raw, "%d/%m/%Y").date()
    except ValueError:
        try:
            dm = datetime.strptime(raw, "%d/%m")
        except ValueError:
            # Retry with a known leap year so '29/02' parses; only day & month
            # are used below (the real year is chosen by the offset loop).
            try:
                dm = datetime.strptime(f"{raw}/2024", "%d/%m/%Y")
            except ValueError:
                dm = None
        if dm is not None:
            # Find the next year (starting at the current year) in which dd/mm is
            # a valid date on/after today — handles 29/02 and past dates.
            for offset in range(0, 8):
                try:
                    cand = dm.replace(year=today.year + offset).date()
                except ValueError:
                    continue  # e.g. 29/02 on a non-leap year
                if cand >= today:
                    parsed = cand
                    break

    if parsed is None:
        return (
            "Não consegui entender a data. Envie no formato dd/mm ou dd/mm/aaaa "
            "(ex: 15/09 ou 15/09/2026)."
        )

    wd = weekday_pt(parsed)
    article = "um" if wd in ("sábado", "domingo") else "uma"
    delta = (parsed - today).days
    rel_near = relative_label(parsed, today)
    if rel_near:
        rel = rel_near
    elif delta > 0:
        rel = f"em {delta} dias"
    else:
        rel = f"há {abs(delta)} dias"

    return f"{parsed.strftime('%d/%m/%Y')} é {article} {wd} ({rel})."


@tool
async def extend_payment_deadline(
    deadline_iso: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Estende o prazo de pagamento da taxa de reserva quando o paciente pede mais tempo.

    Use quando o paciente disser que vai pagar mais tarde, amanhã, em X horas, etc.
    O lembrete automático será reenviado no prazo e o cancelamento ocorrerá
    2h após o lembrete, se não pago. O prazo vai no máximo até 24h antes da consulta.

    deadline_iso: data e hora limite para pagamento em ISO 8601 com fuso (ex: '2026-06-26T10:00:00-03:00').
                  Interprete o pedido do paciente e converta para este formato.
    """
    phone = config["configurable"]["phone"]
    client = await get_supabase()

    # Find the scheduled appointment without booking fee.
    # Buscamos por patient_id: get_users_by_phone devolve um dict por paciente
    # vinculado a este número, com id = patient_id. As consultas do fluxo novo
    # (paciente gerenciado) têm user_id=None, então filtrar por user_id nunca
    # achava nada; e o antigo fallback usava o patient_id do contato responsável,
    # que é None quando ele não é paciente — montando a query com uuid vazio e
    # estourando o Postgres ("invalid input syntax for type uuid"). Isso virava o
    # "erro interno" para qualquer responsável agendando para outra pessoa.
    from app.database import get_users_by_phone
    users = await get_users_by_phone(phone)
    if not users:
        return "Não encontrei cadastro para este número."

    patient_ids = [u["id"] for u in users if u.get("id")]
    from datetime import timezone as _tz
    now_iso = datetime.now(_tz.utc).isoformat()

    appt = None
    for pid in patient_ids:
        result = await client.from_("appointments").select(
            "appointment_id, start_time"
        ).eq("patient_id", pid).eq("status", "scheduled").is_("booking_fee_paid_at", "null").eq("booking_fee_waived", False).gte("start_time", now_iso).order("start_time").limit(1).execute()
        if result.data:
            appt = result.data[0]
            break

    if not appt:
        return "Não encontrei consulta agendada com taxa de reserva pendente para este paciente."

    try:
        deadline_dt = datetime.fromisoformat(deadline_iso)
    except ValueError:
        return f"Formato de data inválido: {deadline_iso}. Use ISO 8601 (ex: '2026-06-26T10:00:00-03:00')."
    if deadline_dt.tzinfo is None:
        deadline_dt = deadline_dt.replace(tzinfo=TZ)

    # O prazo vai no máximo até 24h antes da consulta. Mais que isso, só a
    # atendente isentando a taxa.
    limit_dt = datetime.fromisoformat(appt["start_time"]) - timedelta(hours=24)
    if limit_dt <= datetime.now(TZ):
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Prazo NÃO estendido: a consulta é em "
            "menos de 24h. Explique com carinho que, por ser tão perto da consulta, a taxa "
            "precisa ser paga no prazo normal para garantir a vaga. Não ofereça isenção."
        )
    capped = deadline_dt > limit_dt
    if capped:
        deadline_dt = limit_dt

    # Prazo em coluna própria: mexer em created_at escondia a consulta do
    # lembrete de véspera, que só lembra consultas criadas há mais de 12h (caso Davi).
    await client.from_("appointments").update({
        "payment_deadline_at": deadline_dt.isoformat(),
        "payment_reminder_sent_at": None,
    }).eq("appointment_id", appt["appointment_id"]).execute()

    deadline_local = deadline_dt.astimezone(TZ)
    deadline_str = deadline_local.strftime("%d/%m/%Y às %H:%M")

    await log_event("payment_deadline_extended", phone, {
        "appointment_id": appt["appointment_id"],
        "new_deadline": deadline_dt.isoformat(),
        "requested_deadline": deadline_iso,
    })

    if capped:
        return (f"Prazo de pagamento estendido até {deadline_str}, o limite de 24h antes da "
                "consulta (o paciente pediu depois disso). Explique que a taxa precisa ser paga "
                "até 24h antes da consulta. O lembrete será reenviado automaticamente.")
    return f"Prazo de pagamento estendido até {deadline_str}. O lembrete será reenviado automaticamente."


@tool
async def waive_booking_fee(
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """Isenta a taxa de reserva (R$ 100,00) da consulta agendada mais próxima deste paciente.

    Use APENAS a partir de uma instrução da atendente em nota privada (silent_mode) pedindo
    para isentar/dispensar a taxa de reserva (ex: "Eva, isentar taxa de reserva", "pode
    dispensar a taxa deste paciente"). Você NUNCA decide isentar a taxa por conta própria
    fora desse contexto — é decisão exclusiva da atendente.

    Sem isso, a isenção comunicada verbalmente ao paciente não é reconhecida pelo cancelamento
    automático por falta de pagamento, que verifica apenas o banco de dados.
    """
    if not state.get("silent_mode"):
        return (
            "[INSTRUÇÃO INTERNA — NÃO ENVIE AO PACIENTE] Esta ferramenta só pode ser usada "
            "a partir de uma instrução da atendente em nota privada. Não isente a taxa de "
            "reserva por conta própria."
        )

    phone = config["configurable"]["phone"]
    client = await get_supabase()

    user = await get_user_by_phone(phone)
    if not user:
        return "Não encontrei cadastro para este número."

    now_iso = datetime.now(TZ).isoformat()

    appt = await client.from_("appointments").select(
        "appointment_id, start_time"
    ).eq("patient_id", user["id"]).eq("status", "scheduled").eq(
        "booking_fee_waived", False
    ).is_("booking_fee_paid_at", "null").gte("start_time", now_iso).order("start_time").limit(1).execute()

    if not appt.data:
        return "Não encontrei consulta agendada com taxa de reserva pendente para este paciente."

    appointment_id = appt.data[0]["appointment_id"]
    await client.from_("appointments").update({
        "booking_fee_waived": True,
        "booking_fee_paid_at": now_iso,
    }).eq("appointment_id", appointment_id).execute()

    await log_event("booking_fee_waived", phone, {"appointment_id": appointment_id})

    start_dt = datetime.fromisoformat(appt.data[0]["start_time"]).astimezone(TZ)
    date_str = start_dt.strftime("%d/%m/%Y às %H:%M")
    return (
        f"Taxa de reserva isentada para a consulta de {date_str}. Informe ao paciente que a "
        f"taxa de reserva foi dispensada e que não é necessário nenhum pagamento antecipado."
    )


@tool
async def register_managed_patient(
    patient_name: str,
    birth_date: str,
    is_returning_patient: bool,
    patient_cpf: str,
    patient_email: str,
    relationship: str,
    state: Annotated[dict, InjectedState],
    config: RunnableConfig,
) -> str:
    """
    Cadastra outra pessoa ADULTA (pai, esposa, amigo...) que o contato vai agendar
    neste mesmo WhatsApp, e vincula a ficha ao contato. Chame antes de
    confirm_appointment quando o nome não tem ficha neste número.
    patient_name: nome completo do paciente. birth_date: dd/mm/aaaa.
    is_returning_patient: True se já se consultou na clínica (CPF opcional);
      False para paciente novo (CPF obrigatório).
    relationship: parentesco com quem fala (ex: 'pai', 'esposa', 'amigo').
    Menores de 18 anos: a ferramenta transfere para a atendente e não cadastra.
    """
    from app.utils import looks_like_name, format_person_name

    if not looks_like_name(patient_name):
        return (
            "NOME_INVALIDO: o que foi informado não parece um nome de pessoa. "
            "Peça novamente o nome completo do paciente."
        )

    normalized_birth = _parse_birth_date(birth_date or "")
    if not normalized_birth:
        return "DATA_INVALIDA: peça novamente a data de nascimento do paciente no formato dd/mm/aaaa."
    age = _compute_age(normalized_birth)
    if age is not None and age < 18:
        return await transfer_to_human.coroutine(
            reason="Cadastro de paciente menor gerenciado — v1 adulto-só",
            state=state, config=config,
        )

    patient_cpf = (patient_cpf or "").strip()
    if not is_returning_patient and any(
        kw in patient_cpf.lower() for kw in (
            "não tenho", "nao tenho", "estrangeiro", "estrangeira",
            "não possuo", "nao possuo", "passport", "passaporte",
            "sem cpf", "não tem cpf", "nao tem cpf",
        )
    ):
        patient_cpf = "N/A"  # mesmo tratamento do collect_info para estrangeiros

    if not is_returning_patient and not patient_cpf:
        return "CPF_OBRIGATORIO: para paciente novo, peça o CPF antes de cadastrar."

    phone = config["configurable"]["phone"].replace("@s.whatsapp.net", "")
    contact = await get_contact_by_phone(phone)
    if not contact:
        return "ERRO: contato não encontrado para este número. Transfira para a atendente."

    exact_name = format_person_name(patient_name)
    # Sem patient_id: upsert_patient reconcilia retornante por nome+nascimento
    # ou insere ficha nova; nunca resolve por telefone.
    patient_id = await upsert_patient({
        "name": exact_name,
        "birth_date": normalized_birth,
        "cpf": (patient_cpf or "").strip() or None,
        "email": (patient_email or "").strip() or None,
    })
    if not patient_id:
        return "ERRO: não foi possível cadastrar o paciente. Transfira para a atendente."

    for role in ("agendamento", "financeiro", "consulta"):
        await link_patient_contact(
            patient_id, contact["id"], role, is_self=False, relationship=relationship,
        )

    return (
        f"PACIENTE_CADASTRADO: {exact_name}. Agora chame confirm_appointment com "
        f"patient_name_override=\"{exact_name}\" para o horário escolhido."
    )
