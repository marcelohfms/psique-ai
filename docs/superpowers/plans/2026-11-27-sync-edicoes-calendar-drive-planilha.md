# Sincronizar edições de consulta no Calendar, Drive e planilha — Plano de implementação

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Toda edição de consulta pelo painel (nome do paciente, data, hora, duração, médico) se reflete sozinha no evento do Google Calendar, no arquivo do comprovante no Drive e na(s) linha(s) da planilha Pagamentos, mais um botão de ressincronizar manual.

**Architecture:** Uma função única `sync_appointment_external` mora só no serviço da Eva (`app/`), que já tem as ferramentas maduras de Drive, planilha e Calendar. A fonte da verdade é o banco. A edição de nome mora no painel (`dashboard/`, container separado que não importa `app/`); o painel dispara o sync chamando um endpoint interno da Eva por HTTP, pelo mesmo canal `eva_client` + `X-Admin-Secret` que ele já usa. A remarcação (`app/panel_appointments.py::apply_edit`) chama a função em processo. A planilha é varrida por telefone mais data da consulta, pegando também linhas sem comprovante.

**Tech Stack:** Python 3.12, FastAPI, Supabase (postgrest async), google-api-python-client (Sheets/Drive/Calendar), pytest + pytest-asyncio.

**Spec:** docs/superpowers/specs/2026-11-27-sync-edicoes-calendar-drive-planilha-design.md

## Global Constraints

- Nunca travar o salvamento no banco por causa de uma frente externa. A edição salva primeiro; o sync roda depois, best-effort; falha vira aviso à atendente.
- Nunca trocar o nome do contato (o responsável). Só o nome do paciente (`patients.name` / `_display`) se propaga.
- Só renomear arquivo do Drive que o bot criou. Se o Drive recusar (403/404), pular e avisar, nunca estourar na cara da atendente.
- Coluna Comprovante (I) sempre via `_set_hyperlink_cell` (textFormatRuns), nunca `values().update`, que apaga o hyperlink.
- Forma canônica do nome nas três frentes: `_display(patient)` = `"Nome (nome_social)"` quando há nome social, senão só o nome.
- Nome do arquivo do comprovante só por `build_receipt_filename(nome, "DD/MM/AAAA", valor)` + `rename_file` (que devolve o nome já com a extensão real); o mesmo texto vai para a coluna I.
- Idempotência: rodar o sync duas vezes seguidas não muda nada na segunda vez e não cria duplicata.
- Nunca recriar evento do Calendar quando um patch resolve. Nunca apagar linha da planilha.
- Testes seguindo o CLAUDE.md: um arquivo por camada, mockando Supabase, Calendar, Drive e Sheets. Tudo verde no CI antes de mergear. O trabalho nasce numa worktree, nunca direto na `main`.

## Review Focus

- Consulta sem nenhum comprovante (dinheiro, taxa isenta, cortesia, link sem comprovante, linha antiga): o sweep por telefone mais data tem que corrigir Paciente, Médico e Data da Consulta mesmo sem arquivo no Drive. Coberto na Task 3.
- Linha de outro paciente com a mesma data: o matcher não pode encostar nela. Casa por data mais (telefone vinculado do paciente ou nome antigo), nunca só por data. Coberto na Task 3.
- Vários comprovantes na mesma consulta (taxa + consulta): todas as linhas e todos os arquivos daquele par precisam ser ajustados, não só o primeiro. Coberto na Task 3.
- Eva fora do ar / sem `EVA_BASE_URL` quando a atendente edita o nome: o nome tem que continuar salvo e a atendente ver que o sync ficou pendente, com como repetir. Coberto na Task 6.
- Mudança de data: a planilha e o nome do arquivo guardam a data ANTIGA; o sync tem que achar a linha pela data antiga e gravar a nova. Coberto na Task 3 e Task 5.

---

## File Structure

