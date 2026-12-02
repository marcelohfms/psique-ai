"""Deterministic calendar helpers — weekday and relative-day labels in pt-BR.

LLMs make calendar-arithmetic mistakes, so all weekday / hoje-amanhã reasoning
is computed here and injected into prompts as ready-made labels.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Recife")

# How many days ahead the reference calendar block lists (besides today).
REFERENCE_WINDOW_DAYS = 35

_WEEKDAYS_PT = [
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
]


def weekday_pt(d: date) -> str:
    """Portuguese weekday name, e.g. 'terça-feira'."""
    return _WEEKDAYS_PT[d.weekday()]


def relative_label(target: date, today: date) -> str | None:
    """'hoje' / 'amanhã' / 'depois de amanhã' for near dates, else None."""
    delta = (target - today).days
    if delta == 0:
        return "hoje"
    if delta == 1:
        return "amanhã"
    if delta == 2:
        return "depois de amanhã"
    return None


def date_suffix_pt(target: date, today: date) -> str:
    """Parenthetical content: 'amanhã, quinta-feira' or just 'quinta-feira'."""
    rel = relative_label(target, today)
    wd = weekday_pt(target)
    return f"{rel}, {wd}" if rel else wd


def format_date_pt(target: date, today: date) -> str:
    """'25/06 (amanhã, quinta-feira)' or '10/07 (sexta-feira)'."""
    return f"{target.strftime('%d/%m')} ({date_suffix_pt(target, today)})"


def build_date_reference(now: datetime) -> str:
    """Reference block: current datetime header + a row per day for the next
    REFERENCE_WINDOW_DAYS days, each pre-labelled with its weekday."""
    if now.tzinfo is None:
        raise ValueError("build_date_reference requires a timezone-aware datetime")
    today = now.date()
    lines = [
        f"Data e hora atual (America/Recife): "
        f"{now.strftime('%d/%m/%Y %H:%M')} ({weekday_pt(today)}).",
        "",
        "CALENDÁRIO DE REFERÊNCIA — use SEMPRE estes rótulos prontos. NUNCA calcule",
        "dia da semana nem hoje/amanhã por conta própria:",
    ]
    for i in range(REFERENCE_WINDOW_DAYS + 1):
        d = today + timedelta(days=i)
        if i == 0:
            prefix = "hoje   = "
        elif i == 1:
            prefix = "amanhã = "
        else:
            prefix = " " * 9
        lines.append(f"  {prefix}{d.strftime('%d/%m')} ({weekday_pt(d)})")
    return "\n".join(lines)


def compute_age(birth_date: str | None, today: date) -> int | None:
    """Idade em anos completos em `today`, a partir de uma data de nascimento.

    Aceita os mesmos formatos bagunçados que o cadastro recebe (dd/mm/aaaa,
    ddmmaaaa, ISO, etc.) porque reusa o parser do schema. Retorna None quando a
    data é impossível de interpretar.

    A idade é calculada aqui, no código, e injetada no prompt como fato pronto.
    LLMs erram conta de calendário: a Eva já tratou uma paciente de 18 anos como
    menor de idade duas vezes (Emilly, 5581984503756, 15 e 20/10/2026) porque
    recalculava a idade a partir da data de nascimento e errava."""
    if not birth_date:
        return None
    from app.graph.schemas import _parse_birth_date

    parsed = _parse_birth_date(birth_date.strip()) if isinstance(birth_date, str) else None
    if not parsed:
        return None
    bd = datetime.strptime(parsed, "%d/%m/%Y").date()
    return today.year - bd.year - ((today.month, today.day) < (bd.month, bd.day))


# Palavras relativas que a Eva (LLM) às vezes cola numa data errada. Mantém a
# forma canônica acentuada para a reescrita.
_REL_WORDS = {
    "hoje": 0,
    "amanhã": 1,
    "amanha": 1,
    "depois de amanhã": 2,
    "depois de amanha": 2,
}
_REL_CANONICAL = {0: "hoje", 1: "amanhã", 2: "depois de amanhã"}

# Alternância ordenada do mais longo para o mais curto, senão "amanhã" casaria
# dentro de "depois de amanhã".
_REL_ALT = r"depois de amanh[ãa]|amanh[ãa]|hoje"
_DATE_RE = r"\d{1,2}/\d{1,2}(?:/\d{2,4})?"

# Palavra relativa logo ANTES da data ("hoje, 03/12", "hoje dia 03/12") …
_WORD_THEN_DATE = re.compile(
    rf"(?P<word>{_REL_ALT})(?P<sep>[\s,]{{0,3}}(?:de\s+|dia\s+)?)(?P<date>{_DATE_RE})",
    re.IGNORECASE,
)
# … e a ordem inversa, data e então a palavra entre parêntese/vírgula ("03/12 (hoje")
_DATE_THEN_WORD = re.compile(
    rf"(?P<date>{_DATE_RE})(?P<sep>\s*[\(,]\s*)(?P<word>{_REL_ALT})",
    re.IGNORECASE,
)


def _resolve_near_date(token: str, today: date) -> date | None:
    """dd/mm[/aaaa] → date, escolhendo o ano que deixa a data mais perto de hoje.

    Sem ano, testa ano-1/ano/ano+1 e fica com o de menor distância (resolve a
    virada de ano: 01/01 quando hoje é 31/12). Retorna None se for impossível
    (ex.: 31/02)."""
    parts = token.split("/")
    try:
        d, m = int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None
    if len(parts) == 3:
        y = int(parts[2])
        if y < 100:
            y += 2000
        try:
            return date(y, m, d)
        except ValueError:
            return None
    best: date | None = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            cand = date(y, m, d)
        except ValueError:
            continue
        if best is None or abs((cand - today).days) < abs((best - today).days):
            best = cand
    return best


def _match_case(canonical: str, original: str) -> str:
    """Aplica a capitalização inicial de `original` (ex.: 'Hoje') ao canônico."""
    if original[:1].isupper():
        return canonical[:1].upper() + canonical[1:]
    return canonical


def correct_relative_day_words(text: str, today: date) -> tuple[str, bool]:
    """Conserta 'hoje'/'amanhã'/'depois de amanhã' que contradizem a data colada.

    A Eva já recebe o rótulo certo pronto no prompt, mas às vezes espelha a
    palavra errada que o paciente usou ("hoje, 03/12" quando 03/12 é amanhã —
    caso Sandra, 5581981963813, 02/12/2026). Este guard determinístico lê a data
    adjacente, calcula o rótulo relativo correto e troca só a palavra.

    Age apenas quando a data cai na janela 0–2 dias (hoje/amanhã/depois de
    amanhã), onde existe uma substituição de palavra única e segura; datas mais
    distantes ou palavras sem data ao lado ficam intactas. Devolve (texto,
    houve_correção)."""
    changed = False

    def _sub(match: re.Match) -> str:
        nonlocal changed
        word = match.group("word")
        target = _resolve_near_date(match.group("date"), today)
        if target is None:
            return match.group(0)
        correct_delta = (target - today).days
        if correct_delta not in _REL_CANONICAL:
            return match.group(0)  # fora da janela → sem reescrita segura
        current_delta = _REL_WORDS.get(word.lower())
        if current_delta == correct_delta:
            return match.group(0)  # já consistente
        changed = True
        fixed_word = _match_case(_REL_CANONICAL[correct_delta], word)
        return match.group(0).replace(word, fixed_word, 1)

    out = _WORD_THEN_DATE.sub(_sub, text)
    out = _DATE_THEN_WORD.sub(_sub, out)
    return out, changed


def is_born_confirmed(start: datetime, now: datetime) -> bool:
    """True quando a consulta está a 1 dia ou menos — véspera ou mesmo dia —
    no momento em que ganha o horário. Datas no passado retornam False (não são
    véspera nem mesmo dia). Ambos os argumentos devem ser timezone-aware; a
    comparação é feita pela data real de Recife."""
    days_ahead = (start.astimezone(TZ).date() - now.astimezone(TZ).date()).days
    return 0 <= days_ahead <= 1
