# Bloqueio de agenda pelo painel (atendente) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Permitir que a atendente bloqueie e libere a agenda dos médicos pelo painel, sem deploy, com os feriados bloqueando sozinhos todo ano, tudo visível no Google Calendar.

**Architecture:** As exceções por data saem do código e viram uma tabela no Supabase, a fonte única, lida por uma camada de cache síncrona. Uma função só (`effective_override`) alimenta todas as regras de grade da Eva. O painel chama endpoints `/admin/panel/schedule/*` na Eva, que gravam na tabela e mexem no Calendar. Feriados são linhas materializadas por uma rotina do agendador.

**Tech Stack:** Python, FastAPI, Supabase (`supabase==2.28.2`), Google Calendar API, Jinja2, pacote `holidays`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-01-bloqueio-agenda-painel-design.md`

## Global Constraints

- Português do Brasil em todo texto voltado ao usuário (mensagens, labels, notas). Frases curtas, sem travessão.
- `grid_violation` é síncrona: a leitura das exceções NÃO pode fazer I/O (await). Lê só o cache em memória.
- O painel (`dashboard/`) não importa `app.*` e não acessa o Google Calendar. Ele fala com a Eva por `eva_client.post()` e lê o Supabase direto para listagens.
- Precedência de origem por (médico, data): `panel` > `holiday` > `code` > grade semanal.
- Bloqueio só subtrai disponibilidade. A única exceção é reabrir um feriado, que grava a grade normal (nunca estende além dela).
- Nunca bloquear em cima de consulta já marcada: pular o horário e devolver a lista do que foi pulado.
- Rotinas do agendador rodam como subprocesso `python -m scripts.<módulo>` e devem ser idempotentes.
- Tudo numa git worktree (`.worktrees/<branch>`), nunca na `main`. `uv run pytest --tb=short` passando.

## Review Focus

- `date_to` antes de `date_from`, ou faixa com "horários específicos" (que é só um dia): o endpoint rejeita com 400. → Task 5.
- `scope = hours` com lista vazia, ou horas que não existem na grade daquele dia: validar e ignorar horas inexistentes sem quebrar. → Task 5.
- Supabase indisponível na carga inicial do cache: a Eva serve o último cache conhecido, e no primeiro boot sem cache trata como "sem exceções" e loga, sem derrubar atendimento. → Task 1.
- Bloqueio de uma hora do meio parte a janela em duas, e o bloco de 2h do Dr. Júlio (`merge_adjacent_windows`/`estoura_expediente`) precisa continuar correto sobre as janelas partidas. → Task 2.
- Rotina de feriados rodando de novo não duplica linha nem evento no Calendar. → Task 4.

---

### Task 1: Tabela e camada de dados `schedule_overrides`

**Files:**
- Create: `app/schedule_overrides.py`
- Create: `supabase/migrations/2026-12-01_schedule_overrides.sql` (ou o local que o projeto usa para SQL; senão, SQL no corpo do PR)
- Test: `tests/test_schedule_overrides.py`

**Interfaces:**
- Produces:
  - `Window = tuple[int, int, int, int, str]`
  - `SOURCE_PRIORITY = {"panel": 3, "holiday": 2, "code": 1}`
  - `async def refresh_cache() -> None` — lê todas as linhas e popula `_CACHE`.
  - `async def start_refresh_loop(interval_s: int = 60) -> None` — laço que dá `refresh_cache()` a cada `interval_s`. Necessário porque a rotina de feriados e a migração rodam como SUBPROCESSO (processo separado do web): a invalidação na escrita só vale para escritas do próprio processo web (endpoints de bloquear/liberar), então o processo web precisa do refresh periódico para ver as linhas vindas de fora.
  - `def effective_override(doctor_key: str, date_str: str) -> list[Window] | None` — síncrona; janelas da linha de maior prioridade para a data, ou `None` se não há linha.
  - `def effective_overrides(doctor_key: str) -> dict[str, list[Window]]` — síncrona; date_str → janelas escolhidas, para todas as datas com linha.
  - `async def add_row(doctor_key: str, d: date, windows: list[Window], source: str, note: str, calendar_event_ids: list[str] | None, created_by: str) -> str` — insere e dá refresh; devolve o `id`.
  - `async def delete_row(row_id: str) -> dict | None` — apaga, dá refresh, devolve a linha apagada (para pegar `calendar_event_ids`).
  - `async def list_rows(sources: tuple[str, ...], through: date | None = None) -> list[dict]` — para listagens.

Tabela `schedule_overrides`: `id uuid pk default`, `doctor_key text`, `date date`, `windows jsonb`, `source text`, `note text`, `calendar_event_ids jsonb`, `created_by text`, `created_at timestamptz default now()`. Índice por `(doctor_key, date)`.

- [ ] **Step 1: Escrever os testes que falham** em `tests/test_schedule_overrides.py`:
  - `test_effective_override_picks_highest_priority`: com `_CACHE` populado à mão com uma linha `code` e uma `panel` na mesma data, `effective_override` devolve as janelas da `panel`.
  - `test_effective_override_none_when_no_row`: data sem linha devolve `None`.
  - `test_effective_override_holiday_beats_code`: `holiday` vence `code`.
  - `test_effective_overrides_maps_all_dates`: devolve um dict com a janela escolhida por data.
  - `test_refresh_cache_survives_supabase_error`: `get_supabase` lançando exceção deixa o cache anterior intacto (ou vazio no primeiro boot) e não propaga. (Review Focus: Supabase fora.)

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest tests/test_schedule_overrides.py -v`. Expected: FAIL (módulo/função inexistente).

