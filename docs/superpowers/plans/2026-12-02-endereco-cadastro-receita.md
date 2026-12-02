# Endereço do paciente no cadastro e no painel — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fazer a Eva coletar o endereço do paciente no cadastro (CEP + número, com consulta ao CEP e separação automática) e dar à atendente um bloco de endereço editável no painel, para emissão de receita.

**Architecture:** O endereço vira oito colunas em `patients` (texto cru mais sete partes). A Eva pergunta CEP e número numa pergunta só; o `CollectInfoOutput` devolve as partes já separadas; o `collect_info_node` consulta o CEP num módulo novo (`app/cep.py`, ViaCEP com BrasilAPI de reserva) e completa rua/bairro/cidade/estado, caindo na separação feita pela própria LLM quando a consulta falha. A persistência reusa o caminho do `consultation_reason`. O painel ganha um bloco de endereço que grava pelo `update_patient` já existente.

**Tech Stack:** Python, FastAPI, LangGraph, OpenAI structured output, httpx, Supabase (Postgres), HTML/JS no painel.

**Spec:** `docs/superpowers/specs/2026-12-02-endereco-cadastro-receita-design.md`

## Global Constraints

- Mensagens da Eva em português do Brasil, parágrafos corridos, tom acolhedor.
- Endereço nunca trava o agendamento: ausência ou falha de CEP segue o cadastro.
- Consulta de CEP com timeout curto; qualquer falha retorna vazio e não derruba o fluxo. Sai só o CEP na consulta, nada que identifique o paciente.
- Nomes de coluna canônicos (toda task usa exatamente estes): `address_raw`, `address_zip`, `address_street`, `address_number`, `address_complement`, `address_neighborhood`, `address_city`, `address_state`. Todas são `TEXT NULL`.
- Testes passando no CI (`uv run pytest --tb=short`); a consulta de CEP é testada com a chamada externa mockada.
- Trabalho numa git worktree própria (`.worktrees/<branch>`), nunca na main.
- Ao rodar o pytest, não passe `test_patients.py` como primeiro argumento (import circular conhecido).

## Review Focus

- CEP com máscara ou espaços (`50000-000`, ` 50000000 `): a consulta normaliza para 8 dígitos antes de chamar. Coberto na Task 2.
- CEP inexistente (ViaCEP devolve `{"erro": true}`, BrasilAPI devolve 404): `lookup_cep` retorna `None`, e o cadastro segue com as partes que a LLM separou. Coberto nas Tasks 2 e 4.
- ViaCEP fora do ar ou lento: cai na BrasilAPI; as duas fora, retorna `None` sem levantar exceção. Coberto na Task 2.
- Paciente que não sabe o CEP ou manda o endereço por extenso: a LLM separa o que der, sem consulta. Coberto na Task 4.
- Atendente salvando a ficha sem o bloco de endereço entrar na whitelist: campos seriam descartados em silêncio pelo `_filter`. Coberto na Task 5.

---

### Task 1: Migração das colunas de endereço

**Files:**
- Create: `supabase/migrations/20261202_add_patient_address.sql`

**Interfaces:**
- Produces: as oito colunas de endereço em `patients`, com os nomes canônicos das Global Constraints. Todas as tasks seguintes dependem desses nomes.

- [ ] **Step 1: Escrever a migração**

`ALTER TABLE patients ADD COLUMN IF NOT EXISTS ...` para cada uma das oito colunas (`address_raw`, `address_zip`, `address_street`, `address_number`, `address_complement`, `address_neighborhood`, `address_city`, `address_state`), todas `TEXT NULL`. Seguir o estilo de `supabase/migrations/20260727_add_social_name.sql`.

- [ ] **Step 2: Commit**

```bash
git add supabase/migrations/20261202_add_patient_address.sql
git commit -m "feat(db): colunas de endereço do paciente para receita"
```

Observação: as migrações deste repo são aplicadas ao Supabase manualmente (não há runner no CI). Aplicar antes de subir o resto.

---

### Task 2: Módulo de consulta de CEP

**Files:**
- Create: `app/cep.py`
- Test: `tests/test_cep.py`

**Interfaces:**
- Produces: `async def lookup_cep(cep: str) -> dict | None`. Devolve `{"address_street": str, "address_neighborhood": str, "address_city": str, "address_state": str}` quando acha, ou `None` quando o CEP é inválido, não existe, ou os serviços falham. Normaliza `cep` para 8 dígitos antes de consultar. Tenta ViaCEP (`https://viacep.com.br/ws/{cep}/json/`), e na falha BrasilAPI (`https://brasilapi.com.br/api/cep/v1/{cep}`). Timeout de 5s por serviço.

- [ ] **Step 1: Escrever os testes falhando**