- Criar `app/appointment_sync.py` — a função única de sync e o wrapper por paciente. Onde mora toda a lógica.
- Modificar `app/google_sheets.py` — ler as linhas da Pagamentos (valores + URI do hyperlink da coluna I) e atualizar células de uma linha existente. Hoje o arquivo só anexa.
- Modificar `app/main.py` — endpoint interno `POST /admin/panel/appointments/sync`.
- Modificar `app/panel_appointments.py::apply_edit` — chamar o sync em processo na remarcação.
- Modificar `app/graph/tools.py` — carimbar `appointment_id` nos dois `log_event("payment_receipt_registered", ...)` (linhas ~5004 e ~5227).
- Modificar `dashboard/attendant_db.py::update_patient` — ler o nome antigo e devolver ao chamador o que mudou.
- Modificar `dashboard/attendant_routes.py` (+ template) — disparar o sync via `eva_client` na edição de nome e no botão "Ressincronizar".

---

### Task 1: Ler a planilha Pagamentos (valores + hyperlink da coluna I)

**Files:**
- Modify: `app/google_sheets.py`
- Test: `tests/test_calendar.py` (camada Google; mesma onde já vivem os testes de Sheets/Drive) ou `tests/test_sheets_sync.py` se a camada não existir — um arquivo só por camada.

**Interfaces:**
- Produces: `async def read_payment_rows() -> list[dict]`. Cada dict: `{"row": int (1-based), "paciente": str, "medico": str, "data_consulta": str, "valor": str, "telefone": str, "comprovante_uri": str}`. `comprovante_uri` é o `format.link.uri` do primeiro `textFormatRuns` da coluna I, ou `""` quando não há link. Lê via `spreadsheets().get(..., includeGridData=True, ranges=["Pagamentos!A:J"], fields="sheets(data(rowData(values(formattedValue,textFormatRuns))))")`. Pula a linha de cabeçalho. `""` em campo ausente.

- [ ] **Step 1: Write the failing test**

```python
async def test_read_payment_rows_extracts_values_and_hyperlink(monkeypatch):
    # grid mock: cabeçalho + 1 linha com link na coluna I e 1 linha sem link
    # asserts: len == 2; row numbers 2 e 3; paciente/medico/data/telefone corretos;
    # comprovante_uri == "https://drive.google.com/.../d/FILEID/view" na 1a, "" na 2a
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_calendar.py::test_read_payment_rows_extracts_values_and_hyperlink -v`
Expected: FAIL (`read_payment_rows` não existe).

- [ ] **Step 3: Implement `read_payment_rows() -> list[dict]` in `app/google_sheets.py`**

Usa `_credentials()` + `build("sheets", ...)` num executor, como as outras funções do arquivo. `formattedValue` para o texto das colunas A..H; `textFormatRuns[0].format.link.uri` para o URI da coluna I.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_calendar.py::test_read_payment_rows_extracts_values_and_hyperlink -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/google_sheets.py tests/test_calendar.py
git commit -m "feat(sheets): read_payment_rows lê valores e hyperlink da aba Pagamentos"
```

---

### Task 2: Atualizar células de uma linha existente da Pagamentos

**Files:**
- Modify: `app/google_sheets.py`
- Test: `tests/test_calendar.py`

**Interfaces:**
- Consumes: `_set_hyperlink_cell(service, spreadsheet_id, updated_range, drive_link, filename)` (já existe).
- Produces: `async def update_payment_row(row: int, *, paciente: str | None = None, medico: str | None = None, data_consulta: str | None = None, comprovante: tuple[str, str] | None = None) -> None`. Atualiza, só os campos não-None: B (Paciente), C (Médico), D (Data da Consulta) via um `values().update` em `Pagamentos!B{row}` etc. com `valueInputOption="USER_ENTERED"`; e, quando `comprovante=(drive_link, filename)`, reescreve a coluna I via `_set_hyperlink_cell` passando `updated_range=f"Pagamentos!I{row}:I{row}"`. Nunca toca a coluna I por `values().update`.

- [ ] **Step 1: Write the failing test**

```python
async def test_update_payment_row_writes_only_given_cells(monkeypatch):
    # chama update_payment_row(5, paciente="Arthur Canto Raposo", data_consulta="25/11/2026 15:00",
    #                          comprovante=("https://drive/FILEID", "Arthur_..._R$100-00.jpg"))
    # asserts: values().update chamado p/ B5 e D5 com os valores; NÃO p/ C5 (medico None);
    #          _set_hyperlink_cell chamado uma vez com range I5:I5, link e filename corretos
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_calendar.py::test_update_payment_row_writes_only_given_cells -v`
Expected: FAIL (`update_payment_row` não existe).

- [ ] **Step 3: Implement `update_payment_row(...)` in `app/google_sheets.py`**

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_calendar.py::test_update_payment_row_writes_only_given_cells -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/google_sheets.py tests/test_calendar.py
git commit -m "feat(sheets): update_payment_row corrige B/C/D e reescreve o hyperlink da coluna I"
```

