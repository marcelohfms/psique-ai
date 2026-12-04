"""Tests for each tool in app/graph/tools.py."""
import os
import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage, HumanMessage

from tests.conftest import PHONE, CONFIG

TZ = ZoneInfo("America/Recife")


def _make_state(**kwargs) -> dict:
    base = {
        "phone": PHONE,
        "stage": "patient_agent",
        "user_name": "Maria",
        "patient_name": "Maria",
        "patient_age": 30,
        "is_patient": True,
        "preferred_doctor": "julio",
        "guardian_relationship": None,
        "messages": [],
        "modality_restriction": None,
    }
    base.update(kwargs)
    return base


def _make_supabase_client():
    execute = AsyncMock(return_value=MagicMock(data=[]))
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "or_", "filter", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute
    client = MagicMock()
    client.from_.return_value = table
    return client, table, execute


# ── _sanitize_social_name ─────────────────────────────────────────────────────

def test_sanitize_social_name_strips_age_suffix_with_comma():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name("Malu, 25 anos") == "Malu"


def test_sanitize_social_name_strips_age_suffix_without_comma():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name("Malu 8 anos") == "Malu"


def test_sanitize_social_name_strips_parenthetical():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name("Malu (é como minha família me chama)") == "Malu"


def test_sanitize_social_name_keeps_clean_name_untouched():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name("  João Gabriel  ") == "João Gabriel"


def test_sanitize_social_name_empty_after_stripping_returns_empty():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name("(  )") == ""


def test_sanitize_social_name_handles_none():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name(None) == ""


# ── _mask_patient_name ────────────────────────────────────────────────────────

def test_mask_patient_name_keeps_first_name_masks_rest():
    from app.graph.tools import _mask_patient_name
    assert _mask_patient_name("Maria Júlia Fernandes Lucena") == "Maria J**** F******** L*****"


def test_mask_patient_name_keeps_connectors_whole():
    from app.graph.tools import _mask_patient_name
    # "de" é conectivo: fica inteiro, nunca vira "d*".
    assert _mask_patient_name("Juliana Feitosa de Souza") == "Juliana F****** de S****"


def test_mask_patient_name_single_name_unchanged():
    from app.graph.tools import _mask_patient_name
    assert _mask_patient_name("Maria") == "Maria"


def test_mask_patient_name_empty_and_none():
    from app.graph.tools import _mask_patient_name
    assert _mask_patient_name("") == ""
    assert _mask_patient_name(None) == ""


def test_mask_patient_name_never_exposes_full_surname():
    from app.graph.tools import _mask_patient_name
    masked = _mask_patient_name("Maria Júlia Fernandes Feitosa Lucena")
    # O nome completo original nunca aparece mascarado.
    assert "Fernandes" not in masked
    assert "Feitosa" not in masked
    assert "Lucena" not in masked
    assert masked.startswith("Maria J****")


def test_sanitize_social_name_handles_empty_string():
    from app.graph.tools import _sanitize_social_name
    assert _sanitize_social_name("") == ""


# ── get_available_slots ───────────────────────────────────────────────────────

async def test_get_available_slots_returns_formatted_list():
    from app.graph.tools import get_available_slots
    slots = [
        (datetime(2026, 3, 23, 9, 0, tzinfo=TZ), "escolha"),
        (datetime(2026, 3, 23, 10, 0, tzinfo=TZ), "online"),
    ]
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=slots):
        result = await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "09:00" in result
    assert "10:00" in result


async def test_get_available_slots_no_slots_returns_message():
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]):
        result = await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "Não encontrei horários disponíveis para segunda-feira" in result


async def test_get_available_slots_logs_slots_offered_when_slots_returned():
    """Rastreio de 'pediu data e não continuou': quando horários reais são
    apresentados ao paciente, emite o evento slots_offered (fire-and-forget)
    que alimenta a auditoria de agendamento abandonado."""
    from app.graph.tools import get_available_slots
    slots = [
        (datetime(2026, 3, 23, 9, 0, tzinfo=TZ), "escolha"),
        (datetime(2026, 3, 23, 10, 0, tzinfo=TZ), "online"),
    ]
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=slots), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    mock_log.assert_awaited_once()
    args, _ = mock_log.call_args
    assert args[0] == "slots_offered"
    assert args[1] == PHONE
    assert args[2]["doctor"] == "julio"
    assert args[2]["preferred_day"] == "segunda"
    assert args[2]["preferred_shift"] == "manha"
    assert args[2]["slot_duration_minutes"] == 60


async def test_get_available_slots_no_slots_does_not_log_offer():
    """Sem horários (mensagem de indisponibilidade, sem HH:MM), NÃO emite
    slots_offered — não houve oferta que o paciente pudesse aceitar."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    mock_log.assert_not_awaited()


async def test_get_available_slots_restriction_message_does_not_log_offer():
    """Mensagem de restrição de médico (ex.: Dra. Bruna < 12 anos) não contém
    HH:MM e não deve emitir slots_offered."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-bruna"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="bruna", patient_age=8),
            config=CONFIG,
        )
    assert "Dra. Bruna atende apenas" in result
    mock_log.assert_not_awaited()


async def test_get_available_slots_urgent_same_day_calls_transfer_to_human_directly():
    """Regression: the model previously had to remember to call transfer_to_human
    after seeing "AGENDAMENTO_URGENTE", and sometimes it only told the patient it
    would transfer without actually invoking the tool (leaving the conversation
    stuck with the bot still active and nobody notified). get_available_slots
    must now trigger the real handoff itself instead of relying on the model."""
    from app.graph.tools import get_available_slots

    fixed_now = datetime(2026, 7, 31, 13, 0, tzinfo=TZ)
    weekday = fixed_now.weekday()
    schedules = {"julio": {weekday: [(9, 0, 18, 0, "escolha")]}}

    mock_dt = MagicMock(wraps=datetime)
    mock_dt.now.return_value = fixed_now

    with patch("app.graph.tools.datetime", mock_dt), \
         patch("app.google_calendar._parse_day", return_value=fixed_now.date()), \
         patch("app.google_calendar.DOCTOR_SCHEDULES", schedules), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.transfer_to_human.coroutine", new_callable=AsyncMock,
               return_value="👤 Vou transferir você para um de nossos atendentes. Um momento, por favor!") as mock_transfer:
        result = await get_available_slots.coroutine(
            preferred_day="hoje",
            preferred_shift="tarde",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    mock_transfer.assert_awaited_once()
    _, kwargs = mock_transfer.call_args
    assert kwargs["state"] == _make_state()
    assert kwargs["config"] == CONFIG
    assert "hoje" in kwargs["reason"].lower() or "urgente" in kwargs["reason"].lower()
    assert "Vou transferir você para um de nossos atendentes" in result


async def test_get_available_slots_bruna_always_60min():
    """Dra. Bruna overrides slot_duration_minutes to 60 regardless of input."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-bruna"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]) as mock_slots:
        await get_available_slots.coroutine(
            preferred_day="quarta",
            preferred_shift="manha",
            slot_duration_minutes=120,
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )
    _, kwargs = mock_slots.call_args
    assert kwargs.get("slot_minutes") == 60 or mock_slots.call_args[0][3] == 60


async def test_get_available_slots_bruna_rejects_patient_under_12():
    """Dra. Bruna must not attend patients younger than 12."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-bruna"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="quarta",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="bruna", patient_age=8),
            config=CONFIG,
        )
    assert "12 anos" in result
    mock_slots.assert_not_called()


async def test_get_available_slots_bruna_age_exception_bypasses_under_12():
    """age_exception=True deve permitir paciente menor de 12 anos com Dra. Bruna."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-bruna"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]):
        result = await get_available_slots.coroutine(
            preferred_day="quarta",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="bruna", patient_age=8, age_exception=True),
            config=CONFIG,
        )
    assert "12 anos" not in result


async def test_get_available_slots_julio_rejects_patient_over_65():
    """Dr. Júlio não deve atender pacientes acima de 65 anos."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-julio"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="julio", patient_age=70),
            config=CONFIG,
        )
    assert "65 anos" in result
    mock_slots.assert_not_called()


async def test_get_available_slots_julio_age_exception_bypasses_over_65():
    """age_exception=True deve permitir paciente acima de 65 anos com Dr. Júlio."""
    from app.graph.tools import get_available_slots
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-julio"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]):
        result = await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="julio", patient_age=70, age_exception=True),
            config=CONFIG,
        )
    assert "65 anos" not in result


_real_dt = datetime


class _FrozenDTTuesday(_real_dt):
    """'Today' = 2026-07-07, uma terça-feira, com 4 dias úteis restantes nesta
    semana (terça a sexta) e a semana seguinte começando em 13/07 (segunda)."""
    @classmethod
    def now(cls, tz=None):
        return _real_dt(2026, 7, 7, 10, 0, tzinfo=tz) if tz else _real_dt(2026, 7, 7, 10, 0)


class _FrozenDTWedBefore19(_real_dt):
    """'Agora' = 2026-09-09 (quarta) 17:54, horário de Recife. Reproduz o momento
    do pedido da Kédma: a consulta do Benjamim era 10/09 (quinta) às 10:00, então
    faltavam ~16h (menos de 24h), mas ainda era ANTES das 19h do dia anterior — a
    janela exata em que o prazo antigo ('19h do dia anterior') não disparava e a
    taxa era indevidamente reaproveitada."""
    @classmethod
    def now(cls, tz=None):
        return _real_dt(2026, 9, 9, 17, 54, tzinfo=tz) if tz else _real_dt(2026, 9, 9, 17, 54)


# ── get_available_slots — "qualquer dia" (sem preferência de dia) ─────────────

async def test_get_available_slots_qualquer_dia_uses_current_week_when_enough_days():
    """'qualquer dia' com >=2 dias distintos disponíveis nesta semana NÃO deve buscar a semana seguinte."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day in ("2026-07-07", "2026-07-08"):
            day = int(preferred_day[-2:])
            return [(datetime(2026, 7, day, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "07/07" in result
    assert "08/07" in result
    assert "semana seguinte" not in result.lower()
    assert "outras semanas" not in result.lower()
    called_days = {c.kwargs["preferred_day"] for c in mock_slots.call_args_list}
    assert "2026-07-13" not in called_days  # nunca buscou a semana seguinte


async def test_get_available_slots_qualquer_dia_extends_to_next_week_when_few():
    """Menos de 2 dias distintos nesta semana → soma a semana seguinte inteira."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift != "manha":
            return []
        if preferred_day == "2026-07-07":  # só terça nesta semana
            return [(datetime(2026, 7, 7, 9, 0, tzinfo=TZ), "escolha")]
        if preferred_day == "2026-07-13":  # segunda da semana seguinte
            return [(datetime(2026, 7, 13, 9, 0, tzinfo=TZ), "escolha")]
        if preferred_day == "2026-07-15":  # quarta da semana seguinte
            return [(datetime(2026, 7, 15, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "07/07" in result
    assert "13/07" in result
    assert "15/07" in result
    assert "outras semanas" in result.lower()


# ── get_available_slots — earliest_date (piso "a partir do dia X") ────────────

def _ddmm_in(result: str) -> list[tuple[int, int]]:
    """Extrai (dia, mês) de cada "dd/mm" no texto da oferta."""
    import re
    return [(int(d), int(m)) for d, m in re.findall(r"\b(\d{2})/(\d{2})\b", result)]


async def test_get_available_slots_qualquer_dia_respects_earliest_date():
    """'qualquer dia' com earliest_date no futuro só pode ofertar dias >= o piso.
    Reproduz o caso Mateus (14/10/2026): a mãe pediu horários depois do dia 13 e a
    busca insistia em devolver a semana mais próxima (loop)."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        # Há vaga de manhã em TODO dia útil — sem piso, ofertaria a semana atual.
        if preferred_shift == "manha":
            y, m, d = (int(x) for x in preferred_day.split("-"))
            return [(datetime(y, m, d, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.google_calendar.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            earliest_date="20/07",
            state=_make_state(),
            config=CONFIG,
        )

    offered = _ddmm_in(result)
    assert offered, f"esperava horários ofertados, veio: {result!r}"
    assert all((m, d) >= (7, 20) for d, m in offered), f"ofertou dia antes do piso: {offered}"


async def test_get_available_slots_weekday_respects_earliest_date():
    """Dia da semana com earliest_date pula para a primeira ocorrência >= piso."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha":
            y, m, d = (int(x) for x in preferred_day.split("-"))
            return [(datetime(y, m, d, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.google_calendar.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="segunda",
            preferred_shift="manha",
            slot_duration_minutes=60,
            earliest_date="20/07",
            state=_make_state(),
            config=CONFIG,
        )

    # Sem piso ofertaria 13/07 (1ª segunda após 07/07). Com piso 20/07, só 20/07.
    assert "20/07" in result
    assert "13/07" not in result


async def test_get_available_slots_earliest_date_in_past_is_ignored():
    """Um piso já passado (data ISO explícita anterior a hoje) não muda nada —
    ofertar a semana atual normalmente, sem travar. Obs.: um dd/mm 'passado' NÃO cai
    aqui, pois _parse_day rola para o ano seguinte (vira piso futuro, de propósito)."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day in ("2026-07-07", "2026-07-08"):
            d = int(preferred_day[-2:])
            return [(datetime(2026, 7, d, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.google_calendar.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            earliest_date="2026-07-01",
            state=_make_state(),
            config=CONFIG,
        )

    assert "07/07" in result


# ── _search_week — varredura de uma semana específica ─────────────────────────

async def test_search_week_next_week_lists_all_days_with_slots():
    """_search_week(1) sob _FrozenDTTuesday deve varrer 13–17/07 (seg–sex da
    semana seguinte) e listar todos os dias com vaga, sem teto de 3 dias."""
    from app.graph.tools import _search_week

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day in ("2026-07-13", "2026-07-15", "2026-07-17"):
            d = int(preferred_day[-2:])
            return [(datetime(2026, 7, d, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await _search_week(
            week_offset=1,
            calendar_id="cal123",
            doctor="julio",
            preferred_shift="manha",
            slot_duration_minutes=60,
        )

    assert "13/07" in result
    assert "15/07" in result
    assert "17/07" in result
    called_days = {c.kwargs["preferred_day"] for c in mock_slots.call_args_list}
    assert "2026-07-07" not in called_days   # nunca tocou a semana atual
    assert "2026-07-20" not in called_days   # nunca passou da semana seguinte


async def test_search_week_this_week_only_remaining_business_days():
    """_search_week(0) sob _FrozenDTTuesday varre só ter–sex (07–10/07),
    nunca segunda (06/07, já passou)."""
    from app.graph.tools import _search_week

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day == "2026-07-08":
            return [(datetime(2026, 7, 8, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await _search_week(
            week_offset=0,
            calendar_id="cal123",
            doctor="julio",
            preferred_shift="manha",
            slot_duration_minutes=60,
        )

    assert "08/07" in result
    called_days = {c.kwargs["preferred_day"] for c in mock_slots.call_args_list}
    assert "2026-07-06" not in called_days   # segunda já passou


async def test_search_week_falls_back_to_any_day_when_target_week_empty():
    """Semana alvo vazia → delega a _search_any_day (nunca 'não encontrei')."""
    from app.graph.tools import _search_week

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        # nada na semana seguinte (13–17), só na semana atual (08/07)
        if preferred_shift == "manha" and preferred_day == "2026-07-08":
            return [(datetime(2026, 7, 8, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await _search_week(
            week_offset=1,
            calendar_id="cal123",
            doctor="julio",
            preferred_shift="manha",
            slot_duration_minutes=60,
        )

    assert "08/07" in result   # veio do fallback _search_any_day


# ── get_available_slots — expressão de semana → relação (não pergunta o dia) ──

async def test_get_available_slots_proxima_semana_lists_next_week():
    """'próxima semana' → lista dias da semana seguinte, sem CLARIFICAÇÃO."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day in ("2026-07-13", "2026-07-15"):
            d = int(preferred_day[-2:])
            return [(datetime(2026, 7, d, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="próxima semana",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "CLARIFICAÇÃO" not in result
    assert "13/07" in result
    assert "15/07" in result


async def test_get_available_slots_proxima_semana_works_with_qualquer_shift():
    """Regressão da armadilha: 'próxima semana' + shift 'qualquer' NÃO pode cair
    em 'Não entendi a data' — o roteamento vem antes do branch de shift."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_day == "2026-07-13" and preferred_shift == "tarde":
            return [(datetime(2026, 7, 13, 14, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="próxima semana",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "Não entendi a data" not in result
    assert "13/07" in result


async def test_get_available_slots_essa_semana_lists_remaining_days():
    """'essa semana' → dias úteis restantes desta semana (ter–sex)."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day == "2026-07-09":
            return [(datetime(2026, 7, 9, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="essa semana",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "CLARIFICAÇÃO" not in result
    assert "09/07" in result


async def test_get_available_slots_em_breve_uses_any_day():
    """'em breve' (vago genérico) → próximos dias com vaga, sem CLARIFICAÇÃO."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day in ("2026-07-07", "2026-07-08"):
            d = int(preferred_day[-2:])
            return [(datetime(2026, 7, d, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="em breve",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "CLARIFICAÇÃO" not in result
    assert "07/07" in result


# ── get_available_slots — "final de <mês>" (última semana do mês) ─────────────
# Regression Dione/Pedro Lins (5581999578203, 2026-07-30): a responsável pediu
# "final de agosto" com turno "tarde" e a Eva ofereceu 06/08, 10/08 e 13/08 —
# _search_month_shift ignorava o qualificador "final" e devolvia os 3 primeiros
# dias do mês com vaga. "Final" de um mês = última semana (últimos 7 dias).

async def test_get_available_slots_final_de_agosto_only_offers_last_week():
    """'final de agosto' + tarde → só dias da última semana de agosto (25–31)."""
    from datetime import date as _date
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if preferred_shift == "tarde" and d.month == 8:
            return [(datetime(2026, 8, d.day, 14, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="final de agosto",
            preferred_shift="tarde",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    # Nunca consultou dias fora da última semana de agosto (31 dias → 25–31)
    called_days = {c.kwargs["preferred_day"] for c in mock_slots.call_args_list}
    assert called_days, "esperava chamadas ao calendário"
    assert all(_date.fromisoformat(d).day >= 25 for d in called_days), called_days
    # E só ofereceu dias da última semana
    assert "06/08" not in result
    assert "10/08" not in result
    assert "13/08" not in result
    assert "25/08" in result


async def test_get_available_slots_ultima_semana_de_agosto_routes_to_month_scan():
    """'última semana de agosto' contém "semana", mas deve continuar no month
    scan (25–31) — o catch-all de "semana" NÃO pode sequestrar a frase por causa
    do substring, senão ofereceria qualquer dia da semana atual."""
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if preferred_shift == "tarde" and d.month == 8:
            return [(datetime(2026, 8, d.day, 14, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.google_calendar.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="última semana de agosto",
            preferred_shift="tarde",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    # Todas as consultas ao calendário caíram na última semana de agosto (25–31)
    called_days = {c.kwargs["preferred_day"] for c in mock_slots.call_args_list}
    assert called_days, "esperava chamadas ao calendário"
    assert all(
        _date(2026, 8, 25) <= _date.fromisoformat(d) <= _date(2026, 8, 31)
        for d in called_days
    ), called_days
    # E ofereceu dias da última semana (month scan rodou, catch-all não sequestrou)
    assert "25/08" in result or "27/08" in result


async def test_get_available_slots_final_de_agosto_no_slots_says_final_do_mes():
    """Sem vagas na última semana → mensagem fala do FINAL do mês, sem oferecer
    dias do início/meio como fallback silencioso."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="final de agosto",
            preferred_shift="tarde",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "final de agosto" in result.lower()


async def test_get_available_slots_mes_sem_qualificador_ainda_busca_do_inicio():
    """'agosto' sem qualificador segue devolvendo os primeiros dias do mês."""
    from datetime import date as _date
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if preferred_shift == "tarde" and d.month == 8:
            return [(datetime(2026, 8, d.day, 14, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="agosto",
            preferred_shift="tarde",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "03/08" in result  # 1º dia útil de agosto/2026


# ── get_available_slots — mês inteiro sem turno definido ─────────────────────
# Regression Elisabete/Isaac (5581987385089, 2026-08-02): a paciente perguntou
# "quais os dias disponíveis nesse mês?", a LLM chamou a tool com
# preferred_day="setembro" + preferred_shift="qualquer", e o ramo de turno
# "qualquer" mandava o mês para _parse_day, que devolvia 01/09 — uma terça, dia
# em que o Dr. Júlio não atende. Resposta: "não há horários para terça-feira,
# dia 01/09", sobre uma data que ninguém pediu.

class _FrozenDTAugustSunday(_real_dt):
    """'Today' = 2026-08-02, domingo — mesma data do caso real."""
    @classmethod
    def now(cls, tz=None):
        return _real_dt(2026, 8, 2, 14, 44, tzinfo=tz) if tz else _real_dt(2026, 8, 2, 14, 44)


async def test_get_available_slots_mes_sem_turno_lista_dias_do_mes():
    """'setembro' + turno 'qualquer' → varre o mês e lista os DIAS com vaga,
    em vez de responder sobre o dia 1º."""
    from datetime import date as _date
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if d.weekday() == 1:  # terça: Dr. Júlio não atende
            return []
        return [(datetime(d.year, d.month, d.day, 9, 0, tzinfo=TZ), "escolha")]

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="setembro",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    # Varreu vários dias de setembro, não uma data só
    called_days = [_date.fromisoformat(c.kwargs["preferred_day"]) for c in mock_slots.call_args_list]
    assert len(called_days) > 1
    assert all(d.month == 9 and d.year == 2026 for d in called_days), called_days
    # Nunca afirma indisponibilidade nem fala do dia 1º (terça sem atendimento)
    assert "Não há horários" not in result
    assert "01/09" not in result
    assert "02/09" in result  # quarta, 1º dia útil com vaga
    assert "Setembro" in result


async def test_get_available_slots_mes_sem_turno_sem_vaga_fala_do_mes():
    """Mês sem nenhuma vaga → a mensagem cita o MÊS, nunca um dia específico."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        return []

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="setembro",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "Setembro" in result
    assert "01/09" not in result
    assert "terça" not in result.lower()


# ── get_available_slots — turno combinado "tarde e noite" ────────────────────
# Regressão Havana/Luíza (5581997763235, 2026-09-01): pediu "tarde e noite" e a
# Eva caía no "qualquer", que mostrava só os primeiros horários (de manhã) e
# escondia a tarde/noite que existia. Agora "tarde_noite" é um turno de primeira
# classe: varre a união dos dois turnos e rotula "tarde ou noite" na resposta.

async def test_get_available_slots_mes_turno_combinado_tarde_noite():
    """'setembro' + 'tarde_noite' → repassa o turno combinado ao calendário e
    rotula a resposta como 'tarde ou noite' (nunca 'tarde_noite' cru)."""
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if preferred_shift == "tarde_noite" and d.weekday() == 3:  # quinta
            return [
                (datetime(d.year, d.month, d.day, 14, 0, tzinfo=TZ), "escolha"),
                (datetime(d.year, d.month, d.day, 19, 0, tzinfo=TZ), "escolha"),
            ]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="setembro",
            preferred_shift="tarde_noite",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    # Repassou o turno combinado ao calendário (não quebrou em duas chamadas soltas)
    shifts_asked = {c.kwargs["preferred_shift"] for c in mock_slots.call_args_list}
    assert shifts_asked == {"tarde_noite"}, shifts_asked
    # Rótulo legível, nunca o valor cru com underscore
    assert "tarde ou noite" in result.lower()
    assert "tarde_noite" not in result
    assert "14:00" in result and "19:00" in result


async def test_get_available_slots_mes_qualquer_mostra_tarde_e_noite_nao_so_manha():
    """Fix #2: no modo 'qualquer' por mês, um dia com manhã+tarde+noite deve
    mostrar também tarde e noite, não só os 3 primeiros horários (de manhã)."""
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if preferred_shift == "qualquer" and d.weekday() == 3:  # quinta cheia
            return [
                (datetime(d.year, d.month, d.day, 9, 0, tzinfo=TZ), "escolha"),
                (datetime(d.year, d.month, d.day, 10, 0, tzinfo=TZ), "escolha"),
                (datetime(d.year, d.month, d.day, 11, 0, tzinfo=TZ), "escolha"),
                (datetime(d.year, d.month, d.day, 15, 0, tzinfo=TZ), "escolha"),
                (datetime(d.year, d.month, d.day, 19, 0, tzinfo=TZ), "escolha"),
            ]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="setembro",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    # A amostra do dia precisa representar tarde (15:00) e noite (19:00),
    # não só a manhã (que antes tomava as 3 vagas mostradas).
    assert "15:00" in result, result
    assert "19:00" in result, result


async def test_get_available_slots_dia_com_nome_do_mes_vai_para_a_data():
    """'15 de setembro' é uma data, não um mês: consulta só esse dia."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        return [(datetime(2026, 9, 15, 9, 0, tzinfo=TZ), "escolha")]

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="15 de setembro",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    called_days = {c.kwargs["preferred_day"] for c in mock_slots.call_args_list}
    assert called_days == {"15 de setembro"}
    assert "15/09" in result


async def test_get_available_slots_data_ininteligivel_pede_clarificacao():
    """Sem data reconhecível ('esse mês'), pede clarificação em vez de afirmar
    indisponibilidade de um dia que ninguém pediu."""
    from app.graph.tools import get_available_slots

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, return_value=[]) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="esse mês",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "CLARIFICAÇÃO NECESSÁRIA" in result
    mock_slots.assert_not_called()


async def test_get_available_slots_qualquer_dia_de_setembro_busca_o_mes():
    """'qualquer dia de setembro' é sobre setembro, não sobre a semana atual."""
    from datetime import date as _date
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        return [(datetime(d.year, d.month, d.day, 9, 0, tzinfo=TZ), "escolha")]

    with patch("app.graph.tools.datetime", _FrozenDTAugustSunday), \
         patch("app.google_calendar.datetime", _FrozenDTAugustSunday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots) as mock_slots:
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia de setembro",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    called_days = [_date.fromisoformat(c.kwargs["preferred_day"]) for c in mock_slots.call_args_list]
    assert all(d.month == 9 for d in called_days), called_days
    assert "01/09" in result  # 1º dia útil de setembro/2026 (terça, aqui com vaga fake)


async def test_get_available_slots_qualquer_dia_keeps_expanding_until_found():
    """Duas semanas totalmente vazias NUNCA devem gerar mensagem de 'não encontrei' —
    a busca deve continuar expandindo até achar algo."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day == "2026-07-20":  # 3ª semana, segunda
            return [(datetime(2026, 7, 20, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "20/07" in result
    assert "não encontrei" not in result.lower()


async def test_get_available_slots_qualquer_dia_continues_past_blocked_week_when_still_few_days():
    """1 dia disponível na semana atual + semana seguinte totalmente bloqueada (ex: recesso
    do médico) não pode fazer a busca parar aí — precisa continuar expandindo até achar pelo
    menos _ANY_DAY_MIN_DISTINCT_DAYS dias distintos, mesmo já tendo achado algo antes."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift != "manha":
            return []
        if preferred_day == "2026-07-07":  # só terça nesta semana
            return [(datetime(2026, 7, 7, 9, 0, tzinfo=TZ), "escolha")]
        # semana seguinte (13-17/07) totalmente bloqueada (recesso) — nenhum slot
        if preferred_day == "2026-07-20":  # segunda da 3ª semana
            return [(datetime(2026, 7, 20, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "07/07" in result
    assert "20/07" in result


async def test_get_available_slots_qualquer_dia_e_qualquer_turno_shows_per_shift_breakdown():
    """'qualquer dia' combinado com turno 'qualquer' (o caso real mais comum, já
    que a Eva pergunta o dia antes do turno) deve mostrar o detalhamento por turno."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_day == "2026-07-07" and preferred_shift == "tarde":
            return [(datetime(2026, 7, 7, 14, 0, tzinfo=TZ), "escolha")]
        if preferred_day == "2026-07-08" and preferred_shift == "manha":
            return [(datetime(2026, 7, 8, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "Tarde: 14:00" in result
    assert "Manhã: 09:00" in result


async def test_get_available_slots_turno_qualquer_inclui_modalidade_por_horario():
    """Caso real (5587996089614, 04/08/2026): dia específico + turno "qualquer"
    devolvia só "Manhã: 09:00, 10:00 / Noite: 18:00", sem nenhuma etiqueta de
    modalidade. Sem essa informação a Eva inventou que o horário era
    "exclusivamente online". Todo horário listado precisa vir etiquetado."""
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if preferred_shift == "manha":
            return [(datetime(d.year, d.month, d.day, 9, 0, tzinfo=TZ), "escolha")]
        if preferred_shift == "noite":
            return [(datetime(d.year, d.month, d.day, 18, 0, tzinfo=TZ), "online")]
        return []

    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="quinta",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "09:00 [online ou presencial — paciente escolhe livremente]" in result
    assert "18:00 [apenas online]" in result


async def test_get_available_slots_turno_qualquer_fallback_1h_inclui_modalidade():
    """Mesmo no fallback de 1h (quando não há bloco de 2h seguidas), os horários
    precisam vir com a modalidade — senão a Eva volta a adivinhar."""
    from datetime import date as _date
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        d = _date.fromisoformat(preferred_day)
        if slot_minutes == 60 and preferred_shift == "manha":
            return [(datetime(d.year, d.month, d.day, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="quinta",
            preferred_shift="qualquer",
            slot_duration_minutes=120,
            state=_make_state(),
            config=CONFIG,
        )

    assert "09:00 [online ou presencial — paciente escolhe livremente]" in result


async def test_pick_doctor_by_earliest_availability_picks_earlier_doctor():
    """'qualquer um' entre dois médicos válidos → escolhe o de agenda mais próxima.
    Bruna tem vaga na terça (07/07); Júlio só na quinta (09/07) → retorna 'bruna'."""
    from app.graph.tools import pick_doctor_by_earliest_availability

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if doctor_key == "bruna" and preferred_day == "2026-07-07" and preferred_shift == "manha":
            return [(datetime(2026, 7, 7, 9, 0, tzinfo=TZ), "escolha")]
        if doctor_key == "julio" and preferred_day == "2026-07-09" and preferred_shift == "manha":
            return [(datetime(2026, 7, 9, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        doctor = await pick_doctor_by_earliest_availability(["julio", "bruna"], slot_duration_minutes=60)

    assert doctor == "bruna"


async def test_pick_doctor_by_earliest_availability_bruna_uses_60min():
    """Bruna sempre usa slots de 60min, mesmo quando o parâmetro pede 120 (menor 1ª
    consulta). Só Júlio deve ser consultado com 120min."""
    from app.graph.tools import pick_doctor_by_earliest_availability

    seen: list[tuple[str, int]] = []

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        seen.append((doctor_key, slot_minutes))
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        await pick_doctor_by_earliest_availability(["julio", "bruna"], slot_duration_minutes=120)

    bruna_durations = {mins for doc, mins in seen if doc == "bruna"}
    julio_durations = {mins for doc, mins in seen if doc == "julio"}
    assert bruna_durations == {60}
    assert julio_durations == {120}


async def test_get_available_slots_semana_que_vem_lists_next_week():
    """'semana que vem' agora lista a semana seguinte em vez de pedir clarificação
    (comportamento novo — antes devolvia CLARIFICAÇÃO NECESSÁRIA)."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes, doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day == "2026-07-14":
            return [(datetime(2026, 7, 14, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._prefetch_supabase_busy", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock, side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="semana que vem",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "CLARIFICAÇÃO" not in result
    assert "14/07" in result


# ── confirm_appointment ───────────────────────────────────────────────────────

async def test_confirm_appointment_creates_event_and_notifies():
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-abc123"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "evt-abc123" in result
    assert "Dr. Júlio" in result
    mock_notify.assert_called()  # clinic notified


async def test_confirm_appointment_insert_uses_patient_id_and_contact_id():
    """O insert de novo agendamento grava patient_id + contact_id (não user_id)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _user = {"id": "p-1", "_contact_id": "c-1"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-pid"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_user]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_user), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    _insert_payload = table.insert.call_args[0][0]
    assert _insert_payload.get("patient_id") == "p-1"
    assert _insert_payload.get("contact_id") == "c-1"
    assert "user_id" not in _insert_payload


async def test_confirm_appointment_multi_patient_empty_override_asks_for_name():
    """Contato com múltiplos pacientes e SEM patient_name_override: em vez de gravar no
    escuro pelo user_db_id/patient_name congelados (que causou o caso Renata/Laila+Suzi,
    5581996962165, 14/08/2026 — consulta pedida para Laila nasceu sob Suzi), a tool pede o
    nome completo e NÃO cria evento nem insere agendamento."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _laila = {"id": "laila-id", "patient_name": "Laila Monteiro Viana", "name": "Renata Monteiro"}
    _suzi = {"id": "suzi-id", "patient_name": "Suzi Monteiro Viana", "name": "Renata Monteiro"}
    create_event = AsyncMock(return_value="evt-should-not-happen")
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", create_event), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_laila, _suzi]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="suzi-id", patient_name="Laila Monteiro Viana", patient_email="renata@example.com"),
            config=CONFIG,
        )
    assert "NÃO ENVIE AO PACIENTE" in result
    assert "nome completo" in result.lower()
    assert not table.insert.called
    assert not create_event.called


async def test_confirm_appointment_multi_patient_nonunique_override_asks_for_name():
    """Override que não casa com exatamente um paciente (typo 'Layla', nome parcial, ou dois
    irmãos parecidos) NÃO pode cair no fallback user_db_id — _match_patient_by_name devolve
    None e a rede de segurança pede o nome, sem gravar. Trava o risco principal do design."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _laila = {"id": "laila-id", "patient_name": "Laila Monteiro Viana", "name": "Renata Monteiro"}
    _suzi = {"id": "suzi-id", "patient_name": "Suzi Monteiro Viana", "name": "Renata Monteiro"}
    create_event = AsyncMock(return_value="evt-should-not-happen")
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", create_event), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_laila, _suzi]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="suzi-id", patient_name="Suzi Monteiro Viana", patient_email="renata@example.com"),
            config=CONFIG,
            patient_name_override="Layla",
        )
    assert "NÃO ENVIE AO PACIENTE" in result
    assert not table.insert.called
    assert not create_event.called


async def test_confirm_appointment_multi_patient_valid_override_with_session_note_inserts():
    """A 2ª sessão da 1ª consulta de menor dividida chama confirm_appointment de novo para o
    MESMO paciente, com session_note. Num contato multi-paciente, desde que o override do menor
    seja passado, a rede de segurança NÃO deve travar — o agendamento é inserido normalmente."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _laila = {"id": "laila-id", "patient_name": "Laila Monteiro Viana", "name": "Renata Monteiro"}
    _suzi = {"id": "suzi-id", "patient_name": "Suzi Monteiro Viana", "name": "Renata Monteiro"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-split-2"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_laila, _suzi]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="suzi-id", patient_name="Suzi Monteiro Viana", patient_email="renata@example.com"),
            config=CONFIG,
            session_note="2ª hora — paciente",
            patient_name_override="Laila Monteiro Viana",
        )
    assert "AGENDAMENTO_OK" in result
    assert "nome completo" not in result.lower()
    assert table.insert.called
    _insert_payload = table.insert.call_args[0][0]
    assert _insert_payload.get("patient_id") == "laila-id"


async def test_confirm_appointment_multi_patient_override_beats_user_db_id():
    """patient_name_override (uso da atendente) deve poder mirar num paciente diferente
    do que está em user_db_id — é o mecanismo explícito para isso, documentado na tool."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _laila = {"id": "laila-id", "patient_name": "Laila Monteiro Viana", "name": "Renata Monteiro"}
    _suzi = {"id": "suzi-id", "patient_name": "Suzi Monteiro Viana", "name": "Renata Monteiro"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-override"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_laila, _suzi]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="suzi-id", patient_name="Suzi Monteiro Viana", patient_email="renata@example.com"),
            config=CONFIG,
            patient_name_override="Laila Monteiro Viana",
        )
    _insert_payload = table.insert.call_args[0][0]
    assert _insert_payload.get("patient_id") == "laila-id"


async def test_guard_blocks_second_appointment_when_user_db_id_is_orphan():
    """A guarda de "paciente já tem consulta" resolve o paciente pelo TELEFONE, não por
    state["user_db_id"] — que congela quando a conversa sai do collect_info e passou a
    apontar para ids inexistentes após a migração users→patients (101 de 491 threads em
    03/08/2026).

    Caso Dione / Pedro Lins De Araújo (5581999578203, 30/07/2026): o state carregava
    user_db_id=67b1673f (fantasma), a guarda consultou appointments por esse id, não achou
    nada e liberou um SEGUNDO agendamento ativo — enquanto o insert, que resolvia por
    telefone, gravou o patient_id correto. O agendamento antigo ficou órfão, recebeu
    cobrança de taxa e foi auto-cancelado, disparando "sua vaga foi liberada" para uma
    paciente que estava em dia."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _pedro = {"id": "pedro-id", "patient_name": "Pedro Lins De Araújo", "_contact_id": "c-dione"}
    # Consulta futura JÁ existente do Pedro (outro horário) — a guarda tem de vê-la.
    execute.return_value = MagicMock(data=[
        {"appointment_id": "appt-existente", "start_time": "2027-01-15T14:00:00+00:00", "status": "scheduled"},
    ])
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_pedro]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_pedro), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="67b1673f-fantasma", patient_name="Pedro Lins De Araújo"),
            config=CONFIG,
        )
    # A guarda resolveu pelo telefone e consultou o patient_id REAL, não o fantasma.
    _eq_args = [c.args for c in table.eq.call_args_list if c.args and c.args[0] == "patient_id"]
    assert ("patient_id", "pedro-id") in _eq_args
    assert ("patient_id", "67b1673f-fantasma") not in _eq_args
    # E bloqueou: nenhum evento criado, instrução interna de remarcar devolvida.
    assert "já tem consulta" in result
    mock_create.assert_not_called()


async def test_guard_does_not_block_sibling_on_shared_phone():
    """Contraprova da guarda acima: 23 contatos têm mais de um paciente (famílias que
    usam um telefone só). Resolver pelo telefone NÃO pode bloquear o agendamento de um
    irmão porque outro tem consulta marcada — a guarda precisa mirar exatamente o
    paciente desta conversa (caso Daniela/Silvia/Flavia Passos, 5581981179458).

    Com a política de override obrigatório para contato multi-paciente, o nome do
    irmão-alvo vai em patient_name_override; a asserção segue sendo que o guard mira
    exatamente esse paciente."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _silvia = {"id": "silvia-id", "patient_name": "Silvia De Souza Passos", "name": "Daniela Passos"}
    _flavia = {"id": "flavia-id", "patient_name": "Flavia Souza Passos", "name": "Daniela Passos"}
    _daniela = {"id": "daniela-id", "patient_name": "Daniela De Souza Passos", "name": "Daniela Passos"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-flavia") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[_silvia, _flavia, _daniela]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_silvia), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="flavia-id", patient_name="Flavia Souza Passos"),
            config=CONFIG,
            patient_name_override="Flavia Souza Passos",
        )
    # Consultou a agenda da Flavia — não a da Silvia (que get_user_by_phone devolveria).
    _eq_args = [c.args for c in table.eq.call_args_list if c.args and c.args[0] == "patient_id"]
    assert ("patient_id", "flavia-id") in _eq_args
    assert ("patient_id", "silvia-id") not in _eq_args
    assert "já tem consulta" not in result
    mock_create.assert_called()
    assert table.insert.call_args[0][0].get("patient_id") == "flavia-id"


async def test_resolve_patient_for_booking_ignores_orphan_id_for_single_patient_contact():
    """Contato com um único paciente (1351 de 1374): a resolução é puramente pelo
    telefone, então um user_db_id órfão no state não tem como influenciar."""
    from app.graph.tools import _resolve_patient_for_booking
    _pedro = {"id": "pedro-id", "patient_name": "Pedro Lins De Araújo"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_pedro]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_pedro):
        user = await _resolve_patient_for_booking(
            "5581999578203", {"user_db_id": "67b1673f-fantasma", "patient_name": "Pedro Lins De Araújo"},
        )
    assert user["id"] == "pedro-id"


async def test_confirm_appointment_matches_sibling_by_social_name():
    """Duas pacientes no mesmo telefone (irmãs); uma tem social_name. Um override
    usando o nome social deve resolver para a paciente certa, não para a outra
    nem falhar o match (caso análogo a Laila/Suzi Viana, mas com nome social)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _joao = {"id": "joao-id", "patient_name": "João Pedro Viana", "name": "Renata Viana", "social_name": None}
    _maria = {"id": "maria-id", "patient_name": "Maria Eduarda Viana", "name": "Renata Viana", "social_name": "Malu"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-alias"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_joao, _maria]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_joao), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(patient_name="Zé", patient_email="renata@example.com"),
            config=CONFIG,
            patient_name_override="Malu",
        )
    _insert_payload = table.insert.call_args[0][0]
    assert _insert_payload.get("patient_id") == "maria-id"


async def test_confirm_appointment_normalizes_attendant_all_caps_name():
    """Nota da atendente com o nome do paciente em CAIXA ALTA não deve vazar assim
    para o evento do Calendar nem para a notificação da clínica — ambos devem usar
    o nome canônico de patients.name (caso João Pedro Lins Da Costa Gomes / Ednara
    de Morais Lins, 5581992349207, 2026-07-27)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _joao = {"id": "joao-id", "patient_name": "João Pedro Lins Da Costa Gomes", "name": "Ednara de Morais Lins"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-caps") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_joao]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_joao), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(patient_name="JOÃO PEDRO LINS DA COSTA GOMES"),
            config=CONFIG,
            patient_name_override="JOÃO PEDRO LINS DA COSTA GOMES",
        )
    assert mock_create.call_args.kwargs["patient_name"] == "João Pedro Lins Da Costa Gomes"
    _notify_msg = mock_notify.call_args[0][0]
    assert "Paciente: João Pedro Lins Da Costa Gomes" in _notify_msg
    assert mock_notify.call_args.kwargs["subject"] == "Agendamento realizado — João Pedro Lins Da Costa Gomes"


async def test_confirm_appointment_shows_social_name_in_calendar_and_email():
    """Quando o paciente tem social_name registrado, o evento do Calendar e o
    e-mail da clínica mostram 'Nome Civil (Nome Social)' — nome civil primeiro
    (casa com CPF/prontuário), nome social entre parênteses (como chamar o
    paciente)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _patient = {"id": "patient-id", "patient_name": "Maria Eduarda Viana", "name": "Renata Viana", "social_name": "Malu"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-social") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(patient_name="Maria Eduarda Viana"),
            config=CONFIG,
        )
    assert mock_create.call_args.kwargs["patient_name"] == "Maria Eduarda Viana (Malu)"
    _notify_msg = mock_notify.call_args[0][0]
    assert "Paciente: Maria Eduarda Viana (Malu)" in _notify_msg
    assert mock_notify.call_args.kwargs["subject"] == "Agendamento realizado — Maria Eduarda Viana (Malu)"


async def test_confirm_appointment_no_social_name_uses_plain_name():
    """Regressão: sem social_name, Calendar e e-mail continuam mostrando só o
    nome civil (comportamento existente, sem parênteses vazios)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _patient = {"id": "patient-id", "patient_name": "Carlos Silva", "name": "Carlos Silva"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-plain") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(patient_name="Carlos Silva"),
            config=CONFIG,
        )
    assert mock_create.call_args.kwargs["patient_name"] == "Carlos Silva"
    assert "Paciente: Carlos Silva\n" in mock_notify.call_args[0][0]


async def test_confirm_appointment_resolves_social_name_alias_with_multiple_candidates():
    """Quando há mais de um paciente no telefone (irmãs) e o override bate só com
    o social_name de uma delas, a resolução de nome canônico (usada pro Calendar
    e e-mail) precisa achar essa paciente pelo social_name — não só a resolução
    de patient_id (Task 8) — senão o Calendar mostraria 'Malu' cru, sem o nome
    civil, justamente no caso em que o médico mais precisa dele."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _joao = {"id": "joao-id", "patient_name": "João Pedro Viana", "name": "Renata Viana", "social_name": None}
    _maria = {"id": "maria-id", "patient_name": "Maria Eduarda Viana", "name": "Renata Viana", "social_name": "Malu"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-canon-alias") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_joao, _maria]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(patient_email="renata@example.com"),
            config=CONFIG,
            patient_name_override="Malu",
        )
    assert mock_create.call_args.kwargs["patient_name"] == "Maria Eduarda Viana (Malu)"
    assert "Paciente: Maria Eduarda Viana (Malu)" in mock_notify.call_args[0][0]


async def test_confirm_appointment_with_session_note():
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-xyz"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
            session_note="1ª hora — responsáveis",
        )
    assert "1ª hora — responsáveis" in result


async def test_confirm_appointment_rolls_back_calendar_on_db_failure():
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    execute.side_effect = Exception("DB error")
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-rollback"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "erro" in result.lower()
    mock_cancel.assert_awaited_once_with("cal123", "evt-rollback")


async def test_confirm_appointment_rolls_back_calendar_on_patient_resolution_failure():
    """Falha ANTES do insert (ex.: get_users_by_phone explode por instabilidade do
    Supabase) também deve desfazer o evento do Calendar. Antes dessa correção, o
    try/except só envolvia o insert final — uma exceção em get_users_by_phone/
    _match_by_name deixava o evento órfão no Calendar sem nenhuma linha em
    appointments, e sem essa linha o guard de duplicata nunca disparava, então cada
    retry criava um evento novo (caso Silvia De Souza Passos, 5581998483157: 5
    eventos órfãos no calendário do Dr. Júlio em 10/07/2026 para o dia 24/07 11h)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-orphan"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, side_effect=Exception("Supabase down")), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "erro" in result.lower()
    mock_cancel.assert_awaited_once_with("cal123", "evt-orphan")
    table.insert.assert_not_called()


async def test_confirm_appointment_respects_online_modality_restriction():
    """Se modality_restriction="online" no state, confirm_appointment ignora o modality arg."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-rest-online") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(modality_restriction="online"),
            config=CONFIG,
            modality="presencial",  # LLM passed presencial — should be overridden
        )
    assert "evt-rest-online" in result
    _, kwargs = mock_create.call_args
    assert kwargs.get("modality") == "online"


async def test_confirm_appointment_respects_presencial_modality_restriction():
    """Se modality_restriction="presencial" no state, confirm_appointment usa presencial."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-rest-pres") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(modality_restriction="presencial"),
            config=CONFIG,
            modality="online",  # LLM passed online — should be overridden
        )
    assert "evt-rest-pres" in result
    _, kwargs = mock_create.call_args
    assert kwargs.get("modality") == "presencial"


async def test_confirm_appointment_no_restriction_uses_slot_logic():
    """Sem restrição cadastral, a lógica de slot é aplicada normalmente."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-no-rest") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(modality_restriction=None),
            config=CONFIG,
            modality="presencial",
        )
    assert "evt-no-rest" in result
    _, kwargs = mock_create.call_args
    assert kwargs.get("modality") == "presencial"


async def test_confirm_appointment_blocks_when_patient_has_pending_reschedule():
    """Guard 0 deve bloquear confirm_appointment mesmo quando a consulta existente do
    paciente já está em pending_reschedule (não só 'scheduled') E mesmo quando a data
    original já passou. Caso contrário, confirm_appointment escapa da checagem e cria uma
    linha nova em vez de deixar reschedule_appointment atualizar a consulta existente —
    perdendo a taxa de reserva já paga (caso Tiago Perrelli, 03/07/2026; caso Heitor/
    Ludmilla, 5581996937559, 21/07/2026: pending_reschedule de 02/07 remarcado semanas
    depois). Guard filtra por patient_id específico, não por contato inteiro."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _past = (datetime.now(_tz.utc) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    # Agora apenas 1 execute call: appointments.select().eq("patient_id", ...).in_("status", ...)
    execute.side_effect = [
        MagicMock(data=[{"appointment_id": "old-evt-1", "start_time": _past,
                          "status": "pending_reschedule"}]),   # appointments guard 0
    ]
    _patient = {"id": "patient-1", "patient_name": "Maria"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="patient-1"),
            config=CONFIG,
        )
    assert "NÃO crie um novo agendamento" in result
    assert "mark_reschedule_in_progress" in result
    mock_create.assert_not_called()
    _status_call = next(c for c in table.in_.call_args_list if c.args[0] == "status")
    assert set(_status_call.args[1]) == {"scheduled", "pending_reschedule"}


async def test_confirm_appointment_allows_when_only_past_scheduled_not_completed():
    """Um agendamento 'scheduled' com data no passado (consulta já atendida, ainda não
    marcada como completed) NÃO deve bloquear um novo agendamento — só pending_reschedule
    (qualquer data) e scheduled futuro travam o Guard 0. Sem essa distinção, um paciente
    com uma consulta antiga nunca conseguiria marcar de novo. O filtro de data precisa
    rodar em Python (não só no .gte da query) para ser testável e correto por status."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _past = (datetime.now(_tz.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _guard0 = MagicMock(data=[{"appointment_id": "old-done", "start_time": _past, "status": "scheduled"}])
    _calls = {"n": 0}

    def _side(*a, **k):
        _calls["n"] += 1
        return _guard0 if _calls["n"] == 1 else MagicMock(data=[])
    execute.side_effect = _side
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-new-ok"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "patient-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="patient-1"),
            config=CONFIG,
        )
    assert "NÃO crie um novo agendamento" not in result
    assert "evt-new-ok" in result


async def test_confirm_appointment_guard0_applies_even_with_force_encaixe():
    """force_encaixe deve pular apenas os guards de janela/conflito de agenda, nunca o
    Guard 0 (paciente já tem consulta futura). Caso contrário, uma atendente pedindo para
    'encaixar' um novo horário faz a Eva criar um segundo agendamento em vez de remarcar
    o existente (caso Gustavo Lapenda, 06/07/2026 — dois agendamentos ativos)."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    # Guard 0 agora filtra por patient_id específico, apenas 1 execute call
    execute.side_effect = [
        MagicMock(data=[{"appointment_id": "old-evt-1", "start_time": _future,
                          "status": "scheduled"}]),   # appointments guard 0
    ]
    _patient = {"id": "patient-1", "patient_name": "Maria"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-07-08T13:20:00",
            slot_duration_minutes=60,
            state=_make_state(silent_mode=True, user_db_id="patient-1"),
            config=CONFIG,
            force_encaixe=True,
        )
    assert "NÃO crie um novo agendamento" in result
    assert "mark_reschedule_in_progress" in result
    mock_create.assert_not_called()


async def test_confirm_appointment_blocks_when_slot_taken_by_another_patient_in_supabase():
    """Guard 1b: o horário já está ocupado por OUTRO paciente do mesmo médico segundo o
    Supabase, mesmo que o evento não exista no Calendar. A Guard 1 só pega o próprio
    paciente e a Guard 2 só olha o Calendar — cega justamente à linha `scheduled` cujo
    evento sumiu (o slot-fantasma do caso Maria Clara: dois pacientes no mesmo 17h, os
    dois pagando). fetch_supabase_busy já impede a Eva de OFERECER esse slot; esta guarda
    é a rede de segurança no momento do confirm, para o slot que escapa mesmo assim."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    table.lt.return_value = table  # _make_supabase_client não encadeia lt/gt por padrão
    table.gt.return_value = table
    def _side(*a, **k):
        # A Guard 1b é a única query que encadeia .gt("end_time", ...) — devolve a
        # linha de OUTRO paciente só nela; as demais guardas ficam vazias.
        if table.gt.called:
            return MagicMock(data=[{"appointment_id": "evt-outro", "patient_id": "patient-OUTRO"}])
        return MagicMock(data=[])
    execute.side_effect = _side
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "patient-1"}), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="patient-1"),
            config=CONFIG,
        )
    assert "já está ocupado" in result
    mock_create.assert_not_called()


async def test_confirm_appointment_slot_clash_guard_bypassed_by_force_encaixe():
    """force_encaixe pula a Guard 1b junto com as demais guardas de conflito de agenda:
    a atendente pediu explicitamente para encaixar sobre um horário ocupado."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    # Guard 1b nem deve rodar sob force_encaixe; se rodasse, esta linha bloquearia.
    execute.return_value = MagicMock(data=[{"appointment_id": "evt-outro", "patient_id": "patient-OUTRO"}])
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-encaixe"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "patient-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-07-08T13:00:00",
            slot_duration_minutes=60,
            state=_make_state(silent_mode=True, user_db_id="patient-1"),
            config=CONFIG,
            force_encaixe=True,
        )
    assert "já está ocupado" not in result
    assert "evt-encaixe" in result



async def test_confirm_appointment_born_confirmed_when_tomorrow():
    """Consulta marcada para amanhã nasce confirmada: grava confirmed_at, pinta o
    evento de verde e registra appointment_confirmed(auto)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-tom"), \
         patch("app.google_calendar.grid_violation", return_value=None), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1", "_contact_id": "c-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1", "_contact_id": "c-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime=tomorrow.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    payload = table.insert.call_args[0][0]
    assert payload.get("confirmed_at") is not None
    mock_mark.assert_awaited_once_with("cal123", "evt-tom")
    assert any(c.args[0] == "appointment_confirmed" for c in mock_log.await_args_list)


async def test_confirm_appointment_not_confirmed_when_far():
    """Consulta a 5 dias segue o fluxo normal: confirmed_at nulo, sem pintar."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    far = (datetime.now(TZ) + timedelta(days=5)).replace(hour=9, minute=0, second=0, microsecond=0)
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-far"), \
         patch("app.google_calendar.grid_violation", return_value=None), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1", "_contact_id": "c-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1", "_contact_id": "c-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime=far.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    payload = table.insert.call_args[0][0]
    assert payload.get("confirmed_at") is None
    mock_mark.assert_not_awaited()


# ── confirm_appointment: 1ª consulta de menor dividida em duas sessões ─────────

def _split_state(**kwargs) -> dict:
    """State de menor agendando com o Dr. Júlio a 1ª consulta dividida em 2 sessões."""
    base = dict(patient_age=15, is_patient=False, preferred_doctor="julio",
                user_db_id="patient-1", patient_name="Marcelo Filho")
    base.update(kwargs)
    return _make_state(**base)


async def test_confirm_appointment_allows_second_split_session_of_minor_first():
    """A 1ª consulta de menor com o Dr. Júlio pode ser dividida em duas sessões de 1h em
    dias diferentes (1h com os responsáveis + 1h com o paciente) — a própria Eva oferece
    isso. Ao confirmar a 2ª sessão, o Guard 0 via "paciente já tem consulta futura" e
    mandava remarcar: a Eva chamava reschedule_appointment, o evento da 1ª sessão era
    apagado do Calendar e a MESMA linha era movida para a data da 2ª (caso Marcelo
    Rodrigues de Souza Brayner Filho, 5581999865181, 04/08/2026 — a consulta de 06/08
    09:00 com os responsáveis sumiu da agenda do Dr. Júlio).

    Com session_note preenchido e a consulta existente sendo a outra metade da mesma
    primeira consulta, o guard deve liberar o INSERT de uma segunda linha."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _guard0 = MagicMock(data=[{
        "appointment_id": "evt-1a-sessao", "start_time": _future, "status": "scheduled",
        "consultation_type": "primeira_consulta",
        "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False,
    }])
    _calls = {"n": 0}

    def _side(*a, **k):
        _calls["n"] += 1
        return _guard0 if _calls["n"] == 1 else MagicMock(data=[])
    execute.side_effect = _side
    _patient = {"id": "patient-1", "patient_name": "Marcelo Filho", "_contact_id": "c-1"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-2a-sessao") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_split_state(),
            config=CONFIG,
            session_note="2ª hora — paciente",
        )
    assert "NÃO crie um novo agendamento" not in result
    assert "evt-2a-sessao" in result
    mock_create.assert_called()
    assert table.insert.call_args[0][0].get("consultation_type") == "primeira_consulta"