```python
# normaliza e lê os campos do ViaCEP
async def test_lookup_cep_viacep_ok(...):
    # mock httpx GET viacep -> {"logradouro":"Rua X","bairro":"Boa Viagem","localidade":"Recife","uf":"PE"}
    out = await lookup_cep("50000-000")
    assert out == {"address_street":"Rua X","address_neighborhood":"Boa Viagem",
                   "address_city":"Recife","address_state":"PE"}

async def test_lookup_cep_viacep_not_found_returns_none(...):
    # mock viacep -> {"erro": true}; brasilapi -> 404
    assert await lookup_cep("00000000") is None

async def test_lookup_cep_falls_back_to_brasilapi(...):
    # mock viacep -> raises / 500; brasilapi -> {"street":"Rua Y","neighborhood":"Centro","city":"Recife","state":"PE"}
    out = await lookup_cep("50000000")
    assert out["address_street"] == "Rua Y"

async def test_lookup_cep_both_down_returns_none(...):
    # mock ambos -> httpx error; sem exceção vazando
    assert await lookup_cep("50000000") is None

def test_normalize_cep_strips_mask():
    assert _normalize_cep(" 50000-000 ") == "50000000"
    assert _normalize_cep("123") is None   # menos de 8 dígitos
```

- [ ] **Step 2: Rodar e ver falhar**

Run: `uv run pytest tests/test_cep.py -v`
Expected: FAIL (módulo não existe)

- [ ] **Step 3: Implementar `app/cep.py`**

`_normalize_cep(raw) -> str | None` (só dígitos, exige 8). `lookup_cep` usa `httpx.AsyncClient(timeout=5)`, mapeia ViaCEP (`logradouro/bairro/localidade/uf`) e BrasilAPI (`street/neighborhood/city/state`) para as chaves canônicas, trata `{"erro": true}` e status != 200 como não encontrado, e engole `httpx`/timeout retornando `None`. Logar em nível `warning` quando os dois falham.

- [ ] **Step 4: Rodar e ver passar**

Run: `uv run pytest tests/test_cep.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/cep.py tests/test_cep.py
git commit -m "feat(cep): consulta de CEP via ViaCEP com reserva BrasilAPI"
```

---

### Task 3: Campos de endereço no schema e no estado

**Files:**
- Modify: `app/graph/schemas.py` (classe `CollectInfoOutput`)
- Modify: `app/graph/state.py`
- Test: `tests/test_process_message.py` (bloco de validação do `CollectInfoOutput`)

**Interfaces:**
- Produces: em `CollectInfoOutput`, oito campos `str | None = None` com os nomes canônicos (`address_raw`, `address_zip`, `address_street`, `address_number`, `address_complement`, `address_neighborhood`, `address_city`, `address_state`). Os mesmos oito nomes no `TypedDict` do estado. Tasks 4 e 5 dependem desses nomes.

- [ ] **Step 1: Escrever o teste falhando**

```python
def test_collect_info_output_accepts_address_parts():
    from app.graph.schemas import CollectInfoOutput
    o = CollectInfoOutput(reply="ok", address_zip="50000000", address_number="123",
                          address_street="Rua X", address_city="Recife", address_state="PE")
    assert o.address_zip == "50000000"
    assert o.address_city == "Recife"
```

- [ ] **Step 2: Rodar e ver falhar**

Run: `uv run pytest tests/test_process_message.py::test_collect_info_output_accepts_address_parts -v`
Expected: FAIL (campos inexistentes)

- [ ] **Step 3: Adicionar os campos**

Em `CollectInfoOutput`, adicionar os oito campos opcionais com um `Field(description=...)` curto cada, deixando claro que a LLM preenche só o que o paciente informou e que `address_raw` guarda o texto cru do paciente. Em `app/graph/state.py`, adicionar os oito campos ao TypedDict do estado, ao lado de `consultation_reason`.

- [ ] **Step 4: Rodar e ver passar**

Run: `uv run pytest tests/test_process_message.py::test_collect_info_output_accepts_address_parts -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/graph/schemas.py app/graph/state.py tests/test_process_message.py
git commit -m "feat(collect): campos de endereço no schema e no estado"
```

---

### Task 4: Coleta na Eva — pergunta, consulta de CEP e gravação

**Files:**
- Modify: `app/graph/prompts.py` (FASE 2 da coleta)
- Modify: `app/graph/nodes.py` (`collect_info_node`: consulta de CEP, laço da saída da LLM ~1940, gravação incremental ~2147, gravação final ~2115)
- Test: `tests/test_process_message.py`, `tests/test_prompts.py`

**Interfaces:**
- Consumes: `lookup_cep` (Task 2); os campos do schema/estado (Task 3).
- Produces: gravação das oito colunas de endereço em `patients` via `upsert_user`, tanto no turno a turno quanto no fechamento do cadastro.

- [ ] **Step 1: Escrever os testes falhando**

