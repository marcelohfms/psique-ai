# Calendário de bloqueio de agenda no painel — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Transformar a tela `/agenda` num calendário estilo Google Calendar (Mês + Semana) com disponibilidade ao vivo (livre/ocupado/bloqueado), seletor de mês/ano, menu de ação por slot e seleção múltipla, e tornar os bloqueios já existentes (origem `code`) visíveis e editáveis.

**Architecture:** A Eva (dona da grade e do Calendar) ganha endpoints que entregam o status por dia (mês) e por hora (semana), lendo `effective_override` (cache) e o Google Calendar. O bloqueio em lote reaproveita a composição numa linha `panel` por dia. O painel reescreve `/agenda` como calendário (CSS+JS no template, padrão `retornos.html`), consumindo esses endpoints via `eva_client`. O dicionário `SCHEDULE_EXCEPTIONS` é removido (migração já rodou em produção), deixando a tabela como fonte única.

**Tech Stack:** FastAPI, Supabase, Google Calendar API, Jinja2 + Tailwind/CSS + JS vanilla, pytest.

**Spec:** `docs/superpowers/specs/2026-12-01-calendario-agenda-painel-design.md`

## Global Constraints

- Português do Brasil em todo texto de usuário; sem travessão.
- `grid_violation` e a leitura de exceções são síncronas, sem I/O (só cache). Endpoints novos podem ser async e ler o Calendar.
- Painel (`dashboard/`) não importa `app.*`; fala com a Eva por `eva_client.post`/`get` e lê Supabase direto.
- Cores de status DETERMINÍSTICAS: livre=verde (`#15803d`/bg `#dcfce7`), ocupado=azul (`#1d4ed8`/bg `#dbeafe`), bloqueado=vermelho (`#b91c1c`/bg `#fee2e2`), feriado=âmbar (`#c2410c`/bg `#ffedd5`), fora da grade=cinza hachurado, selecionado=roxo (`--color-primary #6d5b8f`). Chrome (cabeçalho, abas, botões) em roxo Psique, Fira Sans.
- Ícones em SVG (Heroicons/Lucide inline), nunca emoji. Flat (sem sombra pesada), transições 150ms, `cursor:pointer` no clicável, contraste ≥ 4.5:1, foco de teclado visível, `prefers-reduced-motion` respeitado.
- "Hoje" e limites de data em `America/Recife`.
- Bloqueio só subtrai; `code` aditivo aparece e pode ser removido, nunca criado pelo painel.
- Worktree, nunca main. `uv run pytest` (app) e a suíte do dashboard verdes.

## Review Focus

- Semana num dia que o médico não atende: devolve dia sem slots (fora da grade), não erro. → Task 3.
- Consulta de 2h marca as duas horas como `busy` (sobreposição correta). → Task 3.
- Remover uma linha `code` aditiva reverte o dia à grade (semântica de "remover exceção", não "liberar"); o texto do menu é neutro. → Task 4/Task 5.
- Lote onde um item cai em cima de consulta: aquele horário vai para `skipped`, os demais são aplicados. → Task 4.
- Depois do cutover, nada mais lê `SCHEDULE_EXCEPTIONS` (grep limpo). → Task 1.

---

### Task 1: Cutover — remover SCHEDULE_EXCEPTIONS e o fallback

**Files:**
- Modify: `app/google_calendar.py` (remover `SCHEDULE_EXCEPTIONS`, `_merged_exceptions` e o fallback em `_day_override`; ler só `schedule_overrides`)
- Delete: `scripts/migrate_schedule_exceptions.py`, `tests/test_migrate_schedule_exceptions.py`
- Test: `tests/test_calendar.py`, `tests/test_schedule_overrides.py`

**Interfaces:**
- `_day_override(doctor, date_key)` passa a retornar `schedule_overrides.effective_override(doctor, date_key)` direto (None = sem exceção → grade). `_merged_exceptions(doctor)` passa a retornar `effective_overrides(doctor)`.