async def test_second_split_session_inherits_booking_fee_from_first():
    """A taxa de reserva de R$ 100 é uma só para a primeira consulta inteira, paga na 1ª
    sessão. Se a linha da 2ª sessão entrasse com booking_fee_paid_at nulo,
    send_payment_reminders cobraria a taxa de novo e auto-cancelaria a sessão — logo a 2ª
    sessão herda o timestamp da 1ª."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _guard0 = MagicMock(data=[{
        "appointment_id": "evt-1a-sessao", "start_time": _future, "status": "scheduled",
        "consultation_type": "primeira_consulta",
        "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False,
    }])
    _calls = {"n": 0}

    def _side(*a, **k):
        _calls["n"] += 1
        return _guard0 if _calls["n"] == 1 else MagicMock(data=[])
    execute.side_effect = _side
    _patient = {"id": "patient-1", "patient_name": "Marcelo Filho", "_contact_id": "c-1"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-2a"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_split_state(),
            config=CONFIG,
            session_note="2ª hora — paciente",
        )
    assert table.insert.call_args[0][0].get("booking_fee_paid_at") == "2026-08-04T20:58:25+00:00"


async def test_split_session_exception_requires_session_note():
    """A exceção é estreita de propósito: sem session_note não há como distinguir a 2ª
    sessão de um agendamento duplicado comum, então o Guard 0 continua bloqueando."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    execute.side_effect = [MagicMock(data=[{
        "appointment_id": "evt-1a-sessao", "start_time": _future, "status": "scheduled",
        "consultation_type": "primeira_consulta",
        "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False,
    }])]
    _patient = {"id": "patient-1", "patient_name": "Marcelo Filho"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_split_state(),
            config=CONFIG,
        )
    assert "NÃO crie um novo agendamento" in result
    # ...mas a mensagem de bloqueio ensina o caminho certo, em vez de só mandar remarcar —
    # foi obedecendo ao "remarque" genérico que a Eva apagou a 1ª sessão do Marcelo.
    assert 'session_note="2ª hora — paciente"' in result
    mock_create.assert_not_called()


async def test_split_session_exception_does_not_apply_to_pending_reschedule():
    """pending_reschedule é remarcação de verdade em curso, com taxa já paga presa à
    linha. Mesmo com session_note, o guard tem de bloquear — senão a exceção reabre o
    buraco do caso Tiago Perrelli (linha nova em vez de update, taxa perdida)."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    execute.side_effect = [MagicMock(data=[{
        "appointment_id": "evt-1a-sessao", "start_time": _future, "status": "pending_reschedule",
        "consultation_type": "primeira_consulta",
        "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False,
    }])]
    _patient = {"id": "patient-1", "patient_name": "Marcelo Filho"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_split_state(),
            config=CONFIG,
            session_note="2ª hora — paciente",
        )
    assert "NÃO crie um novo agendamento" in result
    mock_create.assert_not_called()


async def test_split_session_exception_blocks_third_session():
    """A 1ª consulta dividida tem exatamente duas partes. Com duas já no banco, uma
    terceira com session_note é agendamento indevido e volta a ser bloqueada."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _f1 = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _f2 = (datetime.now(_tz.utc) + timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _row = {"status": "scheduled", "consultation_type": "primeira_consulta",
            "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False}
    execute.side_effect = [MagicMock(data=[
        dict(_row, appointment_id="evt-1a", start_time=_f1),
        dict(_row, appointment_id="evt-2a", start_time=_f2),
    ])]
    _patient = {"id": "patient-1", "patient_name": "Marcelo Filho"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_split_state(),
            config=CONFIG,
            session_note="3ª hora — extra",
        )
    assert "NÃO crie um novo agendamento" in result
    mock_create.assert_not_called()


async def test_split_session_exception_does_not_apply_to_adult():
    """session_note não pode virar bypass genérico do Guard 0: paciente adulto com
    consulta futura continua bloqueado, independentemente da nota."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    execute.side_effect = [MagicMock(data=[{
        "appointment_id": "evt-adulto", "start_time": _future, "status": "scheduled",
        "consultation_type": "primeira_consulta",
        "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False,
    }])]
    _patient = {"id": "patient-1", "patient_name": "Maria"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(user_db_id="patient-1"),  # 30 anos, is_patient=True
            config=CONFIG,
            session_note="2ª hora — paciente",
        )
    assert "NÃO crie um novo agendamento" in result
    mock_create.assert_not_called()


async def test_split_session_exception_does_not_apply_to_acompanhamento():
    """A consulta existente ser 'acompanhamento' significa que não há primeira consulta
    dividida em curso — é um retorno já marcado, e um novo agendamento é remarcação."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    execute.side_effect = [MagicMock(data=[{
        "appointment_id": "evt-retorno", "start_time": _future, "status": "scheduled",
        "consultation_type": "acompanhamento",
        "booking_fee_paid_at": "2026-08-04T20:58:25+00:00", "booking_fee_waived": False,
    }])]
    _patient = {"id": "patient-1", "patient_name": "Marcelo Filho"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_split_state(),
            config=CONFIG,
            session_note="2ª hora — paciente",
        )
    assert "NÃO crie um novo agendamento" in result
    mock_create.assert_not_called()


# ── confirm_appointment: guard de duração do slot (Dr. Júlio) ──────────────────

async def test_confirm_appointment_julio_rejects_slot_that_overruns_window():
    """Dr. Júlio: bloco de 2h começando às 19:00 numa quinta (janela 18–20) termina
    21:00, estourando o fecho — deve ser rejeitado sem gravar (caso Bernardo, mãe
    Mônica, 5581991320003: 1ª consulta gravada 19:00–21:00 fora da grade)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-26T19:00:00",  # quinta-feira
            slot_duration_minutes=120,
            state=_make_state(preferred_doctor="julio"),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    mock_create.assert_not_called()


async def test_confirm_appointment_julio_accepts_2h_block_that_fits():
    """Dr. Júlio: bloco de 2h às 18:00 numa quinta cabe em 18–20 → aceito."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-2h-fit") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-26T18:00:00",  # quinta-feira
            slot_duration_minutes=120,
            state=_make_state(preferred_doctor="julio"),
            config=CONFIG,
        )
    assert "evt-2h-fit" in result
    mock_create.assert_called_once()


async def test_confirm_appointment_julio_accepts_2h_block_spanning_adjacent_windows():
    """Dr. Júlio: quinta-feira tem duas janelas contíguas na grade — 14–18 e 18–20 —
    que juntas formam um único expediente ininterrupto até as 20h. Um bloco de 2h
    começando às 17:00 (17–19) atravessa a fronteira das 18h entre essas duas
    tuplas, mas não estoura o expediente real — deve ser aceito (caso Davi Souza
    de Brito, 5581995011672, 06/08/2026: atendente pediu 17h–19h, sistema recusou
    dizendo que ultrapassava o expediente, embora o médico atenda até as 20h)."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-2h-span") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-26T17:00:00",  # quinta-feira
            slot_duration_minutes=120,
            state=_make_state(preferred_doctor="julio"),
            config=CONFIG,
        )
    assert "evt-2h-span" in result
    mock_create.assert_called_once()


async def test_confirm_appointment_julio_accepts_60min_split_at_19h():
    """Dr. Júlio: sessão separada de 1h às 19:00 numa quinta cabe em 18–20 → aceito."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-split-19") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-26T19:00:00",  # quinta-feira
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="julio"),
            config=CONFIG,
            session_note="1ª hora — responsáveis",
        )
    assert "evt-split-19" in result
    mock_create.assert_called_once()


# ── confirm_appointment: encaixe da Dra. Bruna começando a :20 vira 40min ──────

async def test_confirm_appointment_bruna_encaixe_at_20min_clamped_to_40():
    """Encaixe da Dra. Bruna começando a :20 termina no topo da hora (40min) para não
    bloquear o slot regular da hora seguinte (ex: sexta 13:20 → 14:00, mantém o 14h)."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-bruna"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-enc-40") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-27T13:20:00",  # sexta-feira
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="bruna", silent_mode=True),
            config=CONFIG,
            force_encaixe=True,
        )
    assert mock_create.call_args.kwargs["slot_minutes"] == 40
    _insert_payload = table.insert.call_args[0][0]
    end_dt = datetime.fromisoformat(_insert_payload["end_time"])
    assert (end_dt.hour, end_dt.minute) == (14, 0)


async def test_confirm_appointment_bruna_encaixe_on_grid_stays_60():
    """Encaixe da Dra. Bruna on-grid (:00) não é encurtado — segue 60min."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-bruna"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-enc-60") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await confirm_appointment.coroutine(
            slot_datetime="2026-03-27T13:00:00",  # sexta-feira
            slot_duration_minutes=60,
            state=_make_state(preferred_doctor="bruna", silent_mode=True),
            config=CONFIG,
            force_encaixe=True,
        )
    assert mock_create.call_args.kwargs["slot_minutes"] == 60


# ── confirm_attendance (idempotência: primeiro a confirmar vence) ──────────────

async def test_confirm_attendance_marks_confirmed_when_not_yet_confirmed():
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    # select de confirmed_at retorna vazio → ainda não confirmado
    execute.return_value = MagicMock(data=[{"confirmed_at": None, "patient_id": "p-1"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "confirmada" in result.lower()
    table.update.assert_called()          # gravou confirmed_at
    mock_log.assert_awaited()             # logou o evento


async def test_confirm_attendance_marks_calendar_event_confirmed():
    """Ao confirmar presença, o evento do Google Calendar do médico vira verde e
    ganha "✅" no título, para a clínica ver de relance quais consultas o paciente
    já confirmou. O calendário é resolvido pelo doctor_id da consulta."""
    from app.graph.tools import confirm_attendance

    def _table(execute):
        t = MagicMock()
        for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
                  "gte", "order", "insert", "update", "upsert", "or_", "filter", "is_"):
            getattr(t, m).return_value = t
        t.execute = execute
        return t

    appts = _table(AsyncMock(return_value=MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled",
        "patient_id": "p-1", "doctor_id": "doc-9",
    }])))
    doctors = _table(AsyncMock(return_value=MagicMock(data={"agenda_id": "dr.julio@gmail.com"})))
    other = _table(AsyncMock(return_value=MagicMock(data=[])))
    client = MagicMock()
    client.from_.side_effect = lambda name: {"appointments": appts, "doctors": doctors}.get(name, other)

    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )

    assert "confirmada" in result.lower()
    mock_mark.assert_awaited_once_with("dr.julio@gmail.com", "evt-abc")


async def test_confirm_attendance_survives_calendar_marking_failure():
    """Uma falha ao pintar/etiquetar o evento no Calendar não pode derrubar a
    confirmação de presença em si."""
    from app.graph.tools import confirm_attendance

    def _table(execute):
        t = MagicMock()
        for m in ("select", "eq", "limit", "single", "update"):
            getattr(t, m).return_value = t
        t.execute = execute
        return t

    appts = _table(AsyncMock(return_value=MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled",
        "patient_id": "p-1", "doctor_id": "doc-9",
    }])))
    doctors = _table(AsyncMock(return_value=MagicMock(data={"agenda_id": "dr.julio@gmail.com"})))
    other = _table(AsyncMock(return_value=MagicMock(data=[])))
    client = MagicMock()
    client.from_.side_effect = lambda name: {"appointments": appts, "doctors": doctors}.get(name, other)

    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock,
               side_effect=RuntimeError("Calendar down")):
        result = await confirm_attendance.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )

    assert "Presença confirmada" in result
    appts.update.assert_called()      # gravou confirmed_at mesmo assim
    mock_log.assert_awaited()         # logou o evento mesmo assim


async def test_confirm_attendance_online_instructs_link_not_address():
    """Consulta ONLINE: a tool decide a modalidade pelo banco e devolve uma instrução
    que manda falar do LINK e proíbe o texto presencial ("te esperamos"/endereço).
    Caso Maria Silvânia (18/10/2026): a Eva confirmou presença de consulta online
    com o texto presencial, sem avisar que o link seria enviado."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled", "patient_id": "p-1",
        "doctor_id": "doc-9", "modality": "online",
    }])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await confirm_attendance.coroutine(
            appointment_id="evt-online",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_called()                 # gravou confirmed_at
    assert "ONLINE" in result
    assert "link" in result.lower()
    assert "NÃO envie o endereço" in result
    assert "te esperamos" in result.lower()      # proíbe explicitamente o texto presencial


async def test_confirm_attendance_presencial_instructs_address_not_link():
    """Consulta PRESENCIAL: a instrução manda enviar o endereço da clínica e proíbe
    falar de link online."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled", "patient_id": "p-1",
        "doctor_id": "doc-9", "modality": "presencial",
    }])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await confirm_attendance.coroutine(
            appointment_id="evt-presencial",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_called()
    assert "PRESENCIAL" in result
    assert "endereço" in result.lower()
    assert "link" in result.lower()              # cita link só para proibir
    assert "NÃO fale de link" in result


async def test_confirm_attendance_is_idempotent_when_already_confirmed():
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    # já existe confirmed_at → segunda confirmação é no-op (primeiro a confirmar vence)
    execute.return_value = MagicMock(data=[{"confirmed_at": "2026-06-19T10:00:00+00:00", "patient_id": "p-1"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_not_called()       # NÃO regravou confirmed_at
    mock_log.assert_not_awaited()          # NÃO logou de novo
    # A segunda confirmação NÃO pode devolver a mesma resposta da primeira: o
    # template de confirmação é verbatim no prompt, então repeti-lo produz uma
    # mensagem byte a byte idêntica à anterior (caso Dr. Paulo Diniz, 28/07/2026).
    # A tool precisa sinalizar ao LLM que já estava confirmada.
    assert "INSTRUÇÃO INTERNA" in result
    assert "NÃO repita" in result


async def test_confirm_attendance_rejects_unknown_appointment_id():
    """Caso Sayonara Lira (01/08/2026): sem consulta agendada, a Eva alucinou o
    appointment_id 'bruna-20260802T1100' (formato de SLOT LIVRE, não de consulta).
    O UPDATE não casou nenhuma linha e a tool ainda assim devolveu
    'Presença confirmada! ✅' — a Eva confirmou presença e mandou o endereço da
    clínica para uma consulta que não existe. A tool precisa recusar."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[])   # nenhuma consulta com esse ID
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="bruna-20260802T1100",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_not_called()
    mock_log.assert_not_awaited()
    assert "INSTRUÇÃO INTERNA" in result
    assert "NÃO confirme presença" in result
    assert not result.startswith("Presença confirmada")


async def test_confirm_attendance_rejects_canceled_appointment():
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{"confirmed_at": None, "status": "canceled", "patient_id": "p-1"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-cancelada",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_not_called()
    mock_log.assert_not_awaited()
    assert "INSTRUÇÃO INTERNA" in result


async def test_confirm_attendance_rejects_completed_appointment():
    """Consulta já realizada (caso Sayonara: a única consulta dela, 17/06, está
    'completed'). Confirmar presença nela faria a Eva dizer 'te esperamos hoje'
    sobre uma consulta passada."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{"confirmed_at": None, "status": "completed", "patient_id": "p-1"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-passada",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_not_called()
    mock_log.assert_not_awaited()
    assert "INSTRUÇÃO INTERNA" in result


async def test_confirm_attendance_accepts_pending_reschedule():
    """pending_reschedule ainda é uma consulta viva — não pode ser recusada."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{"confirmed_at": None, "status": "pending_reschedule", "patient_id": "p-1"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-remarcar",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_called()
    mock_log.assert_awaited()
    assert "confirmada" in result.lower()


async def test_confirm_attendance_rejects_appointment_of_other_contact():
    """PRIVACIDADE: appointment_id real, mas de um paciente que não pertence a este
    contato → NÃO confirma presença nem envia endereço; não grava nada."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{"confirmed_at": None, "status": "scheduled", "patient_id": "estranho-99"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-de-outro",
            state=_make_state(),
            config=CONFIG,
        )
    table.update.assert_not_called()
    mock_log.assert_not_awaited()
    assert "INSTRUÇÃO INTERNA" in result
    assert "não pertence" in result.lower()


async def test_confirm_attendance_rejects_when_more_than_one_day_ahead():
    """Regra: a presença só é confirmada com 1 dia de antecedência. Uma consulta a
    vários dias de distância NÃO pode ter confirmed_at gravado (consultas futuras não
    devem ter marcação de confirmação)."""
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    far = (datetime.now(TZ) + timedelta(days=5)).isoformat()
    execute.return_value = MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled",
        "patient_id": "p-1", "start_time": far,
    }])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-distante", state=_make_state(), config=CONFIG,
        )
    table.update.assert_not_called()         # NÃO gravou confirmed_at
    mock_log.assert_not_awaited()            # NÃO logou
    assert "INSTRUÇÃO INTERNA" in result
    assert not result.startswith("Presença confirmada")


async def test_confirm_attendance_accepts_when_appointment_is_tomorrow():
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).isoformat()
    execute.return_value = MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled",
        "patient_id": "p-1", "start_time": tomorrow,
    }])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-amanha", state=_make_state(), config=CONFIG,
        )
    table.update.assert_called()
    mock_log.assert_awaited()
    assert "confirmada" in result.lower()


async def test_confirm_attendance_accepts_when_appointment_is_today():
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    today = datetime.now(TZ).isoformat()
    execute.return_value = MagicMock(data=[{
        "confirmed_at": None, "status": "scheduled",
        "patient_id": "p-1", "start_time": today,
    }])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_attendance.coroutine(
            appointment_id="evt-hoje", state=_make_state(), config=CONFIG,
        )
    table.update.assert_called()
    mock_log.assert_awaited()
    assert "confirmada" in result.lower()


async def test_confirm_attendance_fail_open_when_start_time_missing_or_unreadable():
    """A trava de véspera é fail-open: se o start_time vier ausente ou ilegível, a
    confirmação NÃO é bloqueada, para nunca travar uma confirmação legítima por uma
    anomalia de dado. Comportamento load-bearing, então fica fixado por teste."""
    from app.graph.tools import confirm_attendance
    for st in (None, "não-é-data"):
        client, table, execute = _make_supabase_client()
        execute.return_value = MagicMock(data=[{
            "confirmed_at": None, "status": "scheduled",
            "patient_id": "p-1", "start_time": st,
        }])
        with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
             patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
             patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
            result = await confirm_attendance.coroutine(
                appointment_id="evt-sem-data", state=_make_state(), config=CONFIG,
            )
        table.update.assert_called()        # gravou confirmed_at mesmo sem data válida
        mock_log.assert_awaited()
        assert "Presença confirmada" in result


# ── cancel_appointment ────────────────────────────────────────────────────────

async def test_cancel_appointment_cancels_and_notifies():
    from app.graph.tools import cancel_appointment
    client, table, execute = _make_supabase_client()
    # maybe_single returns appointment data (patient_id casa com o dono do telefone)
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "p-1"})
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await cancel_appointment.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "cancelada" in result.lower()
    assert "INSTRUÇÃO INTERNA" not in result  # paciente sem outras consultas ativas
    mock_cancel.assert_awaited_once_with("cal123", "evt-abc")
    mock_notify.assert_called()