- [ ] **Step 3: Implementar `app/schedule_overrides.py`.** Cache `_CACHE: dict[str, dict[str, list[tuple[str, list[Window]]]]]` (médico → data → lista de (source, windows)). `effective_override` escolhe por `SOURCE_PRIORITY`. Usar `from app.supabase_client import get_supabase`; `refresh_cache` em try/except que loga e preserva o cache. Parse/serialização das tuplas de janela via listas no jsonb.

- [ ] **Step 4: Rodar e ver passar.** Run: `uv run pytest tests/test_schedule_overrides.py -v`. Expected: PASS.

- [ ] **Step 5: Criar a tabela no Supabase** (rodar o SQL no projeto), chamar `refresh_cache()` no startup da Eva e subir `start_refresh_loop()` como task de background no lifespan de `app/main.py`, junto das outras inicializações.

- [ ] **Step 6: Commit.** `git add app/schedule_overrides.py tests/test_schedule_overrides.py supabase/ app/main.py && git commit -m "feat(agenda): tabela schedule_overrides e cache de exceções"`

---

### Task 2: Subtração de janelas

**Files:**
- Modify: `app/google_calendar.py` (perto de `merge_adjacent_windows`)
- Test: `tests/test_schedule_block_logic.py`

**Interfaces:**
- Consumes: `Window` (Task 1).
- Produces: `def subtract_windows(windows: list[Window], scope: str, hours: list[int] | None) -> list[Window]` — `scope` em `{"full_day","morning","afternoon","hours"}`. `full_day` → `[]`; `morning` remove o que termina até 12h; `afternoon` remove o que começa a partir das 12h; `hours` recorta aquelas horas cheias, podendo partir uma janela em duas. Modalidade preservada em cada janela resultante.