```python
# a) CEP consultado e partes oficiais preenchidas antes de gravar
async def test_collect_info_node_fills_address_from_cep(...):
    # _get_collect_llm -> CollectInfoOutput(reply=..., address_zip="50000000",
    #                      address_number="123", is_complete=False)
    # patch app.graph.nodes.lookup_cep (AsyncMock) ->
    #   {"address_street":"Rua X","address_neighborhood":"Boa Viagem",
    #    "address_city":"Recife","address_state":"PE"}
    # assert upsert_user chamado com address_city="Recife", address_street="Rua X",
    #        address_number="123", address_zip="50000000"

# b) CEP falha: grava o que a LLM separou, sem consulta sobrescrevendo
async def test_collect_info_node_address_without_cep(...):
    # lookup_cep -> None; LLM trouxe address_street/city/state por extenso
    # assert as partes da LLM são gravadas; cadastro não trava
```

Em `tests/test_prompts.py`, um teste que o prompt de coleta cita o pedido de CEP/endereço (substring).

- [ ] **Step 2: Rodar e ver falhar**

Run: `uv run pytest tests/test_process_message.py -k address -v`
Expected: FAIL

- [ ] **Step 3: Implementar**

Prompt: adicionar o item de endereço na lista da FASE 2, logo depois do `patient_email`, e uma regra. A pergunta pede CEP e número (e complemento) numa mensagem só; manda a Eva preencher `address_zip`/`address_number`/`address_complement` e, quando o paciente mandar o endereço por extenso em vez do CEP, separar nas demais partes e guardar o texto original em `address_raw`; endereço é opcional e não trava o cadastro.

Nodes: depois do `await _get_collect_llm().ainvoke(...)` (~1872), se `result.address_zip` normaliza para 8 dígitos, chamar `await lookup_cep(result.address_zip)` e, quando devolver dict, sobrescrever `address_street/neighborhood/city/state` com os valores oficiais (mantendo `address_number`/`address_complement`/`address_raw` da LLM). Adicionar os oito campos ao laço `for field in [...]` (~1940), ao dict incremental (~2147, par estado→coluna) e ao payload da gravação final do `upsert_user` (~2115), seguindo exatamente o padrão do `consultation_reason`. Importar `lookup_cep` de `app.cep` (nome que os testes mockam: `app.graph.nodes.lookup_cep`).

- [ ] **Step 4: Rodar e ver passar**

Run: `uv run pytest tests/test_process_message.py -k address tests/test_prompts.py -v`
Expected: PASS

- [ ] **Step 5: Rodar a suíte da coleta inteira**

Run: `uv run pytest tests/test_process_message.py --tb=short`
Expected: PASS (nada quebrado no fluxo existente)

- [ ] **Step 6: Commit**

```bash
git add app/graph/prompts.py app/graph/nodes.py tests/test_process_message.py tests/test_prompts.py
git commit -m "feat(collect): Eva coleta endereço com consulta de CEP"
```

---

### Task 5: Painel da atendente — whitelist e bloco de endereço

**Files:**
- Modify: `dashboard/attendant_db.py` (`_PATIENT_FIELDS`)
- Modify: `dashboard/templates/atendente.html` (formulário da ficha + `savePatient`)
- Test: `tests/test_dashboard_attendant_db.py`

**Interfaces:**
- Consumes: as colunas de endereço (Task 1).
- Produces: atendente edita e grava as sete partes do endereço pela ficha.

- [ ] **Step 1: Escrever o teste falhando**

```python
def test_address_fields_in_patient_whitelist():
    from attendant_db import _PATIENT_FIELDS
    expected = {"address_zip","address_street","address_number","address_complement",
                "address_neighborhood","address_city","address_state"}
    assert expected.issubset(_PATIENT_FIELDS)
```

(`address_raw` fica de fora da whitelist de propósito: a atendente não edita o texto cru.)

- [ ] **Step 2: Rodar e ver falhar**

Run: `uv run pytest tests/test_dashboard_attendant_db.py::test_address_fields_in_patient_whitelist -v`
Expected: FAIL

- [ ] **Step 3: Implementar**

Em `_PATIENT_FIELDS`, adicionar as sete partes editáveis (sem `address_raw`). Em `atendente.html`, adicionar um bloco "Endereço" na seção da ficha do paciente, usando o helper `field(...)` existente (CEP, rua, número, complemento, bairro, cidade, UF), com os valores vindos de `patient.address_*`; incluir esses campos no objeto `data` do `savePatient`. Reusa o botão "Salvar ficha" e a rota `/api/atendente/paciente/{pid}` que já chamam `update_patient`.

- [ ] **Step 4: Rodar e ver passar**

Run: `uv run pytest tests/test_dashboard_attendant_db.py -v`
Expected: PASS

- [ ] **Step 5: Conferir o painel no navegador**

Abrir a ficha de um paciente, confirmar que o bloco de endereço aparece preenchido e que "Salvar ficha" persiste as sete partes.

- [ ] **Step 6: Commit**

```bash
git add dashboard/attendant_db.py dashboard/templates/atendente.html tests/test_dashboard_attendant_db.py
git commit -m "feat(painel): bloco de endereço editável na ficha do paciente"
```

---

### Task 6: Verificação final

- [ ] **Step 1: Rodar a suíte inteira**

Run: `uv run pytest --tb=short`
Expected: PASS

- [ ] **Step 2: Abrir o PR a partir da worktree**