async def test_cancel_appointment_warns_about_remaining_sibling():
    """Primeira consulta infantil = dois agendamentos que coexistem. Ao cancelar um,
    a tool deve avisar (instrução interna) que ainda há consulta ATIVA do mesmo
    paciente, para a Eva não reportar 'as consultas foram canceladas' tendo cancelado
    só uma. Regressão do caso Marcelo Brayner (5581999865181, 13/08/2026): Eva
    anunciou cancelar as duas partes (17/08 e 24/08) mas só chamou cancel_appointment
    na de 17/08 e mesmo assim confirmou ambas — a de 24/08 ficou scheduled."""
    from app.graph.tools import cancel_appointment
    client, table, execute = _make_supabase_client()
    execute.side_effect = [
        MagicMock(data={"start_time": "2026-08-17T14:00:00-03:00", "booking_fee_paid_at": None, "patient_id": "child-1"}),  # appt select
        MagicMock(data=[]),  # status update
        MagicMock(data=[  # outras consultas ativas do MESMO paciente (inclui a que acabou de cancelar)
            {"appointment_id": "evt-cancelada", "start_time": "2026-08-17T14:00:00-03:00"},
            {"appointment_id": "evt-sibling", "start_time": "2026-08-24T14:00:00-03:00"},
        ]),
    ]
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "child-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await cancel_appointment.coroutine(
            appointment_id="evt-cancelada",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "evt-sibling" in result          # aponta a consulta que ainda está ativa
    assert "evt-cancelada" not in result.split("INSTRUÇÃO INTERNA")[1]  # não lista a já cancelada
    assert "24/08/2026" in result


async def test_cancel_appointment_rejects_appointment_of_other_contact():
    """PRIVACIDADE: um appointment_id cujo patient_id NÃO pertence ao contato do
    remetente não pode ser cancelado — nem liberar a vaga no Calendar, nem tocar no
    banco. Fecha o risco de agir sobre a consulta de um paciente não relacionado."""
    from app.graph.tools import cancel_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "estranho-99"})
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await cancel_appointment.coroutine(
            appointment_id="evt-de-outro",
            state=_make_state(),
            config=CONFIG,
        )
    assert "não pertence" in result.lower()
    mock_cancel.assert_not_awaited()   # NÃO liberou a vaga de terceiro
    table.update.assert_not_called()   # NÃO alterou o banco
    mock_notify.assert_not_called()


# ── cancel_all_appointments ──────────────────────────────────────────────────

async def test_cancel_all_appointments_cancels_every_active_one():
    """Cancela as duas partes da primeira consulta do MESMO paciente de uma vez.
    Deve liberar o Calendar de cada uma e marcar todas como canceled."""
    from app.graph.tools import cancel_all_appointments
    from app.database import DOCTOR_IDS
    client, table, execute = _make_supabase_client()
    julio = DOCTOR_IDS["julio"]
    execute.side_effect = [
        MagicMock(data={"patient_id": "child-1"}),  # resolve patient do appointment de referência
        MagicMock(data=[  # select das consultas ativas do paciente
            {"appointment_id": "evt-17", "start_time": "2026-08-17T14:00:00-03:00",
             "booking_fee_paid_at": "2026-08-04T17:57:00-03:00", "doctor_id": julio,
             "patient_id": "child-1", "status": "scheduled"},
            {"appointment_id": "evt-24", "start_time": "2026-08-24T14:00:00-03:00",
             "booking_fee_paid_at": None, "doctor_id": julio,
             "patient_id": "child-1", "status": "scheduled"},
        ]),
        MagicMock(data=[]),  # update evt-17
        MagicMock(data=[]),  # update evt-24
    ]
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-julio"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "child-1", "patient_name": "Marcelo Filho"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await cancel_all_appointments.coroutine(
            appointment_id="evt-17",
            state=_make_state(),
            config=CONFIG,
        )
    assert "2 consulta(s) cancelada(s)" in result
    assert "17/08/2026" in result and "24/08/2026" in result
    assert mock_cancel.await_count == 2  # libera o Calendar das duas
    mock_cancel.assert_any_await("cal-julio", "evt-17")
    mock_cancel.assert_any_await("cal-julio", "evt-24")
    assert mock_log.await_count == 2
    mock_notify.assert_called_once()  # uma única notificação de lote


async def test_cancel_all_appointments_rejects_appointment_of_other_contact():
    """appointment_id cujo patient_id não pertence a este contato → recusa, sem cancelar nada."""
    from app.graph.tools import cancel_all_appointments
    client, table, execute = _make_supabase_client()
    execute.side_effect = [MagicMock(data={"patient_id": "estranho-99"})]  # patient de outro contato
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-julio"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "child-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await cancel_all_appointments.coroutine(
            appointment_id="evt-de-outro",
            state=_make_state(),
            config=CONFIG,
        )
    assert "inválido" in result.lower()
    mock_cancel.assert_not_awaited()
    mock_notify.assert_not_called()


async def test_cancel_all_appointments_no_active_returns_message():
    """Sem consultas ativas: não chama Calendar nem notifica a clínica."""
    from app.graph.tools import cancel_all_appointments
    client, table, execute = _make_supabase_client()
    execute.side_effect = [
        MagicMock(data={"patient_id": "child-1"}),  # resolve patient
        MagicMock(data=[]),                          # select vazio
    ]
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-julio"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock) as mock_cancel, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "child-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await cancel_all_appointments.coroutine(
            appointment_id="evt-17",
            state=_make_state(),
            config=CONFIG,
        )
    assert "não há consultas ativas" in result.lower()
    mock_cancel.assert_not_awaited()
    mock_notify.assert_not_called()


async def test_cancel_all_appointments_preserve_fee_keeps_paid_ones():
    """preserve_fee=True: consultas com taxa paga viram pending_reschedule (FEE_PRESERVED)."""
    from app.graph.tools import cancel_all_appointments
    from app.database import DOCTOR_IDS
    client, table, execute = _make_supabase_client()
    julio = DOCTOR_IDS["julio"]
    execute.side_effect = [
        MagicMock(data={"patient_id": "child-1"}),  # resolve patient
        MagicMock(data=[
            {"appointment_id": "evt-17", "start_time": "2026-08-17T14:00:00-03:00",
             "booking_fee_paid_at": "2026-08-04T17:57:00-03:00", "doctor_id": julio,
             "patient_id": "child-1", "status": "scheduled"},
        ]),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-julio"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "child-1", "patient_name": "Marcelo Filho"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await cancel_all_appointments.coroutine(
            appointment_id="evt-17",
            state=_make_state(),
            config=CONFIG,
            preserve_fee=True,
        )
    # a chamada de update deve ter marcado pending_reschedule
    update_call = [c for c in table.update.call_args_list]
    assert any(c.args and c.args[0].get("status") == "pending_reschedule" for c in update_call)
    assert "FEE_PRESERVED" in result


# ── mark_reschedule_in_progress ───────────────────────────────────────────────

async def test_mark_reschedule_in_progress_first_reschedule_notice():
    """Primeira remarcação dentro do prazo: marca em andamento e avisa que é única."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=10)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": future_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),  # appointment select
        MagicMock(count=0),         # reschedule count
        MagicMock(data=[]),         # cancel_event update
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "único reagendamento" in result.lower()
    assert "get_available_slots" in result


async def test_mark_reschedule_in_progress_count_query_ignores_unpaid_reschedules():
    """A política de 1 remarcação só conta remarcações feitas com a taxa JÁ PAGA.
    A troca de data feita ANTES do pagamento não tem taxa para transferir, então
    não pode consumir o benefício (caso Maria Luiza, 5581988788701, 03/09/2026:
    trocou 02/10→25/09 às 20h37, taxa só entrou às 22h16). A contagem precisa
    filtrar eventos appointment_rescheduled com fee_paid=false."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=10)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": future_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),  # appointment select
        MagicMock(count=0),         # reschedule count
        MagicMock(data=[]),         # cancel_event update
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    # A contagem precisa ter aplicado um filtro que exclui fee_paid=false, mas
    # mantém os eventos antigos (sem a marca, fee_paid nulo) contando como antes.
    or_calls = [c.args[0] for c in table.or_.call_args_list if c.args]
    fee_filter = next((f for f in or_calls if "fee_paid" in f), None)
    assert fee_filter is not None, "count query não filtra por fee_paid"
    assert "fee_paid.is.null" in fee_filter        # eventos antigos continuam contando
    assert "fee_paid.eq.true" in fee_filter        # remarcações com taxa paga contam
    assert "fee_paid.eq.false" not in fee_filter   # pré-pagamento não conta


async def _run_mark_with_count(count):
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": (datetime.now(TZ) + timedelta(days=10)).isoformat(),
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),
        MagicMock(count=count),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc", state=_make_state(), config=CONFIG,
        )
    return result, table


async def test_mark_reschedule_count_scoped_by_appointment_not_phone():
    """Caso Diego Pita: remarcação anterior de OUTRA consulta não bloqueia esta.
    A contagem filtra por metadata->>appointment_id da consulta atual, sem phone."""
    result, table = await _run_mark_with_count(0)
    assert "já utilizou" not in result.lower()
    assert "único reagendamento" in result.lower()
    eq_calls = [c.args for c in table.eq.call_args_list if len(c.args) == 2]
    assert ("metadata->>appointment_id", "evt-abc") in eq_calls
    assert ("event_type", "appointment_rescheduled") in eq_calls
    assert not any(a[0] == "phone" for a in eq_calls)


async def test_mark_reschedule_blocked_when_same_appointment_already_rescheduled():
    """Mesma consulta já remarcada pelo paciente com taxa paga: política bloqueia."""
    result, _ = await _run_mark_with_count(1)
    assert "POLÍTICA DE REAGENDAMENTO" in result
    assert "nova taxa" in result.lower()


async def test_mark_reschedule_in_progress_canceled_status_says_slot_released():
    """Consulta já cancelada (ex: por timeout de taxa não paga): a tool não pode deixar
    a Eva inferir que a consulta ainda está reservada — regressão do caso Larissa
    (5581991947587, 2026-07-15), onde a Eva disse "ainda está reservada" para uma
    consulta que já tinha sido cancelada."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "canceled",
        "patient_id": "user-1",
        "start_time": (datetime.now(TZ) + timedelta(days=10)).isoformat(),
        "booking_fee_paid_at": None,
        "booking_fee_waived": False,
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "cancelada" in result.lower()
    assert "NÃO diga ao paciente que a consulta \"ainda está reservada\"" in result
    assert "get_available_slots" in result
    table.update.assert_not_called()


async def test_mark_reschedule_in_progress_completed_status_reports_real_status():
    """Status diferente de canceled (ex: completed) também não pode ser confundido
    com "ainda reservada/pendente" — a tool deve indicar o status real."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "completed",
        "patient_id": "user-1",
        "start_time": (datetime.now(TZ) - timedelta(days=10)).isoformat(),
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "completed" in result
    assert "NÃO afirme que a consulta ainda" in result
    table.update.assert_not_called()


async def test_mark_reschedule_in_progress_less_than_24h_blocks_free_flow():
    """Regra das 24h precede a regra do primeiro reagendamento: pedido de remarcação
    a menos de 24h da consulta (taxa já paga) deve redirecionar para o fluxo de nova
    cobrança, mesmo sendo a 1ª remarcação do paciente."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    near_start = (datetime.now(TZ) + timedelta(minutes=14)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": near_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "único reagendamento" not in result.lower()
    assert "cancel_appointment" in result
    assert "confirm_appointment" in result
    table.update.assert_not_called()
    mock_log.assert_not_awaited()


async def test_mark_reschedule_in_progress_less_than_24h_fee_unpaid_proceeds_normally():
    """Se a taxa ainda não foi paga, a remarcação segue o fluxo normal mesmo <24h."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    near_start = (datetime.now(TZ) + timedelta(minutes=14)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": near_start,
        "booking_fee_paid_at": None,
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),
        MagicMock(count=0),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" not in result
    assert "get_available_slots" in result


async def test_mark_reschedule_in_progress_morning_appt_before_19h_still_blocks():
    """Consulta de MANHÃ remarcada na véspera, antes das 19h, ainda está a menos de
    24h e com taxa paga — deve recolher a taxa e cobrar nova (caso Benjamim/Kédma,
    5581996535274, 09/09/2026: consulta 10/09 10:00 remarcada às 17:54 do dia
    anterior = 16h antes). O prazo antigo ('19h do dia anterior') deixava passar
    justamente essa janela; a regra de 24h reais pega."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": "2026-09-10T10:00:00-03:00",
        "booking_fee_paid_at": "2026-09-02T00:01:08-03:00",
        "booking_fee_waived": False,
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools.datetime", _FrozenDTWedBefore19), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "nova taxa" in result.lower()
    assert "cancel_appointment" in result
    assert "confirm_appointment" in result
    table.update.assert_not_called()
    mock_log.assert_not_awaited()


async def test_mark_reschedule_in_progress_silent_mode_bypasses_24h_guard():
    """Reagendamento iniciado pela atendente (silent_mode) ignora a checagem das 24h."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    near_start = (datetime.now(TZ) + timedelta(minutes=14)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": near_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),
        MagicMock(count=0),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(silent_mode=True),
            config=CONFIG,
            initiated_by="clinic",
        )
    assert "INSTRUÇÃO INTERNA" not in result
    assert "get_available_slots" in result


async def test_mark_reschedule_in_progress_silent_mode_without_initiated_by_asks_clarification():
    """Nota da atendente sem deixar claro quem pediu a remarcação: Eva deve perguntar
    (em nota privada) antes de prosseguir, em vez de assumir um lado."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=10)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": future_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(silent_mode=True),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "a pedido do paciente" in result.lower()
    assert "clínica" in result.lower()
    table.update.assert_not_called()
    mock_log.assert_not_awaited()


async def test_mark_reschedule_in_progress_silent_mode_persists_clinic_initiated():
    """Quando a atendente esclarece que a remarcação é por iniciativa da clínica,
    isso deve ser gravado no agendamento para não contar como remarcação do paciente."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=10)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": future_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),  # appointment select
        MagicMock(data=[]),         # cancel_event update
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(silent_mode=True),
            config=CONFIG,
            initiated_by="clinic",
        )
    assert "INSTRUÇÃO INTERNA" not in result
    assert "get_available_slots" in result
    update_call = table.update.call_args
    assert update_call[0][0].get("reschedule_initiated_by") == "clinic"


async def test_mark_reschedule_in_progress_non_silent_mode_always_persists_patient():
    """Fora do silent_mode, quem inicia é sempre o próprio paciente."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=10)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": future_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),  # appointment select
        MagicMock(count=0),         # reschedule count
        MagicMock(data=[]),         # cancel_event update
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    update_call = table.update.call_args
    assert update_call[0][0].get("reschedule_initiated_by") == "patient"


async def test_mark_reschedule_in_progress_count_query_excludes_clinic_initiated():
    """A contagem de remarcações do paciente não deve considerar reagendamentos
    marcados como iniciativa da clínica (senão o médico remarcar consome o
    benefício de remarcação grátis do paciente)."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=10)).isoformat()
    appt_data = {
        "appointment_id": "evt-abc",
        "status": "scheduled",
        "patient_id": "user-1",
        "start_time": future_start,
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
    }
    execute.side_effect = [
        MagicMock(data=appt_data),
        MagicMock(count=0),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(),
            config=CONFIG,
        )
    or_filters = [c.args[0] for c in table.or_.call_args_list if c.args]
    assert "metadata->>initiated_by.is.null,metadata->>initiated_by.eq.patient" in or_filters


# ── reschedule_appointment ────────────────────────────────────────────────────

async def test_reschedule_appointment_updates_event_and_notifies():
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "user-1", "patients": {"name": "Maria"}})
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "remarcada" in result.lower()
    mock_update.assert_awaited_once()
    mock_notify.assert_called()


async def test_reschedule_born_confirmed_when_tomorrow():
    """Remarcar para amanhã nasce confirmada: grava confirmed_at e pinta o evento."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-01-01T09:00:00+00:00",  # data antiga (passado): a data mudou
        "patient_id": "user-1", "patients": {"name": "Maria"},
        "booking_fee_paid_at": None, "booking_fee_waived": False,
        "reschedule_initiated_by": "patient",
    })
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    # Neutraliza o calendário real de bloqueios: "amanhã" é dinâmico e, em dias que
    # caem numa exceção (schedule_overrides) do médico, o reschedule recusaria o horário e o
    # teste falharia dependendo da data em que o CI roda (ex.: julio bloqueado em
    # 19/10/2026).
    with patch("app.schedule_overrides._CACHE", {}), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime=tomorrow.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    payload = table.update.call_args[0][0]
    assert payload.get("confirmed_at") is not None
    mock_mark.assert_awaited_once_with("cal123", "evt-abc")


async def test_reschedule_clears_confirmed_when_far():
    """Remarcar para data distante zera confirmed_at (comportamento atual preservado)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-01-01T09:00:00+00:00",
        "patient_id": "user-1", "patients": {"name": "Maria"},
        "booking_fee_paid_at": None, "booking_fee_waived": False,
        "reschedule_initiated_by": "patient",
    })
    far = (datetime.now(TZ) + timedelta(days=7)).replace(hour=10, minute=0, second=0, microsecond=0)
    # Mesma proteção do teste de "amanhã": data dinâmica não pode depender do
    # calendário real de bloqueios do médico.
    with patch("app.schedule_overrides._CACHE", {}), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime=far.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    payload = table.update.call_args[0][0]
    assert payload.get("confirmed_at") is None
    mock_mark.assert_not_awaited()


# ── lote mark_reschedule_in_progress + reschedule_appointment ────────────────
# Caso Maria Augusta (5587996056531, 29/09/2026): a Eva chamou as duas tools na
# mesma resposta, o ToolNode rodou em paralelo e o reschedule leu a consulta como
# "scheduled" antes de o mark apagar o evento — moveu o evento apagado para a nova
# data e a consulta sumiu do Google Calendar.

def _batch_state(appointment_id="evt-abc"):
    from langchain_core.messages import AIMessage
    ai = AIMessage(content="", tool_calls=[
        {"name": "mark_reschedule_in_progress", "args": {"appointment_id": appointment_id},
         "id": "call-mark", "type": "tool_call"},
        {"name": "reschedule_appointment",
         "args": {"appointment_id": appointment_id, "new_slot_datetime": "2026-12-07T14:00:00",
                  "slot_duration_minutes": 60},
         "id": "call-resched", "type": "tool_call"},
    ])
    return _make_state(messages=[ai])


def test_sibling_mark_call_id_only_when_both_tools_in_batch():
    from langchain_core.messages import AIMessage
    from app.graph.tools import _sibling_mark_call_id
    assert _sibling_mark_call_id(_batch_state(), "evt-abc") == "call-mark"
    # Outra consulta: não é irmã.
    assert _sibling_mark_call_id(_batch_state(), "evt-outra") is None
    # Só o mark no lote (fluxo normal, reschedule vem depois): nada a esperar.
    only_mark = AIMessage(content="", tool_calls=[
        {"name": "mark_reschedule_in_progress", "args": {"appointment_id": "evt-abc"},
         "id": "call-mark", "type": "tool_call"},
    ])
    assert _sibling_mark_call_id(_make_state(messages=[only_mark]), "evt-abc") is None
    assert _sibling_mark_call_id(_make_state(), "evt-abc") is None


def _stateful_appt_client(status_box):
    client, table, execute = _make_supabase_client()

    async def _exec(*a, **k):
        return MagicMock(data={
            "start_time": "2026-12-03T19:00:00+00:00",
            "patient_id": "user-1",
            "patients": {"name": "Maria"},
            "status": status_box["status"],
            "booking_fee_paid_at": "2026-11-01T10:00:00-03:00",
            "booking_fee_waived": False,
            "reschedule_initiated_by": "patient",
        })
    execute.side_effect = _exec
    return client


async def test_reschedule_in_same_batch_waits_for_mark_and_creates_new_event():
    import asyncio
    from app.graph.tools import reschedule_appointment, mark_reschedule_in_progress
    status_box = {"status": "scheduled"}
    client = _stateful_appt_client(status_box)

    async def _fake_mark_impl(appointment_id, state, config, initiated_by):
        await asyncio.sleep(0.05)  # o reschedule já começou e precisa esperar
        status_box["status"] = "pending_reschedule"
        return "Reagendamento marcado como em andamento."

    state = _batch_state()
    with patch("app.graph.tools._mark_reschedule_in_progress_impl", side_effect=_fake_mark_impl), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-novo") as mock_create, \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        resched_res, _ = await asyncio.gather(
            reschedule_appointment.coroutine(
                appointment_id="evt-abc", new_slot_datetime="2026-12-07T14:00:00",
                slot_duration_minutes=60, state=state, config=CONFIG,
            ),
            mark_reschedule_in_progress.coroutine(
                appointment_id="evt-abc", state=state, config=CONFIG,
            ),
        )
    # Viu o pending_reschedule do mark: cria evento novo, não mexe no apagado.
    mock_create.assert_awaited_once()
    mock_update.assert_not_awaited()
    assert "remarcada" in resched_res.lower()
    from app.graph.tools import _MARK_DONE
    assert "call-mark" not in _MARK_DONE


async def test_reschedule_in_same_batch_refuses_when_mark_refuses():
    import asyncio
    from app.graph.tools import reschedule_appointment, mark_reschedule_in_progress
    status_box = {"status": "scheduled"}
    client = _stateful_appt_client(status_box)

    async def _refusing_mark_impl(appointment_id, state, config, initiated_by):
        await asyncio.sleep(0.02)
        return "POLÍTICA DE REAGENDAMENTO: este paciente já utilizou o reagendamento disponível."

    state = _batch_state()
    with patch("app.graph.tools._mark_reschedule_in_progress_impl", side_effect=_refusing_mark_impl), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        resched_res, _ = await asyncio.gather(
            reschedule_appointment.coroutine(
                appointment_id="evt-abc", new_slot_datetime="2026-12-07T14:00:00",
                slot_duration_minutes=60, state=state, config=CONFIG,
            ),
            mark_reschedule_in_progress.coroutine(
                appointment_id="evt-abc", state=state, config=CONFIG,
            ),
        )
    assert "NÃO foi remarcada" in resched_res
    mock_update.assert_not_awaited()
    mock_create.assert_not_awaited()
    mock_log.assert_not_awaited()


async def test_reschedule_appointment_clears_confirmed_at():
    """Ao remarcar, a confirmação de presença da data ANTIGA não pode sobreviver:
    reschedule_appointment deve zerar confirmed_at junto com os flags de lembrete.
    Sem isso, a trava de idempotência de confirm_attendance suprime a confirmação
    genuína da nova data e o evento no Calendar nunca é marcado (caso Isaac 13/09)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-03-23T09:00:00+00:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "confirmed_at": "2026-03-22T10:00:00+00:00",
        "status": "scheduled",
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    # o UPDATE da remarcação é o que carrega os flags de lembrete zerados
    reschedule_update = next(
        c.args[0] for c in table.update.call_args_list
        if c.args and isinstance(c.args[0], dict) and "reminder_day_before_sent_at" in c.args[0]
    )
    assert "confirmed_at" in reschedule_update, "remarcação não zerou confirmed_at"
    assert reschedule_update["confirmed_at"] is None


async def test_reschedule_appointment_event_records_fee_paid_true_when_fee_paid():
    """O evento appointment_rescheduled deve registrar fee_paid=True quando a taxa
    de reserva já estava paga no momento da remarcação — é isso que a política de
    1 remarcação usa depois para saber se essa troca consumiu o benefício."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    # Datas no futuro (>24h): a trava das 24h só bloqueia remarcação de taxa paga
    # dentro do prazo — aqui queremos o fluxo normal para checar o evento gravado.
    old_start = (datetime.now(TZ) + timedelta(days=10)).replace(microsecond=0)
    new_slot = (datetime.now(TZ) + timedelta(days=12)).replace(minute=0, second=0, microsecond=0)
    execute.return_value = MagicMock(data={
        "start_time": old_start.isoformat(),
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
        "status": "scheduled",
    }, count=0)  # count=0: primeira remarcação — o backstop da 2ª não dispara
    # Datas relativas a "agora": zera as exceções de agenda (feriado/bloqueio)
    # para o teste não depender do calendário real do médico. Em 30/09/2026,
    # hoje+12 caía no feriado de 12/10 e a tool recusava antes do evento.
    with patch("app.schedule_overrides._CACHE", {}), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime=new_slot.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    resched = next(
        c for c in mock_log.call_args_list
        if c.args and c.args[0] == "appointment_rescheduled"
    )
    assert resched.args[2]["fee_paid"] is True


async def test_reschedule_appointment_second_reschedule_blocks_and_requires_new_fee():
    """Backstop determinístico da política de 1 remarcação: se o paciente já usou o
    reagendamento que aproveita a taxa (count>=1 de appointment_rescheduled pago),
    reschedule_appointment NÃO remarca carregando a taxa antiga — devolve instrução
    para cobrar uma nova taxa via cancelar + confirmar. Sem este backstop a taxa antiga
    era carregada e o R$100 novo caía como 'Pagamento Parcial' (caso Diego Pita,
    03/11/2026). Espelha a trava das 24h que já existe logo acima."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    old_start = (datetime.now(TZ) + timedelta(days=10)).replace(microsecond=0)
    new_slot = (datetime.now(TZ) + timedelta(days=12)).replace(minute=0, second=0, microsecond=0)
    # count=1: já houve uma remarcação paga antes → esta é a SEGUNDA.
    execute.return_value = MagicMock(data={
        "start_time": old_start.isoformat(),
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
        "reschedule_initiated_by": "patient",
        "status": "scheduled",
    }, count=1)
    with patch("app.schedule_overrides._CACHE", {}), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime=new_slot.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "nova taxa de reserva" in result.lower()
    mock_update.assert_not_awaited()  # não remarcou por cima
    assert not any(
        c.args and c.args[0] == "appointment_rescheduled" for c in mock_log.call_args_list
    ), "não deve registrar appointment_rescheduled na segunda remarcação bloqueada"


async def test_reschedule_appointment_backstop_scoped_by_appointment_not_phone():
    """Caso Diego Pita: remarcação anterior de OUTRA consulta do mesmo telefone não
    pode disparar o backstop da nova taxa. A contagem é escopada por
    metadata->>appointment_id da consulta atual (sem filtro de phone); com count=0
    para esta consulta, a remarcação segue e a taxa é preservada."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    old_start = (datetime.now(TZ) + timedelta(days=10)).replace(microsecond=0)
    new_slot = (datetime.now(TZ) + timedelta(days=12)).replace(minute=0, second=0, microsecond=0)
    execute.return_value = MagicMock(data={
        "start_time": old_start.isoformat(),
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "booking_fee_paid_at": "2026-01-01T10:00:00-03:00",
        "booking_fee_waived": False,
        "status": "scheduled",
    }, count=0)  # nenhuma remarcação desta consulta (a outra é de outro appointment_id)
    with patch("app.schedule_overrides._CACHE", {}), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime=new_slot.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "nova taxa de reserva" not in result.lower()
    mock_update.assert_awaited()  # remarcou normalmente, sem cobrar 2ª taxa
    eq_calls = [c.args for c in table.eq.call_args_list if len(c.args) == 2]
    assert ("metadata->>appointment_id", "evt-abc") in eq_calls
    assert ("event_type", "appointment_rescheduled") in eq_calls
    assert not any(a[0] == "phone" for a in eq_calls)


async def test_reschedule_appointment_event_records_fee_paid_false_when_unpaid():
    """Se a taxa ainda NÃO foi paga, o evento appointment_rescheduled grava
    fee_paid=False — assim a política de 1 remarcação não conta essa troca."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-03-23T09:00:00+00:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "booking_fee_paid_at": None,
        "booking_fee_waived": False,
        "status": "scheduled",
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    resched = next(
        c for c in mock_log.call_args_list
        if c.args and c.args[0] == "appointment_rescheduled"
    )
    assert resched.args[2]["fee_paid"] is False


async def test_reschedule_appointment_within_24h_paid_fee_refuses():
    """Backstop determinístico da regra das 24h: se a Eva pular o aviso do
    mark_reschedule_in_progress e chamar reschedule_appointment direto para uma
    consulta a MENOS de 24h com a taxa já paga, a tool recusa em vez de reaproveitar
    a taxa preservando booking_fee_paid_at na mesma linha (caso Benjamim/Kédma,
    5581996535274: consulta 10/09 10:00 remarcada às 17:54 do dia anterior)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-09-10T10:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Benjamim"},
        "booking_fee_paid_at": "2026-09-02T00:01:08-03:00",
        "booking_fee_waived": False,
        "status": "scheduled",
    })
    with patch("app.graph.tools.datetime", _FrozenDTWedBefore19), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-09-14T11:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "nova taxa" in result.lower()
    mock_update.assert_not_awaited()
    mock_create.assert_not_awaited()
    mock_notify.assert_not_called()
    assert not any(
        c.args and c.args[0] == "appointment_rescheduled"
        for c in mock_log.call_args_list
    )


async def test_reschedule_appointment_more_than_24h_paid_fee_proceeds():
    """A trava das 24h não pode bloquear remarcações no prazo: com 24h ou mais de
    antecedência e taxa paga, reschedule_appointment segue o fluxo normal e preserva
    a taxa (atualiza a mesma linha, sem tocar em booking_fee_paid_at)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-09-12T10:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Benjamim"},
        "booking_fee_paid_at": "2026-09-02T00:01:08-03:00",
        "booking_fee_waived": False,
        "status": "scheduled",
    }, count=0)  # count=0: primeira remarcação — o backstop da 2ª não dispara
    with patch("app.graph.tools.datetime", _FrozenDTWedBefore19), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-09-13T11:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "remarcada" in result.lower()
    mock_update.assert_awaited_once()
    update_data = table.update.call_args[0][0]
    assert "booking_fee_paid_at" not in update_data


_CLINIC_SWAP_MSGS = [
    HumanMessage(content="[Instrução da atendente]: Eva, oferte o horário das 14 horas para a paciente. Se ela confirmar, realize a troca."),
    HumanMessage(content="Confirmado"),
]


def _near_paid_appt():
    """Consulta de hoje, com taxa paga, a poucas horas — dentro da janela das 24h."""
    old = (datetime.now(TZ) + timedelta(hours=16)).replace(minute=0, second=0, microsecond=0)
    return old, {
        "start_time": old.isoformat(),
        "patient_id": "user-1",
        "patients": {"name": "Mariana"},
        "booking_fee_paid_at": "2026-09-24T13:46:35-03:00",
        "booking_fee_waived": False,
        "status": "scheduled",
    }


async def _run_reschedule(state, appt_data, new_slot, **kwargs):
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=appt_data)
    # Datas relativas a "agora": zera as exceções de agenda (recesso/bloqueio)
    # para o teste não depender do calendário real do médico.
    with patch("app.schedule_overrides._CACHE", {}), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime=new_slot.strftime("%Y-%m-%dT%H:%M:%S"),
            slot_duration_minutes=60,
            state=state,
            config=CONFIG,
            **kwargs,
        )
    return result, table, mock_update, mock_log


async def test_reschedule_appointment_clinic_swap_within_24h_keeps_fee():
    """Troca proposta pela clínica por nota privada e confirmada pelo paciente
    (silent_mode=False na confirmação) não cai na regra das 24h: remarca na mesma
    linha, preserva a taxa e registra initiated_by=clinic (caso Mariana Gadelha,
    5581993062020, 27/09/2026: a Eva cancelou a consulta paga e cobrou outra taxa)."""
    old, appt = _near_paid_appt()
    result, table, mock_update, mock_log = await _run_reschedule(
        _make_state(messages=list(_CLINIC_SWAP_MSGS)), appt, old - timedelta(hours=2),
        initiated_by="clinic",
    )
    assert "remarcada" in result.lower()
    mock_update.assert_awaited_once()
    update_data = next(
        c.args[0] for c in table.update.call_args_list
        if c.args and isinstance(c.args[0], dict) and "start_time" in c.args[0]
    )
    assert "booking_fee_paid_at" not in update_data
    assert update_data["reschedule_initiated_by"] == "clinic"
    resched = next(c for c in mock_log.call_args_list if c.args and c.args[0] == "appointment_rescheduled")
    assert resched.args[2]["initiated_by"] == "clinic"


async def test_reschedule_appointment_clinic_claim_without_note_still_refuses():
    """initiated_by="clinic" sem nota recente da atendente é ignorado: o paciente
    não consegue se isentar da regra das 24h sozinho."""
    old, appt = _near_paid_appt()
    result, _, mock_update, _ = await _run_reschedule(
        _make_state(messages=[HumanMessage(content="quero trocar pra 14h")]), appt,
        old - timedelta(hours=2), initiated_by="clinic",
    )
    assert "INSTRUÇÃO INTERNA" in result
    assert "nova taxa" in result.lower()
    assert "EXCEÇÃO" not in result
    mock_update.assert_not_awaited()


async def test_reschedule_appointment_within_24h_with_note_hints_clinic():
    """Com nota da atendente recente e sem initiated_by, a recusa das 24h avisa a
    Eva de que troca da clínica deve ser refeita com initiated_by="clinic"."""
    old, appt = _near_paid_appt()
    result, _, mock_update, _ = await _run_reschedule(
        _make_state(messages=list(_CLINIC_SWAP_MSGS)), appt, old - timedelta(hours=2),
    )
    assert "INSTRUÇÃO INTERNA" in result
    assert 'initiated_by="clinic"' in result
    mock_update.assert_not_awaited()


async def test_reschedule_appointment_old_attendant_note_does_not_count():
    """Uma nota antiga, com várias mensagens do paciente depois, não isenta."""
    from app.graph.tools import _CLINIC_NOTE_LOOKBACK_HUMAN_MSGS
    old, appt = _near_paid_appt()
    msgs = [_CLINIC_SWAP_MSGS[0]] + [
        HumanMessage(content=f"msg {i}") for i in range(_CLINIC_NOTE_LOOKBACK_HUMAN_MSGS)
    ]
    result, _, mock_update, _ = await _run_reschedule(
        _make_state(messages=msgs), appt, old - timedelta(hours=2), initiated_by="clinic",
    )
    assert "nova taxa" in result.lower()
    mock_update.assert_not_awaited()


async def test_mark_reschedule_in_progress_clinic_swap_outside_silent_mode_bypasses_24h():
    """Mesmo caso pelo mark_reschedule_in_progress: fora do silent_mode, com nota
    recente da atendente e initiated_by="clinic", não recusa pela regra das 24h e
    grava reschedule_initiated_by=clinic."""
    from app.graph.tools import mark_reschedule_in_progress
    client, table, execute = _make_supabase_client()
    near_start = (datetime.now(TZ) + timedelta(hours=16)).isoformat()
    execute.side_effect = [
        MagicMock(data={
            "appointment_id": "evt-abc", "status": "scheduled", "patient_id": "user-1",
            "start_time": near_start, "booking_fee_paid_at": "2026-09-24T13:46:35-03:00",
            "booking_fee_waived": False,
        }),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal-123"), \
         patch("app.google_calendar.cancel_event", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await mark_reschedule_in_progress.coroutine(
            appointment_id="evt-abc",
            state=_make_state(messages=list(_CLINIC_SWAP_MSGS)),
            config=CONFIG,
            initiated_by="clinic",
        )
    assert "INSTRUÇÃO INTERNA" not in result
    assert "único reagendamento" not in result.lower()
    assert table.update.call_args[0][0]["reschedule_initiated_by"] == "clinic"


async def test_reschedule_appointment_blocks_when_new_slot_busy():
    """reschedule_appointment deve recusar gravar um novo horário que já está
    ocupado por outro agendamento no Calendar — sem isso, uma oferta desatualizada
    confirmada depois pode colidir com um horário que outro paciente já confirmou
    nesse meio-tempo (caso Raynner/Bernardo, 23/07/2026 19h com o Dr. Júlio).
    confirm_appointment já tinha esse busy-check; reschedule_appointment não tinha."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-03-20T09:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[
             {"start": "2026-03-25T10:00:00-03:00", "end": "2026-03-25T11:00:00-03:00"}
         ]):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert "ocupado" in result.lower()
    mock_update.assert_not_awaited()
    mock_create.assert_not_awaited()


async def test_confirm_appointment_guard0_encaixe_routes_reschedule_without_grid_lookup():
    """Quando a atendente pede um ENCAIXE (force_encaixe=True) para um paciente que já
    tem consulta, o Guard 0 continua bloqueando a criação de uma 2ª consulta — mas NÃO
    pode mandar a Eva passar por get_available_slots (a grade padrão derruba o horário
    fora dela, e o encaixe some — caso Leticia Pimentel, 5581996332827, 24/08/2026).
    A instrução deve mandar remarcar DIRETO para o horário do encaixe, com force_encaixe."""
    from datetime import timezone as _tz
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    _future = (datetime.now(_tz.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    execute.side_effect = [
        MagicMock(data=[{"appointment_id": "old-evt-1", "start_time": _future,
                          "status": "scheduled"}]),
    ]
    _patient = {"id": "patient-1", "patient_name": "Maria"}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_patient]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=_patient), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-08-26T13:20:00",
            slot_duration_minutes=60,
            state=_make_state(silent_mode=True, user_db_id="patient-1"),
            config=CONFIG,
            force_encaixe=True,
        )
    # Ainda bloqueia a criação de uma 2ª consulta e passa pela remarcação
    assert "NÃO crie um novo agendamento" in result
    assert "mark_reschedule_in_progress" in result
    # ...mas manda remarcar direto para o encaixe, sem consultar a grade
    assert "reschedule_appointment" in result
    assert "2026-08-26T13:20:00" in result
    assert "force_encaixe" in result
    # A grade padrão NÃO pode ser consultada — ela derruba o horário do encaixe
    assert "NÃO chame get_available_slots" in result
    mock_create.assert_not_called()


async def test_reschedule_appointment_force_encaixe_skips_busy_check():
    """force_encaixe pula o busy-check no reschedule: a atendente pediu explicitamente
    para encaixar sobre um horário fora da grade (que pode até sobrepor)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-20T09:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Leticia"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="bruna"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.create_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[
             {"start": "2026-08-26T14:00:00-03:00", "end": "2026-08-26T15:00:00-03:00"}
         ]):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-08-26T13:20:00",
            slot_duration_minutes=60,
            state=_make_state(silent_mode=True),
            config=CONFIG,
            modality="presencial",
            force_encaixe=True,
        )
    assert "ocupado" not in result.lower()
    mock_update.assert_awaited_once()


async def test_reschedule_appointment_force_encaixe_bruna_20min_becomes_40():
    """Encaixe da Dra. Bruna começando a :20 dura 40min também no reschedule, para não
    bloquear o slot regular da hora seguinte (espelha confirm_appointment)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-20T09:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Leticia"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="bruna"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.create_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-08-26T13:20:00",
            slot_duration_minutes=60,
            state=_make_state(silent_mode=True),
            config=CONFIG,
            modality="presencial",
            force_encaixe=True,
        )
    assert mock_update.await_args.kwargs.get("slot_minutes") == 40