- [ ] **Step 1: Escrever os testes que falham** em `tests/test_schedule_block_logic.py`:
  - `test_full_day_blocks_everything`: devolve `[]`.
  - `test_morning_keeps_afternoon`: janela manhã+tarde vira só tarde.
  - `test_afternoon_keeps_morning`: o inverso.
  - `test_hours_splits_window`: bloquear 11h numa janela 9–12 devolve 9–11 e... (11h cheia some) resultando em 9–11; bloquear 10h numa janela 9–12 parte em 9–10 e 11–12.
  - `test_hours_split_preserves_julio_2h_fit`: depois de partir a janela, `merge_adjacent_windows` + a regra `estoura_expediente` continuam corretas para um bloco de 2h (Review Focus). Montar o caso e checar via `grid_violation` numa data com a linha mockada, ou testar a composição das janelas resultantes.

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest tests/test_schedule_block_logic.py -v`. Expected: FAIL.

- [ ] **Step 3: Implementar `subtract_windows`** em `app/google_calendar.py`.

- [ ] **Step 4: Rodar e ver passar.** Run: `uv run pytest tests/test_schedule_block_logic.py -v`. Expected: PASS.

- [ ] **Step 5: Commit.** `git commit -am "feat(agenda): subtração de janelas por alcance"`

---

### Task 3: `effective_override` nas regras de grade

**Files:**
- Modify: `app/google_calendar.py` (`grid_violation` ~154, `get_available_slots` ~787, `format_doctor_days_summary` ~344, a função de resumo ~208)
- Modify: `app/graph/tools.py` (~2658, caminho de remarcação)
- Test: `tests/test_calendar.py` (ou onde esses já são testados)

**Interfaces:**
- Consumes: `effective_override`, `effective_overrides` (Task 1).
- Produces: todos os pontos de leitura passam a obter a exceção de uma data por `schedule_overrides.effective_override(doctor, date_key)` (import tardio, como já se faz no projeto), em vez de `SCHEDULE_EXCEPTIONS.get(...)`. O dicionário `SCHEDULE_EXCEPTIONS` continua existindo por ora (removido na Task 6); nesta task a leitura passa a considerar `effective_override` ANTES do dicionário, ou o dicionário é espelhado no cache. Decisão de quem implementa: o mais limpo é o cache já conter as linhas `code` (via Task 6) e os read-sites lerem só `effective_override`; enquanto a migração não rodou, manter o fallback ao dicionário. Documentar a escolha no código.

- [ ] **Step 1: Escrever os testes que falham** em `tests/test_calendar.py`:
  - `test_grid_violation_respects_db_block`: com `effective_override` devolvendo `[]` para a data (monkeypatch/cache), `grid_violation` devolve `dia_bloqueado`.
  - `test_grid_violation_respects_partial_db_block`: janela parcial via override gera `fora_da_excecao` fora dela.
  - `test_get_available_slots_hides_blocked`: `get_available_slots` não oferece horário coberto por override `[]`.
  - `test_existing_exceptions_still_hold`: um caso que hoje passa pelo dicionário continua igual lendo pelo cache.

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest tests/test_calendar.py -v`. Expected: FAIL.

- [ ] **Step 3: Refatorar os read-sites** para `effective_override`/`effective_overrides`. Nos pontos que hoje fazem `if date_key in exc_map:` trocar por `wins = effective_override(doctor, date_key)` e ramificar em `wins is not None`. Nos resumos, iterar `effective_overrides(doctor)`.

- [ ] **Step 4: Rodar a suíte toda.** Run: `uv run pytest --tb=short`. Expected: PASS (nada de regressão).

- [ ] **Step 5: Commit.** `git commit -am "refactor(agenda): regras de grade leem schedule_overrides"`

---

### Task 4: Feriados (biblioteca + rotina de materialização)

**Files:**
- Create: `app/holidays_pe.py`
- Create: `scripts/materialize_holiday_blocks.py`
- Modify: `pyproject.toml` (dep `holidays`), `app/scheduler.py` (nova `Job`)
- Test: `tests/test_holidays_pe.py`, `tests/test_materialize_holiday_blocks.py`

**Interfaces:**
- Consumes: `add_row`, `list_rows` (Task 1); `_create_event`, `_credentials`, `TIMEZONE`, grade dos médicos (`app/google_calendar.py`).
- Produces:
  - `def is_holiday(d: date) -> str | None` — nome do feriado ou `None`. Usa `holidays.Brazil(subdiv="PE")` mais uma lista fixa municipal de Recife (`MUNICIPAL_RECIFE`, ex.: Nossa Senhora do Carmo 16/07), conferida contra as entradas de feriado já existentes no `SCHEDULE_EXCEPTIONS`.
  - `def holidays_in_range(start: date, end: date) -> dict[date, str]`.
  - `scripts/materialize_holiday_blocks.py`: `async def main()` — para cada feriado no horizonte (ex.: 18 meses) e cada médico, garante uma linha `source="holiday"`, `windows=[]`, `note=<nome>`, `created_by="scheduler"` (não duplica se já existe), e cria os eventos "🔒 Bloqueado" no Calendar pulando horário ocupado e evento já criado.