---

### Task 3: Função única de sync (`sync_appointment_external` + `sync_patient_external`)

**Files:**
- Create: `app/appointment_sync.py`
- Test: `tests/test_appointment_sync.py`

**Interfaces:**
- Consumes: `read_payment_rows`, `update_payment_row` (Task 1/2); `build_receipt_filename`, `rename_file`, `_drive_file_id` (`app/google_drive.py`); `update_event` (`app/google_calendar.py`); `get_patient_by_id`, `_linked_contacts_with_marker` (`app/patients.py`); `_get_doctor_calendar_id` (`app/graph/tools.py`); `DOCTOR_IDS`/`DOCTOR_NAMES` (`app/database.py`); `DOCTOR_LABELS` (`app/booking_texts.py`); `_display` (reusar o de `app/panel_appointments.py` ou mover para cá e importar nos dois — escolha do builder, decide nada do comportamento).
- Produces:
  - `async def sync_appointment_external(appointment_id: str, *, old_name: str | None = None, old_appointment_dt: str | None = None) -> dict`. Lê a consulta e o paciente do banco; deixa Calendar, Drive e planilha batendo com o banco. Retorna `{"appointment_id": str, "fronts": {"calendar": "ok"|"skip"|"fail", "drive": ..., "sheet": ...}, "warnings": list[str]}`. Cada frente é best-effort e isolada em try/except: a falha de uma não impede as outras e vira `warning`.
  - `async def sync_patient_external(patient_id: str, *, old_name: str) -> list[dict]`. Itera as consultas do paciente (todas, passado e futuro) e chama `sync_appointment_external` para cada uma, com `old_name`.

Comportamento de `sync_appointment_external`:
- Calendar: `update_event` na agenda do médico (`_get_doctor_calendar_id`) com `patient_name=_display(patient)`, `doctor_name=DOCTOR_LABELS[...]`, start/end/modality/note/email do banco, `confirmed=bool(confirmed_at)`. Reescreve summary e descrição de forma canônica (idempotente). `skip` se não há `appointment_id`.
- Planilha + Drive: `rows = await read_payment_rows()`. Uma linha casa a consulta quando `data_consulta` começa com a data da consulta (do banco, ou `old_appointment_dt` quando dado) E (`telefone` é um dos telefones vinculados do paciente OU `paciente` == `old_name`). Para cada linha que casa:
  - Se `comprovante_uri`: `file_id = _drive_file_id(uri)`; `stem = build_receipt_filename(_display(patient), data_nova, valor_da_linha)`; `final = await rename_file(file_id, stem)` (try/except: 403/404 → não renomeia, warning, e grava a coluna I com `stem` mesmo assim? Não: se o arquivo não foi renomeado, mantém o link e NÃO reescreve o texto para um nome que o Drive não tem — pula a coluna I e avisa). Com rename ok: `update_payment_row(row, paciente=_display(patient), medico=label, data_consulta=data_nova, comprovante=(uri, final))`.
  - Se não há `comprovante_uri` (linha sem arquivo): `update_payment_row(row, paciente=_display(patient), medico=label, data_consulta=data_nova)` (sem tocar a coluna I).