async def test_reschedule_appointment_resets_reminder_fields():
    """Reagendar deve zerar reminder_day_before_sent_at e reminder_day_of_sent_at."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "user-1", "patients": {"name": "Maria"}})
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    update_call = table.update.call_args
    assert update_call is not None
    update_data = update_call[0][0]
    assert update_data.get("reminder_day_before_sent_at") is None
    assert update_data.get("reminder_day_of_sent_at") is None
    assert "reminder_day_before_sent_at" in update_data
    assert "reminder_day_of_sent_at" in update_data


async def test_reschedule_appointment_logs_initiated_by_from_appointment_record():
    """O evento appointment_rescheduled deve refletir reschedule_initiated_by
    gravado pelo mark_reschedule_in_progress, não apenas o silent_mode atual."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-03-23T09:00:00+00:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "reschedule_initiated_by": "clinic",
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log_event, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(silent_mode=True),
            config=CONFIG,
        )
    logged = [c for c in mock_log_event.call_args_list if c.args[0] == "appointment_rescheduled"]
    assert len(logged) == 1
    assert logged[0].args[2]["initiated_by"] == "clinic"


async def test_reschedule_appointment_respects_modality_restriction():
    """reschedule_appointment deve respeitar modality_restriction do state."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    appt_data = {
        "start_time": "2026-03-20T09:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.schedule_overrides._CACHE", {}), \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"):
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-orig",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(modality_restriction="online"),
            config=CONFIG,
            modality="presencial",  # LLM passed presencial — should be overridden
        )
    assert mock_update.called
    _, kwargs = mock_update.call_args
    assert kwargs.get("modality") == "online"


async def test_reschedule_appointment_same_datetime_logs_modality_changed():
    """Se new_slot_datetime é o mesmo horário já agendado (só a modalidade muda),
    não deve contar como o reagendamento gratuito do paciente."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    appt_data = {
        "start_time": "2026-03-25T13:00:00+00:00",  # 10:00 em Recife (UTC-3)
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log_event, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
            modality="online",
        )
    logged_event_types = [call.args[0] for call in mock_log_event.call_args_list]
    assert "modality_changed" in logged_event_types
    assert "appointment_rescheduled" not in logged_event_types


async def test_reschedule_appointment_same_datetime_preserves_confirmed_at():
    """Troca de modalidade por engano (a Eva chamou reschedule em vez de
    change_modality, mantendo a MESMA data/hora) NÃO pode zerar a confirmação de
    presença de uma consulta já confirmada: como a data não muda, confirmed_at e a
    marca ✅/verde no Calendar continuam valendo. Só a remarcação de verdade (data
    nova) zera a confirmação (caso Isaac)."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-03-25T13:00:00+00:00",  # 10:00 em Recife (UTC-3)
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "confirmed_at": "2026-03-24T10:00:00+00:00",
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",  # mesma data/hora
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
            modality="online",
        )
    reschedule_update = next(
        c.args[0] for c in table.update.call_args_list
        if c.args and isinstance(c.args[0], dict) and "reminder_day_before_sent_at" in c.args[0]
    )
    assert reschedule_update["confirmed_at"] == "2026-03-24T10:00:00+00:00", \
        "troca de modalidade (mesma data) não pode zerar confirmed_at"
    # o evento no Calendar mantém a marca de confirmado (✅ + verde)
    assert mock_update.await_args.kwargs.get("confirmed") is True


async def test_reschedule_appointment_new_datetime_still_clears_calendar_mark():
    """Remarcação de verdade (data nova) continua tirando a marca de confirmado do
    evento no Calendar — a confirmação da data antiga não vale para a data nova."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-03-23T09:00:00+00:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
        "confirmed_at": "2026-03-22T10:00:00+00:00",
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await reschedule_appointment.coroutine(
            appointment_id="evt-abc",
            new_slot_datetime="2026-03-25T10:00:00",  # data nova
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    assert mock_update.await_args.kwargs.get("confirmed") is False


async def test_change_modality_keeps_calendar_confirmation_mark_when_confirmed():
    """change_modality não muda a data, então a confirmação de presença segue
    válida — o evento no Calendar deve manter a marca ✅/verde (confirmed=True)."""
    from app.graph.tools import change_modality
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-03T18:00:00+00:00",   # 15:00 em Recife
        "end_time": "2026-08-03T19:00:00+00:00",
        "patient_id": "user-1",
        "modality": "presencial",
        "confirmed_at": "2026-08-02T10:00:00+00:00",
        "patients": {"name": "Maria", "email": "maria@example.com"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await change_modality.coroutine(
            appointment_id="evt-abc",
            new_modality="online",
            state=_make_state(),
            config=CONFIG,
        )
    assert mock_update.await_args.kwargs.get("confirmed") is True


async def test_change_modality_does_not_mark_calendar_when_unconfirmed():
    """Se a consulta ainda não foi confirmada, change_modality não pode inventar a
    marca ✅/verde no Calendar — confirmed=False."""
    from app.graph.tools import change_modality
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-03T18:00:00+00:00",
        "end_time": "2026-08-03T19:00:00+00:00",
        "patient_id": "user-1",
        "modality": "presencial",
        "confirmed_at": None,
        "patients": {"name": "Maria", "email": "maria@example.com"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        await change_modality.coroutine(
            appointment_id="evt-abc",
            new_modality="online",
            state=_make_state(),
            config=CONFIG,
        )
    assert mock_update.await_args.kwargs.get("confirmed") is False


async def test_confirm_appointment_presencial_restriction_on_online_only_slot():
    """Restrição presencial NÃO pode sobrepor slot online-only — deve continuar online."""
    from app.graph.tools import confirm_appointment
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-onlineonly") as mock_create, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar.get_modality_for_slot", return_value="online"):  # slot is online-only
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(modality_restriction="presencial"),  # restriction says presencial
            config=CONFIG,
            modality="presencial",
        )
    assert "evt-onlineonly" in result
    _, kwargs = mock_create.call_args
    assert kwargs.get("modality") == "online"  # online-only wins over presencial restriction


# ── keep_original_appointment ─────────────────────────────────────────────────

def _keep_original_appt_data(**overrides):
    start = datetime(2026, 8, 31, 9, 0, tzinfo=TZ)
    data = {
        "appointment_id": "evt-old",
        "status": "pending_reschedule",
        "patient_id": "user-1",
        "start_time": start.astimezone(ZoneInfo("UTC")).isoformat(),
        "end_time": (start + timedelta(minutes=60)).astimezone(ZoneInfo("UTC")).isoformat(),
        "modality": "presencial",
        "patients": {"name": "Pedro Lins", "email": "pedro@example.com"},
    }
    data.update(overrides)
    return data


async def test_keep_original_appointment_recreates_event_and_restores_status():
    """Paciente desiste da remarcação com o slot original ainda livre: recria o
    evento no Calendar (horário local de Recife) e volta o status para scheduled,
    sem tocar em booking_fee_paid_at/paid_at (caso Pedro Lins, 31/08/2026 09:00,
    Dr. Júlio — a Eva dizia "consulta mantida" mas nada era revertido)."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    execute.side_effect = [
        MagicMock(data=_keep_original_appt_data()),  # appointment select
        MagicMock(data=[]),                          # update
    ]
    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-new") as mock_create, \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "mantida" in result.lower()
    assert "evt-new" in result
    mock_create.assert_awaited_once()
    _, create_kwargs = mock_create.call_args
    # start_time do banco (UTC) deve chegar ao Calendar convertido para Recife
    assert create_kwargs["start"] == datetime(2026, 8, 31, 9, 0, tzinfo=TZ)
    assert create_kwargs["slot_minutes"] == 60
    assert create_kwargs["patient_name"] == "Pedro Lins"
    assert create_kwargs["modality"] == "presencial"
    update_data = table.update.call_args[0][0]
    assert update_data["status"] == "scheduled"
    assert update_data["appointment_id"] == "evt-new"
    assert update_data["reschedule_requested_at"] is None
    # taxa/pagamento preservados: o update não pode tocar nesses campos
    assert "booking_fee_paid_at" not in update_data
    assert "paid_at" not in update_data
    mock_notify.assert_called()


async def test_keep_original_appointment_slot_taken_offers_alternatives():
    """Slot original já ocupado por outro paciente: não recria nada, mantém
    pending_reschedule e instrui a Eva a oferecer novos horários."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=_keep_original_appt_data())
    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create, \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[
             {"start": "2026-08-31T09:00:00-03:00", "end": "2026-08-31T10:00:00-03:00"}
         ]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "ocupado" in result.lower()
    assert "get_available_slots" in result
    mock_create.assert_not_awaited()
    table.update.assert_not_called()


async def test_keep_original_appointment_already_scheduled_is_noop():
    """Consulta já está scheduled (nada a reverter): não mexe no Calendar nem no banco."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=_keep_original_appt_data(status="scheduled"))
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "já está ativa" in result.lower()
    mock_create.assert_not_awaited()
    table.update.assert_not_called()


async def test_keep_original_appointment_canceled_status_reports_real_status():
    """Consulta cancelada não pode ser "mantida" — a Eva não pode dizer que está tudo certo."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=_keep_original_appt_data(status="canceled"))
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]):
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "cancelada" in result.lower()
    assert "get_available_slots" in result
    table.update.assert_not_called()


async def test_keep_original_appointment_rejects_other_patients_appointment():
    """appointment_id de outro paciente: recusa sem tocar em nada."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=_keep_original_appt_data(patient_id="user-999"))
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]):
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "inválido" in result.lower()
    table.update.assert_not_called()


async def test_keep_original_appointment_past_slot_redirects_to_reschedule():
    """Horário original já passou: impossível manter — instrui a seguir a remarcação."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    past = datetime.now(TZ) - timedelta(days=2)
    execute.return_value = MagicMock(data=_keep_original_appt_data(
        start_time=past.isoformat(),
        end_time=(past + timedelta(minutes=60)).isoformat(),
    ))
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    assert "já passou" in result.lower()
    assert "get_available_slots" in result
    mock_create.assert_not_awaited()
    table.update.assert_not_called()


async def test_keep_original_appointment_calendar_failure_keeps_pending_status():
    """create_event falhou: não pode marcar scheduled sem evento no Calendar —
    o status continua pending_reschedule e a Eva é avisada do erro."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=_keep_original_appt_data())
    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, side_effect=Exception("boom")), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    assert "Não foi possível" in result
    table.update.assert_not_called()


async def test_keep_original_born_confirmed_when_tomorrow():
    """Reverter para o horário original que cai amanhã nasce confirmada."""
    from app.graph.tools import keep_original_appointment
    client, table, execute = _make_supabase_client()
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
    end = tomorrow + timedelta(minutes=60)
    execute.return_value = MagicMock(data={
        "appointment_id": "evt-old", "status": "pending_reschedule",
        "patient_id": "user-1",
        "start_time": tomorrow.isoformat(), "end_time": end.isoformat(),
        "modality": "presencial", "patients": {"name": "Maria", "email": "m@x.com"},
    })
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools._resolve_doctor", new_callable=AsyncMock, return_value="julio"), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-new"), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark:
        await keep_original_appointment.coroutine(
            appointment_id="evt-old",
            state=_make_state(),
            config=CONFIG,
        )
    payload = table.update.call_args[0][0]
    assert payload.get("confirmed_at") is not None
    mock_mark.assert_awaited_once_with("cal123", "evt-new")


# ── request_document ──────────────────────────────────────────────────────────

async def test_request_document_inserts_record_and_returns_success():
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock), \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="nota_fiscal",
            patient_email="maria@example.com",
            state=_make_state(),
            config=CONFIG,
        )
    assert "nota_fiscal" in result
    assert "✅" in result


async def test_request_document_accepts_requisicao_type():
    """requisicao é um tipo válido de documento (ex.: requisição de acompanhamento psicológico)."""
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="requisicao",
            patient_email="maria@example.com",
            state=_make_state(),
            config=CONFIG,
        )
    assert "requisicao" in result
    assert "✅" in result
    # planilha recebe o tipo bruto e a clínica é notificada com o rótulo "Requisição"
    assert mock_sheets.await_args.args[4] == "requisicao"
    assert "Requisição" in mock_notify.await_args.kwargs["subject"]


async def test_request_document_accepts_atestado_type():
    """atestado é um tipo válido de documento (ex.: atestado para justificar faltas
    escolares). Caso Bento/Sandro (5581995397978): o pai pediu 'providenciar um
    atestado para apresentar ao colégio' e a Eva só confirmava verbalmente sem
    registrar, porque 'atestado' não estava no enum de request_document."""
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="atestado",
            patient_email="maria@example.com",
            state=_make_state(),
            config=CONFIG,
            observation="Atestado de 01/12 a 05/12/2026 para o colégio",
        )
    assert "atestado" in result
    assert "✅" in result
    # planilha recebe o tipo bruto e a clínica é notificada com o rótulo "Atestado"
    assert mock_sheets.await_args.args[4] == "atestado"
    assert "Atestado" in mock_notify.await_args.kwargs["subject"]


async def test_request_document_succeeds_even_if_sheets_and_email_fail():
    """Fire-and-forget: sheets/email errors must not surface."""
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_sheets.append_document_request", side_effect=Exception("sheets down")), \
         patch("app.email_sender.send_document_request_email", side_effect=Exception("smtp down")):
        result = await request_document.coroutine(
            document_type="laudo",
            patient_email="maria@example.com",
            state=_make_state(),
            config=CONFIG,
            observation="Laudo para a escola, com o diagnóstico, para pedir apoio em sala",
        )
    assert "✅" in result


def _make_supabase_client_with_recent_doc_event():
    """Client onde a query de dedup (events/document_requested) devolve um hit,
    mas todas as outras tabelas devolvem vazio."""
    empty_execute = AsyncMock(return_value=MagicMock(data=[]))
    hit_execute = AsyncMock(return_value=MagicMock(data=[{"id": 1}]))

    def _table(execute):
        t = MagicMock()
        for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
                  "gte", "order", "insert", "update", "upsert", "or_", "filter", "is_"):
            getattr(t, m).return_value = t
        t.execute = execute
        return t

    events_table = _table(hit_execute)
    other_table = _table(empty_execute)
    client = MagicMock()
    client.from_.side_effect = lambda name: events_table if name == "events" else other_table
    return client, events_table, other_table


async def test_request_document_skips_duplicate_within_window():
    """Race de mensagem dupla: duas mensagens do paciente em poucos segundos disparam
    dois request_document. O 2º deve ser idempotente — não insere linha extra em
    documents, não reescreve a planilha, não notifica nem manda 2º e-mail ao médico
    (caso Bernardo Lima Beltrão Teixeira, 5581987415206, 24/08/2026 — 25s de intervalo)."""
    from app.graph.tools import request_document
    client, events_table, other_table = _make_supabase_client_with_recent_doc_event()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock) as mock_email:
        result = await request_document.coroutine(
            document_type="relatorio",
            patient_email="rlabanatomia@gmail.com",
            state=_make_state(patient_name="Bernardo Lima Beltrão Teixeira", patient_age=10),
            config=CONFIG,
        )
    # resposta idempotente de sucesso
    assert "✅" in result
    # nenhum efeito colateral de registro no 2º disparo
    other_table.insert.assert_not_called()
    mock_log.assert_not_awaited()
    mock_notify.assert_not_awaited()
    mock_sheets.assert_not_awaited()
    mock_email.assert_not_awaited()


async def test_nudge_doctor_document_skips_right_after_request():
    """Paciente pede a receita e completa o pedido em mensagens picadas segundos
    depois ("Atenta 60", "Fico no aguardo"). O 2º turno lia isso como cobrança e
    chamava nudge_doctor_document: o médico recebia o e-mail de pedido e, 24s
    depois, um e-mail de cobrança do mesmo documento (caso Soraia Martins,
    5587988258374, 05/10/2026). Logo após um pedido/aviso, o nudge não manda
    e-mail nem grava evento, e orienta a Eva a não dizer que reforçou."""
    from app.graph.tools import nudge_doctor_document
    client, events_table, _ = _make_supabase_client_with_recent_doc_event()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.email_sender.send_document_nudge_email", new_callable=AsyncMock) as mock_email:
        result = await nudge_doctor_document.coroutine(
            patient_message="Atenta 60. Fico no aguardo.",
            state=_make_state(patient_name="Soraia"),
            config=CONFIG,
        )
    mock_email.assert_not_awaited()
    mock_log.assert_not_awaited()
    assert result.startswith("NUDGE_SKIPPED_RECENT")
    assert "NÃO diga que reforçou" in result
    # a guarda olha pedido E aviso anteriores
    events_table.in_.assert_any_call("event_type", ["document_requested", "document_nudge_sent"])


async def test_nudge_doctor_document_sends_when_no_recent_request():
    """Cobrança real (pedido antigo, nada nos últimos minutos) segue mandando o
    e-mail ao médico e gravando o evento."""
    from app.graph.tools import nudge_doctor_document
    client = _make_nudge_client(docs=[{"id": 300, "metadata": {"type": "receita"}}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.email_sender.send_document_nudge_email", new_callable=AsyncMock) as mock_email:
        result = await nudge_doctor_document.coroutine(
            patient_message="Alguma novidade sobre a receita?",
            state=_make_state(),
            config=CONFIG,
        )
    assert result == "NUDGE_OK"
    mock_email.assert_awaited_once()
    assert mock_email.await_args.kwargs["document_type"] == "receita"
    assert mock_email.await_args.kwargs["requested_at"] == "solicitação nº 300"
    assert mock_log.await_args.args[0] == "document_nudge_sent"


def _make_nudge_client(docs):
    """Client do nudge: events sem nada recente; documents devolve `docs`."""
    def _table(data):
        t = MagicMock()
        for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
                  "gte", "order", "insert", "update", "upsert", "or_", "filter", "is_"):
            getattr(t, m).return_value = t
        t.execute = AsyncMock(return_value=MagicMock(data=data))
        return t

    docs_table = _table(docs)
    other_table = _table([])
    client = MagicMock()
    client.from_.side_effect = lambda name: docs_table if name == "documents" else other_table
    client.docs_table = docs_table
    return client


async def test_nudge_doctor_document_registers_request_when_never_requested():
    """Cobrança de laudo que nunca foi pedido: antes ia ao médico um e-mail de
    cobrança com tipo "declaracao" e "data não registrada", e o pedido nunca
    entrava em documents nem na planilha (caso João de Almeida Lima, mãe Valdete,
    5581991748135, 03/10 e 13/10/2026). Agora registra o pedido de verdade."""
    from app.graph.tools import nudge_doctor_document
    client = _make_nudge_client(docs=[])
    fake_request = MagicMock()
    fake_request.coroutine = AsyncMock(return_value="Solicitação de laudo registrada com sucesso! ✅\nJá encaminhamos...")
    state = _make_state(patient_name="João de Almeida Lima", patient_email="mae@example.com")
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.request_document", fake_request), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.email_sender.send_document_nudge_email", new_callable=AsyncMock) as mock_email:
        result = await nudge_doctor_document.coroutine(
            patient_message="Ainda não recebemos o laudo",
            state=state,
            config=CONFIG,
            document_type="laudo",
        )
    assert result.startswith("NUDGE_REGISTERED_NOW")
    fake_request.coroutine.assert_awaited_once()
    kwargs = fake_request.coroutine.await_args.kwargs
    assert kwargs["document_type"] == "laudo"
    assert kwargs["patient_email"] == "mae@example.com"
    # sem e-mail de cobrança nem evento de nudge para um pedido inexistente
    mock_email.assert_not_awaited()
    mock_log.assert_not_awaited()
    # procurou especificamente um pedido de laudo
    client.docs_table.filter.assert_any_call("metadata->>type", "eq", "laudo")


async def test_nudge_doctor_document_without_type_and_no_request_asks():
    """Sem pedido registrado e sem saber o documento, não cobra o médico e manda
    a Eva perguntar qual documento é."""
    from app.graph.tools import nudge_doctor_document
    client = _make_nudge_client(docs=[])
    fake_request = MagicMock()
    fake_request.coroutine = AsyncMock()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.request_document", fake_request), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.email_sender.send_document_nudge_email", new_callable=AsyncMock) as mock_email:
        result = await nudge_doctor_document.coroutine(
            patient_message="Alguma novidade?",
            state=_make_state(patient_email="mae@example.com"),
            config=CONFIG,
        )
    assert result.startswith("NUDGE_NO_REQUEST")
    assert "NÃO diga que avisou" in result
    fake_request.coroutine.assert_not_awaited()
    mock_email.assert_not_awaited()
    mock_log.assert_not_awaited()


async def test_nudge_doctor_document_without_email_asks_for_it():
    """Sem pedido e sem e-mail no state: não registra nada e pede o e-mail."""
    from app.graph.tools import nudge_doctor_document
    client = _make_nudge_client(docs=[])
    fake_request = MagicMock()
    fake_request.coroutine = AsyncMock()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.request_document", fake_request), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.email_sender.send_document_nudge_email", new_callable=AsyncMock) as mock_email:
        result = await nudge_doctor_document.coroutine(
            patient_message="Cadê o laudo?",
            state=_make_state(patient_email=""),
            config=CONFIG,
            document_type="laudo",
        )
    assert result.startswith("NUDGE_NO_REQUEST")
    assert "request_document com document_type='laudo'" in result
    fake_request.coroutine.assert_not_awaited()
    mock_email.assert_not_awaited()


async def test_request_document_receita_controlada_registra_e_orienta_retirada():
    """Pedido de emissão de receita controlada (ex.: Ritalina) grava a medicação na
    planilha E responde com a orientação de receita física / retirada presencial.

    Caso Davi/Daniel (5582993088617): o pai pediu 'providenciar uma receita para
    buscar', que agora é roteado para request_document em vez de só handoff.
    """
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="receita",
            patient_email="daniel@example.com",
            state=_make_state(patient_name="Davi", patient_age=14),
            config=CONFIG,
            medication_note="Ritalina LA 40mg",
        )
    # planilha recebe a medicação na coluna de observação (índice 5)
    assert mock_sheets.await_args.args[4] == "receita"
    assert mock_sheets.await_args.args[5] == "Ritalina LA 40mg"
    # resposta orienta retirada presencial (medicação controlada = receita física)
    assert "física" in result.lower()
    assert "retirada" in result.lower()
    # clínica é notificada com o aviso de receita física
    assert "FÍSICA" in mock_notify.await_args.args[0]


async def test_request_document_receita_nuit_flash_orienta_retirada():
    """Nuit Flash entra na lista de receita física: responde orientando retirada
    presencial e notifica a clínica com o aviso de receita física."""
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock), \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="receita",
            patient_email="paciente@example.com",
            state=_make_state(patient_name="Paciente"),
            config=CONFIG,
            medication_note="Nuit Flash",
        )
    assert "física" in result.lower()
    assert "retirada" in result.lower()
    assert "FÍSICA" in mock_notify.await_args.args[0]


@pytest.mark.parametrize(
    "medication_note",
    [
        "Clonotril 2mg",
        "Dienpax",
        "Apraz 1mg",
        "Somalium 3mg",
        "Dormonid",
        "Sonebon",
        "Urbanil 20mg",
        "Patz SL",
        "Lioram",
        "Lidexor 70mg",
    ],
)
async def test_request_document_receita_nomes_comerciais_orienta_retirada(medication_note):
    """Nomes comerciais das medicações controladas também disparam a receita física."""
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock), \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="receita",
            patient_email="paciente@example.com",
            state=_make_state(patient_name="Paciente"),
            config=CONFIG,
            medication_note=medication_note,
        )
    assert "física" in result.lower()
    assert "retirada" in result.lower()
    assert "FÍSICA" in mock_notify.await_args.args[0]


async def test_request_document_receita_sem_medicacao_pede_medicacao():
    """Receita sem medicação informada não registra — Eva pergunta qual medicação."""
    from app.graph.tools import request_document
    client, _, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="receita",
            patient_email="daniel@example.com",
            state=_make_state(medication_note=None),
            config=CONFIG,
        )
    assert "medicação" in result.lower()
    mock_sheets.assert_not_awaited()


# Contato com pai (paciente dele mesmo) + filha, ambos no mesmo WhatsApp.
_LEANDRO = {"id": "leandro-id", "patient_name": "Leandro dos Anjos Santos", "name": "Leandro dos Anjos Santos", "birth_date": "06/06/1986", "is_patient": True}
_CATARINA = {"id": "catarina-id", "patient_name": "Catarina Vitória Silva dos Anjos", "name": "Leandro dos Anjos Santos", "birth_date": "03/07/2007", "is_patient": False}


async def test_request_document_override_targets_named_patient():
    """Num contato com mais de um paciente, a nota fiscal deve ser registrada no
    paciente que o remetente nomeou — não no nome congelado em state["patient_name"].
    Caso Leandro/Catarina (5581999734009, 09-14/10/2026): o pai pediu a NF da consulta
    da FILHA duas vezes, mas a tool, sem parâmetro de paciente, gravava sempre o nome
    do pai (que também é paciente e estava no state), inclusive quando ele digitou
    "Paciente Catarina Vitória Silva dos Anjos"."""
    from app.graph.tools import request_document
    client, table, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_LEANDRO, _CATARINA]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock) as mock_email:
        result = await request_document.coroutine(
            document_type="nota_fiscal",
            patient_email="leoanjossantos@gmail.com",
            state=_make_state(user_name="Leandro dos Anjos Santos", patient_name="Leandro dos Anjos Santos", preferred_doctor="bruna"),
            config=CONFIG,
            financial_name="Leandro Anjos dos Santos",
            financial_cpf="056.449.644-85",
            patient_name_override="Catarina Vitória Silva dos Anjos",
        )
    assert "✅" in result
    # A linha gravada em documents aponta a FILHA como paciente.
    _insert_payload = table.insert.call_args[0][0]
    assert _insert_payload["metadata"]["patient_name"] == "Catarina Vitória Silva dos Anjos"
    # Responsável financeiro continua sendo o pai.
    assert _insert_payload["metadata"]["financial_name"] == "Leandro Anjos dos Santos"
    # Planilha e e-mail ao médico também recebem o nome da filha.
    assert mock_sheets.await_args.args[0] == "Catarina Vitória Silva dos Anjos"
    assert mock_email.await_args.args[2] == "Catarina Vitória Silva dos Anjos"
    assert "Catarina Vitória Silva dos Anjos" in mock_notify.await_args.kwargs["subject"]


async def test_request_document_multi_patient_without_override_asks_which_patient():
    """Contato com múltiplos pacientes e SEM patient_name_override: em vez de gravar no
    escuro pelo state["patient_name"] (que pode ser o próprio contato, não o paciente da
    consulta), a tool pede o nome e NÃO grava nada — mesma rede de segurança da
    register_payment/confirm_appointment.

    PRIVACIDADE (caso Natalia, 558196332827, 02/12/2026): quem escreve também é
    paciente (_LEANDRO tem is_patient=True), então a Eva oferece 'é pra você mesma?'
    e NÃO revela o nome da filha. O único nome que pode aparecer é o do próprio
    contato."""
    from app.graph.tools import request_document
    client, table, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_LEANDRO, _CATARINA]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock) as mock_email:
        result = await request_document.coroutine(
            document_type="nota_fiscal",
            patient_email="leoanjossantos@gmail.com",
            state=_make_state(patient_name="Leandro dos Anjos Santos"),
            config=CONFIG,
        )
    assert "NÃO ENVIE AO PACIENTE" in result
    # Oferece "é pra você mesma?" porque quem escreve é paciente.
    assert "você mesma" in result
    # NUNCA revela o nome do OUTRO paciente (a filha) a quem escreveu.
    assert "Catarina" not in result
    # O nome do próprio contato pode aparecer (para a Eva usar como override).
    assert "Leandro dos Anjos Santos" in result
    assert not table.insert.called
    mock_sheets.assert_not_awaited()
    mock_notify.assert_not_awaited()
    mock_log.assert_not_awaited()


async def test_request_document_multi_patient_guardian_only_asks_fullname_no_names():
    """Contato que NÃO é paciente (só cuida de outros): a tool pede o NOME COMPLETO
    do paciente sem citar nem listar ninguém — não oferece 'você mesma' (não cabe) e
    não vaza o nome de nenhum dos pacientes."""
    from app.graph.tools import request_document
    _filha_a = {"id": "a-id", "patient_name": "Catarina Vitória Silva dos Anjos", "name": "Mãe Responsável", "is_patient": False}
    _filho_b = {"id": "b-id", "patient_name": "Leonardo Jose de Sousa Pimentel", "name": "Mãe Responsável", "is_patient": False}
    client, table, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_filha_a, _filho_b]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="receita",
            patient_email="mae@gmail.com",
            state=_make_state(patient_name="Mãe Responsável"),
            config=CONFIG,
            medication_note="Ansitec 5mg",
        )
    assert "NÃO ENVIE AO PACIENTE" in result
    assert "NOME COMPLETO" in result
    assert "você mesma" not in result
    # Nenhum nome de paciente vaza no retorno.
    assert "Catarina" not in result
    assert "Leonardo" not in result
    assert not table.insert.called
    mock_sheets.assert_not_awaited()
    mock_notify.assert_not_awaited()
    mock_log.assert_not_awaited()


async def test_request_document_multi_patient_override_no_match_asks():
    """Override que não casa com exatamente um paciente do contato (typo, nome parcial
    ambíguo) NÃO pode cair no nome do state — pede o nome completo, sem gravar."""
    from app.graph.tools import request_document
    client, table, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_LEANDRO, _CATARINA]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="nota_fiscal",
            patient_email="leoanjossantos@gmail.com",
            state=_make_state(patient_name="Leandro dos Anjos Santos"),
            config=CONFIG,
            patient_name_override="Katarina",
        )
    assert "NÃO ENVIE AO PACIENTE" in result
    assert not table.insert.called
    mock_sheets.assert_not_awaited()
    mock_notify.assert_not_awaited()


async def test_request_document_single_patient_contact_unaffected():
    """Contato com um único paciente: sem override, grava normalmente (resolução não
    muda o comportamento da imensa maioria dos contatos)."""
    from app.graph.tools import request_document
    client, table, _ = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_CATARINA]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock):
        result = await request_document.coroutine(
            document_type="nota_fiscal",
            patient_email="leoanjossantos@gmail.com",
            state=_make_state(patient_name="Catarina Vitória Silva dos Anjos"),
            config=CONFIG,
        )
    assert "✅" in result
    assert table.insert.called
    _insert_payload = table.insert.call_args[0][0]
    assert _insert_payload["metadata"]["patient_name"] == "Catarina Vitória Silva dos Anjos"


# ── transfer_to_human ─────────────────────────────────────────────────────────

async def test_transfer_to_human_deactivates_user():
    from app.graph.tools import transfer_to_human
    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock):
        result = await transfer_to_human.coroutine(
            reason="Paciente quer falar com humano",
            state=_make_state(),
            config=CONFIG,
        )
    mock_upsert.assert_awaited_once()
    call_kwargs = mock_upsert.call_args[0]
    assert call_kwargs[1]["active"] is False
    assert "deactivated_at" in call_kwargs[1]
    assert "atendente" in result.lower()


async def test_transfer_to_human_adds_private_note_to_chatwoot():
    """On human transfer, a private note with patient context is added to Chatwoot."""
    from app.graph.tools import transfer_to_human
    from app.chatwoot import register_conversation, _store
    _store.clear()
    register_conversation(PHONE, 42)

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.graph.tools.unassign_agent_bot", new_callable=AsyncMock), \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock) as mock_note:
        await transfer_to_human.coroutine(
            reason="Paciente escolheu presencial",
            state=_make_state(),
            config=CONFIG,
        )
    mock_note.assert_awaited_once()
    note_text = mock_note.call_args[0][1]
    assert "Transferido pelo bot" in note_text
    assert "Paciente escolheu presencial" in note_text


async def test_transfer_to_human_sends_only_to_user():
    """transfer_to_human returns the message directly (no send_text call); message goes to patient via LangGraph."""
    from app.graph.tools import transfer_to_human
    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock):
        result = await transfer_to_human.coroutine(
            reason="teste",
            state=_make_state(),
            config=CONFIG,
        )
    assert mock_send.await_count == 0
    assert "transferir" in result.lower() or "encaminhar" in result.lower()


# ── confirm_attendance ────────────────────────────────────────────────────────

async def test_confirm_attendance_sets_confirmed_at():
    from app.graph.tools import confirm_attendance
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[{"confirmed_at": None, "status": "scheduled", "patient_id": "p-1"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await confirm_attendance.coroutine(
            appointment_id="evt-abc123",
            state=_make_state(),
            config=CONFIG,
        )
    assert "confirmada" in result.lower()
    # Verify the update was called with confirmed_at
    update_call = table.update.call_args[0][0]
    assert "confirmed_at" in update_call


async def test_confirm_appointment_copies_booking_fee_waived_to_appointment():
    """When user has booking_fee_waived=True, the appointment row gets booking_fee_waived=True
    and booking_fee_paid_at is set immediately. Return string must NOT instruct PIX payment."""
    from app.graph.tools import confirm_appointment
    client, table, execute = _make_supabase_client()
    mock_user = {"id": "user-wv", "booking_fee_waived": True, "custom_price": None}
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-waived"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[mock_user]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=mock_user), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-07-09T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    # Return string must NOT contain PIX instructions
    assert "PIX" not in result
    assert "taxa de reserva" not in result.lower()
    # DB insert must include booking_fee_waived=True and non-null booking_fee_paid_at
    insert_call_data = table.insert.call_args[0][0]
    assert insert_call_data["booking_fee_waived"] is True
    assert insert_call_data["booking_fee_paid_at"] is not None


# ── _expected_consultation_amount ────────────────────────────────────────────

def test_expected_consultation_amount_price_override():
    """price_override is the patient's custom CARD price — the R$50 PIX/cash
    discount still applies on top of it, except for courtesy (0)."""
    from app.graph.tools import _expected_consultation_amount
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 6, 1, tzinfo=ZoneInfo("America/Recife"))
    # Baseline: Dr. Júlio adult post-June → 700 - 50 = 650
    assert _expected_consultation_amount("julio", 35, None, now) == 650
    # price_override=500 (card price): returns 500 - 50 = 450 (PIX/cash discount applies)
    assert _expected_consultation_amount("julio", 35, None, now, price_override=500) == 450
    # price_override=0: returns 0 (courtesy, no discount math)
    assert _expected_consultation_amount("julio", 35, None, now, price_override=0) == 0
    # price_override=None: standard formula still applies
    assert _expected_consultation_amount("bruna", 40, None, now, price_override=None) == 650


# ── register_payment ──────────────────────────────────────────────────────────

def _make_supabase_client_with_appointment(start_time="2026-03-23T09:00:00+00:00", end_time="2026-03-23T10:00:00+00:00"):
    """Supabase client that serves register_payment's two sequential appointment queries.

    Call order:
      1. appts_result — appointments joined with users (patient resolution)
      2. appt_result  — full appointment details (payment logic)
      3+. update/upsert/linked-appts → generic empty response

    Defaults to a start_time already in the past relative to the fixed "today"
    used across these tests, so the default fixture exercises the
    already-occurred payment-timing branch unless overridden with a future date.
    """
    # Call 1: new appointment-centric query with users join
    appts_with_users = MagicMock(data=[{
        "appointment_id": "apt-1",
        "start_time": start_time,
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "status": "scheduled",
        "patients": {"id": "user-123", "name": "Maria"},
    }])
    # Call 2: full appointment fetch for payment logic
    apt_data = MagicMock(data=[{
        "appointment_id": "apt-1",
        "start_time": start_time,
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "end_time": end_time,
        "paid_at": None,
        "booking_fee_paid_at": None,
        # Consulta que já passou vira completed pelo cron complete_appointments
        # (24h após o fim). Uma "scheduled" antiga não existe na vida real e
        # _pick_appointment_to_pay a descarta pela janela de 15 dias.
        "status": "completed" if datetime.fromisoformat(start_time) < datetime.now(TZ) else "scheduled",
        "consultation_type": "retorno",
    }])
    empty = MagicMock(data=[])

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        # Call 1: appts_with_users (patient resolution — appointment + users join)
        if _side_effect.call_count == 1:
            return appts_with_users
        # Call 2: scheduled_raw (PRIORITY 1) → found scheduled appointment to pay
        if _side_effect.call_count == 2:
            return apt_data
        return empty
    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup lê daqui. Vazia por padrão, então
    # nenhum comprovante é tratado como duplicado nos testes que não configuram isto.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client, table, execute


async def test_register_payment_appends_sheet_and_notifies():
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )

    assert "✅" in result
    mock_sheets.assert_awaited_once()
    sheets_kwargs = mock_sheets.call_args
    assert "Maria" in sheets_kwargs[0][0]          # patient_name
    assert "100,00" in sheets_kwargs[0][4]         # amount
    assert "https://drive.google.com" in sheets_kwargs[0][5]  # drive_link
    mock_notify.assert_called()
    notify_msg = mock_notify.call_args[0][0]       # message is first positional arg
    assert "Maria" in notify_msg
    assert "https://drive.google.com" in notify_msg


async def test_register_payment_unreadable_without_drive_link_tells_clinic_to_fetch():
    """Comprovante com valor ilegível E sem link do Drive (caso Rayssa, 03/09/2026):
    a leitura falhou e o arquivo não ficou salvo. O aviso à clínica precisa deixar
    claro que não há link e mandar buscar o comprovante na conversa do paciente —
    senão a atendente registra sem ter o comprovante à mão."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="?",
            drive_link="",
            state=_make_state(messages=[HumanMessage(content="[imagem]: comprovante ilegível")]),
            config=CONFIG,
        )

    # Nada é registrado como pago quando o valor é ilegível.
    mock_sheets.assert_not_called()
    assert "✅" not in result
    notify_msg = mock_notify.call_args[0][0]
    assert "ILEGÍVEL" in notify_msg
    # Sem link: precisa instruir a buscar o arquivo na conversa do paciente.
    assert "conversa" in notify_msg.lower()
    assert "Link:" not in notify_msg  # não mostra um "Link:" vazio