- [ ] **Step 1: Atualizar os testes** que semeavam via `SCHEDULE_EXCEPTIONS` para semear o cache/tabela de `schedule_overrides`; o teste `test_existing_exceptions_still_hold` vira "lê da tabela". Rode e veja falhar o que depende do dict.
- [ ] **Step 2: Rodar** `uv run pytest tests/test_calendar.py tests/test_schedule_overrides.py -v` — esperado: FAIL nos que ainda referenciam o dict.
- [ ] **Step 3: Remover** `SCHEDULE_EXCEPTIONS`, `_merged_exceptions` e o ramo de fallback; apontar as leituras para `effective_override`/`effective_overrides`. Apagar o script de migração e seu teste. `grep -rn SCHEDULE_EXCEPTIONS app/ scripts/ tests/` deve voltar vazio.
- [ ] **Step 4: Rodar** a suíte completa `uv run pytest --tb=short` — esperado: PASS.
- [ ] **Step 5: Commit.** `git commit -am "refactor(agenda): fonte única na tabela, remove SCHEDULE_EXCEPTIONS"`

---

### Task 2: Endpoint de resumo do mês

**Files:**
- Modify: `app/panel_schedule.py` (função `month_status`), `app/main.py` (endpoint)
- Test: `tests/test_panel_schedule.py`

**Interfaces:**
- Consumes: `schedule_overrides.effective_override`, a grade (`_get_doctor_schedule`/`DOCTOR_SCHEDULES`), `subtract`/comparação de janelas de `google_calendar`.
- Produces: `async def month_status(doctor, year, month) -> list[dict]` → por dia com exceção: `{date, kind, id}` onde `kind ∈ {"dia_bloqueado","bloqueio_parcial","feriado","horario_extra"}`. `kind` vem de comparar as janelas efetivas com a grade do dia (vazio=dia_bloqueado; subconjunto=bloqueio_parcial; inclui hora fora da grade=horario_extra; `source="holiday"`=feriado). Dias sem exceção não entram.
- Endpoint `GET /admin/panel/schedule/month` (query doctor/year/month, `_check_admin_secret`), devolve a lista.

- [ ] **Step 1: Testes** em `tests/test_panel_schedule.py`: `test_month_status_classifies_kinds` (um dia vazio→dia_bloqueado; parcial→bloqueio_parcial; holiday→feriado; janela que estende a grade→horario_extra), cache mockado.
- [ ] **Step 2: Rodar** `uv run pytest tests/test_panel_schedule.py -k month -v` — FAIL.
- [ ] **Step 3: Implementar** `month_status` e o endpoint.
- [ ] **Step 4: Rodar** — PASS.
- [ ] **Step 5: Commit.** `git commit -am "feat(agenda): endpoint de resumo do mês"`

---

### Task 3: Endpoint de disponibilidade da semana

**Files:**
- Modify: `app/panel_schedule.py` (função `week_availability`), `app/main.py` (endpoint)
- Test: `tests/test_panel_schedule.py`

**Interfaces:**
- Consumes: grade do dia; `effective_override`; busy do Calendar (reutilizar o helper de busy usado em `panel_booking` — `_calendar_busy`/`_get_busy` — ou o `_day_events` de `panel_schedule`).
- Produces: `async def week_availability(doctor, start_date) -> dict` → por dia (7) uma lista dos slots da grade daquele dia com `{hour, status, id?}`, `status ∈ {"free","busy","blocked"}`. Dias/horas fora da grade não entram (o painel desenha hachurado). `blocked` carrega o `id` da linha quando vier de uma linha `panel`/`code`.
- Endpoint `GET /admin/panel/schedule/week` (query doctor/start, `_check_admin_secret`).