- Idempotência: se o valor já está certo, `update_event`/`update_payment_row` regravam o mesmo conteúdo; `rename_file` para o mesmo nome é no-op efetivo. A segunda rodada não cria nada novo.

- [ ] **Step 1: Write the failing tests**

```python
async def test_sync_name_change_renames_drive_and_rewrites_sheet_and_calendar(...):
    # 1 consulta, 1 linha com comprovante; old_name="Thassia Canto Raposo"
    # asserts: rename_file chamado com stem do nome novo; update_payment_row com B/D/I;
    #          update_event chamado com patient_name=_display(novo)

async def test_sync_sweeps_row_without_comprovante(...):
    # linha sem hyperlink casa por telefone+data: update_payment_row corrige B/C/D, I intocada
    # fronts["drive"] == "skip" (não há arquivo), sheet == "ok"

async def test_sync_does_not_touch_other_patient_same_date(...):
    # outra linha mesma data, outro telefone e outro nome: NÃO é atualizada

async def test_sync_multiple_comprovantes_same_consulta(...):
    # duas linhas (taxa + consulta) do mesmo par: as duas renomeadas e reescritas

async def test_sync_partial_failure_sheet_down(...):
    # read_payment_rows levanta; calendar e drive ok; retorna warning e fronts["sheet"]=="fail";
    # não propaga exceção

async def test_sync_foreign_drive_file_skipped(...):
    # rename_file levanta 403: coluna I NÃO é reescrita, warning, demais frentes seguem

async def test_sync_date_change_matches_by_old_date(...):
    # old_appointment_dt="24/11/2026 15:00", banco diz 25/11; linha achada pela data antiga,
    # gravada com a data nova e nome do arquivo com a data nova

async def test_sync_is_idempotent(...):
    # segunda rodada com tudo já certo: nenhum update_* com valor diferente, sem exceção
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_appointment_sync.py -v`
Expected: FAIL (módulo não existe).

- [ ] **Step 3: Implement `app/appointment_sync.py`**

Matcher de data por prefixo (parte antes do espaço). Telefones vinculados via `_linked_contacts_with_marker`. Cada frente num try/except próprio preenchendo `fronts` e `warnings`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_appointment_sync.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/appointment_sync.py tests/test_appointment_sync.py
git commit -m "feat(sync): sync_appointment_external deixa Calendar, Drive e planilha batendo com o banco"
```

---

### Task 4: Disparar o sync na remarcação (`apply_edit`, em processo)

**Files:**
- Modify: `app/panel_appointments.py` (`apply_edit`, ~256-351)
- Test: `tests/test_process_message.py` ou o arquivo onde já vivem os testes do painel de consultas (um por camada).

**Interfaces:**
- Consumes: `sync_appointment_external` (Task 3).
- Produces: nada novo; `apply_edit` passa a chamar o sync depois de gravar o banco, com a data ANTIGA em mãos, e junta os warnings do sync aos `warnings` que já devolve.

- [ ] **Step 1: Write the failing test**

```python
async def test_apply_edit_calls_sync_with_old_date(...):
    # remarcação muda a data; asserts: sync_appointment_external chamado com
    # appointment_id novo e old_appointment_dt = data/hora antiga; warnings do sync propagados
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_process_message.py::test_apply_edit_calls_sync_with_old_date -v`
Expected: FAIL

- [ ] **Step 3: Implement**

Depois do `_update_row` bem-sucedido, montar `old_dt` a partir de `req["start"]` (formato `"%d/%m/%Y %H:%M"`), chamar `sync_appointment_external(appointment_id, old_appointment_dt=old_dt)` em try/except (best-effort), e estender `warnings`. O Calendar já foi tratado pelo próprio `apply_edit`; o sync aqui cobre Drive e planilha, e reconfere o Calendar de forma idempotente.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_process_message.py::test_apply_edit_calls_sync_with_old_date -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/panel_appointments.py tests/test_process_message.py
git commit -m "feat(painel): remarcação dispara o sync (Drive + planilha) com a data antiga"
```