async def test_register_payment_rename_failure_still_succeeds():
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock, side_effect=Exception("Drive unavailable")), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert "✅" in result
    # A failed rename must not go unnoticed — the clinic notification should flag
    # that the Drive filename may not match this patient/payment.
    notify_msg = mock_notify.call_args[0][0]
    assert "não pôde ser renomeado" in notify_msg


async def test_register_payment_sheets_append_failure_notifies_clinic():
    """A failed write to the Pagamentos sheet must not go unnoticed — the clinic
    notification should flag that the payment was NOT recorded in the spreadsheet,
    even though the appointment fields were updated and Eva reports success to the
    patient (caso Ana Patrícia De Souza, 2026-07-20: three payments processed with
    booking_fee_paid_at set and event logged, but silently missing from the sheet)."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock, side_effect=Exception("Sheets API unavailable")), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert "✅" in result
    notify_msg = mock_notify.call_args[0][0]
    assert "NÃO" in notify_msg and "planilha" in notify_msg


def _make_supabase_client_fee_just_paid(start_time, booking_fee_paid_at):
    """Client servindo uma consulta AGENDADA cuja taxa de reserva acabou de ser
    paga (booking_fee_paid_at recente). Reproduz o 2º envio do mesmo comprovante
    de R$100 (caso Gabriel Botelho, 5581999893449, 01/09/2026)."""
    appts_with_users = MagicMock(data=[{
        "appointment_id": "apt-1",
        "start_time": start_time,
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "status": "scheduled",
        "patients": {"id": "user-123", "name": "Gabriel"},
    }])
    apt_data = MagicMock(data=[{
        "appointment_id": "apt-1",
        "start_time": start_time,
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "end_time": start_time,
        "paid_at": None,
        "booking_fee_paid_at": booking_fee_paid_at,
        "status": "scheduled",
        "consultation_type": "retorno",
    }])
    empty = MagicMock(data=[])

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        if _side_effect.call_count == 1:
            return appts_with_users
        if _side_effect.call_count == 2:
            return apt_data
        return empty
    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client, table, execute


async def test_register_payment_resent_booking_fee_not_treated_as_partial():
    """2º envio do MESMO comprovante da taxa de reserva (R$100), segundos após o
    1º, não pode virar 'Pagamento Parcial'. Antes o código, vendo a taxa já paga,
    tratava o R$100 como pagamento extra e anunciava saldo R$450 em vez de R$550
    (caso Gabriel Botelho, 5581999893449, 01/09/2026). Deve reconhecer o reenvio,
    reconfirmar o saldo correto e NÃO gravar uma 2ª linha na planilha."""
    from app.graph.tools import register_payment
    now = datetime.now(TZ)
    start_time = (now + timedelta(days=30)).isoformat()           # consulta futura
    fee_paid = (now - timedelta(seconds=30)).isoformat()          # taxa paga há 30s
    client, _, _ = _make_supabase_client_fee_just_paid(start_time, fee_paid)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Gabriel"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/segundo-arquivo/view",
            state=_make_state(preferred_doctor="bruna", patient_name="Gabriel", user_name="Gabriel"),
            config=CONFIG,
        )

    # Saldo correto: 650 (consulta) - 100 (taxa) = 550
    assert "550" in result
    assert "450" not in result
    assert "Pagamento Parcial" not in result
    # Reenvio não gera 2ª linha na planilha
    mock_sheets.assert_not_awaited()


async def test_register_payment_old_booking_fee_still_records_normally():
    """Fora da janela de reenvio (taxa paga há horas), um novo R$100 volta ao
    fluxo normal e é gravado na planilha — a guarda de reenvio não pode engolir
    um pagamento que chega bem depois da taxa."""
    from app.graph.tools import register_payment
    now = datetime.now(TZ)
    start_time = (now + timedelta(days=30)).isoformat()
    fee_paid = (now - timedelta(hours=3)).isoformat()             # taxa paga há 3h
    client, _, _ = _make_supabase_client_fee_just_paid(start_time, fee_paid)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Gabriel"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/tardio/view",
            state=_make_state(preferred_doctor="bruna", patient_name="Gabriel", user_name="Gabriel"),
            config=CONFIG,
        )

    # Fora da janela: grava normalmente (não é curto-circuito de reenvio).
    mock_sheets.assert_awaited_once()
    assert "já estava registrada" not in result


async def test_register_payment_rename_uses_no_extension_and_sanitizes_amount():
    """The filename passed to rename_file must have no extension (rename_file now
    preserves whatever extension the file was actually uploaded with) and the
    amount portion must use hyphens instead of commas/dots."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock) as mock_rename, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="R$ 100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    new_filename = mock_rename.call_args[0][1]
    assert "." not in new_filename
    assert "," not in new_filename
    assert "100-00" in new_filename


async def test_register_payment_forwards_resolved_drive_filename_to_sheet():
    """The extension is only known after the rename (rename_file reads the current
    name from Drive), so register_payment must hand the resolved name to
    append_payment_receipt instead of letting the sheet rebuild its own — otherwise
    the comprovante text in column I never matches the file (caso PDF: sheet dizia
    .jpg; e a vírgula do valor divergia do hífen do nome real)."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    resolved = "Maria_23-03-2026_R$100-00.pdf"
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock, return_value=resolved), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="R$ 100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert mock_sheets.call_args.kwargs["receipt_filename"] == resolved


async def test_register_payment_rename_failure_leaves_sheet_filename_unresolved():
    """If the rename failed, there is no resolved name to show — pass none through so
    append_payment_receipt falls back to the canonical stem instead of displaying a
    name the Drive file does not have."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock, side_effect=Exception("Drive unavailable")), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="R$ 100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert mock_sheets.call_args.kwargs["receipt_filename"] == ""


def _make_supabase_client_with_canceled_appointment(slot_taken=False):
    """Supabase client for the late-payment recovery path: the patient has NO
    scheduled appointment, only a canceled one with a pending booking fee whose
    date is still in the future.

    Call order:
      1. appts_with_users → empty (no scheduled appointment for this phone)
      2. canceled_result  → the canceled appointment awaiting the fee
      3. conflict check   → empty when the slot is still free
    """
    future_start = (datetime.now(TZ) + timedelta(days=12)).replace(hour=16, minute=0, second=0, microsecond=0)
    future_end = future_start + timedelta(hours=1)
    canceled = MagicMock(data=[{
        "appointment_id": "apt-canceled-1",
        "start_time": future_start.isoformat(),
        "end_time": future_end.isoformat(),
        "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd",
        "status": "canceled",
        "patients": {"id": "user-123", "name": "Mismania Karla Pereira", "birth_date": "14/01/1980"},
    }])
    conflict = MagicMock(data=[{"id": "other-appt"}] if slot_taken else [])
    empty = MagicMock(data=[])

    table = MagicMock()

    # Honour the select() projection: a column the query never asked for must not
    # show up in the result. Without this the mock hands back every key and a
    # missing column in the real select goes unnoticed.
    selected: dict[str, str] = {"cols": ""}

    def _select(cols="*", *_a, **_kw):
        selected["cols"] = cols
        return table

    def _project(rows):
        cols = selected["cols"]
        if "*" in cols:
            return rows
        return [{k: v for k, v in row.items() if k in cols} for row in rows]

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        if _side_effect.call_count == 1:
            return empty       # no scheduled appointment
        if _side_effect.call_count == 2:
            return MagicMock(data=_project(canceled.data))  # canceled, fee pending
        if _side_effect.call_count == 3:
            return conflict    # slot conflict check
        return empty
    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    for m in ("eq", "in_", "limit", "single", "maybe_single",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.select = MagicMock(side_effect=_select)
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client


async def test_register_payment_recovers_canceled_appointment_with_free_slot():
    """Fee paid after the appointment was auto-canceled for non-payment: the
    canceled-appointment query must select end_time, which the slot-conflict
    check reads. Omitting it raised KeyError('end_time') and the whole payment
    registration crashed — the exact path of a patient who pays late.
    """
    from app.graph.tools import register_payment
    client = _make_supabase_client_with_canceled_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Mismania Karla Pereira"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )

    assert "CONSULTA_CANCELADA_REATIVAVEL" in result
    assert "apt-canceled-1" in result
    assert "Mismania Karla Pereira" in result


async def test_register_payment_canceled_appointment_slot_already_taken():
    """Same recovery path, but the freed slot was taken by someone else in the
    meantime — Eva must be told to arrange a new date instead of reactivating."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_with_canceled_appointment(slot_taken=True)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Mismania Karla Pereira"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )

    assert "CONSULTA_CANCELADA_SEM_SLOT" in result
    assert "pending_reschedule" in result


async def test_register_payment_reactivation_slot_taken_returns_marker():
    """Branch slot-taken da reativação via patient_name_override (tools.py ~2912,
    caso Ricardo José Vieira Cunha Filho, 10/08/2026): o horário original já tem
    evento no Calendar → status vira pending_reschedule com booking_fee_paid_at no
    mesmo instante, e o retorno TEM de conter REACTIVATION_SLOT_TAKEN_MARKER — é
    por esse fragmento que o patient_agent_node detecta o resultado e o envia ao
    paciente verbatim, sem re-síntese pela LLM. Reescrever a mensagem sem o marker
    desligaria o guard silenciosamente."""
    from app.graph.tools import register_payment, REACTIVATION_SLOT_TAKEN_MARKER

    julio_id = "d5baa58b-a788-4f40-b8c0-512c189150be"
    slot_start = (datetime.now(TZ) + timedelta(days=3)).replace(hour=14, minute=0, second=0, microsecond=0)
    slot_end = slot_start + timedelta(hours=1)

    results = [
        # 1. patients ilike (patient_name_override)
        MagicMock(data=[{"id": "user-123", "name": "Ricardo José Vieira Cunha Filho", "doctor_id": julio_id}]),
        # 2. PRIORITY 1: scheduled → nenhum
        MagicMock(data=[]),
        # 3. PRIORITY 2: canceled futuro com taxa pendente → existe (defere à reativação)
        MagicMock(data=[{"appointment_id": "apt-ricardo"}]),
        # 4. canceled_result da reativação
        MagicMock(data=[{
            "appointment_id": "apt-ricardo",
            "start_time": slot_start.isoformat(),
            "end_time": slot_end.isoformat(),
            "doctor_id": julio_id,
            "modality": "presencial",
        }]),
        # 5. doctors.agenda_id (.single())
        MagicMock(data={"agenda_id": "cal-julio"}),
        # 6. update → pending_reschedule + booking_fee_paid_at
        MagicMock(data=[]),
        # 7. patients.custom_price (maybe_single)
        MagicMock(data={}),
    ]
    execute = AsyncMock(side_effect=results)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single", "ilike",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from

    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-1"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "user-123"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581988912861"}]), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[
             {"start": slot_start.isoformat(), "end": slot_end.isoformat()},
         ]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
            patient_name_override="Ricardo José Vieira Cunha Filho",
        )

    assert REACTIVATION_SLOT_TAKEN_MARKER in result
    # Nada de linguagem de sucesso da reativação — o horário foi perdido.
    assert "reagendada" not in result
    assert "garantida" not in result
    # Assinatura do branch: pending_reschedule e taxa gravadas no mesmo update.
    update_payloads = [c.args[0] for c in table.update.call_args_list if c.args]
    assert any(
        p.get("status") == "pending_reschedule" and p.get("booking_fee_paid_at")
        for p in update_payloads
    ), f"update pending_reschedule não encontrado: {update_payloads}"


def _marcia_case_client(results):
    """Supabase mock com sequência de execute() e tabela `events` isolada (dedup)."""
    execute = AsyncMock(side_effect=results)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single", "ilike",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))
    client = MagicMock()
    client.from_.side_effect = lambda name: events_table if name == "events" else table
    return client, table


async def _run_marcia_case(amount: str, results: list, slot_start: datetime):
    from app.graph.tools import register_payment
    client, table = _marcia_case_client(results)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-1"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "user-123"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581996566872"}]), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="new-event-id"), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount=amount,
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
            patient_name_override="Maria Beatriz Cavalcante Zamorano",
        )
    return result, table


def _marcia_paid_scheduled(julio_id: str) -> dict:
    """Consulta de ontem, ainda scheduled (cron só marca completed 24h depois) e já quitada."""
    start = datetime.now(TZ) - timedelta(days=1)
    return {
        "appointment_id": "apt-ontem", "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=1)).isoformat(), "doctor_id": julio_id,
        "paid_at": start.isoformat(), "booking_fee_paid_at": start.isoformat(),
        "status": "scheduled", "consultation_type": "acompanhamento",
        "booking_fee_waived": True, "is_courtesy": False,
    }


async def test_register_payment_fee_reactivates_canceled_when_scheduled_is_paid():
    """Caso Marcia Zamorano (5581996566872, 09/10/2026): o cron cancelou a consulta
    de 28/01 por falta da taxa e o PIX de R$100 chegou 2min depois. A consulta de
    ontem, ainda scheduled e já quitada, vencia a seleção e a guarda paid_at
    respondia 'já estava registrado' sem gravar. Agora R$100 com a agendada quitada
    e uma futura cancelada devendo a taxa reativa a cancelada."""
    julio_id = "d5baa58b-a788-4f40-b8c0-512c189150be"
    slot_start = (datetime.now(TZ) + timedelta(days=90)).replace(hour=10, minute=0, second=0, microsecond=0)
    results = [
        MagicMock(data=[{"id": "user-123", "name": "Maria Beatriz Cavalcante Zamorano", "doctor_id": julio_id}]),
        MagicMock(data=[_marcia_paid_scheduled(julio_id)]),          # candidatos scheduled/completed
        MagicMock(data=[{"appointment_id": "apt-jan"}]),             # futura cancelada com taxa pendente
        MagicMock(data=[{                                            # canceled_result da reativação
            "appointment_id": "apt-jan", "start_time": slot_start.isoformat(),
            "end_time": (slot_start + timedelta(hours=1)).isoformat(),
            "doctor_id": julio_id, "modality": "presencial",
        }]),
        MagicMock(data={"agenda_id": "cal-julio"}),                  # doctors.agenda_id
        MagicMock(data=[]),                                          # update → scheduled
        MagicMock(data={}),                                          # custom_price
    ]
    result, table = await _run_marcia_case("100,00", results, slot_start)

    assert "já estava registrado" not in result
    update_payloads = [c.args[0] for c in table.update.call_args_list if c.args]
    assert any(
        p.get("status") == "scheduled" and p.get("booking_fee_paid_at")
        and p.get("appointment_id") == "new-event-id"
        for p in update_payloads
    ), f"reativação não encontrada: {update_payloads}"


async def test_register_payment_non_fee_amount_keeps_already_paid_guard():
    """Valor que não é a taxa (R$600) com a agendada quitada continua caindo na
    guarda 'já estava registrado', mesmo havendo futura cancelada devendo a taxa."""
    julio_id = "d5baa58b-a788-4f40-b8c0-512c189150be"
    slot_start = (datetime.now(TZ) + timedelta(days=90)).replace(hour=10, minute=0, second=0, microsecond=0)
    results = [
        MagicMock(data=[{"id": "user-123", "name": "Maria Beatriz Cavalcante Zamorano", "doctor_id": julio_id}]),
        MagicMock(data=[_marcia_paid_scheduled(julio_id)]),
        MagicMock(data=[{"appointment_id": "apt-jan"}]),
    ]
    result, table = await _run_marcia_case("600,00", results, slot_start)

    assert "já estava registrado" in result
    assert not table.update.call_args_list


async def test_register_payment_rename_unknown_amount_uses_placeholder():
    """amount='?' (not identified) must not produce a broken filename like
    '..._R$.pdf' or '..._R$?.pdf' — falls back to a readable placeholder."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock) as mock_rename, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="?",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    new_filename = mock_rename.call_args[0][1]
    assert "valor-nao-identificado" in new_filename
    assert "?" not in new_filename


async def test_register_payment_unreadable_amount_notifies_clinic_not_patient():
    """amount='?' (ilegível mesmo após a releitura): a Eva NÃO confirma e NÃO
    pergunta o valor ao paciente. Avisa a clínica para lançar manualmente e devolve
    instrução interna para uma resposta neutra. NÃO grava planilha, sem exceção."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="?",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )

    # Instrução interna neutra, nunca uma confirmação
    assert "[INSTRUÇÃO INTERNA" in result
    assert "✅" not in result
    assert "NÃO peça o valor ao paciente" in result  # não transfere ao paciente
    # Avisou a clínica para lançar manualmente
    mock_notify.assert_awaited()
    assert "ILEGÍVEL" in mock_notify.call_args[0][0]
    # Não gravou a planilha com '?'
    mock_sheets.assert_not_awaited()
    # Não travou o fluxo: string normal, sem exceção
    assert isinstance(result, str) and result


def _make_override_client_with_booker(candidates: list[dict], appt: dict):
    """Como _make_supabase_client_for_override, mas a consulta (call 2) é passada
    pelo teste — para carregar `contact_id` (quem agendou) na linha."""
    ilike_result = MagicMock(data=candidates)
    apt_data = MagicMock(data=[appt])
    empty = MagicMock(data=[])

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        if _side_effect.call_count == 1:
            return ilike_result
        if _side_effect.call_count == 2:
            return apt_data
        return empty
    _side_effect.call_count = 0

    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "gt", "lt", "order", "insert", "update", "upsert", "is_", "ilike"):
        getattr(table, m).return_value = table
    table.execute = AsyncMock(side_effect=_side_effect)

    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()
    client.from_.side_effect = lambda name: events_table if name == "events" else table
    return client


async def test_register_payment_terceiro_confirma_para_quem_agendou():
    """Ponta gêmea do caso Bento: um terceiro manda o comprovante informando o
    nome do paciente (patient_name_override). O aviso extra ao número do paciente
    deve ir para QUEM AGENDOU a consulta paga (appointments.contact_id), não para
    o primeiro contato de role 'consulta' (get_contacts_for_patient[0]), que não
    tem ordem garantida."""
    from app.graph.tools import register_payment
    appt = {
        "appointment_id": "apt-1",
        "start_time": "2026-12-01T12:00:00+00:00",
        "end_time": "2026-12-01T13:00:00+00:00",
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "paid_at": None,
        "booking_fee_paid_at": None,
        "status": "scheduled",
        "consultation_type": "retorno",
        "booking_fee_waived": False,
        "is_courtesy": False,
        "contact_id": "c-daniella",  # quem agendou
    }
    client = _make_override_client_with_booker(
        [{"id": "bento-id", "name": "Bento Libonati", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"}],
        appt,
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "sender-contact"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "bento-id"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581990000001"}]), \
         patch("app.patients.get_contact_by_id", new_callable=AsyncMock, return_value={"phone": "5581991749847", "name": "Daniella"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock, return_value=""), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock) as mock_send:
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Bento Libonati",
            state=_make_state(),
            config=CONFIG,
        )

    assert "✅" in result
    mock_send.assert_awaited_once()
    assert mock_send.await_args.args[0] == "5581991749847@s.whatsapp.net"


async def test_register_payment_stamps_appointment_id_in_event():
    """O evento payment_receipt_registered da Eva carrega o appointment_id da
    consulta ancorada, como o painel já faz."""
    from app.graph.tools import register_payment
    appt = {
        "appointment_id": "apt-stamp-1",
        "start_time": "2026-12-01T12:00:00+00:00",
        "end_time": "2026-12-01T13:00:00+00:00",
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "paid_at": None,
        "booking_fee_paid_at": None,
        "status": "scheduled",
        "consultation_type": "retorno",
        "booking_fee_waived": False,
        "is_courtesy": False,
        "contact_id": "c-daniella",
    }
    client = _make_override_client_with_booker(
        [{"id": "bento-id", "name": "Bento Libonati", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"}],
        appt,
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "sender-contact"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "bento-id"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581990000001"}]), \
         patch("app.patients.get_contact_by_id", new_callable=AsyncMock, return_value={"phone": "5581991749847", "name": "Daniella"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock, return_value=""), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Bento Libonati",
            state=_make_state(),
            config=CONFIG,
        )

    receipt_calls = [c for c in mock_log.await_args_list if c.args[0] == "payment_receipt_registered"]
    assert len(receipt_calls) == 1
    assert receipt_calls[0].args[2]["appointment_id"] == "apt-stamp-1"


def _make_supabase_client_for_override(candidates: list[dict]):
    """Supabase client for patient_name_override tests: call 1 is the `patients`
    ilike search (returns `candidates`), call 2 is the scheduled-appointment lookup
    (found), the rest are empty."""
    ilike_result = MagicMock(data=candidates)
    apt_data = MagicMock(data=[{
        "appointment_id": "apt-1",
        "start_time": "2026-03-23T09:00:00+00:00",
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "end_time": "2026-03-23T10:00:00+00:00",
        "paid_at": None,
        "booking_fee_paid_at": None,
        "status": "scheduled",
        "consultation_type": "retorno",
    }])
    empty = MagicMock(data=[])

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        if _side_effect.call_count == 1:
            return ilike_result
        if _side_effect.call_count == 2:
            return apt_data
        return empty
    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "order", "insert", "update", "upsert", "is_", "ilike"):
        getattr(table, m).return_value = table
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client


async def test_register_payment_override_ambiguous_name_never_leaks_other_patients():
    """PRIVACIDADE (caso Maria Gabriela, 5581999893449, 01/09/2026): quando o
    remetente NÃO tem vínculo (patient_contacts) e o nome informado bate com vários
    pacientes não relacionados (ex.: '%Francisco%' → 'Francisco Fonseca Lima' e
    'Francisco Domingues Bruno de Faria'), register_payment NÃO pode listar esses
    nomes de volta — isso expõe dados de pacientes de terceiros a um contato. Deve
    pedir o nome completo, sem citar ninguém, e não registrar nada."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_for_override([
        {"id": "wrong-id", "name": "Francisco Fonseca Lima", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"},
        {"id": "right-id", "name": "Francisco Domingues Bruno de Faria", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Francisco",
            state=_make_state(),
            config=CONFIG,
        )

    # Nenhum nome de paciente pode vazar.
    assert "Francisco Fonseca Lima" not in result
    assert "Francisco Domingues Bruno de Faria" not in result
    # E deve pedir o nome completo, sem registrar nada.
    assert "nome completo" in result.lower()
    mock_sheets.assert_not_awaited()


async def test_register_payment_multiple_patients_on_phone_demands_new_tool_call():
    """Regressão (Juliana, 5581981845995, 04/08/2026): o telefone tem duas
    pacientes (mãe e filha), então register_payment devolveu só a pergunta
    'Para qual deles é o comprovante?'. Eva perguntou à paciente em forma de
    sim/não, ela respondeu 'Sim' — e Eva escreveu 'sua taxa de reserva foi
    recebida e sua consulta está garantida' SEM chamar register_payment de novo.
    booking_fee_paid_at ficou nulo e o cron de cobrança disparou ~2h depois,
    depois de Eva já ter confirmado o recebimento.

    O retorno da desambiguação precisa dizer explicitamente que NADA foi
    registrado e que a tool tem de ser chamada de novo com
    patient_name_override — inclusive quando a resposta do paciente for um
    'sim' a uma pergunta fechada.

    PRIVACIDADE (05/11/2026): aqui as duas pacientes têm o MESMO telefone mas
    NENHUMA com consulta em aberto (mock genérico sem agendamentos), então a Eva
    ainda precisa perguntar — porém o nome completo NÃO pode aparecer; sai
    mascarado (primeiro nome inteiro, resto com inicial + asteriscos)."""
    from app.graph.tools import register_payment
    _mae = {"id": "mae-id", "patient_name": "Juliana Fernandes Feitosa de Souza"}
    _filha = {"id": "filha-id", "patient_name": "Maria Júlia Fernandes Feitosa Lucena"}
    client, _table, _execute = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_mae, _filha]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )

    # O nome COMPLETO nunca pode vazar na pergunta.
    assert "Juliana Fernandes Feitosa de Souza" not in result
    assert "Maria Júlia Fernandes Feitosa Lucena" not in result
    assert "Fernandes" not in result and "Feitosa" not in result and "Lucena" not in result
    # Mas o nome mascarado sim, pra pessoa reconhecer de quem se trata.
    assert "Juliana F******** F****** de S****" in result
    assert "Maria J**** F******** F****** L*****" in result
    mock_sheets.assert_not_awaited()
    # o retorno é instrução interna, não texto pronto pro paciente
    assert "INSTRUÇÃO INTERNA" in result
    # e precisa exigir a nova chamada da tool, não só a pergunta
    assert "register_payment" in result
    assert "patient_name_override" in result


async def test_register_payment_multi_patient_single_open_appt_resolves_without_asking():
    """Fix 05/11/2026 (caso Juliana, 5581981845995): o telefone tem duas pacientes
    (mãe e filha), mas só UMA tem consulta em aberto. Antes a Eva perguntava de
    quem era o comprovante e ainda expunha o nome completo das duas. Agora ela
    ancora na consulta em aberto: só a filha tem agendamento, então o comprovante
    é dela e o pagamento é registrado SEM perguntar nada."""
    from app.graph.tools import register_payment
    # A query de agendamentos (call 1 do mock) devolve só a Maria (user-123).
    client, _table, _execute = _make_supabase_client_with_appointment()
    _mae = {"id": "mae-id", "patient_name": "Juliana Fernandes Feitosa de Souza"}
    _filha = {"id": "user-123", "patient_name": "Maria"}
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_mae, _filha]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )

    # Não perguntou de quem é, não pediu nome, não listou ninguém.
    assert "INSTRUÇÃO INTERNA" not in result
    assert "Para qual paciente" not in result
    assert "Juliana" not in result
    # Registrou normalmente a favor da única paciente com consulta aberta.
    assert "✅" in result
    mock_sheets.assert_awaited_once()


def _make_supabase_client_two_open_appts():
    """Dois pacientes DIFERENTES com consulta agendada no mesmo telefone: a query
    de resolução (call 1) devolve dois agendamentos, um por paciente."""
    appts_with_users = MagicMock(data=[
        {"appointment_id": "apt-mae", "start_time": "2027-01-10T09:00:00+00:00",
         "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be", "status": "scheduled",
         "patients": {"id": "mae-id", "name": "Juliana Fernandes Feitosa de Souza"}},
        {"appointment_id": "apt-filha", "start_time": "2027-01-11T09:00:00+00:00",
         "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be", "status": "scheduled",
         "patients": {"id": "filha-id", "name": "Maria Júlia Fernandes Feitosa Lucena"}},
    ])
    empty = MagicMock(data=[])

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        return appts_with_users if _side_effect.call_count == 1 else empty
    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client, table, execute


async def test_register_payment_multi_patient_two_open_appts_asks_with_masked_names():
    """Quando duas pacientes do mesmo telefone têm consulta em aberto, a dúvida é
    real e a Eva pergunta de quem é o comprovante — mas o nome completo NÃO pode
    aparecer; sai mascarado, e nada é registrado até a nova chamada da tool."""
    from app.graph.tools import register_payment
    client, _table, _execute = _make_supabase_client_two_open_appts()
    _mae = {"id": "mae-id", "patient_name": "Juliana Fernandes Feitosa de Souza"}
    _filha = {"id": "filha-id", "patient_name": "Maria Júlia Fernandes Feitosa Lucena"}
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[_mae, _filha]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )

    assert "INSTRUÇÃO INTERNA" in result
    assert "patient_name_override" in result
    mock_sheets.assert_not_awaited()
    # Nome completo nunca; mascarado sim.
    assert "Fernandes" not in result and "Lucena" not in result
    assert "Juliana F******** F****** de S****" in result
    assert "Maria J**** F******** F****** L*****" in result


def _make_supabase_client_self_path_old_completed():
    """Supabase client for the SELF-PATH late-balance case: the patient pays the
    saldo from their OWN number (no patient_name_override), and their only
    appointment is a COMPLETED consultation more than 15 days ago whose booking
    fee was already paid.

    The mock is date-aware for every appointment lookup that applies a
    `.gte("start_time", ...)` lower bound: if the window starts after the consult
    date (e.g. now-15d for a 35-day-old consult) it hides the appointment, exactly
    like the real database. Two windows matter here:
      - the SELF-PATH resolution query (`appts_result`) — hiding the appt made
        `seen_users` empty, so Eva asked "Para qual paciente é este comprovante?"
        even though the phone has a single, unambiguous patient (caso Danniela,
        5581991950147, same root as the override-path double-fee bug);
      - the candidate query (`_candidates_raw`, scheduled + completed) — hiding it
        made expected_remaining the full price instead of price-100.

    Call order (client.from_):
      1. appts_result     — resolution (appointments + patients join)
      2. _candidates_raw  — the old completed appt, iff window includes it
      3. patients custom_price → None
      4+. updates / misc → empty
    """
    now = datetime.now(TZ)
    consult_start = now - timedelta(days=35)      # consultation already happened, >15d ago
    resolution_appt = {
        "appointment_id": "apt-old-completed",
        "start_time": consult_start.isoformat(),
        "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd",  # Dra. Bruna
        "status": "completed",
        "patients": {"id": "dan-id", "name": "Danniela Azevedo Ramos De Almeida"},
    }
    completed_appt = {
        "appointment_id": "apt-old-completed",
        "start_time": consult_start.isoformat(),
        "end_time": (consult_start + timedelta(hours=1)).isoformat(),
        "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd",
        "paid_at": None,
        "booking_fee_paid_at": (now - timedelta(days=58)).isoformat(),  # paid a previous month
        "status": "completed",
        "consultation_type": None,
        "booking_fee_waived": False,
    }
    empty = MagicMock(data=[])

    captured = {"start_gte": None}

    def _gte(col, val):
        if col == "start_time":
            captured["start_gte"] = val
        return table

    def _hidden():
        lb = captured["start_gte"]
        return lb is not None and datetime.fromisoformat(lb) > consult_start

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        n = _side_effect.call_count
        if n == 1:
            hidden = _hidden()
            captured["start_gte"] = None
            return empty if hidden else MagicMock(data=[resolution_appt])   # appts_result
        if n == 2:
            hidden = _hidden()
            captured["start_gte"] = None
            return empty if hidden else MagicMock(data=[completed_appt])    # candidatas
        captured["start_gte"] = None
        return empty

    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "order", "insert", "update", "upsert", "is_", "gt", "lt", "neq", "ilike"):
        getattr(table, m).return_value = table
    table.gte = MagicMock(side_effect=_gte)
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`
    # nem interferir no rastreio de `.gte("start_time", ...)` acima.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client


async def test_register_payment_self_path_resolves_old_completed_appointment():
    """Self-path (patient pays from their own number, no name override): a saldo
    for a consultation that happened more than 15 days ago must resolve to that
    patient and settle the consultation — NOT trigger "Para qual paciente é este
    comprovante?" nor charge the booking fee again.

    Same root as caso Danniela (5581991950147, 12/08/2026), but in the SELF-PATH
    resolution query, which bounded appointments to now-15d. The phone has a
    single unambiguous patient, so the 15-day window only ever hid the right
    answer — it was never needed for disambiguation (that is handled earlier from
    get_users_by_phone). With the window gone, R$550 QUITA a R$650 consult whose
    R$100 fee was already paid."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_self_path_old_completed()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "dan-id", "patient_name": "Danniela Azevedo Ramos De Almeida"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools._increment_amount_paid", new_callable=AsyncMock, return_value=65000):  # taxa R$100 + saldo R$550
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )

    assert "Para qual paciente" not in result
    mock_sheets.assert_awaited_once()
    assert mock_sheets.call_args.kwargs["payment_type"] == "Consulta"
    assert "QUITADA" in result
    assert "Pagamento Parcial" not in result


async def test_register_payment_override_ambiguous_name_demands_new_tool_call():
    """Mesmo buraco do teste acima, no ramo de nome ambíguo (ilike com vários
    candidatos): a pergunta sozinha deixa Eva livre pra 'confirmar' o pagamento
    sem registrar nada."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_for_override([
        {"id": "wrong-id", "name": "Francisco Fonseca Lima", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"},
        {"id": "right-id", "name": "Francisco Domingues Bruno de Faria", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Francisco",
            state=_make_state(),
            config=CONFIG,
        )

    assert "INSTRUÇÃO INTERNA" in result
    assert "register_payment" in result
    assert "patient_name_override" in result


async def test_register_payment_override_disambiguates_via_sender_contact_link():
    """When multiple patients share the search name, but the sender's phone is
    already linked (patient_contacts) to exactly one of them, use that one
    instead of asking — this is the common case (a guardian paying for their
    own registered dependent)."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_for_override([
        {"id": "wrong-id", "name": "Francisco Fonseca Lima", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"},
        {"id": "right-id", "name": "Francisco Domingues Bruno de Faria", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-1"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "right-id", "name": "Francisco Domingues Bruno de Faria"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5511900000000"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Francisco",
            state=_make_state(),
            config=CONFIG,
        )

    assert "✅" in result
    mock_sheets.assert_awaited_once()
    assert "Francisco Domingues Bruno de Faria" in mock_sheets.call_args[0][0]


async def test_register_payment_override_unlinked_sender_requires_confirmation():
    """A UNIQUE ilike match is not proof of identity — the sender could type a
    name that happens to match a different patient's registration. If the
    sender's phone has no known link (patient_contacts) to the matched patient,
    register_payment must ask for explicit confirmation instead of silently
    filing the payment under that patient's name."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_for_override([
        {"id": "some-id", "name": "Maria Eduarda Souza", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"},
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Maria Eduarda Souza",
            state=_make_state(),
            config=CONFIG,
        )

    assert "Maria Eduarda Souza" in result
    mock_sheets.assert_not_awaited()


async def test_register_payment_override_unlinked_sender_confirmed_registers():
    """Once the attendant/Eva has confirmed with the sender that the receipt is
    really for that patient, passing sender_confirmed_patient=True must bypass
    the patient_contacts link requirement and register the payment normally."""
    from app.graph.tools import register_payment
    client = _make_supabase_client_for_override([
        {"id": "some-id", "name": "Maria Eduarda Souza", "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be"},
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5511900000000"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Maria Eduarda Souza",
            sender_confirmed_patient=True,
            state=_make_state(),
            config=CONFIG,
        )

    assert "✅" in result
    mock_sheets.assert_awaited_once()
    assert "Maria Eduarda Souza" in mock_sheets.call_args[0][0]


def _make_supabase_client_with_old_completed_appointment():
    """Supabase client for the LATE-BALANCE path: the patient has NO scheduled and
    NO future-canceled appointment — only a COMPLETED consultation that happened
    more than 15 days ago, whose booking fee was already paid (in a previous month).

    The mock is date-aware for the completed-appointment lookup: it honours the
    `.gte("start_time", ...)` lower bound the query applies. A lookback window that
    starts after the consultation date (e.g. now-15d for a 35-day-old consult) hides
    the appointment, exactly as the real database does. This is what let Eva ignore
    the already-paid R$100 booking fee and charge it a second time (caso Danniela
    Azevedo, 5581991950147, 2026-08-12).

    Call order (client.from_):
      1. patients ilike  → the single candidate (name-override resolution)
      2. _candidates_raw → the old completed appt, IFF the query's date window includes it
      3. patients custom_price → empty → None
      4+. updates / misc → empty
    """
    now = datetime.now(TZ)
    consult_start = now - timedelta(days=35)      # consultation already happened, >15d ago
    candidate = {
        "id": "dan-id",
        "name": "Danniela Azevedo Ramos De Almeida",
        "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd",  # Dra. Bruna
    }
    completed_appt = {
        "appointment_id": "apt-old-completed",
        "start_time": consult_start.isoformat(),
        "end_time": (consult_start + timedelta(hours=1)).isoformat(),
        "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd",
        "paid_at": None,
        "booking_fee_paid_at": (now - timedelta(days=58)).isoformat(),  # paid a previous month
        "status": "completed",
        "consultation_type": None,
        "booking_fee_waived": False,
    }
    empty = MagicMock(data=[])

    captured = {"start_gte": None}

    def _gte(col, val):
        if col == "start_time":
            captured["start_gte"] = val
        return table

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        n = _side_effect.call_count
        if n == 1:
            captured["start_gte"] = None
            return MagicMock(data=[candidate])          # ilike patients
        if n == 2:
            # _candidates_raw: a start_time lower bound after the consult date
            # hides it — reproducing the 15-day-window bug.
            lb = captured["start_gte"]
            captured["start_gte"] = None
            hidden = lb is not None and datetime.fromisoformat(lb) > consult_start
            return empty if hidden else MagicMock(data=[completed_appt])
        return empty

    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "order", "insert", "update", "upsert", "is_", "gt", "lt", "neq", "ilike"):
        getattr(table, m).return_value = table
    table.gte = MagicMock(side_effect=_gte)
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`
    # nem interferir no rastreio de `.gte("start_time", ...)` acima.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client