- [ ] **Step 1: Testes**: `test_week_availability_marks_free_busy_blocked` (hora livre=free; consulta no Calendar=busy, inclusive consulta de 2h marcando 2 horas; override=blocked com id); `test_week_day_off_has_no_slots`. Calendar e cache mockados.
- [ ] **Step 2: Rodar** `uv run pytest tests/test_panel_schedule.py -k week -v` — FAIL.
- [ ] **Step 3: Implementar** `week_availability` e o endpoint.
- [ ] **Step 4: Rodar** — PASS.
- [ ] **Step 5: Commit.** `git commit -am "feat(agenda): endpoint de disponibilidade da semana"`

---

### Task 4: Bloqueio em lote

**Files:**
- Modify: `app/panel_schedule.py` (`handle_block` aceita lista), `app/main.py` (se necessário)
- Test: `tests/test_panel_schedule.py`

**Interfaces:**
- `handle_block(body)` passa a aceitar, além do formato atual, `{"items": [{date, scope, hours?}...], doctor}`. Aplica item a item reusando a composição numa linha `panel` por dia; devolve `{"ok", "blocks":[...], "skipped":[...]}` agregando os horários pulados por consulta. O formato de item único atual continua válido (retrocompatível).

- [ ] **Step 1: Testes**: `test_block_bulk_applies_all_items`; `test_block_bulk_skips_consulta_keeps_rest` (um item cai em consulta → vai para skipped, os outros aplicam); formato de item único segue passando.
- [ ] **Step 2: Rodar** `uv run pytest tests/test_panel_schedule.py -k bulk -v` — FAIL.
- [ ] **Step 3: Implementar** o suporte a lista em `handle_block`.
- [ ] **Step 4: Rodar** a suíte de `test_panel_schedule.py` — PASS.
- [ ] **Step 5: Commit.** `git commit -am "feat(agenda): bloqueio em lote de horários e dias"`

---

### Task 5: Tela de calendário no painel

**Files:**
- Rewrite: `dashboard/templates/agenda.html`
- Modify: `dashboard/main.py` (rotas `/agenda`, `/api/agenda/*`), `dashboard/eva_client.py` (adicionar `get` se faltar)
- Test: `dashboard/tests/test_main_agenda.py`

**Interfaces:**
- Consumes: endpoints `month`, `week`, `block` (lote), `unblock` via `eva_client`.
- Produces: `GET /agenda` renderiza o calendário (Mês/Semana, seletor mês/ano, abas por médico). `GET /api/agenda/month` e `/api/agenda/week` repassam para a Eva. `POST /api/agenda/block` (aceita item único ou lista) e `/api/agenda/unblock`. JS do calendário: render das duas visões a partir dos dados, menu de ação por slot/dia, estado de seleção múltipla, cores de status determinísticas, ícones SVG.

- [ ] **Step 1: Testes** em `dashboard/tests/test_main_agenda.py` (mockando `eva_client`): `test_agenda_page_renders`; `test_api_month_forwards`; `test_api_week_forwards`; `test_block_bulk_forwards_and_returns_skipped`; `test_unblock_forwards`; `test_eva_unavailable_surfaces_error`.
- [ ] **Step 2: Rodar** `cd dashboard && uv run pytest tests/test_main_agenda.py -v` — FAIL.
- [ ] **Step 3: Implementar** rotas/endpoints e reescrever o template (CSS+JS) conforme o mockup aprovado `calendario-v3.html` e o padrão de `retornos.html`. Seguir o checklist de acessibilidade da skill ui-ux-pro-max.
- [ ] **Step 4: Rodar** a suíte do dashboard — PASS; e `uv run pytest --tb=short` na raiz — PASS.
- [ ] **Step 5: Commit.** `git commit -am "feat(painel): tela de calendário de bloqueio de agenda"`

---

## Ordem e dependências

Task 1 → 2 → 3 → 4 → 5. As 2, 3 e 4 só dependem da base já mergeada (poderiam ir em paralelo); a 5 depende das três. O cutover (1) vem primeiro para a tela já lidar com fonte única.
