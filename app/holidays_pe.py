"""Feriados que valem para a Clínica Psiquê (Recife, PE).

Junta os feriados nacionais e estaduais de PE (pacote `holidays`, que calcula
os móveis, como Sexta-feira Santa) com os municipais de Recife, que o pacote
não traz. A rotina scripts/materialize_holiday_blocks.py grava isso na tabela
schedule_overrides; a leitura nunca calcula feriado na hora.
"""
from datetime import date, timedelta

import holidays

# (mês, dia, nome). Municipais de Recife que o pacote não cobre.
MUNICIPAL_RECIFE: tuple[tuple[int, int, str], ...] = (
    (7, 16, "Nossa Senhora do Carmo"),
    (12, 8, "Nossa Senhora da Conceição"),
)

# Do grupo "optional" do pacote, só estes entram (Carnaval seg/ter e Corpus Christi).
# Quarta-feira de Cinzas, Dia do Servidor e as vésperas ficam de fora: a atendente
# bloqueia à mão se a clínica fechar.
_OPTIONAL_KEEP = ("Carnaval", "Corpus Christi")

_CACHE: dict[int, dict[date, str]] = {}


def _is_dropped_optional(d: date, name: str, year: int) -> bool:
    public = holidays.Brazil(subdiv="PE", years=year)
    return d not in public and name not in _OPTIONAL_KEEP


def _year(year: int) -> dict[date, str]:
    if year not in _CACHE:
        pkg = holidays.Brazil(subdiv="PE", years=year, categories=("public", "optional"))
        days = {d: n for d, n in pkg.items() if not _is_dropped_optional(d, n, year)}
        for month, day, name in MUNICIPAL_RECIFE:
            days.setdefault(date(year, month, day), name)
        _CACHE[year] = days
    return _CACHE[year]


def is_holiday(d: date) -> str | None:
    return _year(d.year).get(d)


def holidays_in_range(start: date, end: date) -> dict[date, str]:
    out: dict[date, str] = {}
    for year in range(start.year, end.year + 1):
        for d, name in _year(year).items():
            if start <= d <= end:
                out[d] = name
    return dict(sorted(out.items()))
