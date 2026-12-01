import asyncio
import os
import re
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

TIMEZONE = "America/Recife"
TZ = ZoneInfo(TIMEZONE)

# Working hours per doctor per weekday (0=Mon … 6=Sun).
# Each entry: (start_h, start_m, end_h, end_m, modality)
# modality values:
#   "online"                  — slot is exclusively online (no choice)
#   "escolha"                 — patient chooses online or presencial
# Edit here to change doctor availability — no other file needs to change.
# Date-specific exceptions that override DOCTOR_SCHEDULES for a single day.
# Key: "YYYY-MM-DD", Value: list of windows (same tuple format as DOCTOR_SCHEDULES).
# Empty list means the doctor does not work on that date.
SCHEDULE_EXCEPTIONS: dict[str, dict[str, list[tuple[int, int, int, int, str]]]] = {
    "julio": {
        "2026-06-01": [(9, 0, 12, 0, "escolha"), (14, 0, 19, 0, "escolha")],  # Segunda: adiciona tarde
        "2026-06-02": [],                                                       # Terça: sem atendimento
        "2026-06-03": [],                                                       # Quarta: sem atendimento
        "2026-06-04": [],                                                       # Quinta: sem atendimento
        "2026-06-15": [],                                                       # Segunda: sem atendimento (bloqueado)
        "2026-06-17": [(9, 0, 13, 0, "escolha")],                              # Quarta: manhã estendida até 13h (inclui slot 12:00)
        "2026-06-23": [],                                                       # Segunda: sem atendimento (bloqueado)
        "2026-06-24": [],                                                       # Quarta: sem atendimento
        "2026-06-29": [],                                                       # Segunda: sem atendimento (bloqueado)
        "2026-06-30": [(13, 0, 18, 0, "escolha")],                             # Terça: atendimento à tarde (exceção)
        "2026-07-06": [],                                                       # Segunda: sem atendimento (bloqueado)
        "2026-07-23": [],                                                       # Quinta: sem atendimento (bloqueado)
        "2026-07-16": [],                                                       # Quinta: feriado Nossa Senhora do Carmo (Recife)
        "2026-08-03": [(9, 0, 12, 0, "escolha"), (14, 0, 17, 0, "escolha")],   # Segunda: 17h bloqueado
        "2026-08-20": [(9, 0, 10, 0, "escolha"), (15, 0, 18, 0, "escolha")],  # Quinta: 10h, 11h, 14h e 18h-20h bloqueados
        "2026-08-31": [(9, 0, 12, 0, "escolha")],                              # Segunda: tarde (a partir das 14h) bloqueada
        "2026-09-07": [],                                                       # Segunda: feriado Independência do Brasil
        "2026-09-17": [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha"), (18, 0, 19, 0, "escolha")],  # Quinta: 19h bloqueado
        "2026-09-23": [],                                                       # Quarta: sem atendimento (bloqueado)
        "2026-09-30": [(9, 0, 11, 0, "escolha")],                              # Quarta: 11h bloqueado
        "2026-10-12": [],                                                       # Segunda: feriado Nossa Sra. Aparecida
        "2026-10-15": [],                                                       # Quinta: sem atendimento (bloqueado)
        "2026-10-19": [],                                                       # Segunda: sem atendimento (bloqueado)
        "2026-10-21": [],                                                       # Quarta: sem atendimento (bloqueado)
        "2026-10-22": [],                                                       # Quinta: sem atendimento (bloqueado)
        "2026-10-26": [],                                                       # Segunda: sem atendimento (bloqueado)
        "2026-10-28": [],                                                       # Quarta: sem atendimento (bloqueado)
        "2026-10-29": [],                                                       # Quinta: sem atendimento (bloqueado)
        "2026-11-02": [],                                                       # Segunda: feriado Finados
        "2026-12-02": [(10, 0, 12, 0, "escolha")],                             # Quarta: 9h bloqueado
        "2026-12-24": [],                                                       # Quinta: ponto facultativo Véspera de Natal
        "2026-12-28": [],                                                       # Segunda: recesso de fim de ano
        "2026-12-30": [],                                                       # Quarta: recesso de fim de ano
        "2026-12-31": [],                                                       # Quinta: ponto facultativo Véspera de Ano Novo
        # Dr. Júlio volta do recesso em 04/01/2027 (agenda liberada a partir dessa data)
        "2027-01-06": [],                                                       # Quarta: sem atendimento (bloqueado)
        "2027-01-20": [],                                                       # Quarta: sem atendimento (bloqueado)
    },
    "bruna": {
        "2026-05-22": [],  # Sexta: sem atendimento
        "2026-06-22": [],  # Segunda: sem atendimento
        "2026-06-23": [],  # Terça: sem atendimento
        "2026-06-24": [],  # Quarta: sem atendimento
        "2026-06-29": [(7, 30, 8, 30, "online")],  # Segunda: só manhã (tarde bloqueada)
        "2026-07-16": [],  # Quinta: feriado Nossa Senhora do Carmo (Recife)
        "2026-07-24": [],  # Sexta: sem atendimento (bloqueado)
        "2026-08-03": [],  # Segunda: sem atendimento (bloqueado)
        "2026-08-05": [],  # Quarta: sem atendimento (bloqueado)
        "2026-08-07": [],  # Sexta: sem atendimento (bloqueado)
        "2026-08-19": [(9, 0, 12, 0, "escolha"), (14, 0, 16, 0, "escolha")],  # Quarta: 16h e 17h bloqueados
        "2026-08-31": [(7, 30, 8, 30, "online")],  # Segunda: só manhã (tarde bloqueada)
        "2026-09-07": [],  # Segunda: feriado Independência do Brasil
        "2026-09-09": [(9, 0, 12, 0, "escolha")],  # Quarta: tarde (14h-18h) bloqueada
        "2026-10-09": [(8, 0, 13, 0, "escolha")],  # Sexta: 12h liberado; tarde (13h-15h) bloqueada
        "2026-10-12": [],  # Segunda: feriado Nossa Sra. Aparecida
        "2026-11-02": [],  # Segunda: feriado Finados
        "2026-11-13": [],  # Sexta: sem atendimento (bloqueado)
        "2026-11-20": [],  # Sexta: feriado Consciência Negra
        "2026-12-25": [],  # Sexta: feriado Natal
        "2026-12-28": [],  # Segunda: recesso de fim de ano
        "2026-12-30": [],  # Quarta: recesso de fim de ano
        "2027-01-01": [],  # Sexta: feriado Ano Novo / recesso (volta 08/01)
        "2027-01-04": [],  # Segunda: recesso de fim de ano (volta 08/01)
        "2027-01-06": [],  # Quarta: recesso de fim de ano (volta 08/01)
    },
}

DOCTOR_SCHEDULES: dict[str, dict[int, list[tuple[int, int, int, int, str]]]] = {
    "bruna": {
        0: [(14, 0, 18, 0, "online")],                               # Segunda — só à tarde, tudo online (14h/15h/16h/17h)
        2: [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha")],    # Quarta — paciente escolhe
        4: [(8, 0, 12, 0, "escolha"), (13, 0, 16, 0, "online")],     # Sexta — manhã escolha, tarde online
    },
    "julio": {
        0: [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha")],                             # Segunda
        2: [(9, 0, 12, 0, "escolha")],                                                         # Quarta
        3: [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha"), (18, 0, 20, 0, "escolha")],  # Quinta
    },
}

# Permanent schedule changes starting from a given date.
# Format: { doctor_key: [ (date_from, new_schedule_dict) ] }
# new_schedule_dict has the same format as DOCTOR_SCHEDULES (weekday → windows).
# The first entry whose date_from <= target_date applies (list is checked in reverse order).
SCHEDULE_CHANGES: dict[str, list[tuple[date, dict[int, list[tuple[int, int, int, int, str]]]]]] = {}


def _get_doctor_schedule(doctor_key: str, target_date: date) -> dict[int, list[tuple[int, int, int, int, str]]]:
    """Return the correct weekly schedule for a doctor on a given date,
    applying any permanent schedule changes that took effect on or before that date."""
    base = DOCTOR_SCHEDULES.get(doctor_key, {})
    changes = SCHEDULE_CHANGES.get(doctor_key, [])
    # Apply changes in order — last applicable one wins
    for change_date, new_schedule in sorted(changes, key=lambda x: x[0]):
        if target_date >= change_date:
            base = new_schedule
    return base


def merge_adjacent_windows(
    windows: list[tuple[int, int, int, int, str]],
) -> list[tuple[int, int, int, int, str]]:
    """Merge back-to-back windows (same modality, one's end == next's start)
    into a single window, so a multi-hour block can span the boundary between
    them. Some schedules split one continuous shift into consecutive tuples
    for exception granularity (e.g. Júlio's Thursday 14–18 + 18–20 is really
    one uninterrupted 14–20 shift) — without merging, a 2h block starting at
    17:00 looks like it overruns the 18:00 "window end" even though the
    doctor has no gap there."""
    if not windows:
        return []
    ordered = sorted(windows, key=lambda w: (w[0], w[1]))
    merged = [ordered[0]]
    for sh, sm, eh, em, modality in ordered[1:]:
        psh, psm, peh, pem, pmodality = merged[-1]
        if modality == pmodality and (peh, pem) == (sh, sm):
            merged[-1] = (psh, psm, eh, em, modality)
        else:
            merged.append((sh, sm, eh, em, modality))
    return merged


def subtract_windows(
    windows: list[tuple[int, int, int, int, str]],
    scope: str,
    hours: list[int] | None,
) -> list[tuple[int, int, int, int, str]]:
    """Tira de `windows` o trecho bloqueado por `scope` e devolve o que sobra.

    full_day -> nada sobra; morning -> corta tudo antes das 12h; afternoon ->
    corta tudo a partir das 12h; hours -> corta as horas cheias de `hours`
    (11 = 11:00-12:00), podendo partir uma janela em duas. A modalidade de cada
    janela é preservada. Pedaços separados não são colados de volta, então a
    regra do Júlio (bloco precisa caber numa janela) enxerga o buraco.
    """
    if scope == "full_day":
        return []
    if scope == "morning":
        cuts = [(0, 12 * 60)]
    elif scope == "afternoon":
        cuts = [(12 * 60, 24 * 60)]
    elif scope == "hours":
        cuts = [(h * 60, (h + 1) * 60) for h in sorted(set(hours or []))]
    else:
        raise ValueError(f"scope inválido: {scope!r}")

    result: list[tuple[int, int, int, int, str]] = []
    for sh, sm, eh, em, modality in windows:
        pieces = [(sh * 60 + sm, eh * 60 + em)]
        for cs, ce in cuts:
            nxt = []
            for ps, pe in pieces:
                if ce <= ps or cs >= pe:
                    nxt.append((ps, pe))
                    continue
                if ps < cs:
                    nxt.append((ps, cs))
                if ce < pe:
                    nxt.append((ce, pe))
            pieces = nxt
        result.extend((ps // 60, ps % 60, pe // 60, pe % 60, modality) for ps, pe in pieces)
    return result


def _day_override(doctor: str, date_key: str):
    """Janelas de exceção de uma data, ou None se não há exceção.

    Contrato: a linha do banco (schedule_overrides) VENCE o dicionário
    SCHEDULE_EXCEPTIONS, que segue como fallback até a migração (Task 6) o
    remover. Tabela vazia = comportamento antigo. `[]` significa "não atende".
    """
    from app.schedule_overrides import effective_override

    wins = effective_override(doctor, date_key)
    if wins is not None:
        return wins
    return SCHEDULE_EXCEPTIONS.get(doctor, {}).get(date_key)


def _merged_exceptions(doctor: str) -> dict:
    """Dicionário + linhas do banco (banco vence) para resumos/enumerações."""
    from app.schedule_overrides import effective_overrides

    return {**SCHEDULE_EXCEPTIONS.get(doctor, {}), **effective_overrides(doctor)}


def grid_violation(doctor: str, start: datetime, slot_minutes: int) -> str | None:
    """Confere `start` (já em Recife) contra a grade do médico.

    Devolve None se o horário cabe, ou um código:
    dia_bloqueado | fora_da_excecao | dia_sem_atendimento | fora_da_grade | estoura_expediente.
    Fonte única da regra usada por confirm_appointment e pelo painel da atendente.
    """
    date_key = start.date().isoformat()
    slot_min = start.hour * 60 + start.minute

    day_wins = _day_override(doctor, date_key)
    if day_wins is not None:
        if not day_wins:
            return "dia_bloqueado"
        if not any((sh * 60 + sm) <= slot_min < (eh * 60 + em) for sh, sm, eh, em, _ in day_wins):
            return "fora_da_excecao"
    else:
        day_wins = DOCTOR_SCHEDULES.get(doctor, {}).get(start.weekday())
        if day_wins is None:
            return "dia_sem_atendimento"
        if not any((sh * 60 + sm) <= slot_min < (eh * 60 + em) for sh, sm, eh, em, _ in day_wins):
            return "fora_da_grade"

    # Dr. Júlio: o bloco inteiro precisa caber numa janela (caso Bernardo/Mônica, 09/07/2026).
    if doctor == "julio":
        end_min = slot_min + slot_minutes
        if not any(
            (sh * 60 + sm) <= slot_min and end_min <= (eh * 60 + em)
            for sh, sm, eh, em, _ in merge_adjacent_windows(day_wins)
        ):
            return "estoura_expediente"
    return None


_WEEKDAY_NAMES = {0: "Segunda", 1: "Terça", 2: "Quarta", 3: "Quinta", 4: "Sexta", 5: "Sábado", 6: "Domingo"}
_DOCTOR_LABELS = {"bruna": "Dra. Bruna", "julio": "Dr. Júlio"}


def _shift_label(start_h: int, end_h: int) -> str:
    """Map a time window to a generic shift name in Portuguese."""
    if end_h <= 12:
        return "manhã"
    if start_h >= 18:
        return "noite"
    if start_h >= 12:
        return "tarde"
    if start_h < 12 and end_h > 12:
        return "manhã e tarde"
    return "manhã"


_MODALITY_LABELS = {
    "online": "apenas online",
    "escolha": "online ou presencial",
    "presencial_sob_consulta": "online ou presencial",
}


def format_doctor_schedules() -> str:
    """Return a natural-language Portuguese summary of all doctor schedules.
    Reads from DOCTOR_SCHEDULES and overlays SCHEDULE_EXCEPTIONS for the next
    14 days so Eva has accurate availability when guiding day selection.
    Describes shifts generically (manhã/tarde/noite) rather than exact hours,
    and includes modality info per window.
    """
    today = date.today()
    # Map each doctor's upcoming exceptions: weekday → (date_str, windows | None)
    upcoming_exceptions: dict[str, dict[int, tuple[str, list | None]]] = {}
    for doctor_key in set(SCHEDULE_EXCEPTIONS) | set(DOCTOR_SCHEDULES):
        exc_map = _merged_exceptions(doctor_key)
        for date_str, windows in exc_map.items():
            exc_date = date.fromisoformat(date_str)
            if 0 <= (exc_date - today).days <= 14:
                if doctor_key not in upcoming_exceptions:
                    upcoming_exceptions[doctor_key] = {}
                upcoming_exceptions[doctor_key][exc_date.weekday()] = (date_str, windows or None)

    lines = []
    for doctor_key in DOCTOR_SCHEDULES:
        days = _get_doctor_schedule(doctor_key, today)
        label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
        lines.append(f"{label}:")
        doc_exc = upcoming_exceptions.get(doctor_key, {})

        # Collect all weekdays: regular + exception-only days
        all_weekdays = sorted(set(days.keys()) | {wd for wd, (_, w) in doc_exc.items() if w})

        for weekday in all_weekdays:
            exc_entry = doc_exc.get(weekday)  # None means no exception this week

            # Build regular-schedule description for this weekday (used below)
            regular_windows = days.get(weekday, [])
            regular_parts: list[str] = []
            regular_seen: set = set()
            for entry in regular_windows:
                sh, sm, eh, em, modality = entry
                shift = _shift_label(sh, eh)
                mod = _MODALITY_LABELS.get(modality, modality)
                key = (shift, modality)
                if key not in regular_seen:
                    regular_parts.append(f"{shift} ({mod})")
                    regular_seen.add(key)
            regular_str = ", ".join(regular_parts) if regular_parts else "sem atendimento"

            if exc_entry is not None:
                exc_date_str, exc_windows = exc_entry
                exc_date_label = date.fromisoformat(exc_date_str).strftime("%d/%m")
                if exc_windows is None:
                    # Blocked on this specific date — still show the regular schedule so
                    # the LLM knows the doctor normally works on this weekday.
                    lines.append(
                        f"  - {_WEEKDAY_NAMES[weekday]}: {regular_str} "
                        f"[EXCETO {exc_date_label}: sem atendimento nesta data]"
                    )
                else:
                    # Different/extended schedule on this specific date — show both the
                    # exception windows and the regular schedule for other occurrences.
                    exc_parts: list[str] = []
                    exc_seen: set = set()
                    for entry in exc_windows:
                        sh, sm, eh, em, modality = entry
                        shift = _shift_label(sh, eh)
                        mod = _MODALITY_LABELS.get(modality, modality)
                        key = (shift, modality)
                        if key not in exc_seen:
                            exc_parts.append(f"{shift} ({mod})")
                            exc_seen.add(key)
                    lines.append(
                        f"  - {_WEEKDAY_NAMES[weekday]}: {regular_str} "
                        f"[em {exc_date_label}: {', '.join(exc_parts)}]"
                    )
            else:
                # Regular schedule — no upcoming exception
                lines.append(f"  - {_WEEKDAY_NAMES[weekday]}: {regular_str}")
    return "\n".join(lines)


_SHIFT_ORDER = ("manhã", "tarde", "noite")


def _shifts_for_windows(windows: list[tuple[int, int, int, int, str]]) -> list[str]:
    """Turnos (manhã/tarde/noite) cobertos por uma lista de janelas, em ordem."""
    found: set[str] = set()
    for sh, _sm, eh, _em, _modality in windows:
        for part in _shift_label(sh, eh).split(" e "):
            found.add(part)
    return [s for s in _SHIFT_ORDER if s in found]


def _join_pt(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " e " + items[-1]


def format_doctor_days_summary(days_ahead: int = 14) -> str:
    """Uma linha fechada por médico com os dias da semana em que ele atende e o
    turno de cada dia, derivada de DOCTOR_SCHEDULES, seguida das exceções de
    data (SCHEDULE_EXCEPTIONS) dos próximos `days_ahead` dias.

    format_doctor_schedules() já expõe a grade completa, mas em formato de lista
    por dia — o LLM lê isso como referência e, ao responder de memória turnos
    depois, generaliza ("atende de manhã e à tarde") ou inventa dias (caso
    Elisabete/Isaac, 02/08/2026: "segundas, quartas ou sextas" para o Dr. Júlio,
    sendo sexta dia da Dra. Bruna). Esta súmula dá a frase pronta, sem inferência.

    As exceções vêm junto porque o COLLECT_SYSTEM não recebe
    format_doctor_schedules() — só o patient_agent recebe. Sem elas, no cadastro
    a Eva afirma "Dr. Júlio atende segunda" num feriado.
    """
    today = date.today()
    lines = [
        "DIAS DE ATENDIMENTO — grade real do sistema. Esta é a ÚNICA fonte sobre "
        "em que dias e turnos cada médico atende. NUNCA cite um dia que não esteja "
        "aqui e NUNCA repita os turnos de um dia em outro:"
    ]
    for doctor_key in DOCTOR_SCHEDULES:
        days = _get_doctor_schedule(doctor_key, today)
        label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
        parts: list[str] = []
        for weekday in sorted(days):
            shifts = _shifts_for_windows(days[weekday])
            if not shifts:
                continue
            desc = f"só {shifts[0]}" if len(shifts) == 1 else _join_pt(shifts)
            parts.append(f"{_WEEKDAY_NAMES[weekday].lower()} ({desc})")
        if not parts:
            continue
        lines.append(
            f"- {label} atende SOMENTE: {'; '.join(parts)}. "
            f"Não atende em nenhum outro dia."
        )

    exc_lines: list[str] = []
    for doctor_key in DOCTOR_SCHEDULES:
        label = _DOCTOR_LABELS.get(doctor_key, doctor_key)
        entries: list[str] = []
        for date_str, windows in sorted(_merged_exceptions(doctor_key).items()):
            exc_date = date.fromisoformat(date_str)
            if not 0 <= (exc_date - today).days <= days_ahead:
                continue
            weekday = _WEEKDAY_NAMES[exc_date.weekday()].lower()
            when = f"{exc_date.strftime('%d/%m')} ({weekday})"
            shifts = _shifts_for_windows(windows)
            if not shifts:
                entries.append(f"{when} sem atendimento")
            else:
                desc = f"só {shifts[0]}" if len(shifts) == 1 else _join_pt(shifts)
                entries.append(f"{when} atende {desc}")
        if entries:
            exc_lines.append(f"- {label}: {'; '.join(entries)}.")

    if exc_lines:
        lines.append(
            f"DATAS EXCEPCIONAIS (próximos {days_ahead} dias) — sobrepõem a grade "
            f"acima NAQUELAS DATAS. Nunca ofereça uma data listada aqui como "
            f"disponível se ela estiver marcada como sem atendimento:"
        )
        lines.extend(exc_lines)

    return "\n".join(lines)


def get_modality_for_slot(doctor_key: str, slot_dt: datetime) -> str:
    """Return the modality constraint for a given slot datetime."""
    weekday = slot_dt.weekday()
    windows = DOCTOR_SCHEDULES.get(doctor_key, {}).get(weekday, [])
    slot_min = slot_dt.hour * 60 + slot_dt.minute
    for entry in windows:
        sh, sm, eh, em, modality = entry
        if (sh * 60 + sm) <= slot_min < (eh * 60 + em):
            return modality
    return "escolha"


SHIFT_HOURS: dict[str, tuple[int, int]] = {
    "manha":  (7, 12),
    "tarde":  (13, 18),
    "noite":  (18, 21),
    # Turnos combinados: o paciente costuma pedir dois turnos juntos ("tarde e
    # noite", "manhã ou tarde"). Sem eles, a Eva não tinha como expressar o pedido
    # e caía no "qualquer" (que mostra só os primeiros horários do dia, sempre de
    # manhã) — escondendo a tarde/noite que existia (caso Havana/Luíza,
    # 5581997763235). A janela é a união contígua dos dois turnos; o recorte por
    # grade do médico e a regra "o slot pertence ao turno em que começa" cuidam do
    # resto, então não há risco de horário duplicado.
    "manha_tarde": (7, 18),
    "tarde_noite": (13, 21),
}

_WEEKDAYS_PT: dict[str, int] = {
    "segunda": 0, "terca": 1, "terça": 1,
    "quarta": 2,  "quinta": 3, "sexta": 4,
    "sabado": 5,  "sábado": 5, "domingo": 6,
}


def _credentials() -> Credentials:
    return Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/calendar"],
    )


def _next_weekday(weekday: int) -> date:
    today = datetime.now(TZ).date()
    days_ahead = weekday - today.weekday()
    if days_ahead <= 0:
        days_ahead += 7
    return today + timedelta(days=days_ahead)


# Phrases that mean the patient explicitly wants NEXT week, not just the
# nearest future occurrence of a weekday (which may still fall this week).
_NEXT_WEEK_PATTERNS = ("próxima semana", "proxima semana", "semana que vem", "semana seguinte")


def _next_week_weekday(weekday: int) -> date:
    """Date of `weekday` within "próxima semana" — defined as the Monday
    following the current week through that same week's Friday — even if the
    nearest raw occurrence of `weekday` would still fall within the current week."""
    today = datetime.now(TZ).date()
    next_monday = today + timedelta(days=7 - today.weekday())
    return next_monday + timedelta(days=weekday)


_MONTHS_PT = {
    "janeiro": 1, "fevereiro": 2, "março": 3, "marco": 3,
    "abril": 4, "maio": 5, "junho": 6, "julho": 7,
    "agosto": 8, "setembro": 9, "outubro": 10,
    "novembro": 11, "dezembro": 12,
}


# "Final" de um mês = a ÚLTIMA SEMANA (últimos 7 dias corridos) daquele mês.
# "fim/final de semana" (= sábado/domingo) NÃO é qualificador de fim de mês.
_MONTH_END_PATTERNS = (
    "final", "fim", "fins",
    "última semana", "ultima semana",
    "últimos dias", "ultimos dias",
)


def _wants_month_end(s: str) -> bool:
    cleaned = s.lower().replace("final de semana", "").replace("fim de semana", "")
    return any(p in cleaned for p in _MONTH_END_PATTERNS)


def _month_end_window_start(year: int, month: int) -> date:
    """Primeiro dia da janela 'final do mês' (últimos 7 dias corridos)."""
    from calendar import monthrange
    _, days_in_month = monthrange(year, month)
    return date(year, month, days_in_month - 6)


def _next_weekday_in_month(weekday: int, year: int, month: int) -> date:
    """First occurrence of `weekday` on or after the 1st of the given month/year."""
    d = date(year, month, 1)
    days_ahead = weekday - d.weekday()
    if days_ahead < 0:
        days_ahead += 7
    return d + timedelta(days=days_ahead)


_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_DAY_BEFORE_MONTH_RE = re.compile(
    r"(?<!\d)(\d{1,2})(?!\d)\s*(?:de\s+|/)?\s*(" + "|".join(_MONTHS_PT) + r")"
)


def month_and_year(s: str) -> tuple[int, int] | None:
    """(year, month) do mês citado no texto, ou None se nenhum mês for citado.

    O ano vem explícito no texto ("setembro de 2027") ou é inferido: mês já
    totalmente passado neste ano → ano seguinte."""
    s = s.lower().strip()
    month_num = next((num for name, num in _MONTHS_PT.items() if name in s), None)
    if month_num is None:
        return None
    year_match = _YEAR_RE.search(s)
    if year_match:
        return int(year_match.group(1)), month_num
    today = datetime.now(TZ).date()
    year = today.year + 1 if month_num < today.month else today.year
    return year, month_num


def is_month_only(s: str) -> bool:
    """True quando o texto se refere a um MÊS INTEIRO ("setembro", "final de
    agosto", "mês de outubro") e não a um dia específico dentro dele.

    Um mês é um intervalo, não uma data: quem receber True deve varrer o mês
    (ver _search_month_shift) em vez de chamar _parse_day."""
    s = s.lower().strip()
    if not any(name in s for name in _MONTHS_PT):
        return False
    if any(name in s for name in _WEEKDAYS_PT):
        return False
    if _DAY_BEFORE_MONTH_RE.search(s):
        return False
    # Qualquer outro número de 1–2 dígitos (fora um ano de 4) indica um dia.
    return not re.search(r"(?<!\d)\d{1,2}(?!\d)", _YEAR_RE.sub("", s))


def _parse_day(preferred_day: str) -> date | None:
    s = preferred_day.lower().strip()
    today = datetime.now(TZ).date()

    if s in ("hoje", "today"):
        return today
    if s in ("amanha", "amanhã", "tomorrow"):
        return today + timedelta(days=1)

    # Weekday name + month name together (e.g. "quinta de agosto", "quinta-feira em agosto")
    # → search starting from that month, not from today.
    _weekday_match = next(((name, wd) for name, wd in _WEEKDAYS_PT.items() if name in s), None)
    _month_match = next(((name, num) for name, num in _MONTHS_PT.items() if name in s), None)
    if _weekday_match and _month_match:
        _, wd = _weekday_match
        _, month_num = _month_match
        year = today.year
        if date(year, month_num, 1) < date(today.year, today.month, 1):
            year += 1
        if _wants_month_end(s):
            # "quinta do final de agosto" → 1ª quinta dentro da última semana
            start = _month_end_window_start(year, month_num)
            days_ahead = (wd - start.weekday()) % 7
            return start + timedelta(days=days_ahead)
        return _next_weekday_in_month(wd, year, month_num)

    if _weekday_match and any(p in s for p in _NEXT_WEEK_PATTERNS):
        return _next_week_weekday(_weekday_match[1])

    if _weekday_match:
        return _next_weekday(_weekday_match[1])
    try:
        return date.fromisoformat(s)
    except ValueError:
        pass
    # Handle dd/mm/yyyy or dd/mm format (e.g. "27/07/2026", "25/05", "25-05")
    try:
        parts = s.replace("-", "/").split("/")
        if len(parts) == 3:
            day, month, year = int(parts[0]), int(parts[1]), int(parts[2])
            return date(year, month, day)
        if len(parts) == 2:
            day, month = int(parts[0]), int(parts[1])
            year = today.year
            d = date(year, month, day)
            if d < today:
                d = date(year + 1, month, day)
            return d
    except (ValueError, IndexError):
        pass
    # Dia + nome do mês (ex: "15 de setembro", "dia 3 de outubro", "15/setembro")
    _day_month = _DAY_BEFORE_MONTH_RE.search(s)
    if _day_month:
        day_num = int(_day_month.group(1))
        month_num = _MONTHS_PT[_day_month.group(2)]
        year_match = _YEAR_RE.search(s)
        year = int(year_match.group(1)) if year_match else today.year
        try:
            d = date(year, month_num, day_num)
        except ValueError:
            return None
        if not year_match and d < today:
            d = date(year + 1, month_num, day_num)
        return d

    # Mês sozinho (ex: "setembro", "final de agosto") NÃO é um dia. Antes isto
    # caía no dia 1º do mês e a Eva respondia sobre uma data que o paciente nunca
    # pediu (caso 5581987385089, 02/08/2026: "setembro" → terça 01/09, dia em que
    # o Dr. Júlio nem atende). Quem precisa varrer um mês inteiro deve usar
    # is_month_only()/month_and_year() e percorrer os dias.
    return None


def _normalize_shift(shift: str) -> str:
    return shift.lower().replace("ã", "a").replace("manhã", "manha").strip()


def _get_busy(service, calendar_id: str, window_start: datetime, window_end: datetime) -> list:
    """
    Return busy ranges using events().list() so that ALL events are considered,
    including those marked as 'free' (transparent) by external apps.
    freebusy() only returns opaque events, missing many external bookings.
    """
    import logging as _log
    _logger = _log.getLogger(__name__)

    result = service.events().list(
        calendarId=calendar_id,
        timeMin=window_start.isoformat(),
        timeMax=window_end.isoformat(),
        singleEvents=True,
        orderBy="startTime",
    ).execute()

    events = result.get("items", [])
    busy = []
    for evt in events:
        # Skip cancelled events
        if evt.get("status") == "cancelled":
            continue
        start_raw = evt.get("start", {})
        end_raw = evt.get("end", {})
        # Skip all-day events (they use 'date' not 'dateTime')
        if "dateTime" not in start_raw:
            continue
        # Only block slots for bot-created appointments. Manual events added by
        # the attendant (blocking their personal time, notes, etc.) should not
        # prevent the bot from offering or restoring a slot.
        # Bot events are identified by: (a) extendedProperties.private.source=="psique-bot"
        # (added to new events going forward) or (b) summary starting with "Consulta"
        # (convention used for all existing bot-created events).
        _private = (evt.get("extendedProperties") or {}).get("private") or {}
        _is_bot_event = (
            _private.get("source") == "psique-bot"
            or (evt.get("summary") or "").startswith("Consulta")
        )
        if not _is_bot_event:
            continue
        busy.append({"id": evt.get("id"), "start": start_raw["dateTime"], "end": end_raw["dateTime"]})

    _logger.warning("EVENTS_BUSY calendar=%s window=%s→%s found=%d events=%s",
                    calendar_id, window_start, window_end, len(busy), busy)
    return busy


def _create_event(service, calendar_id: str, event: dict) -> str:
    # Temporary diagnostic: log which account owns this calendar
    try:
        cal_info = service.calendars().get(calendarId=calendar_id).execute()
        import logging
        logging.getLogger(__name__).warning("CALENDAR_OWNER: %s", cal_info.get("id"))
    except Exception:
        pass
    result = service.events().insert(calendarId=calendar_id, body=event).execute()
    return result["id"]


def _cancel_event(service, calendar_id: str, event_id: str) -> None:
    service.events().delete(calendarId=calendar_id, eventId=event_id).execute()


def _update_event(service, calendar_id: str, event_id: str, patch: dict) -> None:
    service.events().patch(calendarId=calendar_id, eventId=event_id, body=patch).execute()


# Cor "Sage" do Google Calendar (verde claro). É a marca visual de consulta com
# presença confirmada pelo paciente no lembrete de véspera.
CONFIRMED_COLOR_ID = "2"
CONFIRMED_PREFIX = "✅ "


def _mark_event_confirmed(service, calendar_id: str, event_id: str) -> None:
    # Lê o evento atual para preservar o título já existente (inclusive edições
    # manuais da clínica) e só acrescenta o "✅" quando ainda não está lá.
    event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    summary = event.get("summary") or ""
    if not summary.startswith(CONFIRMED_PREFIX.strip()):
        summary = f"{CONFIRMED_PREFIX}{summary}".strip()
    patch = {"summary": summary, "colorId": CONFIRMED_COLOR_ID}
    service.events().patch(calendarId=calendar_id, eventId=event_id, body=patch).execute()


async def fetch_supabase_busy(
    doctor_key: str,
    window_start: datetime,
    window_end: datetime,
) -> list[tuple[datetime, datetime, str]]:
    """Faixas ocupadas segundo a tabela `appointments`, para cruzar com o Calendar.

    O Calendar sozinho não é fonte confiável de ocupação: qualquer linha `scheduled`
    cujo evento não exista — deletado por engano, falha no create_event, linha criada
    por script one-off — deixa o horário parecendo livre, e a Eva vende o mesmo slot de
    novo (caso Maria Clara Ramos Perecmanis, 03/08/2026 17h com o Dr. Júlio: os eventos
    foram deletados num ajuste de agenda em 28-29/07, a linha seguiu `scheduled` e em
    30/07 o horário foi vendido para outra paciente — as duas pagaram a taxa).

    `status == "scheduled"` é `eq`, não `in_`: em `pending_reschedule` o slot é liberado
    de propósito enquanto o paciente escolhe o novo horário, e bloquear ali impediria a
    própria remarcação.

    Devolve `(início, fim, appointment_id)`. A checagem de divergência contra o Calendar
    é separada (`_log_calendar_divergence`) justamente porque esta busca é feita UMA vez
    para o horizonte inteiro de uma varredura, enquanto a divergência precisa ser avaliada
    janela a janela, contra o busy daquele dia.

    Cada query custa ~260 ms. Chamar por dia e por turno numa varredura de 8 semanas
    daria 120 queries (~31 s só de espera), então quem varre busca uma vez e repassa o
    resultado via `supabase_busy` em `get_available_slots`.
    """
    import logging as _log_sb
    _logger_sb = _log_sb.getLogger(__name__)

    from app.database import DOCTOR_IDS, get_supabase
    doctor_id = DOCTOR_IDS.get(doctor_key)
    if not doctor_id:
        # Sem médico identificado não dá para consultar a agenda certa; manter o
        # comportamento atual é melhor que bloquear com dados de outra pessoa.
        return []

    client = await get_supabase()
    result = await (
        client.from_("appointments")
        .select("appointment_id, start_time, end_time")
        .eq("doctor_id", doctor_id)
        .eq("status", "scheduled")
        .lt("start_time", window_end.isoformat())
        .gt("end_time", window_start.isoformat())
        .execute()
    )

    ranges: list[tuple[datetime, datetime, str]] = []
    for row in (result.data or []):
        try:
            bs = datetime.fromisoformat(row["start_time"]).astimezone(TZ)
            be = datetime.fromisoformat(row["end_time"]).astimezone(TZ)
        except (TypeError, ValueError, KeyError):
            _logger_sb.error("SUPABASE_BUSY_BAD_ROW doctor=%s row=%s", doctor_key, row)
            continue
        ranges.append((bs, be, str(row.get("appointment_id") or "")))
    return ranges


def _log_calendar_divergence(
    doctor_key: str,
    supabase_busy: list[tuple[datetime, datetime, str]],
    calendar_busy: list[tuple[datetime, datetime]],
) -> None:
    """Registra as linhas `scheduled` que não têm evento correspondente no Calendar.

    A inconsistência é um bug em si: bloquear em silêncio esconderia o problema até
    alguém rodar uma auditoria na mão ou uma paciente reclamar — que foi exatamente como
    o caso Maria Clara apareceu, tarde demais, com duas pacientes já tendo pago.
    """
    import logging as _log_dv
    _logger_dv = _log_dv.getLogger(__name__)
    for bs, be, appointment_id in supabase_busy:
        if not any(cs < be and ce > bs for cs, ce in calendar_busy):
            _logger_dv.error(
                "CALENDAR_DIVERGENCE doctor=%s appointment_id=%s %s→%s está scheduled no "
                "Supabase mas não tem evento correspondente no Calendar",
                doctor_key, appointment_id,
                bs.strftime("%d/%m/%Y %H:%M"), be.strftime("%H:%M"),
            )


async def get_available_slots(
    calendar_id: str,
    preferred_day: str,
    preferred_shift: str,
    slot_minutes: int = 60,
    doctor_key: str | None = None,
    supabase_busy: list[tuple[datetime, datetime, str]] | None = None,
) -> list[tuple[datetime, str]]:
    """Return list of (slot_start, modality) pairs for available slots.

    `supabase_busy`: faixas já buscadas por quem varre vários dias, para não repetir a
    query (~260 ms) em cada dia e cada turno. Quando None, esta chamada busca as suas.
    """
    target_date = _parse_day(preferred_day)
    if not target_date:
        return []

    weekday = target_date.weekday()
    slot_delta = timedelta(minutes=slot_minutes)

    # Build working windows: use doctor schedule if available, else fall back to shift
    doctor_schedule = _get_doctor_schedule(doctor_key or "", target_date) if doctor_key else DOCTOR_SCHEDULES.get(doctor_key or "", {})
    shift = _normalize_shift(preferred_shift)
    shift_start_h, shift_end_h = SHIFT_HOURS.get(shift, (8, 18))

    # Check for date-specific exception first
    date_key = target_date.isoformat()
    _day_exc = _day_override(doctor_key or "", date_key)
    if _day_exc is not None:
        day_windows_raw = _day_exc  # may be [] (no work that day)
    elif doctor_schedule:
        day_windows_raw = doctor_schedule.get(weekday)
    else:
        day_windows_raw = None

    # Último horário em que um slot pode COMEÇAR, quando um turno foi pedido. None =
    # sem limite ("qualquer" turno, ou médico sem grade cadastrada).
    latest_start_dt: datetime | None = None

    if doctor_schedule or _day_exc is not None:
        if day_windows_raw is None:
            return []  # doctor doesn't work on this day
        if shift in SHIFT_HOURS:
            # Keep only windows that overlap with the requested shift.
            # Compare total minutes, not just the hour, so a window like
            # 7:30-8:30 correctly overlaps an 8:00 shift boundary.
            shift_start_min = shift_start_h * 60
            shift_end_min = shift_end_h * 60
            filtered = [
                entry for entry in day_windows_raw
                if (entry[0] * 60 + entry[1]) < shift_end_min
                and (entry[2] * 60 + entry[3]) > shift_start_min
            ]
            if not filtered:
                return []  # doctor doesn't work this shift on this day
            shift_start_dt = datetime(target_date.year, target_date.month, target_date.day, shift_start_h, 0, tzinfo=TZ)
            shift_end_dt   = datetime(target_date.year, target_date.month, target_date.day, shift_end_h,   0, tzinfo=TZ)
            # Um slot pertence ao turno em que ele COMEÇA. É só o início que precisa
            # ser recortado — é ele que evita o mesmo horário aparecer em dois turnos
            # (uma janela 14h-19h não pode oferecer 18:00 na tarde E na noite).
            #
            # Recortar também o FIM apagava o slot que atravessa a borda: a segunda da
            # Dra. Bruna vai das 16:30 às 18:30, e o 17:30 (17:30→18:30) estourava a
            # tarde, que termina às 18:00, e não cabia na noite, que começava às 18:00
            # com só meia hora de janela. O horário não existia para ninguém.
            latest_start_dt = shift_end_dt
            windows = []
            for entry in filtered:
                ws = datetime(target_date.year, target_date.month, target_date.day, entry[0], entry[1], tzinfo=TZ)
                we = datetime(target_date.year, target_date.month, target_date.day, entry[2], entry[3], tzinfo=TZ)
                ws = max(ws, shift_start_dt)
                if ws < we:
                    windows.append((ws, we, entry[4]))
        else:
            # No specific shift requested ("qualquer"): return every window for
            # the day as-is, with no shift-based filtering or clipping.
            windows = [
                (
                    datetime(target_date.year, target_date.month, target_date.day, entry[0], entry[1], tzinfo=TZ),
                    datetime(target_date.year, target_date.month, target_date.day, entry[2], entry[3], tzinfo=TZ),
                    entry[4],
                )
                for entry in day_windows_raw
            ]
            if not windows:
                return []
    else:
        start_hour, end_hour = shift_start_h, shift_end_h
        windows = [(
            datetime(target_date.year, target_date.month, target_date.day, start_hour, 0, tzinfo=TZ),
            datetime(target_date.year, target_date.month, target_date.day, end_hour, 0, tzinfo=TZ),
            "escolha",
        )]

    # Fetch busy times covering the full span of all windows
    overall_start = min(w[0] for w in windows)
    overall_end = max(w[1] for w in windows)

    import logging as _log2
    _log2.getLogger(__name__).warning(
        "GET_SLOTS_START doctor=%s calendar=%s date=%s windows=%s",
        doctor_key, calendar_id, target_date,
        [(w[0].strftime("%H:%M"), w[1].strftime("%H:%M")) for w in windows],
    )

    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    loop = asyncio.get_running_loop()
    try:
        busy_raw = await loop.run_in_executor(
            None, _get_busy, service, calendar_id, overall_start, overall_end
        )
    except Exception as _e:
        _log2.getLogger(__name__).error("GET_SLOTS_BUSY_ERROR doctor=%s calendar=%s error=%s", doctor_key, calendar_id, _e)
        busy_raw = []

    busy_ranges = []
    for b in busy_raw:
        bs = datetime.fromisoformat(b["start"]).astimezone(TZ)
        be = datetime.fromisoformat(b["end"]).astimezone(TZ)
        # Events shorter than 1 minute (including zero-duration) are treated as 1h
        # so the containing slot is properly blocked.
        if (be - bs).total_seconds() < 60:
            be = bs + timedelta(hours=1)
        busy_ranges.append((bs, be))

    # Cruza com a tabela `appointments`: o Calendar sozinho não vê a consulta cujo
    # evento sumiu, e o slot fantasma é oferecido e vendido de novo.
    if doctor_key:
        try:
            if supabase_busy is None:
                supabase_busy = await fetch_supabase_busy(doctor_key, overall_start, overall_end)
            # Quem varre repassa o horizonte inteiro; só interessa o que cruza ESTA janela.
            in_window = [
                (bs, be, aid) for bs, be, aid in supabase_busy
                if bs < overall_end and be > overall_start
            ]
            _log_calendar_divergence(doctor_key, in_window, busy_ranges)
            busy_ranges.extend((bs, be) for bs, be, _ in in_window)
        except Exception as _e:
            # Fail-open, mesmo tratamento dado a _get_busy: derrubar toda a oferta de
            # horários por uma falha de banco é pior que o risco residual.
            _log2.getLogger(__name__).error(
                "GET_SLOTS_SUPABASE_ERROR doctor=%s error=%s", doctor_key, _e
            )

    min_start = datetime.now(TZ) + timedelta(hours=4)

    # Always advance by 1h so we find every possible starting hour, even for
    # 2h slots (e.g. a 17h start for a 17h–19h block would be missed if we
    # advanced by slot_delta=2h and only checked 14h, 16h, 18h).
    advance = timedelta(hours=1)
    slots: list[tuple[datetime, str]] = []
    for window_start, window_end, modality in windows:
        current = window_start
        while current + slot_delta <= window_end:
            # O slot é do turno em que começa; passou da borda, é do turno seguinte.
            if latest_start_dt is not None and current >= latest_start_dt:
                break
            slot_end = current + slot_delta
            if current >= min_start and not any(current < be and slot_end > bs for bs, be in busy_ranges):
                slots.append((current, modality))
            current += advance

    # Safety net: discard any slot that falls outside the doctor's defined schedule
    # windows (catches edge-cases where doctor_key was missing or mismatched).
    # Uses _get_doctor_schedule so that SCHEDULE_CHANGES are respected.
    if doctor_key and doctor_key in DOCTOR_SCHEDULES:
        validated: list[tuple[datetime, str]] = []
        for slot_dt, mod in slots:
            slot_date_key = slot_dt.date().isoformat()
            day_wins = _day_override(doctor_key, slot_date_key)
            if day_wins is None:
                day_wins = DOCTOR_SCHEDULES[doctor_key].get(slot_dt.weekday(), [])
            slot_min = slot_dt.hour * 60 + slot_dt.minute
            if any(
                (sh * 60 + sm) <= slot_min < (eh * 60 + em)
                for sh, sm, eh, em, _ in day_wins
            ):
                validated.append((slot_dt, mod))
        slots = validated

    slots.sort(key=lambda x: x[0])
    return slots


async def create_event(
    calendar_id: str,
    start: datetime,
    slot_minutes: int,
    patient_name: str,
    doctor_name: str,
    is_minor_first: bool = False,
    session_note: str = "",
    modality: str = "",
    patient_email: str = "",
    patient_number: str = "",
) -> str:
    """Create a Google Calendar event and return the event ID."""
    end = start + timedelta(minutes=slot_minutes)
    description = f"Paciente: {patient_name}\nMédico: {doctor_name}"
    if modality:
        modality_label = "Online" if modality == "online" else "Presencial"
        description += f"\nModalidade: {modality_label}"
    if patient_number:
        number_clean = patient_number.replace("@s.whatsapp.net", "")
        description += f"\nNúmero: {number_clean}"
    if patient_email:
        description += f"\nE-mail: {patient_email}"
    if session_note:
        description += f"\n\n{session_note}"
    elif is_minor_first:
        description += "\n\n1ª hora: conversa com os pais/responsáveis\n2ª hora: consulta com o paciente"

    modality_label = "Online" if modality == "online" else "Presencial"
    summary = f"Consulta — {patient_name} [{modality_label}]"
    if session_note:
        summary += f" ({session_note})"

    event = {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE},
        "end": {"dateTime": end.isoformat(), "timeZone": TIMEZONE},
        "extendedProperties": {"private": {"source": "psique-bot"}},
    }

    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    loop = asyncio.get_running_loop()
    event_id = await loop.run_in_executor(
        None, _create_event, service, calendar_id, event
    )
    return event_id


async def cancel_event(calendar_id: str, event_id: str) -> None:
    """Delete a Google Calendar event."""
    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _cancel_event, service, calendar_id, event_id)


async def update_event(
    calendar_id: str,
    event_id: str,
    new_start: datetime,
    slot_minutes: int,
    patient_name: str,
    doctor_name: str,
    is_minor_first: bool = False,
    modality: str = "",
    patient_email: str = "",
    patient_number: str = "",
    session_note: str = "",
    confirmed: bool = False,
) -> None:
    """Patch an existing Google Calendar event with a new start/end time.

    `confirmed=True` mantém a marca de confirmação (prefixo ✅ + cor verde), que o
    patch do título apagaria."""
    new_end = new_start + timedelta(minutes=slot_minutes)
    description = f"Paciente: {patient_name}\nMédico: {doctor_name}"
    if modality:
        modality_label = "Online" if modality == "online" else "Presencial"
        description += f"\nModalidade: {modality_label}"
    if patient_number:
        number_clean = patient_number.replace("@s.whatsapp.net", "")
        description += f"\nNúmero: {number_clean}"
    if patient_email:
        description += f"\nE-mail: {patient_email}"
    if session_note:
        description += f"\n\n{session_note}"
    elif is_minor_first:
        description += "\n\n1ª hora: conversa com os pais/responsáveis\n2ª hora: consulta com o paciente"

    modality_label = "Online" if modality == "online" else "Presencial"
    new_summary = f"Consulta — {patient_name} [{modality_label}]"
    if session_note:
        new_summary += f" ({session_note})"
    if confirmed:
        new_summary = f"{CONFIRMED_PREFIX}{new_summary}"

    patch = {
        "summary": new_summary,
        "start": {"dateTime": new_start.isoformat(), "timeZone": TIMEZONE},
        "end":   {"dateTime": new_end.isoformat(),   "timeZone": TIMEZONE},
        "description": description,
        "extendedProperties": {"private": {"source": "psique-bot"}},
    }
    if confirmed:
        patch["colorId"] = CONFIRMED_COLOR_ID
    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _update_event, service, calendar_id, event_id, patch)


async def mark_event_confirmed(calendar_id: str, event_id: str) -> None:
    """Marca o evento como confirmado: pinta de verde e prefixa "✅" no título."""
    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _mark_event_confirmed, service, calendar_id, event_id)


def _unmark_event_confirmed(service, calendar_id: str, event_id: str) -> None:
    # Desfaz a marca de confirmado: tira o "✅ " do título (preservando o resto,
    # inclusive edições manuais da clínica) e limpa o colorId para voltar à cor
    # padrão do calendário. Simétrico a _mark_event_confirmed.
    event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    summary = event.get("summary") or ""
    prefix = CONFIRMED_PREFIX.strip()
    if summary.startswith(prefix):
        summary = summary[len(prefix):].lstrip()
    patch = {"summary": summary, "colorId": None}
    service.events().patch(calendarId=calendar_id, eventId=event_id, body=patch).execute()


async def mark_event_unconfirmed(calendar_id: str, event_id: str) -> None:
    """Desfaz a marca de confirmado: remove o "✅" do título e volta a cor ao padrão."""
    creds = _credentials()
    service = build("calendar", "v3", credentials=creds)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _unmark_event_confirmed, service, calendar_id, event_id)
