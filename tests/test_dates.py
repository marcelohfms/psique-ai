"""Unit tests for app/dates.py — deterministic calendar helpers."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.dates import (
    weekday_pt,
    relative_label,
    date_suffix_pt,
    format_date_pt,
    build_date_reference,
    is_born_confirmed,
    compute_age,
    correct_relative_day_words,
    REFERENCE_WINDOW_DAYS,
)

TZ = ZoneInfo("America/Recife")


def test_weekday_pt_known_dates():
    # 2026-06-24 is a Wednesday; 2026-06-23 a Tuesday; 2026-06-28 a Sunday
    assert weekday_pt(date(2026, 6, 24)) == "quarta-feira"
    assert weekday_pt(date(2026, 6, 23)) == "terça-feira"
    assert weekday_pt(date(2026, 6, 28)) == "domingo"


def test_relative_label_near_dates():
    today = date(2026, 6, 24)
    assert relative_label(date(2026, 6, 24), today) == "hoje"
    assert relative_label(date(2026, 6, 25), today) == "amanhã"
    assert relative_label(date(2026, 6, 26), today) == "depois de amanhã"
    assert relative_label(date(2026, 6, 27), today) is None
    assert relative_label(date(2026, 6, 23), today) is None


def test_date_suffix_combines_relative_and_weekday():
    today = date(2026, 6, 24)
    assert date_suffix_pt(date(2026, 6, 25), today) == "amanhã, quinta-feira"
    assert date_suffix_pt(date(2026, 7, 10), today) == "sexta-feira"


def test_format_date_pt():
    today = date(2026, 6, 24)
    assert format_date_pt(date(2026, 6, 25), today) == "25/06 (amanhã, quinta-feira)"
    assert format_date_pt(date(2026, 7, 10), today) == "10/07 (sexta-feira)"


def test_build_date_reference_structure():
    now = datetime(2026, 6, 24, 14, 30, tzinfo=TZ)
    block = build_date_reference(now)
    # Header line with current date + weekday
    assert "Data e hora atual (America/Recife): 24/06/2026 14:30 (quarta-feira)." in block
    assert "CALENDÁRIO DE REFERÊNCIA" in block
    # hoje / amanhã rows present and correctly labelled
    assert "hoje   = 24/06 (quarta-feira)" in block
    assert "amanhã = 25/06 (quinta-feira)" in block
    # Window covers today + REFERENCE_WINDOW_DAYS days (one row each)
    last_day = (now.date()).toordinal() + REFERENCE_WINDOW_DAYS
    from datetime import date as _date
    assert _date.fromordinal(last_day).strftime("%d/%m") in block


def test_build_date_reference_month_rollover():
    # 35 days ahead of 2026-06-24 is 2026-07-29
    now = datetime(2026, 6, 24, 9, 0, tzinfo=TZ)
    block = build_date_reference(now)
    assert "29/07 (quarta-feira)" in block


def test_build_date_reference_rejects_naive_datetime():
    with pytest.raises(ValueError):
        build_date_reference(datetime(2026, 6, 24, 9, 0))  # naive, no tzinfo


def test_is_born_confirmed_boundaries():
    now = datetime(2026, 6, 24, 15, 0, tzinfo=TZ)
    # mesmo dia (mais cedo no mesmo dia também conta)
    assert is_born_confirmed(datetime(2026, 6, 24, 9, 0, tzinfo=TZ), now) is True
    # véspera
    assert is_born_confirmed(datetime(2026, 6, 25, 9, 0, tzinfo=TZ), now) is True
    # dois dias à frente → não
    assert is_born_confirmed(datetime(2026, 6, 26, 9, 0, tzinfo=TZ), now) is False
    # data no passado → não (não é véspera nem mesmo dia)
    assert is_born_confirmed(datetime(2026, 6, 23, 9, 0, tzinfo=TZ), now) is False


def test_is_born_confirmed_uses_recife_date_from_utc():
    now = datetime(2026, 6, 24, 15, 0, tzinfo=TZ)
    # 2026-06-25T01:00:00+00:00 == 2026-06-24 22:00 em Recife (UTC-3) → mesmo dia
    assert is_born_confirmed(datetime.fromisoformat("2026-06-25T01:00:00+00:00"), now) is True


# ── compute_age ───────────────────────────────────────────────────────────────
# A idade é calculada no código (LLMs erram conta de calendário). Caso real:
# Emilly, nascida 28/02/2008, foi tratada como menor de 18 em 15/10/2026 e
# 20/10/2026 porque a LLM recalculava a idade e errava.

def test_compute_age_birthday_already_passed_this_year():
    # Nasceu 28/02/2008; em 15/10/2026 já fez 18 (aniversário em fevereiro).
    assert compute_age("28/02/2008", date(2026, 10, 15)) == 18
    assert compute_age("28/02/2008", date(2026, 10, 20)) == 18


def test_compute_age_birthday_not_yet_this_year():
    # Nasceu 28/12/2008; em 15/10/2026 ainda tem 17 (aniversário em dezembro).
    assert compute_age("28/12/2008", date(2026, 10, 15)) == 17


def test_compute_age_on_exact_birthday():
    # No próprio dia do aniversário, a idade já conta.
    assert compute_age("28/02/2008", date(2026, 2, 28)) == 18
    # Um dia antes, ainda não.
    assert compute_age("28/02/2008", date(2026, 2, 27)) == 17


def test_compute_age_accepts_messy_formats():
    # Mesmos formatos que _parse_birth_date aceita.
    assert compute_age("28022008", date(2026, 10, 15)) == 18
    assert compute_age("2008-02-28", date(2026, 10, 15)) == 18


def test_compute_age_unparseable_returns_none():
    assert compute_age("não sei", date(2026, 10, 15)) is None
    assert compute_age("", date(2026, 10, 15)) is None
    assert compute_age(None, date(2026, 10, 15)) is None


# ── correct_relative_day_words ──────────────────────────────────────────────────
# Caso real: Sandra (5581981963813, 02/12/2026). A consulta do Vicente era
# AMANHÃ (03/12), mas a paciente disse "hoje" e a Eva espelhou o erro, escrevendo
# "marcada para hoje, 03/12" — advérbio relativo errado colado à data certa.
# Este guard determinístico conserta a palavra a partir da data adjacente.

def test_corrects_hoje_when_date_is_tomorrow():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("marcada para hoje, 03/12, às 14:00", today)
    assert fixed is True
    assert out == "marcada para amanhã, 03/12, às 14:00"


def test_corrects_amanha_when_date_is_today():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("a consulta é amanhã, 02/12", today)
    assert fixed is True
    assert out == "a consulta é hoje, 02/12"


def test_corrects_to_depois_de_amanha():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("será hoje, 04/12", today)
    assert fixed is True
    assert out == "será depois de amanhã, 04/12"


def test_correct_word_left_unchanged():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("a consulta é amanhã, 03/12, às 14:00", today)
    assert fixed is False
    assert out == "a consulta é amanhã, 03/12, às 14:00"


def test_date_before_word_order():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("03/12 (hoje, quinta)", today)
    assert fixed is True
    assert out == "03/12 (amanhã, quinta)"


def test_capitalization_preserved():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("Hoje, 03/12, Vicente tem consulta.", today)
    assert fixed is True
    assert out == "Amanhã, 03/12, Vicente tem consulta."


def test_year_rollover_inferred():
    # 01/01 com hoje 31/12/2026 resolve para 2027 → amanhã.
    today = date(2026, 12, 31)
    out, fixed = correct_relative_day_words("hoje, 01/01", today)
    assert fixed is True
    assert out == "amanhã, 01/01"


def test_full_date_with_year_respected():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("hoje, 03/12/2026, às 14:00", today)
    assert fixed is True
    assert out == "amanhã, 03/12/2026, às 14:00"


def test_out_of_window_date_left_alone():
    # 18 dias à frente não tem rótulo relativo curto — não é seguro reescrever.
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("amanhã, 20/12", today)
    assert fixed is False
    assert out == "amanhã, 20/12"


def test_bare_relative_word_without_date_untouched():
    today = date(2026, 12, 2)
    out, fixed = correct_relative_day_words("a consulta do Vicente é amanhã às 14:00", today)
    assert fixed is False
    assert out == "a consulta do Vicente é amanhã às 14:00"