async def test_register_payment_settles_saldo_of_completed_appt_older_than_15_days():
    """The saldo of a consultation that happened more than 15 days ago must settle
    the consultation — NOT be charged the booking fee again.

    Danniela's consult (Dra. Bruna, R$650) had its R$100 booking fee paid in June.
    On 12/08 she paid the R$550 saldo. Because the completed-appointment lookup was
    bounded to the last 15 days, the 35-day-old consult was invisible, so Eva did
    not know the fee was paid: she treated R$550 as a partial payment still owing
    R$100 and asked for it again (double booking fee). With the appointment found,
    expected_remaining is 650-100=550, so R$550 QUITA the consultation.
    """
    from app.graph.tools import register_payment
    client = _make_supabase_client_with_old_completed_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-1"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "dan-id"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581991950147"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools._increment_amount_paid", new_callable=AsyncMock, return_value=65000):  # taxa R$100 + saldo R$550
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Danniela Azevedo Ramos De Almeida",
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )

    # R$550 must settle the consultation, not read as a partial payment.
    mock_sheets.assert_awaited_once()
    assert mock_sheets.call_args.kwargs["payment_type"] == "Consulta"
    assert "QUITADA" in result
    assert "Pagamento Parcial" not in result


async def test_register_payment_single_linked_patient_resolves_without_leaking():
    """Caso Maria Gabriela (5581999893449, 01/09/2026): o contato tem UM único
    paciente vinculado (o filho, 'Gabriel Botelho De Oliveira'), mas o nome curto
    informado ('Gabriel') bate com dezenas de pacientes não relacionados no banco.
    A busca por nome (limit 5) trouxe cinco 'Gabriel/Gabriela' de OUTRAS famílias e
    a Eva listou os cinco nomes de volta — vazamento de dados de terceiros.

    Como o remetente tem exatamente um paciente vinculado, register_payment deve
    resolver silenciosamente para ELE, sem perguntar e sem jamais citar os nomes
    dos pacientes não relacionados."""
    from app.graph.tools import register_payment
    # A busca por "%Gabriel%" devolve cinco pacientes NÃO relacionados (o filho não
    # aparece no top-5 entre dezenas de homônimos).
    client = _make_supabase_client_for_override([
        {"id": "unrelated-1", "name": "Melissa Gabrielle Florentino De Lima", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
        {"id": "unrelated-2", "name": "Gabriela Domingos Freitas", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
        {"id": "unrelated-3", "name": "Antônio Gabriell Barbosa Vilela De Melo", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
        {"id": "unrelated-4", "name": "Gabriela Thayse Alves", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
        {"id": "unrelated-5", "name": "Gabriel Galindo de Souza", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"},
    ])
    _linked_son = {"id": "gabriel-botelho-id", "name": "Gabriel Botelho De Oliveira", "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd"}
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-mg"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[_linked_son]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581999893449"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            patient_name_override="Gabriel",
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )

    # Nenhum nome de paciente não relacionado pode aparecer na resposta.
    for _name in ("Melissa Gabrielle", "Gabriela Domingos", "Antônio Gabriell",
                  "Gabriela Thayse", "Gabriel Galindo"):
        assert _name not in result, f"vazou nome não relacionado: {_name}"
    # Resolveu para o único paciente vinculado e registrou o pagamento sob o nome dele.
    assert "✅" in result
    mock_sheets.assert_awaited_once()
    assert "Gabriel Botelho De Oliveira" in mock_sheets.call_args[0][0]


# ── register_refund_request / confirm_refund_completed (guarda de dono) ────────

async def test_register_refund_request_rejects_appointment_of_other_contact():
    """PRIVACIDADE: não registra reembolso de consulta cujo paciente não pertence a
    este contato — não toca no banco nem na planilha."""
    from app.graph.tools import register_refund_request
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "estranho-99"})
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheet, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await register_refund_request.coroutine(
            appointment_id="evt-de-outro",
            amount="100,00",
            reason="cancelou com antecedência",
            state=_make_state(),
            config=CONFIG,
        )
    assert "não pertence" in result.lower()
    table.update.assert_not_called()
    mock_sheet.assert_not_awaited()
    mock_log.assert_not_awaited()


async def test_register_refund_request_registers_for_own_appointment():
    """Caminho feliz: consulta do próprio contato → registra normalmente."""
    from app.graph.tools import register_refund_request
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "p-1"})
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await register_refund_request.coroutine(
            appointment_id="evt-meu",
            amount="100,00",
            reason="cancelou com antecedência",
            state=_make_state(),
            config=CONFIG,
        )
    assert "reembolso" in result.lower()
    table.update.assert_called()
    mock_log.assert_awaited()


async def test_confirm_refund_completed_rejects_appointment_of_other_contact():
    """PRIVACIDADE: não confirma estorno de consulta de outro contato."""
    from app.graph.tools import confirm_refund_completed
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={"start_time": "2026-03-23T09:00:00+00:00", "patient_id": "estranho-99"})
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "p-1"}]), \
         patch("app.google_sheets.append_refund_request", new_callable=AsyncMock) as mock_sheet, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await confirm_refund_completed.coroutine(
            appointment_id="evt-de-outro",
            amount="100,00",
            state=_make_state(),
            config=CONFIG,
        )
    assert "não pertence" in result.lower()
    table.update.assert_not_called()
    mock_sheet.assert_not_awaited()
    mock_log.assert_not_awaited()


# ── _parse_brl_amount ──────────────────────────────────────────────────────────

def test_parse_brl_amount_comma_decimal():
    from app.graph.tools import _parse_brl_amount
    assert _parse_brl_amount("100,00") == 100.0


def test_parse_brl_amount_dot_decimal():
    """A plain/US-style dot decimal ('100.00') must NOT be mangled into 10000.0
    by treating the dot as a thousands separator."""
    from app.graph.tools import _parse_brl_amount
    assert _parse_brl_amount("100.00") == 100.0


def test_parse_brl_amount_thousands_with_comma_decimal():
    from app.graph.tools import _parse_brl_amount
    assert _parse_brl_amount("1.200,00") == 1200.0


def test_parse_brl_amount_with_currency_prefix_and_spaces():
    from app.graph.tools import _parse_brl_amount
    assert _parse_brl_amount("R$ 650,00") == 650.0


def test_parse_brl_amount_unidentified_returns_zero():
    from app.graph.tools import _parse_brl_amount
    assert _parse_brl_amount("?") == 0.0
    assert _parse_brl_amount("") == 0.0


async def test_register_payment_silent_mode_recovers_drive_link_from_history():
    """Attendant note (silent_mode=True) asking to register an existing receipt:
    drive_link="" should be recovered by scanning recent conversation messages."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    state = _make_state(
        silent_mode=True,
        messages=[
            HumanMessage(content="[imagem]: COMPROVANTE DE PAGAMENTO: R$ 100,00 [drive_link:https://drive.google.com/file/d/xyz789/view]"),
            HumanMessage(content="[Instrução da atendente]: pode registrar o comprovante acima"),
        ],
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock) as mock_rename, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="100,00",
            drive_link="",
            state=state,
            config=CONFIG,
        )
    mock_rename.assert_awaited_once()
    assert mock_rename.call_args[0][0] == "xyz789"
    sheets_kwargs = mock_sheets.call_args
    assert "https://drive.google.com/file/d/xyz789/view" in sheets_kwargs[0][5]  # drive_link


async def test_register_payment_patient_insists_already_sent_recovers_from_history():
    """Patient claims 'já enviei, está aqui!' on a later turn with no new image
    attached — drive_link is empty and there's no silent_mode/attendant note involved.
    The bot previously missed/ignored the image; register_payment must still recover
    the receipt link by scanning recent conversation history (not just attendant-note
    triggered calls), otherwise it wrongly tells the patient nothing was received."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    state = _make_state(
        messages=[
            HumanMessage(content="[imagem]: COMPROVANTE DE PAGAMENTO: R$ 100,00 [drive_link:https://drive.google.com/file/d/abc123/view]"),
            HumanMessage(content="eu enviei sim, está aqui!"),
        ],
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock) as mock_rename, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="100,00",
            drive_link="",
            state=state,
            config=CONFIG,
        )
    mock_rename.assert_awaited_once()
    assert mock_rename.call_args[0][0] == "abc123"
    sheets_kwargs = mock_sheets.call_args
    assert "https://drive.google.com/file/d/abc123/view" in sheets_kwargs[0][5]


async def test_register_payment_is_link_skips_history_scan_even_in_silent_mode():
    """is_link=True payments (attendant-confirmed via 'PAGAMENTO CONFIRMADO') intentionally
    have no receipt image — even in silent_mode, drive_link must stay empty rather than
    being backfilled from an unrelated older comprovante in the conversation."""
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment()
    state = _make_state(
        silent_mode=True,
        messages=[
            HumanMessage(content="[imagem]: COMPROVANTE DE PAGAMENTO: R$ 100,00 [drive_link:https://drive.google.com/file/d/old222/view]"),
        ],
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock) as mock_rename, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="600,00",
            drive_link="",
            is_link=True,
            state=state,
            config=CONFIG,
        )
    mock_rename.assert_not_awaited()


async def test_transfer_to_human_unassigns_chatwoot_bot(mock_send_text):
    """When bot hands off to human, Chatwoot agent bot is unassigned for that conversation."""
    from app.graph.tools import transfer_to_human
    from app.chatwoot import register_conversation, _store
    _store.clear()
    register_conversation("5511999999999@s.whatsapp.net", 77)

    config = {
        "configurable": {
            "phone": "5511999999999@s.whatsapp.net",
            "thread_id": "5511999999999@s.whatsapp.net",
        }
    }
    state = {"user_name": "João", "patient_name": "João"}

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock), \
         patch("app.graph.tools.unassign_agent_bot", new_callable=AsyncMock) as mock_unassign:
        await transfer_to_human.ainvoke(
            {"reason": "paciente quer falar com atendente", "state": state},
            config=config,
        )
        mock_unassign.assert_called_once_with(77)


async def test_register_payment_sets_booking_fee_paid_at():
    """R$100 payment should set booking_fee_paid_at (taxa de reserva), not paid_at."""
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    # R$100 → taxa de reserva: only booking_fee_paid_at should be set, not paid_at
    update_calls = [c for c in table.update.call_args_list if "booking_fee_paid_at" in c[0][0]]
    assert len(update_calls) == 1
    paid_at_calls = [c for c in table.update.call_args_list if "paid_at" in c[0][0] and "booking_fee_paid_at" not in c[0][0]]
    assert len(paid_at_calls) == 0
    assert "taxa de reserva registrada" in result
    # The fixture's appointment is already in the past (2026-03-23, before "today"),
    # so the note must say the balance can be settled now — never "no dia da consulta"
    # (caso Geórgia, 2026-07-21: Eva told a patient with a past appointment to pay
    # "no dia da consulta" as if it hadn't happened yet).
    assert "já ocorreu" in result
    assert "no dia da consulta" not in result


async def test_register_payment_booking_fee_future_appointment_says_no_dia_da_consulta():
    """When the appointment is still in the future, the balance note should keep
    saying it's due "no dia da consulta" — only past appointments get the
    already-occurred wording."""
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment(
        start_time="2026-12-23T09:00:00+00:00", end_time="2026-12-23T10:00:00+00:00",
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert "no dia da consulta" in result
    assert "já ocorreu" not in result


async def test_register_payment_full_amount_sets_paid_at():
    """Full payment (>= expected) should set both paid_at and booking_fee_paid_at."""
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )
    # Full payment: both paid_at and booking_fee_paid_at should be set
    update_calls = [c for c in table.update.call_args_list if "paid_at" in c[0][0]]
    assert len(update_calls) == 1
    assert "QUITADA" in result


# ── consultar_data ────────────────────────────────────────────────────────────

async def test_consultar_data_full_date():
    from app.graph.tools import consultar_data
    # 2026-09-15 is a Tuesday
    result = await consultar_data.coroutine(data="15/09/2026")
    assert "15/09/2026" in result
    assert "terça-feira" in result


async def test_consultar_data_today_and_tomorrow():
    from app.graph.tools import consultar_data
    now = datetime.now(TZ)
    today_str = now.strftime("%d/%m/%Y")
    tomorrow_str = (now + timedelta(days=1)).strftime("%d/%m/%Y")
    assert "(hoje)" in await consultar_data.coroutine(data=today_str)
    assert "(amanhã)" in await consultar_data.coroutine(data=tomorrow_str)


async def test_consultar_data_dd_mm_infers_future_year():
    from app.graph.tools import consultar_data
    now = datetime.now(TZ)
    # A date far behind in the year should resolve to a future occurrence,
    # never to a past date.
    result = await consultar_data.coroutine(data="01/01")
    # The output year is today's year or next year, and the relative part is
    # a future "(em N dias)" or "(hoje)" — never "atrás".
    assert "atrás" not in result


async def test_consultar_data_invalid_input():
    from app.graph.tools import consultar_data
    result = await consultar_data.coroutine(data="banana")
    assert "dd/mm" in result


async def test_consultar_data_leap_day_dd_mm():
    from app.graph.tools import consultar_data
    result = await consultar_data.coroutine(data="29/02")
    # Must resolve to a real Feb 29 (next leap year), not the invalid-input message.
    assert "29/02" in result
    assert "Não consegui entender" not in result


async def test_consultar_data_future_relative_em_n_dias():
    from app.graph.tools import consultar_data
    now = datetime.now(TZ)
    future = (now + timedelta(days=10)).strftime("%d/%m/%Y")
    result = await consultar_data.coroutine(data=future)
    assert "em 10 dias" in result


async def test_consultar_data_past_explicit_date_ha_n_dias():
    from app.graph.tools import consultar_data
    now = datetime.now(TZ)
    past = (now - timedelta(days=5)).strftime("%d/%m/%Y")
    result = await consultar_data.coroutine(data=past)
    assert "há 5 dias" in result
    assert "atrás" not in result


def _make_supabase_client_with_appointment_waived(booking_fee_waived=True, custom_price=None, is_courtesy=False):
    """Like _make_supabase_client_with_appointment but with booking_fee_waived in the appointment row.
    Call 3 returns custom_price data instead of empty."""
    appts_with_users = MagicMock(data=[{
        "appointment_id": "apt-wv",
        "start_time": "2026-06-15T10:00:00+00:00",
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "status": "scheduled",
        "patients": {"id": "user-123", "name": "Maria"},
    }])
    apt_data = MagicMock(data=[{
        "appointment_id": "apt-wv",
        "start_time": "2026-06-15T10:00:00+00:00",
        "doctor_id": "d5baa58b-a788-4f40-b8c0-512c189150be",
        "end_time": "2026-06-15T11:00:00+00:00",
        "paid_at": None,
        "booking_fee_paid_at": None,
        "status": "completed",  # já passou: o cron complete_appointments a marcaria
        "consultation_type": None,
        "booking_fee_waived": booking_fee_waived,
        "is_courtesy": is_courtesy,
    }])
    custom_price_data = MagicMock(data={"custom_price": custom_price})
    empty = MagicMock(data=[])

    def _side_effect(*_a, **_kw):
        _side_effect.call_count += 1
        # Call 1: appts_with_users (patient resolution)
        if _side_effect.call_count == 1:
            return appts_with_users
        # Call 2: scheduled_raw (PRIORITY 1) → found scheduled appointment
        if _side_effect.call_count == 2:
            return apt_data
        # Call 3: custom_price_data
        if _side_effect.call_count == 3:
            return custom_price_data
        return empty
    _side_effect.call_count = 0

    execute = AsyncMock(side_effect=_side_effect)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single",
              "gte", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    # Tabela `events` isolada: a guarda de dedup do register_payment lê daqui,
    # sempre vazia, para não consumir/deslocar a sequência de calls de `table`.
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client, table, execute


async def test_register_payment_booking_fee_waived_no_deduction():
    """When booking_fee_waived=True on the appointment, expected_remaining = expected (no R$100 deduction).
    Dr. Júlio adult June 2026: expected=650. Paying 650 → QUITADA."""
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment_waived(
        booking_fee_waived=True, custom_price=None
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="650,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(preferred_doctor="julio", patient_age=35),
            config=CONFIG,
        )
    assert "QUITADA" in result


async def test_register_payment_courtesy_zero_price():
    """When custom_price=0 (courtesy), the tool returns QUITADA immediately."""
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment_waived(
        booking_fee_waived=True, custom_price=0
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="0,00",
            drive_link="",
            state=_make_state(preferred_doctor="julio", patient_age=35, messages=[HumanMessage(content="[Instrução da atendente]: registre o pagamento, é cortesia")]),
            config=CONFIG,
        )
    assert "QUITADA" in result
    assert "cortesia" in result.lower()


async def test_register_payment_courtesy_per_appointment():
    """Cortesia marcada na consulta (painel), com a ficha sem preço zero, também é QUITADA."""
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment_waived(
        booking_fee_waived=True, custom_price=None, is_courtesy=True
    )
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="0,00",
            drive_link="",
            state=_make_state(preferred_doctor="julio", patient_age=35, messages=[HumanMessage(content="[Instrução da atendente]: registre o pagamento, é cortesia")]),
            config=CONFIG,
        )
    assert "QUITADA" in result
    assert "cortesia" in result.lower()


# ── waive_booking_fee ─────────────────────────────────────────────────────────


async def test_waive_booking_fee_requires_silent_mode():
    """Eva não pode isentar a taxa por conta própria fora de nota privada da atendente."""
    from app.graph.tools import waive_booking_fee
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await waive_booking_fee.coroutine(
            state=_make_state(),
            config=CONFIG,
        )
    assert "INSTRUÇÃO INTERNA" in result
    table.update.assert_not_called()
    mock_log.assert_not_awaited()


async def test_waive_booking_fee_no_user_found():
    from app.graph.tools import waive_booking_fee
    client, table, execute = _make_supabase_client()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=None):
        result = await waive_booking_fee.coroutine(
            state=_make_state(silent_mode=True),
            config=CONFIG,
        )
    assert "Não encontrei cadastro" in result


async def test_waive_booking_fee_no_pending_appointment():
    from app.graph.tools import waive_booking_fee
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data=[])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "patient-1"}):
        result = await waive_booking_fee.coroutine(
            state=_make_state(silent_mode=True),
            config=CONFIG,
        )
    assert "Não encontrei consulta agendada" in result


async def test_waive_booking_fee_updates_appointment_and_logs():
    """Caso principal: isenta a taxa gravando booking_fee_waived no agendamento —
    sem isso, o cancelamento automático por falta de pagamento não reconhece a isenção
    combinada verbalmente (bug reportado: consulta cancelada apesar da taxa isentada)."""
    from app.graph.tools import waive_booking_fee
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=3)).isoformat()
    execute.side_effect = [
        MagicMock(data=[{"appointment_id": "evt-abc", "start_time": future_start}]),  # select
        MagicMock(data=[]),  # update
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "patient-1"}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await waive_booking_fee.coroutine(
            state=_make_state(silent_mode=True),
            config=CONFIG,
        )
    assert "isentada" in result.lower()
    table.update.assert_called_once()
    update_payload = table.update.call_args[0][0]
    assert update_payload["booking_fee_waived"] is True
    assert update_payload["booking_fee_paid_at"] is not None
    mock_log.assert_awaited_once()
    assert mock_log.call_args[0][0] == "booking_fee_waived"


# ── update_patient_ages script logic ─────────────────────────────────────────

def test_age_from_birth_date_dd_mm_yyyy():
    from scripts.update_patient_ages import _age_from_birth_date
    from datetime import date
    today = date(2026, 5, 18)
    # Birthday already passed this year
    assert _age_from_birth_date("10/03/1990", today) == 36
    # Birthday not yet reached this year
    assert _age_from_birth_date("20/07/1990", today) == 35


def test_age_from_birth_date_iso():
    from scripts.update_patient_ages import _age_from_birth_date
    from datetime import date
    today = date(2026, 5, 18)
    assert _age_from_birth_date("1990-03-10", today) == 36


def test_age_from_birth_date_exact_birthday():
    from scripts.update_patient_ages import _age_from_birth_date
    from datetime import date
    today = date(2026, 5, 18)
    assert _age_from_birth_date("18/05/1990", today) == 36  # birthday today → counts


def test_age_from_birth_date_minor():
    from scripts.update_patient_ages import _age_from_birth_date
    from datetime import date
    today = date(2026, 5, 18)
    assert _age_from_birth_date("15/03/2015", today) == 11
    assert _age_from_birth_date("15/03/2015", today) < 18


def test_age_from_birth_date_invalid_returns_none():
    from scripts.update_patient_ages import _age_from_birth_date
    assert _age_from_birth_date("not-a-date") is None
    assert _age_from_birth_date("") is None
    assert _age_from_birth_date(None) is None


async def test_update_patient_ages_only_updates_changed():
    """Script must update only rows where age differs from birth_date calculation."""
    from scripts.update_patient_ages import main
    from datetime import date
    from unittest.mock import AsyncMock, MagicMock, patch

    today = date(2026, 5, 18)

    users = [
        # age already correct — must NOT be updated
        {"id": "u1", "name": "Alice", "patient_name": None, "birth_date": "10/03/1990", "age": 36},
        # age wrong (didn't update last year) — must be updated
        {"id": "u2", "name": "Bob",   "patient_name": None, "birth_date": "10/03/1990", "age": 35},
        # no stored age — must be updated
        {"id": "u3", "name": "Carol", "patient_name": None, "birth_date": "20/07/2015", "age": None},
    ]

    # Build a single chain mock that handles all builder patterns:
    # .select().not_.is_().execute()  AND  .update().eq().execute()
    chain = MagicMock()
    chain.execute = AsyncMock(return_value=MagicMock(data=users))
    chain.not_ = chain        # attribute access (not a call)
    chain.is_.return_value = chain
    chain.eq.return_value = chain

    table = MagicMock()
    table.select.return_value = chain
    # Each .update() call must return a fresh chain with its own execute tracker
    update_execute = AsyncMock(return_value=MagicMock(data=[]))
    update_chain = MagicMock()
    update_chain.eq.return_value = update_chain
    update_chain.execute = update_execute
    table.update.return_value = update_chain

    client = MagicMock()
    client.from_.return_value = table

    with patch("scripts.update_patient_ages.date") as mock_date, \
         patch("supabase.acreate_client", new_callable=AsyncMock, return_value=client):
        mock_date.today.return_value = today
        mock_date.side_effect = lambda *a, **kw: date(*a, **kw)
        await main()

    # update() should have been called exactly twice (u2 and u3)
    assert table.update.call_count == 2
    updated_ids = {call.args[0]["age"] for call in table.update.call_args_list}
    # Both updates set age=36 (u2: corrects stale age; u3: was None → now 10)
    # u3 born 20/07/2015, today 18/05/2026 → age 10
    ages_written = [call.args[0]["age"] for call in table.update.call_args_list]
    assert 36 in ages_written   # u2 corrected
    assert 10 in ages_written   # u3 filled in


# ── save_patient_email ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_save_patient_email_passes_user_id_from_state():
    """save_patient_email must pass user_id=state['user_db_id'] so upsert_user updates
    the known patient directly, instead of falling back to resolve_active_patient
    (which can silently no-op when the patient_contacts link isn't resolvable yet)."""
    from app.graph.tools import save_patient_email

    state = _make_state(user_db_id="patient-id-1")

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await save_patient_email.coroutine(
            email="paciente@email.com",
            state=state,
            config=CONFIG,
        )

    mock_upsert.assert_awaited_once_with(
        PHONE, {"email": "paciente@email.com"}, user_id="patient-id-1"
    )
    assert "paciente@email.com" in result


# ── set_social_name ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_set_social_name_sanitizes_and_persists():
    from app.graph.tools import set_social_name
    state = _make_state(user_db_id="patient-id-1")
    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await set_social_name.coroutine(
            social_name="Malu, 25 anos",
            state=state,
            config=CONFIG,
        )
    mock_upsert.assert_awaited_once_with(PHONE, {"social_name": "Malu"}, user_id="patient-id-1")
    mock_log.assert_awaited_once_with("social_name_set", PHONE, {"social_name": "Malu"})
    assert "Malu" in result


@pytest.mark.asyncio
async def test_set_social_name_rejects_empty_after_sanitization():
    from app.graph.tools import set_social_name
    state = _make_state(user_db_id="patient-id-1")
    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await set_social_name.coroutine(
            social_name="(  )",
            state=state,
            config=CONFIG,
        )
    mock_upsert.assert_not_awaited()
    assert "não entendi" in result.lower()


# ── request_registration_update ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_request_registration_update_email():
    """For field=email: updates DB AND sends notification email."""
    from app.graph.tools import request_registration_update

    state = _make_state(patient_name="Ana Souza")

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await request_registration_update.coroutine(
            field="email",
            new_value="ana.novo@email.com",
            state=state,
            config=CONFIG,
        )

    # DB must be updated for email
    mock_upsert.assert_awaited_once()
    assert "ana.novo@email.com" in str(mock_upsert.call_args)

    # Notification must be sent
    mock_notify.assert_awaited_once()
    notify_call_str = str(mock_notify.call_args)
    assert "alteração cadastral" in notify_call_str.lower() or "Ana Souza" in notify_call_str

    assert "email" in result.lower()


@pytest.mark.asyncio
async def test_request_registration_update_other_field():
    """For non-email field: sends notification but does NOT update DB."""
    from app.graph.tools import request_registration_update

    state = _make_state(patient_name="Carlos Lima")

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await request_registration_update.coroutine(
            field="CPF",
            new_value="123.456.789-00",
            state=state,
            config=CONFIG,
        )

    # DB must NOT be updated for non-email fields
    mock_upsert.assert_not_awaited()

    # Notification must still be sent
    mock_notify.assert_awaited_once()

    assert "CPF" in result or "cpf" in result.lower()


@pytest.mark.asyncio
async def test_request_registration_update_missing_patient_name_applies_directly():
    """When is_patient=False and patient_name is still missing/defaulted to the
    contact's own name, filling it in is not an "edit" of an established value —
    it's collect_info's job that slipped through. Must update the DB immediately
    instead of just queueing a manual review (fixed 2026-07-01, Adriana case)."""
    from app.graph.tools import request_registration_update

    state = _make_state(
        user_name="Adriana de Faria Pilar",
        patient_name="Adriana de Faria Pilar",  # stale default, never a real answer
        is_patient=False,
        user_db_id="patient-id-1",
    )

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await request_registration_update.coroutine(
            field="nome do paciente",
            new_value="Francisco Domingues Bruno de Faria",
            state=state,
            config=CONFIG,
        )

    mock_upsert.assert_awaited_once()
    assert mock_upsert.call_args.kwargs.get("user_id") == "patient-id-1" or "patient-id-1" in str(mock_upsert.call_args)
    assert "Francisco Domingues Bruno de Faria" in str(mock_upsert.call_args)
    mock_notify.assert_awaited_once()
    assert "sucesso" in result.lower()


@pytest.mark.asyncio
async def test_request_registration_update_existing_patient_name_stays_manual():
    """A genuine correction of an ALREADY-confirmed, distinct patient_name must
    still go through manual review — only the stale-default case auto-applies."""
    from app.graph.tools import request_registration_update

    state = _make_state(
        user_name="Thamiris Izidoro",
        patient_name="Ednaldo José Izidoro da Silva",  # already a real, distinct name
        is_patient=False,
        user_db_id="patient-id-2",
    )

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock) as mock_upsert, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await request_registration_update.coroutine(
            field="nome do paciente",
            new_value="Ednaldo José da Silva",
            state=state,
            config=CONFIG,
        )

    mock_upsert.assert_not_awaited()
    mock_notify.assert_awaited_once()
    assert "equipe" in result.lower()


@pytest.mark.asyncio
async def test_request_registration_update_returns_confirmation():
    """Return value must mention the requested field."""
    from app.graph.tools import request_registration_update

    state = _make_state(patient_name="Beatriz")

    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await request_registration_update.coroutine(
            field="data de nascimento",
            new_value="15/03/1990",
            state=state,
            config=CONFIG,
        )

    assert "data de nascimento" in result.lower() or "data" in result.lower()
    # Bot stays active — no transfer indicator in return value
    assert "transfer" not in result.lower()
    assert "atendente" not in result.lower() or "equipe" in result.lower()


async def test_reschedule_appointment_presencial_restriction_on_online_only_slot():
    """Restrição presencial NÃO pode sobrepor slot online-only no reagendamento — deve continuar online."""
    from app.graph.tools import reschedule_appointment
    client, table, execute = _make_supabase_client()
    appt_data = {
        "start_time": "2026-03-20T09:00:00-03:00",
        "patient_id": "user-1",
        "patients": {"name": "Maria"},
    }
    execute.return_value = MagicMock(data=appt_data)
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.schedule_overrides._CACHE", {}), \
         patch("app.google_calendar.get_modality_for_slot", return_value="online"):  # slot is online-only
        result = await reschedule_appointment.coroutine(
            appointment_id="evt-orig",
            new_slot_datetime="2026-03-25T10:00:00",
            slot_duration_minutes=60,
            state=_make_state(modality_restriction="presencial"),  # restriction says presencial
            config=CONFIG,
            modality="presencial",  # LLM passed presencial — online-only slot should win
        )
    assert mock_update.called
    _, kwargs = mock_update.call_args
    assert kwargs.get("modality") == "online"  # online-only slot wins over presencial restriction


# ── send_pending_payments_reminder filter logic ───────────────────────────────

def test_pending_payments_courtesy_filter():
    from scripts.send_pending_payments_reminder import _not_courtesy
    rows = [
        {"patients": {"custom_price": 0}},
        {"is_courtesy": True, "patients": {"custom_price": 300}},
        {"patients": {"custom_price": None}},
    ]
    assert [_not_courtesy(r) for r in rows] == [False, False, True]


def test_pending_payments_patient_and_contact_extraction():
    """_patient_and_contact must read patient name/phone via patients -> patient_contacts -> contacts,
    preferring the is_self contact, since appointments.patient_id no longer joins to `users`."""
    from scripts.send_pending_payments_reminder import _patient_and_contact

    appt_with_guardian = {
        "patients": {
            "name": "Miguel",
            "custom_price": None,
            "patient_contacts": [
                {"is_self": False, "contacts": {"phone": "5581999999999", "name": "Mãe do Miguel"}},
                {"is_self": True, "contacts": {"phone": "5581888888888", "name": "Miguel"}},
            ],
        },
    }
    patient, contact, phone = _patient_and_contact(appt_with_guardian)
    assert patient == "Miguel"
    assert contact == "Miguel"
    assert phone == "5581888888888"

    appt_no_contacts = {"patients": {"name": "Ana", "custom_price": None, "patient_contacts": []}}
    patient, contact, phone = _patient_and_contact(appt_no_contacts)
    assert patient == "Ana"
    assert contact == "—"
    assert phone == "—"


# ── send_doctor_daily_agenda patient name extraction ──────────────────────────

def test_doctor_daily_agenda_reads_patient_name_from_patients_join():
    """appt.get("patients") replaces the stale appt.get("users") join post-refactor."""
    from scripts.send_doctor_daily_agenda import _format_agenda_email

    appts = [{
        "start_time": "2026-06-01T13:00:00-03:00",
        "end_time": "2026-06-01T14:00:00-03:00",
        "modality": "online",
        "paid_at": None,
        "patients": {"name": "Miguel"},
    }]
    _, body = _format_agenda_email("Dr. Júlio", "01/06/2026", appts)
    assert "Miguel" in body
    assert "Paciente" not in body


# ── _notify_clinic: falha de e-mail nunca some em silêncio ────────────────────

@pytest.mark.asyncio
async def test_notify_clinic_logs_event_when_smtp_not_configured():
    """SMTP ausente registra clinic_email_failed em vez de retornar em silêncio.

    Regressão: até 27/07/2026 o e-mail simplesmente não saía e nada indicava isso —
    pagamentos do Arthur Tenório e da Camila Brasileiro ficaram sem notificar a clínica.
    """
    from app.graph.tools import _notify_clinic

    with patch.dict(os.environ, {"SMTP_HOST": "", "SMTP_USER": "", "SMTP_PASSWORD": "",
                                 "CLINIC_NOTIFY_EMAIL": ""}, clear=False), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        await _notify_clinic("corpo", phone=PHONE, subject="Comprovante recebido — Arthur")

    mock_log.assert_awaited_once()
    event_type, phone, metadata = mock_log.await_args.args
    assert event_type == "clinic_email_failed"
    assert phone == PHONE
    assert metadata["subject"] == "Comprovante recebido — Arthur"
    assert metadata["origin"] == "bot"
    assert "CLINIC_NOTIFY_EMAIL" in metadata["reason"]


@pytest.mark.asyncio
async def test_notify_clinic_logs_event_when_send_raises():
    """Erro de SMTP no envio também vira clinic_email_failed — e não propaga."""
    from app.graph.tools import _notify_clinic

    async def boom(subject, body):
        raise OSError("connection refused")

    with patch("app.email_sender.send_clinic_notification_email", side_effect=boom), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        await _notify_clinic("corpo", phone=PHONE, subject="Pagamento registrado — Ana")

    mock_log.assert_awaited_once()
    event_type, _, metadata = mock_log.await_args.args
    assert event_type == "clinic_email_failed"
    assert "connection refused" in metadata["reason"]


@pytest.mark.asyncio
async def test_notify_clinic_does_not_raise_when_log_event_also_fails():
    """Notificação nunca derruba o fluxo do paciente, mesmo sem conseguir auditar."""
    from app.graph.tools import _notify_clinic

    async def boom(subject, body):
        raise OSError("connection refused")

    with patch("app.email_sender.send_clinic_notification_email", side_effect=boom), \
         patch("app.graph.tools.log_event", side_effect=RuntimeError("db down")):
        await _notify_clinic("corpo", phone=PHONE, subject="qualquer")


# ── change_modality ──────────────────────────────────────────────────────────

def test_change_modality_is_bound_to_the_agent():
    """Caso Maria Cecília (15139085575, 03/08/2026): a paciente avisou que a consulta
    daquele dia seria online, a Eva respondeu "vou registrar" — e nada mudou. A tool
    change_modality existia e o prompt mandava chamá-la, mas ela nunca foi incluída em
    TOOLS, então a LLM não tinha como chamá-la: sobrava só o texto de confirmação."""
    from app.graph.nodes import TOOLS
    from app.graph.tools import change_modality
    assert change_modality in TOOLS, "change_modality não está bound na LLM"


@pytest.mark.asyncio
async def test_change_modality_keeps_the_original_appointment_time():
    """start_time vem do banco em UTC. Usar .replace(tzinfo=TZ) em vez de
    .astimezone(TZ) reescrevia o evento 3h adiante do horário real."""
    from app.graph.tools import change_modality
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-03T18:00:00+00:00",   # 15:00 em Recife
        "end_time": "2026-08-03T19:00:00+00:00",
        "patient_id": "user-1",
        "modality": "presencial",
        "patients": {"name": "Maria", "email": "maria@example.com"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await change_modality.coroutine(
            appointment_id="evt-abc",
            new_modality="online",
            state=_make_state(),
            config=CONFIG,
        )

    mock_update.assert_awaited_once()
    kwargs = mock_update.await_args.kwargs
    assert kwargs["new_start"].astimezone(TZ).strftime("%H:%M") == "15:00"
    assert kwargs["slot_minutes"] == 60
    assert kwargs["modality"] == "online"
    assert "15:00" in result


@pytest.mark.asyncio
async def test_change_modality_refuses_presencial_on_online_only_slot():
    """O turno marcado como "apenas online" na grade do médico não vira presencial
    só porque o paciente pediu — confirm_appointment já barrava isso."""
    from app.graph.tools import change_modality
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-07T17:00:00+00:00",
        "end_time": "2026-08-07T18:00:00+00:00",
        "patient_id": "user-1",
        "modality": "online",
        "patients": {"name": "Maria", "email": "maria@example.com"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.get_modality_for_slot", return_value="online"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await change_modality.coroutine(
            appointment_id="evt-abc",
            new_modality="presencial",
            state=_make_state(),
            config=CONFIG,
        )

    mock_update.assert_not_awaited()
    assert "online" in result.lower()


@pytest.mark.asyncio
async def test_change_modality_refuses_when_registration_restricts_modality():
    """modality_restriction do cadastro vale mais que a preferência do momento —
    mesma precedência já aplicada em confirm_appointment e reschedule_appointment."""
    from app.graph.tools import change_modality
    client, table, execute = _make_supabase_client()
    execute.return_value = MagicMock(data={
        "start_time": "2026-08-03T18:00:00+00:00",
        "end_time": "2026-08-03T19:00:00+00:00",
        "patient_id": "user-1",
        "modality": "online",
        "patients": {"name": "Maria", "email": "maria@example.com"},
    })
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.update_event", new_callable=AsyncMock) as mock_update, \
         patch("app.google_calendar.get_modality_for_slot", return_value="escolha"), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await change_modality.coroutine(
            appointment_id="evt-abc",
            new_modality="presencial",
            state=_make_state(modality_restriction="online"),
            config=CONFIG,
        )

    mock_update.assert_not_awaited()
    assert "cadastro" in result.lower()


# ── custo do cruzamento com o Supabase ────────────────────────────────────────
# Cada query ao Supabase custa ~260 ms. Uma varredura de "qualquer dia" consulta
# vários dias e, em "qualquer" turno, três turnos por dia — buscar por chamada
# daria 120 queries (~31 s) para ler sempre os mesmos dados.