- [ ] **Step 1: Escrever os testes que falham:**
  - `tests/test_holidays_pe.py`: `test_fixed_holiday` (Natal 25/12), `test_moveable_holiday` (Sexta-feira Santa num ano conhecido), `test_municipal_recife` (16/07), `test_non_holiday_returns_none`.
  - `tests/test_materialize_holiday_blocks.py`: `test_creates_rows_and_events` (Supabase e Calendar mockados), `test_idempotent_no_duplicates` (rodar duas vezes não duplica linha nem evento — Review Focus), `test_skips_occupied_slot`.

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest tests/test_holidays_pe.py tests/test_materialize_holiday_blocks.py -v`. Expected: FAIL.

- [ ] **Step 3: Adicionar a dep `holidays`** (pinar versão recente) e implementar `app/holidays_pe.py`.

- [ ] **Step 4: Implementar `scripts/materialize_holiday_blocks.py`** e registrar a `Job` em `app/scheduler.py` (ex.: `At(3, grace_hours=12)`, diária; idempotente, então sem trava de evento obrigatória).

- [ ] **Step 5: Rodar e ver passar.** Run: `uv run pytest tests/test_holidays_pe.py tests/test_materialize_holiday_blocks.py -v`. Expected: PASS.

- [ ] **Step 6: Commit.** `git commit -am "feat(agenda): feriados automáticos materializados na tabela"`

---

### Task 5: Handlers e endpoints de bloquear/liberar (Eva)

**Files:**
- Create: `app/panel_schedule.py`
- Modify: `app/main.py` (dois endpoints)
- Test: `tests/test_panel_schedule.py`

**Interfaces:**
- Consumes: `effective_override` (ignorando `panel` para compor), `subtract_windows` (Task 2), `add_row`/`delete_row` (Task 1), `_create_event`/`_cancel_event`/`_credentials` e a grade (Task 3/`app/google_calendar.py`), `panel_booking.PanelInputError`.
- Produces:
  - `async def handle_block(body: dict) -> tuple[int, dict]` — body: `{doctor, date_from, date_to, scope, hours?, reopen_holiday?}`. Valida (`date_to >= date_from`; `scope=hours` exige um dia só e ao menos uma hora válida). Para cada dia: janelas base = `effective_override` ignorando `panel`, senão grade; `reopen_holiday=true` grava a grade normal; senão `subtract_windows`. Lista eventos do dia no Calendar e pula horário com consulta; cria eventos "🔒 Bloqueado" nos horários retirados; chama `add_row` com `source="panel"` e os ids. Devolve `(200, {ok, blocks:[...], skipped:[{date,hour}...]})`.
  - `async def handle_unblock(body: dict) -> tuple[int, dict]` — body `{id}`. `delete_row` → apaga os eventos por `calendar_event_ids` (`_cancel_event`). Devolve `(200, {ok})`.
- Endpoints em `app/main.py`, espelhando o padrão existente:
  - `POST /admin/panel/schedule/block` → `_check_admin_secret` + `_run_panel(panel_schedule.handle_block, request)`.
  - `POST /admin/panel/schedule/unblock` → idem com `handle_unblock`.

- [ ] **Step 1: Escrever os testes que falham** em `tests/test_panel_schedule.py` (Supabase e Calendar mockados):
  - `test_block_full_day_creates_row_and_events`.
  - `test_block_skips_occupied_slot`: horário com consulta não vira evento e volta em `skipped` (anti-goal).
  - `test_block_range_expands_days`.
  - `test_block_rejects_date_to_before_from`: `PanelInputError` (Review Focus).
  - `test_block_hours_requires_single_day_and_valid_hours` (Review Focus).
  - `test_unblock_deletes_row_and_events`.
  - `test_reopen_holiday_writes_grade_windows`.

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest tests/test_panel_schedule.py -v`. Expected: FAIL.

- [ ] **Step 3: Implementar `app/panel_schedule.py`.**

- [ ] **Step 4: Ligar os endpoints em `app/main.py`.**

- [ ] **Step 5: Rodar e ver passar.** Run: `uv run pytest tests/test_panel_schedule.py -v`. Expected: PASS.

- [ ] **Step 6: Commit.** `git commit -am "feat(agenda): endpoints de bloquear e liberar pelo painel"`

---

### Task 6: Migração e remoção do `SCHEDULE_EXCEPTIONS`