---

### Task 5: Endpoint interno da Eva `POST /admin/panel/appointments/sync`

**Files:**
- Modify: `app/main.py` (perto dos outros `/admin/panel/appointments/*`, ~639-671)
- Test: `tests/test_webhook.py` (camada dos endpoints FastAPI)

**Interfaces:**
- Consumes: `sync_appointment_external`, `sync_patient_external` (Task 3); guarda `X-Admin-Secret` como os endpoints vizinhos.
- Produces: endpoint que aceita corpo `{"appointment_id": str}` (botão / uma consulta) OU `{"patient_id": str, "old_name": str}` (edição de nome). Retorna `200 {"results": [...], "warnings": [...]}`. Sem segredo válido: `401` como os vizinhos.

- [ ] **Step 1: Write the failing tests**

```python
def test_sync_endpoint_requires_admin_secret(client): ...  # 401 sem segredo
def test_sync_endpoint_by_appointment_id(client, monkeypatch): ...  # chama sync_appointment_external
def test_sync_endpoint_by_patient_id(client, monkeypatch): ...       # chama sync_patient_external
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_webhook.py -k sync_endpoint -v`
Expected: FAIL

- [ ] **Step 3: Implement the endpoint in `app/main.py`**

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_webhook.py -k sync_endpoint -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/main.py tests/test_webhook.py
git commit -m "feat(api): endpoint interno /admin/panel/appointments/sync"
```

---

### Task 6: Edição de nome no painel dispara o sync (`update_patient` + rota)

**Files:**
- Modify: `dashboard/attendant_db.py` (`update_patient`, ~668)
- Modify: `dashboard/attendant_routes.py` (a rota que chama `update_patient`)
- Test: `dashboard/tests/` (arquivo dos testes de attendant_db / rotas)

**Interfaces:**
- Consumes: `eva_client.post` (`dashboard/eva_client.py`), `EvaUnavailable`, `EvaTimeout`.
- Produces: `update_patient` passa a ler `patients.name` ANTES de gravar e a retornar o nome antigo quando o nome mudou: `async def update_patient(patient_id, data) -> str | None` (nome antigo se mudou, senão `None`). A rota, depois do save, se veio nome antigo, chama `eva_client.post("/admin/panel/appointments/sync", {"patient_id": patient_id, "old_name": old})` em try/except `EvaUnavailable`/`EvaTimeout`, best-effort, e mostra à atendente um aviso quando o sync não pôde rodar. O nome continua salvo em qualquer caso.

- [ ] **Step 1: Write the failing tests**

```python
async def test_update_patient_returns_old_name_when_changed(...): ...
async def test_update_patient_returns_none_when_name_unchanged(...): ...
async def test_route_calls_eva_sync_after_name_change(...): ...
async def test_route_keeps_save_when_eva_unavailable(...):  # EvaUnavailable → save ok + aviso
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd dashboard && uv run pytest -k "update_patient or eva_sync" -v`
Expected: FAIL

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd dashboard && uv run pytest -k "update_patient or eva_sync" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dashboard/attendant_db.py dashboard/attendant_routes.py dashboard/tests
git commit -m "feat(painel): edição de nome dispara o sync na Eva e avisa se ela estiver fora"
```

---

### Task 7: Botão "Ressincronizar" por consulta no painel