async def test_qualquer_dia_busca_o_supabase_uma_vez_so():
    """A varredura semanal faz UMA busca ao Supabase, não uma por dia/turno."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes,
                          doctor_key, **_kw):
        return []  # nada disponível → força a varredura a expandir ao máximo

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.fetch_supabase_busy", new_callable=AsyncMock,
               return_value=[]) as mock_fetch, \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock,
               side_effect=_fake_slots) as mock_slots:
        await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="qualquer",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert mock_slots.await_count > 10, "a varredura deveria ter consultado vários dias"
    assert mock_fetch.await_count == 1, (
        f"esperava 1 busca ao Supabase para a varredura inteira, "
        f"houve {mock_fetch.await_count} para {mock_slots.await_count} consultas de dia/turno"
    )


async def test_varredura_repassa_as_faixas_do_supabase_para_cada_dia():
    """As faixas buscadas uma vez precisam chegar a cada chamada — se ficarem pelo
    caminho, o cruzamento silenciosamente para de valer e o slot fantasma volta."""
    from app.graph.tools import get_available_slots

    faixas = [(datetime(2026, 7, 8, 9, 0, tzinfo=TZ), datetime(2026, 7, 8, 10, 0, tzinfo=TZ), "evt-1")]

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes,
                          doctor_key, **_kw):
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.fetch_supabase_busy", new_callable=AsyncMock,
               return_value=faixas), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock,
               side_effect=_fake_slots) as mock_slots:
        await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert mock_slots.call_args_list
    assert all(c.kwargs.get("supabase_busy") == faixas for c in mock_slots.call_args_list)


async def test_falha_no_prefetch_nao_derruba_a_busca_de_horarios():
    """Fail-open: se o Supabase cair, a varredura segue com os dados do Calendar."""
    from app.graph.tools import get_available_slots

    async def _fake_slots(*, calendar_id, preferred_day, preferred_shift, slot_minutes,
                          doctor_key, **_kw):
        if preferred_shift == "manha" and preferred_day in ("2026-07-07", "2026-07-08"):
            day = int(preferred_day[-2:])
            return [(datetime(2026, 7, day, 9, 0, tzinfo=TZ), "escolha")]
        return []

    with patch("app.graph.tools.datetime", _FrozenDTTuesday), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.fetch_supabase_busy", new_callable=AsyncMock,
               side_effect=RuntimeError("supabase fora do ar")), \
         patch("app.google_calendar.get_available_slots", new_callable=AsyncMock,
               side_effect=_fake_slots):
        result = await get_available_slots.coroutine(
            preferred_day="qualquer dia",
            preferred_shift="manha",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )

    assert "07/07" in result
    assert "08/07" in result
# ── Match de paciente por nome em telefone compartilhado ─────────────────────
# A busca por nome desempata qual paciente de um contato está sendo agendado.
# Ela roda em três passadas (nome civil exato, nome social exato, substring) e
# desde o #131 vale também para o guard de consulta duplicada, não só para o
# insert — então um match errado passou a poder bloquear ou liberar o irmão
# errado. São 23 contatos com mais de um paciente (famílias que dividem um
# telefone), incluindo o caso Daniela/Silvia Passos (5581981179458, 3 pacientes).

def test_match_por_nome_respeita_limite_de_palavra():
    """"Ana" casava com "Mariana Silva": a busca por substring não olhava limite
    de palavra e anexava a consulta ao irmão errado."""
    from app.graph.tools import _match_patient_by_name

    pacientes = [
        {"id": "p1", "patient_name": "Mariana Silva"},
        {"id": "p2", "patient_name": "Ana Souza"},
    ]

    assert _match_patient_by_name(pacientes, "Ana")["id"] == "p2"


def test_match_por_nome_nao_escolhe_pela_ordem_da_lista():
    """Com três irmãs "Maria ...", o alvo "Maria" casava com todas e a escolhida
    era só a primeira que o Supabase devolvesse. Sem critério para decidir, a
    busca desiste em vez de chutar."""
    from app.graph.tools import _match_patient_by_name

    irmas = [
        {"id": "p1", "patient_name": "Maria Clara Passos"},
        {"id": "p2", "patient_name": "Maria Eduarda Passos"},
        {"id": "p3", "patient_name": "Maria Luiza Passos"},
    ]

    assert _match_patient_by_name(irmas, "Maria") is None


def test_match_por_nome_ainda_casa_quando_so_uma_irma_bate():
    """O aperto não pode quebrar o caso normal: substring que identifica UMA
    paciente continua valendo."""
    from app.graph.tools import _match_patient_by_name

    irmas = [
        {"id": "p1", "patient_name": "Maria Clara Passos"},
        {"id": "p2", "patient_name": "Joana Eduarda Passos"},
    ]

    assert _match_patient_by_name(irmas, "Clara")["id"] == "p1"


def test_match_por_nome_exato_vence_ambiguidade_de_substring():
    """Nome civil exato é a primeira passada — a ambiguidade da terceira não
    pode atrapalhar quem já foi identificado com precisão."""
    from app.graph.tools import _match_patient_by_name

    pacientes = [
        {"id": "p1", "patient_name": "Maria"},
        {"id": "p2", "patient_name": "Maria Eduarda"},
    ]

    assert _match_patient_by_name(pacientes, "Maria")["id"] == "p1"


def test_match_por_nome_lida_com_acento():
    from app.graph.tools import _match_patient_by_name

    pacientes = [
        {"id": "p1", "patient_name": "Luciana Araújo"},
        {"id": "p2", "patient_name": "Ana Araújo"},
    ]

    assert _match_patient_by_name(pacientes, "Ana")["id"] == "p2"


async def test_resolve_patient_com_varios_pacientes_e_nada_identificando_prefere_o_ativo():
    """Caminho que ficou descoberto no #131: contato com vários pacientes, sem
    override da atendente, com user_db_id órfão e nome que não identifica ninguém.
    Não dá para saber qual irmã é — mas guard e insert usam o MESMO resolvedor,
    então pelo menos concordam, e a escolha cai numa regra definida (o paciente
    ativo) em vez da ordem em que o Supabase respondeu."""
    from app.graph.tools import _resolve_patient_for_booking
    _clara = {"id": "clara-id", "patient_name": "Maria Clara Passos", "active": False}
    _duda = {"id": "duda-id", "patient_name": "Maria Eduarda Passos", "active": True}

    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[_clara, _duda]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock,
               return_value=_duda):
        user = await _resolve_patient_for_booking(
            "5581981179458",
            {"user_db_id": "id-fantasma", "patient_name": "Maria"},
        )

    assert user["id"] == "duda-id"


# ── Guard: comprovante PIX para chave que não é da clínica ───────────────────
from app.graph.tools import _receipt_destination_is_foreign


def test_foreign_phone_key_is_flagged():
    # Caso real João Pedro: PIX para a própria chave-telefone, não para o CNPJ.
    desc = ("COMPROVANTE DE PAGAMENTO: valor transferido R$ 100,00, "
            "chave PIX +55 81 99242 4522, nome do destinatário José Reinaldo da Costa "
            "Gomes Filho, data/hora da transação 18/08/2026 - 11:00:07.")
    assert _receipt_destination_is_foreign(desc) is True


def test_clinic_cnpj_with_punctuation_passes():
    desc = ("COMPROVANTE DE PAGAMENTO: valor R$ 100,00, "
            "chave PIX 42.006.848/0001-78, nome do destinatário PSIQUE, 18 AGO 2026.")
    assert _receipt_destination_is_foreign(desc) is False


def test_clinic_cnpj_plain_digits_passes():
    desc = ("COMPROVANTE DE PAGAMENTO: R$ 100,00, chave PIX 42006848000178, "
            "destinatário PSIQUE.")
    assert _receipt_destination_is_foreign(desc) is False


def test_masked_key_without_foreign_key_passes():
    # Máscara curta, sem chave estrangeira legível → fail-open.
    desc = "COMPROVANTE DE PAGAMENTO: R$ 100,00, chave PIX ***.848/1-78, PSIQUE."
    assert _receipt_destination_is_foreign(desc) is False


def test_masked_cnpj_with_surrounding_digits_passes():
    # Caso real Martin/Felipe (04/11/2026): o Santander mascarou o CNPJ da
    # clínica como "42.***.***/0001-7*" e os dígitos de data/ID ao redor
    # empurravam o token além de 11 dígitos, barrando um PIX que era da própria
    # clínica. Chave mascarada (asterisco) → fail-open.
    desc = ("COMPROVANTE DE PAGAMENTO: Valor transferido: R$ 600,00. "
            "Destinatário: Psique Servicos Em Atendimentos Medicos Ltda. "
            "Chave PIX/CNPJ do destinatário: 42.***.***/0001-7*. "
            "Data/hora da transação: 04/11/2026 - 09:36:20. Instituição: "
            "033 - BANCO SANTANDER S.A., ID E9040088820261104123673275142112.")
    assert _receipt_destination_is_foreign(desc) is False


def test_empty_description_passes():
    assert _receipt_destination_is_foreign("") is False


def test_third_party_cpf_is_flagged():
    desc = ("COMPROVANTE DE PAGAMENTO: R$ 100,00, chave PIX 123.456.789-00, "
            "nome do destinatário Fulano de Tal, 18/08/2026.")
    assert _receipt_destination_is_foreign(desc) is True


def test_mercado_pago_misread_direction_not_flagged():
    """Leitura trocada do Mercado Pago (caso Luanna 03/11/2026): o modelo rotulou a
    conta de ORIGEM como 'destinatário', mas o CNPJ da clínica aparece no texto (como
    remetente). O guard faz fail-open e NÃO barra — register_payment registra normal.
    A recusa indevida vinha só da Eva, não do guard."""
    desc = (
        "COMPROVANTE DE PAGAMENTO: Valor transferido R$ 100. "
        "Destinatário: TUR ALEGRIA E SUCESSO AGENCIA DE TURISMO LTDA. "
        "(CNPJ 48.283.807/0001-05). Remetente: Psique (BANCO C6 S.A., "
        "CNPJ 42.006.848/0001-78). Data/hora 3/novembro/2026 às 11:55:47."
    )
    assert _receipt_destination_is_foreign(desc) is False


@pytest.mark.asyncio
async def test_register_payment_blocks_foreign_key_no_side_effects():
    from app.graph.tools import register_payment

    desc = ("COMPROVANTE DE PAGAMENTO: valor transferido R$ 100,00, "
            "chave PIX +55 81 99242 4522, nome do destinatário José Reinaldo, "
            "18/08/2026 - 11:00:07.")
    state = {"messages": [], "preferred_doctor": "julio"}
    config = {"configurable": {"phone": "5581992424522"}}

    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock) as mock_db, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheet:
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/ABC/view",
            state=state,
            config=config,
            image_description=desc,
        )

    assert "42006848000178" in result
    assert "outra chave" in result.lower()
    mock_db.assert_not_called()       # rejeitou antes de tocar o Supabase
    mock_sheet.assert_not_called()    # nada gravado na planilha


@pytest.mark.asyncio
async def test_register_payment_clinic_key_passes_guard():
    # Comprovante com a chave da clínica NÃO é barrado: a tool avança além do guard.
    from app.graph.tools import register_payment

    desc = ("COMPROVANTE DE PAGAMENTO: R$ 100,00, chave PIX 42.006.848/0001-78, "
            "nome do destinatário PSIQUE, 18/08/2026.")
    state = {"messages": [], "preferred_doctor": "julio"}
    config = {"configurable": {"phone": "5581999999999"}}
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock,
               side_effect=RuntimeError("reached get_supabase")) as mock_db:
        with pytest.raises(RuntimeError, match="reached get_supabase"):
            await register_payment.coroutine(
                amount="100,00", drive_link="", state=state, config=config,
                image_description=desc,
            )
    mock_db.assert_called_once()  # passou pelo guard


@pytest.mark.asyncio
async def test_register_payment_panel_skips_guard_even_with_foreign_desc():
    # Pagamento do painel (is_link=True) ignora o guard mesmo com desc de chave estrangeira.
    from app.graph.tools import register_payment

    desc = ("COMPROVANTE DE PAGAMENTO: chave PIX +55 81 99242 4522, "
            "nome do destinatário José Reinaldo.")
    state = {"messages": [], "preferred_doctor": "julio"}
    config = {"configurable": {"phone": "5581999999999"}}
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock,
               side_effect=RuntimeError("reached get_supabase")) as mock_db:
        with pytest.raises(RuntimeError, match="reached get_supabase"):
            await register_payment.coroutine(
                amount="100,00", drive_link="", state=state, config=config,
                image_description=desc, is_link=True,
            )
    mock_db.assert_called_once()  # guard pulado, avançou


def _client_with_appointment_and_event(event_rows):
    """Como _make_supabase_client_with_appointment, mas a tabela events devolve
    event_rows na query de dedup (lista de dicts, ex: [{'id': 'e1'}])."""
    client, table, execute = _make_supabase_client_with_appointment()
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=event_rows))
    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from
    return client, table, execute


async def test_register_payment_dedup_same_drive_link_skips_write():
    """Segundo processamento do MESMO comprovante (mesmo drive_link, <30min):
    não grava planilha, não grava evento, e devolve o marcador de dedup para o
    node suprimir a 2a mensagem. Corrida de processamento duplo — casos Silvia
    5581981179458 (11s) e Renato 34637036406 (52s)."""
    from app.graph.tools import register_payment, RECEIPT_DEDUP_MARKER
    client, table, execute = _client_with_appointment_and_event([{"id": "e-prev"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
        )

    assert RECEIPT_DEDUP_MARKER in result
    mock_sheets.assert_not_called()
    mock_log.assert_not_called()
    assert not table.insert.called
    assert not table.update.called


async def test_register_payment_different_drive_link_registers_normally():
    """Comprovante com drive_link DIFERENTE (não é a mesma imagem) grava normal.
    events vazio para este link → sem dedup."""
    from app.graph.tools import register_payment, RECEIPT_DEDUP_MARKER
    client, table, execute = _client_with_appointment_and_event([])  # nenhum evento prévio
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/NOVO/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert RECEIPT_DEDUP_MARKER not in result
    assert "✅" in result
    mock_sheets.assert_awaited_once()


async def test_register_payment_panel_link_never_dedups():
    """Lançamento do painel (is_link=True, sem drive_link) nunca entra na guarda de
    dedup, mesmo que a tabela events tivesse algo — a guarda exige drive_link."""
    from app.graph.tools import register_payment, RECEIPT_DEDUP_MARKER
    client, table, execute = _client_with_appointment_and_event([{"id": "e-prev"}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="600,00",
            drive_link="",
            state=_make_state(messages=[HumanMessage(content="[Instrução da atendente]: PAGAMENTO CONFIRMADO Maria R$ 600,00")]),
            config=CONFIG,
            is_link=True,
        )
    assert RECEIPT_DEDUP_MARKER not in result
    mock_sheets.assert_awaited_once()


async def test_receipt_already_registered_uses_30min_window():
    """A janela de dedup é _BOOKING_FEE_RESEND_WINDOW_MINUTES (30min): o cutoff
    passado a .gte(created_at, ...) fica ~30min atrás de agora. Garante que um
    reenvio do mesmo comprovante FORA dessa janela (dias depois) não seria pego."""
    from datetime import datetime, timezone, timedelta
    from app.graph.tools import _receipt_already_registered, _BOOKING_FEE_RESEND_WINDOW_MINUTES
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))
    client = MagicMock()
    client.from_.return_value = events_table

    before = datetime.now(timezone.utc)
    await _receipt_already_registered(client, "5581999999999", "https://drive/x")
    after = datetime.now(timezone.utc)

    # captura o cutoff passado a .gte("created_at", cutoff)
    gte_args = [c.args for c in events_table.gte.call_args_list if c.args and c.args[0] == "created_at"]
    assert gte_args, "esperava .gte('created_at', cutoff)"
    cutoff = datetime.fromisoformat(gte_args[0][1])
    esperado_min = before - timedelta(minutes=_BOOKING_FEE_RESEND_WINDOW_MINUTES)
    esperado_max = after - timedelta(minutes=_BOOKING_FEE_RESEND_WINDOW_MINUTES)
    assert esperado_min <= cutoff <= esperado_max, f"cutoff {cutoff} fora da janela de 30min"


async def test_receipt_already_registered_returns_false_on_db_error():
    """Falha na leitura de dedup não derruba o registro do pagamento: retorna False."""
    from app.graph.tools import _receipt_already_registered
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(side_effect=Exception("supabase down"))
    client = MagicMock()
    client.from_.return_value = events_table
    assert await _receipt_already_registered(client, "5581999999999", "https://drive/x") is False


# ── Escolha da consulta que recebe o comprovante ─────────────────────────────
# Caso Rafael Carvalho (5581989822725, 26/09/2026): consulta de 18/09 realizada
# com saldo de R$550 em aberto e consulta de 30/09 agendada, cortesia, já
# quitada pela atendente. O PIX de R$550 caiu na de 30/09 (agendada mais
# recente), bateu na guarda de "já estava registrado" e nada foi gravado.

def _appt(aid, days, status, paid=False, fee_paid=False, fee_waived=False, fee_paid_at=None):
    now = datetime.now(TZ)
    start = now + timedelta(days=days)
    return {
        "appointment_id": aid,
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=1)).isoformat(),
        "doctor_id": "18b01f87-eacd-4905-bd4a-a8293991e6fd",
        "paid_at": (now - timedelta(days=1)).isoformat() if paid else None,
        "booking_fee_paid_at": fee_paid_at or ((now - timedelta(days=20)).isoformat() if fee_paid else None),
        "status": status,
        "consultation_type": None,
        "booking_fee_waived": fee_waived,
    }


def test_pick_payment_appt_prefers_open_completed_over_paid_courtesy():
    from app.graph.tools import _pick_appointment_to_pay
    rows = [
        _appt("apt-18-09", -9, "completed", fee_paid=True),
        _appt("apt-30-09", 3, "scheduled", paid=True, fee_paid=True, fee_waived=True),
    ]
    assert _pick_appointment_to_pay(rows, 550.0, datetime.now(TZ))["appointment_id"] == "apt-18-09"


def test_pick_payment_appt_oldest_open_completed_first():
    from app.graph.tools import _pick_appointment_to_pay
    rows = [
        _appt("apt-recente", -5, "completed", fee_paid=True),
        _appt("apt-antiga", -40, "completed", fee_paid=True),
        _appt("apt-futura", 7, "scheduled", fee_paid=True),
    ]
    assert _pick_appointment_to_pay(rows, 550.0, datetime.now(TZ))["appointment_id"] == "apt-antiga"


def test_pick_payment_appt_future_when_no_past_open():
    from app.graph.tools import _pick_appointment_to_pay
    rows = [
        _appt("apt-passada-paga", -10, "completed", paid=True, fee_paid=True),
        _appt("apt-futura-2", 20, "scheduled", fee_paid=True),
        _appt("apt-futura-1", 5, "scheduled", fee_paid=True),
    ]
    assert _pick_appointment_to_pay(rows, 550.0, datetime.now(TZ))["appointment_id"] == "apt-futura-1"


def test_pick_payment_appt_booking_fee_goes_to_future_appt_owing_fee():
    """R$100 com consulta futura ainda sem taxa: é a taxa dela. Jogar numa consulta
    antiga em aberto deixaria a futura sem taxa e o cron a cancelaria."""
    from app.graph.tools import _pick_appointment_to_pay
    rows = [
        _appt("apt-antiga", -30, "completed", fee_paid=True),
        _appt("apt-nova", 6, "scheduled"),
    ]
    assert _pick_appointment_to_pay(rows, 100.0, datetime.now(TZ))["appointment_id"] == "apt-nova"


def test_pick_payment_appt_booking_fee_resend_stays_on_same_appt():
    """Reenvio do R$100 logo após a taxa: continua na mesma consulta futura, para a
    guarda de reenvio reconhecer, e não vira pagamento parcial da antiga."""
    from app.graph.tools import _pick_appointment_to_pay
    recent = (datetime.now(TZ) - timedelta(minutes=5)).isoformat()
    rows = [
        _appt("apt-antiga", -30, "completed", fee_paid=True),
        _appt("apt-nova", 6, "scheduled", fee_paid_at=recent),
    ]
    assert _pick_appointment_to_pay(rows, 100.0, datetime.now(TZ))["appointment_id"] == "apt-nova"


def test_pick_payment_appt_ignores_stale_scheduled():
    """Agendada com mais de 15 dias que nunca virou completed não entra (mesma
    janela da antiga PRIORITY 1)."""
    from app.graph.tools import _pick_appointment_to_pay
    rows = [
        _appt("apt-velha-agendada", -40, "scheduled"),
        _appt("apt-futura", 5, "scheduled", fee_paid=True),
    ]
    assert _pick_appointment_to_pay(rows, 550.0, datetime.now(TZ))["appointment_id"] == "apt-futura"


def test_pick_payment_appt_all_paid_returns_none():
    from app.graph.tools import _pick_appointment_to_pay
    rows = [
        _appt("apt-a", -10, "completed", paid=True, fee_paid=True),
        _appt("apt-b", 5, "scheduled", paid=True, fee_paid=True),
    ]
    assert _pick_appointment_to_pay(rows, 550.0, datetime.now(TZ)) is None


async def test_register_payment_saldo_goes_to_open_completed_not_paid_courtesy():
    """Ponta a ponta do caso Rafael: R$550 quita a consulta realizada de 18/09 em
    vez de responder 'já estava registrado' pela cortesia de 30/09."""
    from app.graph.tools import register_payment
    rows = [
        _appt("apt-30-09", 3, "scheduled", paid=True, fee_paid=True, fee_waived=True),
        _appt("apt-18-09", -9, "completed", fee_paid=True),
    ]
    resolution = MagicMock(data=[{
        "appointment_id": "apt-30-09", "start_time": rows[0]["start_time"],
        "doctor_id": rows[0]["doctor_id"], "status": "scheduled",
        "patients": {"id": "rafael-id", "name": "Rafael Carvalho De Castro E Silva"},
    }])
    results = [resolution, MagicMock(data=rows)]

    async def _exec(*_a, **_kw):
        return results.pop(0) if results else MagicMock(data=[])

    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single", "gte", "gt", "lt",
              "neq", "order", "insert", "update", "upsert", "is_", "ilike"):
        getattr(table, m).return_value = table
    table.execute = AsyncMock(side_effect=_exec)
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))
    client = MagicMock()
    client.from_.side_effect = lambda name: events_table if name == "events" else table

    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "rafael-id", "patient_name": "Rafael Carvalho De Castro E Silva"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools._increment_amount_paid", new_callable=AsyncMock, return_value=65000):  # taxa R$100 + saldo R$550
        result = await register_payment.coroutine(
            amount="550,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(preferred_doctor="bruna"),
            config=CONFIG,
        )

    assert "já estava registrado" not in result
    assert "QUITADA" in result
    mock_sheets.assert_awaited_once()
    assert mock_sheets.call_args.kwargs["payment_type"] == "Consulta"
    paid_updates = [c for c in table.eq.call_args_list if c.args == ("appointment_id", "apt-18-09")]
    assert paid_updates, "o pagamento deveria ser gravado na consulta de 18/09"


# ── extend_payment_deadline ──────────────────────────────────────────────────
# Caso Davi (04/10/2026): o prazo prorrogado era guardado empurrando created_at
# para o futuro (prazo − 2h). O lembrete de véspera só lembra consultas criadas
# há mais de 12h, então a consulta "ainda não criada" ficou sem lembrete.


async def test_extend_payment_deadline_writes_own_column_not_created_at():
    from app.graph.tools import extend_payment_deadline
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=3)).isoformat()
    execute.side_effect = [
        MagicMock(data=[{"appointment_id": "evt-abc", "start_time": future_start}]),  # select
        MagicMock(data=[]),  # update
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.database.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await extend_payment_deadline.coroutine(
            deadline_iso="2026-10-05T07:00:00-03:00",
            state=_make_state(),
            config=CONFIG,
        )
    assert "Prazo de pagamento estendido até 05/10/2026 às 07:00" in result
    payload = table.update.call_args.args[0]
    assert "created_at" not in payload
    assert payload["payment_deadline_at"] == "2026-10-05T07:00:00-03:00"
    assert payload["payment_reminder_sent_at"] is None


async def test_extend_payment_deadline_rejects_invalid_date():
    from app.graph.tools import extend_payment_deadline
    client, table, execute = _make_supabase_client()
    future_start = (datetime.now(TZ) + timedelta(days=3)).isoformat()
    execute.return_value = MagicMock(data=[{"appointment_id": "evt-abc", "start_time": future_start}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.database.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await extend_payment_deadline.coroutine(
            deadline_iso="amanhã",
            state=_make_state(),
            config=CONFIG,
        )
    assert "Formato de data inválido" in result
    table.update.assert_not_called()


async def test_extend_payment_deadline_caps_at_24h_before_appointment():
    """Prazo pedido depois de 24h antes da consulta vira o limite de 24h antes
    (caso Davi: pediu para pagar no dia da consulta)."""
    from app.graph.tools import extend_payment_deadline
    client, table, execute = _make_supabase_client()
    execute.side_effect = [
        MagicMock(data=[{"appointment_id": "evt-abc", "start_time": "2099-10-05T18:00:00+00:00"}]),
        MagicMock(data=[]),
    ]
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.database.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await extend_payment_deadline.coroutine(
            deadline_iso="2099-10-05T07:00:00-03:00",
            state=_make_state(),
            config=CONFIG,
        )
    payload = table.update.call_args.args[0]
    assert datetime.fromisoformat(payload["payment_deadline_at"]) == \
        datetime.fromisoformat("2099-10-04T18:00:00+00:00")
    assert "04/10/2099 às 15:00" in result
    assert "24h antes" in result


async def test_extend_payment_deadline_refused_when_appointment_within_24h():
    """Consulta a menos de 24h: não há prazo para estender."""
    from app.graph.tools import extend_payment_deadline
    client, table, execute = _make_supabase_client()
    soon = (datetime.now(TZ) + timedelta(hours=20)).isoformat()
    execute.return_value = MagicMock(data=[{"appointment_id": "evt-abc", "start_time": soon}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.database.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "patient-1"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log:
        result = await extend_payment_deadline.coroutine(
            deadline_iso=(datetime.now(TZ) + timedelta(hours=10)).isoformat(),
            state=_make_state(),
            config=CONFIG,
        )
    assert result.startswith("[INSTRUÇÃO INTERNA")
    table.update.assert_not_called()
    mock_log.assert_not_awaited()


async def test_extend_payment_deadline_managed_patient_found_by_patient_id():
    """Caso responsável agendando para outra pessoa (ex.: mãe + filho menor): a
    consulta do fluxo novo tem user_id=None e patient_id preenchido, e o contato
    (responsável) não tem patient_id próprio. A busca precisa achar a consulta por
    patient_id — nunca montar a query com patient_id vazio, que estoura o Postgres
    (invalid input syntax for type uuid: "") e vira o "erro interno" que a Eva
    relatou (caso real 27/11/2026)."""
    from app.graph.tools import extend_payment_deadline
    from postgrest.exceptions import APIError

    future_start = (datetime.now(TZ) + timedelta(days=12)).isoformat()
    appt = {"appointment_id": "evt-managed", "start_time": future_start}

    class _FilterAwareTable:
        def __init__(self):
            self._filters = {}
            self._pending_update = None
            self.update_calls = []
        def select(self, *_a, **_k):
            return self
        def is_(self, col, val):
            self._filters[col] = None if val == "null" else val
            return self
        def eq(self, col, val):
            # Espelha o Postgres: uuid vazio/None é rejeitado.
            if col == "patient_id" and (val is None or val == ""):
                raise APIError({"message": 'invalid input syntax for type uuid: ""',
                                "code": "22P02"})
            self._filters[col] = val
            return self
        def gte(self, *_a, **_k):
            return self
        def order(self, *_a, **_k):
            return self
        def limit(self, *_a, **_k):
            return self
        def update(self, payload):
            self._pending_update = payload
            self.update_calls.append(payload)
            return self
        async def execute(self):
            if self._pending_update is not None:
                self._pending_update = None
                self._filters = {}
                return MagicMock(data=[])
            # Só acha a consulta quando filtrada pelo patient_id do paciente gerenciado.
            match = (self._filters.get("patient_id") == "patient-1"
                     and self._filters.get("status") == "scheduled")
            self._filters = {}
            return MagicMock(data=[appt] if match else [])

    table = _FilterAwareTable()
    client = MagicMock()
    client.from_.return_value = table

    # get_users_by_phone devolve um dict por paciente vinculado (id = patient_id).
    # get_user_by_phone devolve o CONTATO responsável, sem patient_id próprio.
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.database.get_users_by_phone", new_callable=AsyncMock,
               return_value=[{"id": "patient-1"}]), \
         patch("app.database.get_user_by_phone", new_callable=AsyncMock,
               return_value={"id": "contact-1", "patient_id": None}), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock):
        result = await extend_payment_deadline.coroutine(
            deadline_iso=(datetime.now(TZ) + timedelta(days=5)).replace(microsecond=0).isoformat(),
            state=_make_state(),
            config=CONFIG,
        )

    assert "Prazo de pagamento estendido" in result
    assert table.update_calls, "deveria ter gravado o novo prazo"
    assert table.update_calls[0]["payment_reminder_sent_at"] is None


async def test_register_payment_link_without_attendant_note_is_blocked():
    """Caso Marília (5581991912704, 08/10/2026): a atendente mandou o link de R$ 650,
    a mãe disse "Pagamento efetuado, obrigada!" e a Eva deu baixa com is_link=True
    sem o PAGAMENTO CONFIRMADO. Sem nota da atendente, nada pode ser gravado."""
    from app.graph.tools import register_payment, PAYMENT_UNCONFIRMED_MARKER
    client, table, _ = _make_supabase_client_with_appointment()
    state = _make_state(messages=[
        AIMessage(content="Para realizar o pagamento de R$ 650,00, acesse o Link de Pagamento abaixo"),
        HumanMessage(content="Pagamento efetuado, obrigada!"),
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets:
        result = await register_payment.coroutine(
            amount="650,00", drive_link="", state=state, config=CONFIG, is_link=True,
        )
    assert PAYMENT_UNCONFIRMED_MARKER in result
    assert "QUITADA" not in result
    mock_sheets.assert_not_awaited()
    mock_notify.assert_not_awaited()
    table.update.assert_not_called()
    assert mock_log.call_args[0][0] == "payment_unconfirmed_blocked"


async def test_register_payment_pix_without_receipt_or_note_is_blocked():
    """PIX sem imagem e sem nota da atendente ("fiz o pix de 600") também não grava."""
    from app.graph.tools import register_payment, PAYMENT_UNCONFIRMED_MARKER
    client, _, _ = _make_supabase_client_with_appointment()
    state = _make_state(messages=[HumanMessage(content="já fiz o pix de 600")])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets:
        result = await register_payment.coroutine(
            amount="600,00", drive_link="", state=state, config=CONFIG,
        )
    assert PAYMENT_UNCONFIRMED_MARKER in result
    mock_sheets.assert_not_awaited()


async def test_register_payment_unrelated_attendant_note_does_not_authorize():
    """Nota recente sobre outro assunto ("pode encaminhar os relatórios") não
    autoriza baixa pelo link."""
    from app.graph.tools import register_payment, PAYMENT_UNCONFIRMED_MARKER
    client, _, _ = _make_supabase_client_with_appointment()
    state = _make_state(messages=[
        HumanMessage(content="[Instrução da atendente]: pode encaminhar os relatórios ao Dr. Júlio"),
        HumanMessage(content="Pagamento efetuado, obrigada!"),
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets:
        result = await register_payment.coroutine(
            amount="650,00", drive_link="", state=state, config=CONFIG, is_link=True,
        )
    assert PAYMENT_UNCONFIRMED_MARKER in result
    mock_sheets.assert_not_awaited()


async def test_register_payment_link_with_pagamento_confirmado_note_registers():
    """Com o PAGAMENTO CONFIRMADO da atendente, a baixa pelo link segue normal."""
    from app.graph.tools import register_payment, PAYMENT_UNCONFIRMED_MARKER
    client, _, _ = _make_supabase_client_with_appointment()
    state = _make_state(silent_mode=True, messages=[
        HumanMessage(content="Pagamento efetuado, obrigada!"),
        HumanMessage(content="[Instrução da atendente]: PAGAMENTO CONFIRMADO Maria R$ 650,00"),
    ])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets:
        result = await register_payment.coroutine(
            amount="650,00", drive_link="", state=state, config=CONFIG, is_link=True,
        )
    assert PAYMENT_UNCONFIRMED_MARKER not in result
    assert "QUITADA" in result
    mock_sheets.assert_awaited_once()


# ── Trava de comprovante repetido (mesmo md5 de arquivo) ─────────────────────
# Caso Miguel Costa Loureiro (5581991012815): o arquivo do comprovante da consulta
# de 03/09 foi reusado para dar baixa na de 08/10.

_PREV_RECEIPT_ROW = {
    "phone": "5581991012815",
    "created_at": "2026-09-03T22:12:09.856812+00:00",
    "metadata": {
        "patient_name": "Miguel Costa Loureiro",
        "appointment_dt": "03/09/2026 18:00",
        "drive_link": "https://drive.google.com/file/d/ANTIGO/view",
        "file_md5": "06aaf6d31b6a69aa9abca9704b68a29f",
    },
}


def _client_with_events_sequence(*event_results):
    """events devolve cada lista na ordem das queries (1ª = dedup por drive_link,
    2ª = busca por md5)."""
    client, table, execute = _make_supabase_client_with_appointment()
    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(side_effect=[MagicMock(data=r) for r in event_results]
                                     + [MagicMock(data=[])] * 5)
    client.from_.side_effect = lambda name: events_table if name == "events" else table
    return client, table, events_table


async def test_register_payment_blocks_reused_receipt_file():
    from app.graph.tools import register_payment, DUPLICATE_RECEIPT_MARKER
    client, table, _ = _client_with_events_sequence([], [_PREV_RECEIPT_ROW])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.google_drive.get_file_md5", new_callable=AsyncMock,
               return_value="06aaf6d31b6a69aa9abca9704b68a29f"), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock) as mock_rename, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await register_payment.coroutine(
            amount="650,00",
            drive_link="https://drive.google.com/file/d/NOVO/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert DUPLICATE_RECEIPT_MARKER in result
    assert "consulta de 03/09/2026 18:00" in result
    mock_sheets.assert_not_called()
    mock_rename.assert_not_called()
    assert not table.update.called
    mock_notify.assert_awaited_once()
    assert "ANTIGO" in mock_notify.await_args.args[0]
    assert mock_log.await_args.args[0] == "payment_duplicate_receipt_blocked"


async def test_register_payment_new_receipt_file_records_md5():
    from app.graph.tools import register_payment, DUPLICATE_RECEIPT_MARKER
    client, table, _ = _client_with_events_sequence([], [])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.google_drive.get_file_md5", new_callable=AsyncMock, return_value="md5novo"), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/NOVO/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert DUPLICATE_RECEIPT_MARKER not in result
    mock_sheets.assert_awaited_once()
    registered = [c for c in mock_log.await_args_list if c.args[0] == "payment_receipt_registered"]
    assert registered and registered[0].args[2]["file_md5"] == "md5novo"
    assert "appointment_dt" in registered[0].args[2]


async def test_register_payment_md5_unavailable_registers_without_md5():
    """Drive fora do ar (md5 vazio): fail-open, registra e não grava file_md5."""
    from app.graph.tools import register_payment, DUPLICATE_RECEIPT_MARKER
    client, table, _ = _client_with_events_sequence([], [_PREV_RECEIPT_ROW])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/NOVO/view",
            state=_make_state(),
            config=CONFIG,
        )
    assert DUPLICATE_RECEIPT_MARKER not in result
    mock_sheets.assert_awaited_once()
    registered = [c for c in mock_log.await_args_list if c.args[0] == "payment_receipt_registered"]
    assert registered and "file_md5" not in registered[0].args[2]


async def test_find_previous_receipt_ignores_same_drive_link():
    """Mesmo drive_link é a corrida de processamento duplo, não reuso."""
    from app.graph.tools import _find_previous_receipt
    events_table = MagicMock()
    for m in ("select", "eq", "order", "limit"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[_PREV_RECEIPT_ROW]))
    client = MagicMock()
    client.from_.return_value = events_table
    same = _PREV_RECEIPT_ROW["metadata"]["drive_link"]
    assert await _find_previous_receipt(client, "06aaf6d31b6a69aa9abca9704b68a29f", same) is None
    assert await _find_previous_receipt(client, "06aaf6d31b6a69aa9abca9704b68a29f", "https://outro") == _PREV_RECEIPT_ROW
    assert await _find_previous_receipt(client, "", "https://outro") is None


async def test_find_previous_receipt_db_error_is_fail_open():
    from app.graph.tools import _find_previous_receipt
    events_table = MagicMock()
    for m in ("select", "eq", "order", "limit"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(side_effect=Exception("supabase down"))
    client = MagicMock()
    client.from_.return_value = events_table
    assert await _find_previous_receipt(client, "abc", "https://x") is None


# ── Achado 6: rótulo da nota de transferência (Paciente vs Contato) ────────────

async def test_transfer_note_labels_known_patient_as_paciente():
    """Com paciente cadastrado no número, a nota mantém o rótulo 'Paciente'."""
    from app.graph.tools import transfer_to_human
    from app.chatwoot import register_conversation, _store
    _store.clear()
    register_conversation(PHONE, 77)
    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.graph.tools.unassign_agent_bot", new_callable=AsyncMock), \
         patch("app.database.get_user_by_phone", new_callable=AsyncMock,
               return_value={"patient_name": "Carlos Silva", "name": "Carlos"}), \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock) as mock_note:
        await transfer_to_human.coroutine(reason="x", state=_make_state(), config=CONFIG)
    note = mock_note.call_args[0][1]
    assert "👤 Paciente: Carlos Silva" in note


async def test_transfer_note_labels_unknown_sender_as_contato():
    """Remetente sem paciente cadastrado (ex.: contato comercial) NÃO é rotulado
    'Paciente' na nota de transferência."""
    from app.graph.tools import transfer_to_human
    from app.chatwoot import register_conversation, _store
    _store.clear()
    register_conversation(PHONE, 78)
    state = _make_state(patient_name=None, user_name=None, is_patient=None)
    with patch("app.graph.tools.upsert_user", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock), \
         patch("app.graph.tools.unassign_agent_bot", new_callable=AsyncMock), \
         patch("app.database.get_user_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock) as mock_note:
        await transfer_to_human.coroutine(reason="x", state=state, config=CONFIG)
    note = mock_note.call_args[0][1]
    assert "Paciente:" not in note
    assert "👤 Contato:" in note


async def test_register_payment_reactivation_born_confirmed_when_tomorrow():
    """Reativar uma consulta cancelada cujo horário original cai amanhã e segue
    livre: recria o evento, grava confirmed_at e pinta o Calendar."""
    from app.graph.tools import register_payment

    julio_id = "d5baa58b-a788-4f40-b8c0-512c189150be"
    slot_start = (datetime.now(TZ) + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
    slot_end = slot_start + timedelta(hours=1)

    results = [
        MagicMock(data=[{"id": "user-123", "name": "Ricardo", "doctor_id": julio_id}]),
        MagicMock(data=[]),  # scheduled → nenhum
        MagicMock(data=[{"appointment_id": "apt-ricardo"}]),  # canceled futuro c/ taxa pendente
        MagicMock(data=[{  # canceled_result da reativação
            "appointment_id": "apt-ricardo",
            "start_time": slot_start.isoformat(),
            "end_time": slot_end.isoformat(),
            "doctor_id": julio_id,
            "modality": "presencial",
        }]),
        MagicMock(data={"agenda_id": "cal-julio"}),  # doctors.agenda_id (.single())
        MagicMock(data=[]),  # update → scheduled + booking_fee_paid_at + confirmed_at
        MagicMock(data={}),  # patients.custom_price (maybe_single)
    ]
    execute = AsyncMock(side_effect=results)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single", "ilike",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()

    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from

    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-1"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "user-123"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581988912861"}]), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-react"), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock) as mock_mark, \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
            patient_name_override="Ricardo",
        )

    update_payloads = [c.args[0] for c in table.update.call_args_list]
    assert any(p.get("confirmed_at") for p in update_payloads), update_payloads
    mock_mark.assert_awaited_once_with("cal-julio", "evt-react")


# ── confirm_appointment: trava anti-duplicata no banco (índice único) ──────────

async def test_confirm_appointment_unique_violation_returns_already_registered():
    """Corrida replay: outra rota (reativação do comprovante) deixou a consulta
    scheduled no mesmo (paciente, horário) um instante antes, e o índice único parcial
    do banco recusa o INSERT (Postgres 23505). A tool NÃO pode persistir uma 2ª linha
    nem dizer que agendou: desfaz o evento órfão no Calendar e responde que a consulta
    já está registrada. Caso Dario Gleison (5581998196655, 09/11/2026 14:00)."""
    from app.graph.tools import confirm_appointment
    from postgrest.exceptions import APIError
    client, table, execute = _make_supabase_client()
    # Só o INSERT de appointments falha; os selects das guardas seguem vazios.
    insert_chain = MagicMock()
    insert_chain.execute = AsyncMock(side_effect=APIError({
        "code": "23505",
        "message": 'duplicate key value violates unique constraint '
                   '"uniq_appointments_patient_slot_scheduled"',
    }))
    table.insert.return_value = insert_chain
    cancel_event = AsyncMock()
    log_event = AsyncMock()
    with patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal123"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-dup"), \
         patch("app.google_calendar.cancel_event", cancel_event), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-1"}]), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value={"id": "user-1"}), \
         patch("app.graph.tools.log_event", log_event), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify:
        result = await confirm_appointment.coroutine(
            slot_datetime="2026-03-23T09:00:00",
            slot_duration_minutes=60,
            state=_make_state(),
            config=CONFIG,
        )
    # Mensagem amigável de duplicata, não erro genérico nem confirmação de agendamento.
    assert "já está registrada" in result
    assert "evt-dup" not in result
    # Evento órfão no Calendar desfeito.
    cancel_event.assert_awaited_once()
    # Nada de appointment_booked e nada de notificar a clínica — não houve booking novo.
    assert not any(c.args and c.args[0] == "appointment_booked" for c in log_event.call_args_list)
    mock_notify.assert_not_called()


async def test_register_payment_reactivation_unique_violation_routes_to_winner():
    """Espelho da corrida: o INSERT do confirm_appointment venceu e já deixou a consulta
    scheduled neste (paciente, horário); o índice único recusa a reativação (23505). Em vez
    de pagar a linha CANCELADA (que auto-cancelaria a ativa), o pagamento é roteado para a
    linha scheduled vencedora e o evento órfão recém-criado é desfeito no Calendar."""
    from app.graph.tools import register_payment
    from postgrest.exceptions import APIError

    julio_id = "d5baa58b-a788-4f40-b8c0-512c189150be"
    slot_start = (datetime.now(TZ) + timedelta(days=5)).replace(hour=14, minute=0, second=0, microsecond=0)
    slot_end = slot_start + timedelta(hours=1)

    _results = [
        MagicMock(data=[{"id": "user-123", "name": "Ricardo", "doctor_id": julio_id}]),  # resolve override
        MagicMock(data=[]),                                           # scheduled → nenhum
        MagicMock(data=[{"appointment_id": "apt-ricardo-cancel"}]),   # canceled futuro c/ taxa pendente
        MagicMock(data=[{                                             # canceled_result da reativação
            "appointment_id": "apt-ricardo-cancel",
            "start_time": slot_start.isoformat(),
            "end_time": slot_end.isoformat(),
            "doctor_id": julio_id,
            "modality": "online",
        }]),
        MagicMock(data={"agenda_id": "cal-julio"}),                   # doctors.agenda_id (.single())
        APIError({"code": "23505", "message": 'duplicate key value violates unique constraint '
                  '"uniq_appointments_patient_slot_scheduled"'}),     # reativação UPDATE recusada
        MagicMock(data=[{"appointment_id": "apt-winner-sched"}]),     # _winner: linha scheduled vencedora
        MagicMock(data={}),                                           # patients.custom_price (maybe_single)
    ]
    _calls = {"i": 0}
    def _exec(*_a, **_k):
        i = _calls["i"]; _calls["i"] += 1
        if i < len(_results):
            r = _results[i]
            if isinstance(r, Exception):
                raise r
            return r
        return MagicMock(data=[])
    execute = AsyncMock(side_effect=_exec)
    table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "single", "maybe_single", "ilike",
              "gte", "gt", "lt", "neq", "order", "insert", "update", "upsert", "is_"):
        getattr(table, m).return_value = table
    table.execute = execute

    events_table = MagicMock()
    for m in ("select", "eq", "in_", "limit", "gte", "order"):
        getattr(events_table, m).return_value = events_table
    events_table.execute = AsyncMock(return_value=MagicMock(data=[]))

    client = MagicMock()
    def _from(name):
        return events_table if name == "events" else table
    client.from_.side_effect = _from

    cancel_event = AsyncMock()
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.patients.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "contact-1"}), \
         patch("app.patients.get_patients_by_contact", new_callable=AsyncMock, return_value=[{"id": "user-123"}]), \
         patch("app.patients.get_contacts_for_patient", new_callable=AsyncMock, return_value=[{"phone": "5581988912861"}]), \
         patch("app.google_calendar._credentials", return_value=MagicMock()), \
         patch("googleapiclient.discovery.build", return_value=MagicMock()), \
         patch("app.google_calendar._get_busy", return_value=[]), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-orphan"), \
         patch("app.google_calendar.cancel_event", cancel_event), \
         patch("app.google_calendar.mark_event_confirmed", new_callable=AsyncMock), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="100,00",
            drive_link="https://drive.google.com/file/d/abc/view",
            state=_make_state(),
            config=CONFIG,
            patient_name_override="Ricardo",
        )

    # Evento órfão recém-criado foi desfeito.
    cancel_event.assert_awaited_once_with("cal-julio", "evt-orphan")
    # Pagamento roteado para a linha vencedora, nunca para a cancelada.
    eq_targets = [c.args for c in table.eq.call_args_list if c.args and c.args[0] == "appointment_id"]
    assert ("appointment_id", "apt-winner-sched") in eq_targets, eq_targets
    assert ("appointment_id", "apt-ricardo-cancel") not in [
        c.args for c in table.update.call_args_list
    ]
    assert "sucesso" in result.lower() or "registrado" in result.lower()


def test_is_unique_violation_detects_code_and_text():
    """_is_unique_violation reconhece 23505 pelo atributo .code (APIError) e, como
    rede, pelo texto; e não dispara em erro qualquer."""
    from app.graph.tools import _is_unique_violation
    from postgrest.exceptions import APIError
    assert _is_unique_violation(APIError({"code": "23505", "message": "dup"}))
    assert _is_unique_violation(Exception('duplicate key value violates unique constraint "uniq_appointments_patient_slot_scheduled"'))
    assert _is_unique_violation(Exception("algo com 23505 no meio"))
    assert not _is_unique_violation(Exception("timeout na rede"))
    assert not _is_unique_violation(APIError({"code": "23503", "message": "fk"}))


# ── register_payment: PIX complementares somam e quitam pelo valor rígido ─────

async def _run_pix(amount, acc, *, client=None, md5_prev=False, expected=600):
    """Roda register_payment com _increment_amount_paid mockado devolvendo
    `acc` (acumulado após a parcela). Devolve (result, ctx)."""
    from app.graph.tools import register_payment
    if client is None:
        client, table, _ = _make_supabase_client_with_appointment(
            start_time=(datetime.now(TZ) + timedelta(days=30)).isoformat(),
            end_time=(datetime.now(TZ) + timedelta(days=30, hours=1)).isoformat(),
        )
    else:
        table = None
    ctx = {}
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._expected_consultation_amount", return_value=expected), \
         patch("app.google_drive.get_file_md5", new_callable=AsyncMock, return_value="md5x"), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.graph.tools._find_previous_receipt", new_callable=AsyncMock,
               return_value=({"metadata": {"drive_link": "https://x/antigo"}} if md5_prev else None)), \
         patch("app.graph.tools._increment_amount_paid", new_callable=AsyncMock, return_value=acc) as mock_inc, \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock) as mock_sheets, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount=amount,
            drive_link="https://drive.google.com/file/d/pix2/view",
            state=_make_state(),
            config=CONFIG,
        )
    ctx.update(inc=mock_inc, sheets=mock_sheets, notify=mock_notify, table=table)
    return result, ctx


def _updated_fields(table):
    out = {}
    for c in table.update.call_args_list:
        out.update(c.args[0])
    return out


async def test_segundo_pix_complementar_quita_a_consulta():
    result, ctx = await _run_pix("200,00", 600)
    assert "QUITADA" in result
    assert _updated_fields(ctx["table"]).get("paid_at") is not None
    assert ctx["sheets"].call_args.kwargs["payment_type"] == "Consulta"
    ctx["inc"].assert_awaited_once()
    assert ctx["inc"].await_args.args[2] == 200


async def test_parcela_intermediaria_mostra_saldo_real():
    result, ctx = await _run_pix("200,00", 400)
    assert ctx["sheets"].call_args.kwargs["payment_type"] == "Pagamento Parcial"
    assert "200" in result
    assert "paid_at" not in _updated_fields(ctx["table"])


async def test_pagamento_a_mais_quita_e_avisa_clinica():
    result, ctx = await _run_pix("300,00", 700)
    assert ctx["sheets"].call_args.kwargs["payment_type"] == "Consulta"
    assert _updated_fields(ctx["table"]).get("paid_at") is not None
    assert "-" not in result.split("Valor pago")[-1].replace("—", "")
    assert "Saldo" not in result
    msgs = [c.args[0] for c in ctx["notify"].await_args_list]
    assert any("Excedente: R$ 100.00" in m for m in msgs)


async def test_reenvio_md5_repetido_nao_soma():
    result, ctx = await _run_pix("200,00", 600, md5_prev=True)
    ctx["inc"].assert_not_awaited()
    ctx["sheets"].assert_not_called()


async def test_primeira_consulta_dividida_soma_igual_nas_duas_linhas():
    start = (datetime.now(TZ) + timedelta(days=30)).isoformat()
    client, table, execute = _make_supabase_client_with_appointment(start_time=start, end_time=start)
    base = execute.side_effect

    def _se(*a, **kw):
        r = base(*a, **kw)
        if base.call_count == 2:
            r.data[0]["consultation_type"] = "primeira_consulta"
        if base.call_count == 3:
            return MagicMock(data=[
                {"appointment_id": "id_parte1", "start_time": start},
                {"appointment_id": "id_parte2", "start_time": start},
            ])
        return r
    execute.side_effect = _se
    result, ctx = await _run_pix("300,00", 300, client=client)
    assert set(ctx["inc"].await_args.args[1]) == {"id_parte1", "id_parte2"}
    assert ctx["inc"].await_args.args[2] == 300


# ── register_payment: pagamentos da atendente alimentam o acumulado ───────────

def _rpc_spy(client):
    rpc_exec = AsyncMock(return_value=MagicMock(data=0))
    client.rpc = MagicMock(return_value=MagicMock(execute=rpc_exec))
    return client.rpc


async def test_pagamento_link_seta_acumulado_cheio():
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment(
        start_time=(datetime.now(TZ) + timedelta(days=30)).isoformat(),
        end_time=(datetime.now(TZ) + timedelta(days=30, hours=1)).isoformat(),
    )
    rpc = _rpc_spy(client)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._expected_consultation_amount", return_value=600), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="600,00", drive_link="", is_link=True,
            state=_make_state(silent_mode=True, messages=[
                HumanMessage(content="[Instrução da atendente]: PAGAMENTO CONFIRMADO Maria R$ 600,00"),
            ]),
            config=CONFIG,
        )
    assert "QUITADA" in result
    rpc.assert_any_call("set_amount_paid", {"p_appointment_id": "apt-1", "p_reais": 600})


async def test_cortesia_nao_fica_com_saldo_pendente():
    from app.graph.tools import register_payment
    client, _, _ = _make_supabase_client_with_appointment_waived(
        booking_fee_waived=True, custom_price=0
    )
    rpc = _rpc_spy(client)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount="0,00", drive_link="",
            state=_make_state(preferred_doctor="julio", patient_age=35, messages=[HumanMessage(content="[Instrução da atendente]: registre o pagamento, é cortesia")]),
            config=CONFIG,
        )
    assert "QUITADA" in result
    rpc.assert_any_call("set_amount_paid", {"p_appointment_id": "apt-wv", "p_reais": 0})


# ── register_payment: rpc de acumulado falha (fail-open corrigido) ────────────

async def _run_pix_rpc_falha(amount, prev_reais, *, update_falha=False, expected=600):
    from app.graph.tools import register_payment
    client, table, execute = _make_supabase_client_with_appointment(
        start_time=(datetime.now(TZ) + timedelta(days=30)).isoformat(),
        end_time=(datetime.now(TZ) + timedelta(days=30, hours=1)).isoformat(),
    )
    orig = execute.side_effect

    def _wrapped(*a, **k):
        if update_falha and table.update.called:
            raise RuntimeError("db down")
        res = orig(*a, **k)
        data = getattr(res, "data", None)
        if isinstance(data, list):
            for row in data:
                if isinstance(row, dict) and "paid_at" in row:
                    row["amount_paid"] = prev_reais
        return res
    execute.side_effect = _wrapped
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[{"id": "user-123", "patient_name": "Maria"}]), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._expected_consultation_amount", return_value=expected), \
         patch("app.google_drive.get_file_md5", new_callable=AsyncMock, return_value="md5x"), \
         patch("app.google_drive.rename_file", new_callable=AsyncMock), \
         patch("app.graph.tools._find_previous_receipt", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools._increment_amount_paid", new_callable=AsyncMock, side_effect=RuntimeError("rpc down")), \
         patch("app.google_sheets.append_payment_receipt", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.graph.tools.send_text", new_callable=AsyncMock):
        result = await register_payment.coroutine(
            amount=amount,
            drive_link="https://drive.google.com/file/d/pix2/view",
            state=_make_state(),
            config=CONFIG,
        )
    return result, table, mock_notify


def test_register_payment_select_inclui_amount_paid():
    import inspect
    from app.graph import tools
    src = inspect.getsource(tools.register_payment.coroutine)
    assert '"amount_paid"' in src.split("_appt_fields = (")[1].split(")")[0]


async def test_rpc_falha_persiste_acumulado_real_e_nao_quita_errado():
    # prévio 400 (taxa + parcial), nova parcela 100 => 500 < 600: nada de QUITADA
    result, table, notify = await _run_pix_rpc_falha("100,00", 400)
    persisted = [c.args[0] for c in table.update.call_args_list if "amount_paid" in c.args[0]]
    assert persisted and persisted[-1]["amount_paid"] == 500  # le o 400 real
    assert "QUITADA" not in result


async def test_rpc_falha_e_persistencia_falha_degrada_sem_quitar():
    result, table, notify = await _run_pix_rpc_falha("600,00", 0, update_falha=True)
    assert "QUITADA" not in result
    assert "confirmado" in result
    fields = {}
    for c in table.update.call_args_list:
        fields.update(c.args[0])
    assert "paid_at" not in fields
    notify.assert_awaited()


# ── register_document_request (refactor) ──────────────────────────────────────

async def test_request_document_delega_para_register_document_request():
    """request_document é um wrapper fino: delega todo o trabalho para
    register_document_request e devolve o retorno dela sem alterar. Isso é o que
    permite ao guard de registro silencioso chamar o mesmo miolo por baixo."""
    from app.graph import tools as tools_mod
    captured = {}

    async def _stub(document_type, patient_email, state, config,
                    medication_note="", financial_name="", financial_cpf="",
                    financial_email="", patient_name_override="", observation=""):
        captured["document_type"] = document_type
        captured["patient_email"] = patient_email
        captured["state"] = state
        captured["config"] = config
        captured["medication_note"] = medication_note
        captured["patient_name_override"] = patient_name_override
        return "OK_STUB"

    _state = _make_state()
    with patch.object(tools_mod, "register_document_request", _stub):
        result = await tools_mod.request_document.coroutine(
            document_type="receita",
            patient_email="luiz@example.com",
            state=_state,
            config=CONFIG,
            medication_note="Escitalopram 20mg",
            patient_name_override="Luiz",
        )

    assert result == "OK_STUB"
    assert captured["document_type"] == "receita"
    assert captured["patient_email"] == "luiz@example.com"
    assert captured["state"] is _state
    assert captured["config"] is CONFIG
    assert captured["medication_note"] == "Escitalopram 20mg"
    assert captured["patient_name_override"] == "Luiz"


# ── Trava: confirm_appointment não agenda em ficha de outra pessoa ───────────
from app.graph.tools import _exact_patient_match, confirm_appointment as _confirm_tool_t1


def test_exact_patient_match_ignores_prefix_and_folds_accents():
    son = {"patient_name": "Helder Siqueira Maciel Júnior", "social_name": None}
    jose = {"patient_name": "José da Silva", "social_name": None}
    assert _exact_patient_match([son], "Helder Siqueira Maciel") is None
    assert _exact_patient_match([son], "helder siqueira maciel júnior") == son
    assert _exact_patient_match([jose], "Jose da Silva") == jose


@pytest.mark.asyncio
async def test_confirm_blocks_override_for_unregistered_person():
    son = {"id": "son-id", "patient_name": "Helder Siqueira Maciel Júnior"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[son]), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(preferred_doctor="bruna"),
            CONFIG, patient_name_override="Helder Siqueira Maciel")
    assert "register_managed_patient" in out
    mock_create.assert_not_called()


@pytest.mark.asyncio
async def test_confirm_does_not_block_when_override_matches_exactly():
    son = {"id": "son-id", "patient_name": "Helder Siqueira Maciel Júnior"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[son]), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt") as mock_create, \
         patch("app.graph.tools._resolve_patient_for_booking", new_callable=AsyncMock, return_value=son), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=_make_supabase_client()):
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(preferred_doctor="bruna"),
            CONFIG, patient_name_override="Helder Siqueira Maciel Júnior")
    assert "register_managed_patient" not in out
    mock_create.assert_called_once()


@pytest.mark.asyncio
async def test_confirm_empty_override_single_patient_not_blocked():
    me = {"id": "me-id", "patient_name": "Maria"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[me]), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt") as mock_create, \
         patch("app.graph.tools._resolve_patient_for_booking", new_callable=AsyncMock, return_value=me), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=_make_supabase_client()):
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(), CONFIG, patient_name_override="")
    assert "register_managed_patient" not in out
    mock_create.assert_called_once()


def test_first_name_match_unique_first_name_but_not_multiword_prefix():
    """Relaxamento seguro do guard: só o PRIMEIRO nome (token único) casa, e só
    quando singulariza UM paciente. Prefixo de várias palavras continua sem casar
    (preserva o caso Helder pai x filho Júnior)."""
    from app.graph.tools import _first_name_match
    jonas = {"patient_name": "Jonas Leonardo da Silva Bezerra"}
    son = {"patient_name": "Helder Siqueira Maciel Júnior"}
    # primeiro nome único casa (sem acento/caixa)
    assert _first_name_match([jonas], "Jonas") == jonas
    assert _first_name_match([jonas], "jonas") == jonas
    # prefixo de VÁRIAS palavras NÃO casa — é outra pessoa (pai), não uma abreviação
    assert _first_name_match([son], "Helder Siqueira Maciel") is None
    # ambíguo: dois pacientes com o mesmo primeiro nome → desiste
    a = {"patient_name": "Ana Paula Souza"}
    b = {"patient_name": "Ana Beatriz Lima"}
    assert _first_name_match([a, b], "Ana") is None
    # não olha o nome do contato/responsável (campo "name"), só o do paciente
    contato = {"patient_name": "Jonas Leonardo da Silva Bezerra",
               "name": "Maria José Joelma da Silva Bezerra"}
    assert _first_name_match([contato], "Maria") is None


@pytest.mark.asyncio
async def test_confirm_does_not_block_when_override_is_unique_first_name():
    """Override só com o primeiro nome deve agendar quando singulariza UM paciente
    do número. Caso Jonas (5581999787152, 01/12/2026): a Eva mandou 'Jonas' e a
    ficha é 'Jonas Leonardo da Silva Bezerra'; o guard exigia nome completo e
    transferia pra atendente sem necessidade."""
    jonas = {"id": "jonas-id", "patient_name": "Jonas Leonardo da Silva Bezerra"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[jonas]), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt") as mock_create, \
         patch("app.graph.tools._resolve_patient_for_booking", new_callable=AsyncMock, return_value=jonas), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=_make_supabase_client()):
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(preferred_doctor="bruna"),
            CONFIG, patient_name_override="Jonas")
    assert "register_managed_patient" not in out
    mock_create.assert_called_once()


# ── register_managed_patient ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_register_managed_patient_creates_ficha_and_links_three_roles():
    from app.graph.tools import register_managed_patient
    contact = {"id": "contact-id"}
    with patch("app.graph.tools.get_contact_by_phone", new_callable=AsyncMock, return_value=contact), \
         patch("app.graph.tools.upsert_patient", new_callable=AsyncMock, return_value="dad-id") as mock_up, \
         patch("app.graph.tools.link_patient_contact", new_callable=AsyncMock) as mock_link:
        out = await register_managed_patient.coroutine(
            "Helder Siqueira Maciel", "10/03/1960", False, "123.456.789-00",
            "pai@x.com", "pai", _make_state(), CONFIG)
    assert out.startswith("PACIENTE_CADASTRADO:")
    assert "Helder Siqueira Maciel" in out
    args, kwargs = mock_up.call_args
    assert args[0]["birth_date"] == "10/03/1960"
    roles = {c.args[2] for c in mock_link.call_args_list}
    assert roles == {"agendamento", "financeiro", "consulta"}
    assert all(c.kwargs.get("is_self") is False for c in mock_link.call_args_list)


@pytest.mark.asyncio
async def test_register_managed_patient_minor_transfers_and_creates_nothing():
    from app.graph.tools import register_managed_patient
    with patch("app.graph.tools.upsert_patient", new_callable=AsyncMock) as mock_up, \
         patch("app.graph.tools.transfer_to_human") as mock_transfer:
        mock_transfer.coroutine = AsyncMock(return_value="transferido")
        out = await register_managed_patient.coroutine(
            "Joãozinho Silva", "10/03/2015", False, "", "", "filho", _make_state(), CONFIG)
    mock_up.assert_not_called()
    mock_transfer.coroutine.assert_awaited_once()
    assert out == "transferido"


@pytest.mark.asyncio
async def test_register_managed_patient_rejects_non_name():
    from app.graph.tools import register_managed_patient
    with patch("app.graph.tools.upsert_patient", new_callable=AsyncMock) as mock_up:
        out = await register_managed_patient.coroutine(
            "quinta-feira à tarde", "10/03/1960", False, "", "", "pai", _make_state(), CONFIG)
    mock_up.assert_not_called()
    assert "nome" in out.lower()


@pytest.mark.asyncio
async def test_register_managed_patient_returning_relies_on_reconciliation():
    from app.graph.tools import register_managed_patient
    contact = {"id": "contact-id"}
    with patch("app.graph.tools.get_contact_by_phone", new_callable=AsyncMock, return_value=contact), \
         patch("app.graph.tools.upsert_patient", new_callable=AsyncMock, return_value="existing-id") as mock_up, \
         patch("app.graph.tools.link_patient_contact", new_callable=AsyncMock):
        out = await register_managed_patient.coroutine(
            "Helder Siqueira Maciel", "10/03/1960", True, "", "pai@x.com", "pai",
            _make_state(), CONFIG)
    assert out.startswith("PACIENTE_CADASTRADO:")
    assert len(mock_up.call_args.args) == 1
    assert "patient_id" not in mock_up.call_args.kwargs


@pytest.mark.asyncio
async def test_register_managed_patient_new_without_cpf_does_not_write():
    from app.graph.tools import register_managed_patient
    with patch("app.graph.tools.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "c"}), \
         patch("app.graph.tools.upsert_patient", new_callable=AsyncMock) as mock_up, \
         patch("app.graph.tools.link_patient_contact", new_callable=AsyncMock) as mock_link:
        out = await register_managed_patient.coroutine(
            "Helder Siqueira Maciel", "10/03/1960", False, "", "pai@x.com", "pai",
            _make_state(), CONFIG)
    assert "CPF_OBRIGATORIO" in out
    mock_up.assert_not_called()
    mock_link.assert_not_called()


@pytest.mark.asyncio
async def test_register_managed_patient_invalid_birth_date_does_not_write():
    from app.graph.tools import register_managed_patient
    with patch("app.graph.tools.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "c"}), \
         patch("app.graph.tools.upsert_patient", new_callable=AsyncMock) as mock_up:
        out = await register_managed_patient.coroutine(
            "Helder Siqueira Maciel", "sei la", False, "123.456.789-00", "", "pai",
            _make_state(), CONFIG)
    assert "DATA_INVALIDA" in out
    mock_up.assert_not_called()


@pytest.mark.asyncio
async def test_register_managed_patient_missing_contact_does_not_write():
    from app.graph.tools import register_managed_patient
    with patch("app.graph.tools.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.graph.tools.upsert_patient", new_callable=AsyncMock) as mock_up:
        out = await register_managed_patient.coroutine(
            "Helder Siqueira Maciel", "10/03/1960", False, "123.456.789-00", "", "pai",
            _make_state(), CONFIG)
    assert out.startswith("ERRO")
    mock_up.assert_not_called()


# ── Fix-wave: trava de cadastro (multi-ficha, falha de leitura, acento, CPF) ──

@pytest.mark.asyncio
async def test_confirm_register_guard_fires_for_multi_patient_contact():
    a = {"id": "a-id", "patient_name": "Laila Souza"}
    b = {"id": "b-id", "patient_name": "Suzi Souza"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[a, b]), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock) as mock_create:
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(preferred_doctor="bruna"),
            CONFIG, patient_name_override="Helder Siqueira Maciel")
    assert "register_managed_patient" in out
    assert "Qual o nome completo do paciente" not in out
    mock_create.assert_not_called()


@pytest.mark.asyncio
async def test_confirm_register_guard_skipped_when_users_fetch_fails():
    son = {"id": "son-id", "patient_name": "Helder Siqueira Maciel Júnior"}
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, side_effect=RuntimeError("supabase fora")), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt"), \
         patch("app.graph.tools._resolve_patient_for_booking", new_callable=AsyncMock, return_value=son), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=_make_supabase_client()):
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(preferred_doctor="bruna"),
            CONFIG, patient_name_override="Helder Siqueira Maciel")
    assert "register_managed_patient" not in out


@pytest.mark.asyncio
async def test_confirm_books_on_fathers_ficha_after_registration():
    """Loop fechado: com a ficha do pai criada, o INSERT de appointments grava o
    patient_id do PAI, nunca o do filho (caso Helder pai x filho Júnior)."""
    son = {"id": "son-id", "patient_name": "Helder Siqueira Maciel Júnior"}
    dad = {"id": "dad-id", "patient_name": "Helder Siqueira Maciel"}
    client, table, _execute = _make_supabase_client()
    with patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=[son, dad]), \
         patch("app.graph.tools._get_doctor_calendar_id", new_callable=AsyncMock, return_value="cal"), \
         patch("app.google_calendar.create_event", new_callable=AsyncMock, return_value="evt-123"), \
         patch("app.graph.tools.get_user_by_phone", new_callable=AsyncMock, return_value=dad), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock), \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock), \
         patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client):
        out = await _confirm_tool_t1.coroutine(
            "2026-12-02T11:00:00", 60, _make_state(preferred_doctor="bruna"),
            CONFIG, patient_name_override="Helder Siqueira Maciel")
    assert "register_managed_patient" not in out
    assert table.insert.called, f"insert nao chamado; saida: {out}"
    payload = table.insert.call_args.args[0]
    assert payload["appointment_id"] == "evt-123"
    assert payload["patient_id"] == "dad-id"
    assert payload["patient_id"] != "son-id"


def test_match_patient_by_name_exact_folds_accents():
    from app.graph.tools import _match_patient_by_name
    jose = {"id": "j", "patient_name": "José da Silva"}
    outro = {"id": "o", "patient_name": "Maria Souza"}
    assert _match_patient_by_name([outro, jose], "Jose da Silva")["id"] == "j"
    assert _match_patient_by_name([outro, {"id": "s", "patient_name": "X", "social_name": "Zé Açaí"}], "ze acai")["id"] == "s"


@pytest.mark.asyncio
@pytest.mark.parametrize("cpf_text", ["não tenho", "sou estrangeiro", "passaporte", "sem cpf"])
async def test_register_managed_patient_new_foreigner_cpf_accepted_as_na(cpf_text):
    from app.graph.tools import register_managed_patient
    with patch("app.graph.tools.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "c"}), \
         patch("app.graph.tools.upsert_patient", new_callable=AsyncMock, return_value="p-id") as mock_up, \
         patch("app.graph.tools.link_patient_contact", new_callable=AsyncMock):
        out = await register_managed_patient.coroutine(
            "John Smith Doe", "10/03/1960", False, cpf_text, "", "amigo",
            _make_state(), CONFIG)
    assert out.startswith("PACIENTE_CADASTRADO:")
    assert mock_up.call_args.args[0]["cpf"] == "N/A"


# ── request_document: observação do pedido ───────────────────────────────────
# Caso Luiz Roberto (5581982273830, 04/12/2026): o paciente pediu "o recibo do
# pagamento de 650,00 pela consulta em 11/11/26" e a linha da planilha saiu com a
# Observação vazia. A clínica precisa saber a que consulta o recibo/nota fiscal se
# refere, e, em laudo/atestado/declaração, para quem, de quê e de quando a quando.

def _make_doc_client(appointments=None, recent_event=False):
    """Cliente Supabase com a tabela appointments e a de events controladas."""
    def _table(data):
        t = MagicMock()
        for m in ("select", "eq", "in_", "limit", "single", "maybe_single", "gte", "lte",
                  "gt", "lt", "neq", "order", "insert", "update", "upsert", "or_", "filter", "is_"):
            getattr(t, m).return_value = t
        t.execute = AsyncMock(return_value=MagicMock(data=data))
        return t
    tables = {
        "appointments": _table(appointments or []),
        "events": _table([{"id": "evt"}] if recent_event else []),
    }
    other = _table([])
    client = MagicMock()
    client.from_.side_effect = lambda name: tables.get(name, other)
    return client, other


_APPTS_LUIZ = [
    {"start_time": "2026-11-11T19:00:00+00:00", "doctor_id": "__BRUNA__", "amount_paid": 650, "status": "completed"},
    {"start_time": "2026-09-30T17:00:00+00:00", "doctor_id": "__BRUNA__", "amount_paid": 650, "status": "completed"},
]


def _appts_luiz():
    from app.database import DOCTOR_IDS
    return [dict(a, doctor_id=DOCTOR_IDS["bruna"]) for a in _APPTS_LUIZ]


async def _run_request_document(client, **kwargs):
    from app.graph.tools import request_document
    users = kwargs.pop("users", [{"id": "pat-1", "patient_name": "Luiz Roberto", "is_patient": True}])
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client), \
         patch("app.graph.tools.get_users_by_phone", new_callable=AsyncMock, return_value=users), \
         patch("app.graph.tools.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.graph.tools._notify_clinic", new_callable=AsyncMock) as mock_notify, \
         patch("app.google_sheets.append_document_request", new_callable=AsyncMock) as mock_sheets, \
         patch("app.email_sender.send_document_request_email", new_callable=AsyncMock) as mock_email:
        result = await request_document.coroutine(
            patient_email="luiz@example.com", state=_make_state(), config=CONFIG, **kwargs)
    return result, mock_sheets, mock_email, mock_notify, mock_log


@pytest.mark.parametrize("doc_type", ["laudo", "atestado", "declaracao", "relatorio"])
async def test_request_document_exige_observacao_em_laudo_atestado_declaracao(doc_type):
    """Sem observação, laudo/atestado/declaração/relatório NÃO registram: a Eva
    recebe a instrução de resumir o que o paciente disse ou perguntar."""
    client, other = _make_doc_client()
    result, mock_sheets, mock_email, mock_notify, mock_log = await _run_request_document(
        client, document_type=doc_type)
    assert "INSTRUÇÃO INTERNA" in result and "observation" in result
    assert "✅" not in result
    other.insert.assert_not_called()
    mock_sheets.assert_not_awaited()
    mock_email.assert_not_awaited()
    mock_notify.assert_not_awaited()
    mock_log.assert_not_awaited()


async def test_request_document_atestado_grava_observacao_em_todas_as_frentes():
    """A observação do atestado (período e finalidade) vai para documents, para a
    planilha, para o e-mail do médico e para o aviso da clínica."""
    client, other = _make_doc_client()
    obs = "Atestado de 01/12 a 05/12/2026 para o trabalho"
    result, mock_sheets, mock_email, mock_notify, _ = await _run_request_document(
        client, document_type="atestado", observation=obs)
    assert "✅" in result
    assert other.insert.call_args[0][0]["metadata"]["note"] == obs
    assert mock_sheets.await_args.args[5] == obs
    assert mock_email.await_args.kwargs["observation"] == obs
    assert f"Observação: {obs}" in mock_notify.await_args.args[0]


async def test_request_document_recibo_sem_consulta_informada_usa_a_ultima():
    """Paciente pede recibo sem dizer de qual consulta: a observação aponta a
    última consulta dele, com data, médico e valor pago."""
    client, _ = _make_doc_client(appointments=_appts_luiz())
    result, mock_sheets, _, _, _ = await _run_request_document(client, document_type="recibo")
    assert "✅" in result
    obs = mock_sheets.await_args.args[5]
    assert obs == ("Paciente não informou a consulta; última consulta: "
                   "11/11/2026 com Dra. Bruna, R$ 650,00 pagos")


async def test_request_document_recibo_com_data_informada_casa_com_o_cadastro():
    """Paciente diz a consulta (data antiga, não a última): a observação mantém o
    que ele disse e acrescenta os dados da consulta daquele dia."""
    client, _ = _make_doc_client(appointments=_appts_luiz())
    _, mock_sheets, _, _, _ = await _run_request_document(
        client, document_type="nota_fiscal", observation="Consulta de 30/09/26.")
    obs = mock_sheets.await_args.args[5]
    assert obs == ("Consulta de 30/09/26. Consulta no cadastro: "
                   "30/09/2026 com Dra. Bruna, R$ 650,00 pagos")


async def test_request_document_recibo_data_sem_consulta_no_cadastro_mantem_fala():
    """Data informada que não bate com nenhuma consulta: não troca pela última —
    vale o que o paciente disse, para a clínica conferir."""
    client, _ = _make_doc_client(appointments=_appts_luiz())
    _, mock_sheets, _, _, _ = await _run_request_document(
        client, document_type="recibo", observation="Consulta de 15/10/2026")
    assert mock_sheets.await_args.args[5] == "Consulta de 15/10/2026"


async def test_request_document_recibo_sem_consulta_no_cadastro_registra_mesmo_assim():
    client, _ = _make_doc_client(appointments=[])
    result, mock_sheets, _, _, _ = await _run_request_document(client, document_type="recibo")
    assert "✅" in result
    assert mock_sheets.await_args.args[5] == ""


async def test_request_document_receita_mantem_medicacao_na_observacao():
    client, _ = _make_doc_client()
    _, mock_sheets, _, mock_notify, _ = await _run_request_document(
        client, document_type="receita", medication_note="Sertralina 50mg")
    assert mock_sheets.await_args.args[5] == "Sertralina 50mg"
    assert "Medicação: Sertralina 50mg" in mock_notify.await_args.args[0]


async def test_has_recent_document_request():
    from app.graph.tools import has_recent_document_request
    client, _ = _make_doc_client(recent_event=True)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client):
        assert await has_recent_document_request("5581982273830", "recibo", 60) is True
    client, _ = _make_doc_client(recent_event=False)
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, return_value=client):
        assert await has_recent_document_request("5581982273830", "recibo", 60) is False
    # erro de banco: na dúvida, deixa registrar
    with patch("app.graph.tools.get_supabase", new_callable=AsyncMock, side_effect=RuntimeError("db")):
        assert await has_recent_document_request("5581982273830", "recibo", 60) is False