**Files:**
- Create: `scripts/migrate_schedule_exceptions.py`
- Modify: `app/google_calendar.py` (remover o dicionário e o fallback da Task 3)
- Test: `tests/test_migrate_schedule_exceptions.py`

**Interfaces:**
- Consumes: `SCHEDULE_EXCEPTIONS` (antes de remover), `is_holiday` (Task 4), `add_row` (Task 1).
- Produces: `scripts/migrate_schedule_exceptions.py` grava uma linha `source="code"` por (médico, data) do dicionário, PULANDO as datas que `is_holiday` reconhece (os feriados vêm da Task 4), `created_by="migration"`, `note` do comentário quando dá.

- [ ] **Step 1: Escrever o teste que falha** em `tests/test_migrate_schedule_exceptions.py`:
  - `test_migration_fidelity`: depois de migrar (Supabase mockado em memória) e popular o cache, `effective_overrides(doctor)` devolve, para as datas não-feriado, o mesmo mapa que o `SCHEDULE_EXCEPTIONS` devolvia.
  - `test_migration_skips_holidays`: datas de feriado do dicionário não viram linha `code`.

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest tests/test_migrate_schedule_exceptions.py -v`. Expected: FAIL.

- [ ] **Step 3: Implementar o script de migração.**

- [ ] **Step 4: Rodar o script contra o Supabase real** (uma vez), conferir as linhas, e então remover `SCHEDULE_EXCEPTIONS` e o fallback a ele em `app/google_calendar.py`.

- [ ] **Step 5: Rodar a suíte toda.** Run: `uv run pytest --tb=short`. Expected: PASS.

- [ ] **Step 6: Commit.** `git commit -am "chore(agenda): migra SCHEDULE_EXCEPTIONS para a tabela e remove do código"`

---

### Task 7: Tela do painel

**Files:**
- Create: `dashboard/templates/agenda.html`
- Modify: `dashboard/main.py` (rota GET `/agenda` + endpoints POST), `dashboard/templates/base.html` (link no menu)
- Test: `tests/test_main_agenda.py` em `dashboard/tests/`

**Interfaces:**
- Consumes: `eva_client.post` (para block/unblock), `get_supabase` (para listar a tabela `schedule_overrides`).
- Produces:
  - `GET /agenda` — página com o formulário (médico, De/Até, alcance, horas quando um dia só) e duas listas lidas do Supabase: bloqueios `panel` e feriados `holiday` chegando, cada feriado com botão de reabrir por médico.
  - `POST /api/agenda/block` (body Pydantic `BlockBody`) → `eva_client.post("/admin/panel/schedule/block", body)`; repassa `skipped` para a tela.
  - `POST /api/agenda/unblock` (body `{id}`) → `eva_client.post("/admin/panel/schedule/unblock", ...)`.
  - Tratar `EvaUnavailable`/`EvaTimeout` como as outras rotas do painel já fazem.

- [ ] **Step 1: Escrever os testes que falham** em `dashboard/tests/test_main_agenda.py` (com `eva_client` e Supabase mockados, seguindo `test_main_*` existentes):
  - `test_agenda_page_lists_blocks_and_holidays`.
  - `test_block_calls_eva_and_returns_skipped`.
  - `test_unblock_calls_eva`.
  - `test_eva_unavailable_surfaces_error`.

- [ ] **Step 2: Rodar e ver falhar.** Run: `uv run pytest dashboard/tests/test_main_agenda.py -v`. Expected: FAIL.

- [ ] **Step 3: Implementar a rota, os endpoints e o template.** Seguir o padrão de `/retornos` (GET renderiza, POST usa BaseModel) e de `attendant_routes` para a chamada à Eva.

- [ ] **Step 4: Rodar e ver passar.** Run: `uv run pytest dashboard/tests/test_main_agenda.py -v`. Expected: PASS.

- [ ] **Step 5: Commit.** `git commit -am "feat(painel): tela de bloqueio de agenda"`

---

## Ordem e dependências

Task 1 → Task 2 → Task 3 → Task 4 e Task 5 (ambas dependem de 1/2/3) → Task 6 (depende de 1 e 4) → Task 7 (depende de 1 e 5). Tasks 4 e 5 podem ser feitas em paralelo depois da 3.