**Files:**
- Modify: `dashboard/attendant_routes.py` (nova rota, ex. `POST /consulta/{appointment_id}/ressincronizar`)
- Modify: `dashboard/templates/` (o template da tela da consulta)
- Test: `dashboard/tests/`

**Interfaces:**
- Consumes: `eva_client.post("/admin/panel/appointments/sync", {"appointment_id": ...})`.
- Produces: a rota chama o endpoint da Eva e devolve à tela um resultado ou um aviso (Eva fora). Lugar e rótulo exatos do botão ficam a cargo do builder.

- [ ] **Step 1: Write the failing test**

```python
async def test_ressincronizar_button_calls_eva_sync(...): ...  # POST → eva_client com appointment_id
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd dashboard && uv run pytest -k ressincronizar -v`
Expected: FAIL

- [ ] **Step 3: Implement the route and add the button to the template**

- [ ] **Step 4: Run test to verify it passes**

Run: `cd dashboard && uv run pytest -k ressincronizar -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add dashboard/attendant_routes.py dashboard/templates dashboard/tests
git commit -m "feat(painel): botão Ressincronizar dispara o sync da consulta"
```

---

### Task 8: Carimbar `appointment_id` nos novos eventos de pagamento da Eva

**Files:**
- Modify: `app/graph/tools.py` (os dois `log_event("payment_receipt_registered", ...)`, ~5004 e ~5227)
- Test: `tests/test_tools.py`

**Interfaces:**
- Produces: os dois eventos passam a gravar `"appointment_id": <id da consulta ancorada>` no metadata, como o painel já faz (`dashboard/payments.py:949`). Sem backfill de eventos antigos. O sync não depende disso para achar linhas (varre a planilha), mas o carimbo deixa o vínculo determinístico para o futuro, como o design decidiu.

- [ ] **Step 1: Write the failing test**

```python
async def test_register_payment_stamps_appointment_id_in_event(...):
    # register_payment de um comprovante ancorado numa consulta:
    # asserts: o metadata do payment_receipt_registered inclui appointment_id
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_tools.py::test_register_payment_stamps_appointment_id_in_event -v`
Expected: FAIL

- [ ] **Step 3: Implement**

Incluir `appointment_id` no dict de metadata nos dois `log_event`, usando o id da consulta já resolvido em `register_payment`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_tools.py::test_register_payment_stamps_appointment_id_in_event -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/graph/tools.py tests/test_tools.py
git commit -m "feat(pagamento): evento de comprovante da Eva passa a carimbar o appointment_id"
```

---

## Self-review

- **Cobertura do design:** função única (Task 3), banco como verdade (Task 3), Calendar por patch idempotente (Task 3/4), Drive só de arquivo do bot (Task 3), planilha varrida por telefone mais data pegando linhas sem comprovante (Task 3, decisão da Ayexa), três disparos — nome (Task 6), remarcação (Task 4), botão (Task 7) —, falha parcial sem travar o save (Global + Task 3/6), carimbo do appointment_id (Task 8). Onde a função mora foi resolvido como "só na Eva, painel chama por HTTP" por causa do container separado do painel; difere da recomendação tentativa do design (módulo compartilhado) e está anotado no cabeçalho.
- **Tipos:** `sync_appointment_external(appointment_id, *, old_name, old_appointment_dt) -> dict` e `sync_patient_external(patient_id, *, old_name) -> list[dict]` usados do mesmo jeito nas Tasks 4, 5. `read_payment_rows`/`update_payment_row` usados só na Task 3. `update_patient` muda assinatura de `-> None` para `-> str | None`; só a rota da Task 6 a consome.
- **Proporção:** plano em linha com o design; blocos de código são nomes de teste e asserts, não corpos.
- **Em aberto para o builder (não decide comportamento):** onde fica `_display` compartilhado; texto exato do aviso de falha; lugar e rótulo do botão.
