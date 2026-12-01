from datetime import date

from app.google_calendar import SCHEDULE_EXCEPTIONS
from app.holidays_pe import holidays_in_range, is_holiday


def test_fixed_holiday():
    assert is_holiday(date(2026, 12, 25)) == "Natal"


def test_moveable_holiday():
    assert "Sexta-feira Santa" in is_holiday(date(2027, 3, 26))


def test_municipal_recife():
    assert "Carmo" in is_holiday(date(2026, 7, 16))
    assert "Carmo" in is_holiday(date(2027, 7, 16))


def test_non_holiday_returns_none():
    assert is_holiday(date(2026, 12, 10)) is None


def test_holidays_in_range():
    r = holidays_in_range(date(2026, 12, 1), date(2026, 12, 31))
    assert set(r) == {date(2026, 12, 8), date(2026, 12, 25)}


def test_known_feriados_in_schedule_exceptions_are_recognized():
    """Todo 'feriado' já bloqueado à mão no código tem que ser reconhecido."""
    # só os cuja anotação não é recesso/ponte; checamos as datas nacionais/municipais
    known = ["2026-07-16", "2026-09-07", "2026-10-12", "2026-11-02",
             "2026-11-20", "2026-12-25", "2027-01-01"]
    for ds in known:
        assert ds in SCHEDULE_EXCEPTIONS["bruna"] or ds in SCHEDULE_EXCEPTIONS["julio"]
        assert is_holiday(date.fromisoformat(ds)), ds


def test_carnaval_recognized():
    assert is_holiday(date(2027, 2, 8)) == "Carnaval"
    assert is_holiday(date(2027, 2, 9)) == "Carnaval"


def test_corpus_christi_recognized():
    assert is_holiday(date(2027, 5, 27)) == "Corpus Christi"


def test_quarta_de_cinzas_not_blocked():
    assert is_holiday(date(2027, 2, 10)) is None


def test_other_optional_days_not_blocked():
    assert is_holiday(date(2027, 12, 24)) is None
    assert is_holiday(date(2027, 10, 28)) is None
