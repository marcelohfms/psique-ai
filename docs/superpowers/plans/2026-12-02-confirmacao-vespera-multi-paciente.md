# Confirmação de véspera em número multi-paciente — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Numa resposta afirmativa a um lembrete de confirmação de véspera, confirmar a consulta do lembrete direto, sem abrir o menu de paciente, mesmo em número com vários pacientes.

**Architecture:** Mexe só em `collect_info_node` (app/graph/nodes.py). Antes da auto-seleção ampla atual (qualquer consulta futura), entra uma auto-seleção estreita: se a última mensagem humana é afirmativa e exatamente um paciente do número tem consulta "aguardando confirmação" (status scheduled, lembrete de véspera enviado, não confirmada, hoje ou amanhã), seleciona esse paciente e segue pelo caminho normal (`patient_agent` → `confirm_attendance`). Em paralelo, o casamento por nome do menu passa a usar só as palavras que distinguem um paciente dos outros, ignorando sobrenome compartilhado.

**Tech Stack:** Python, LangGraph, Supabase (async), pytest.

**Spec:** docs/superpowers/specs/2026-12-02-confirmacao-vespera-multi-paciente-design.md

## Global Constraints

- Toda a mudança nasce numa git worktree a partir da `main` (`.worktrees/<branch>`), nunca na main.
- Rodar testes com `uv run pytest --tb=short`. Todos precisam passar.
- Decisão de roteamento determinística, sem depender da LLM.
- Fail-open: falha na consulta ao banco cai no comportamento atual (menu), nunca derruba o turno.
- Fuso de referência: America/Recife.
- Nenhuma mudança em `scripts/send_appointment_reminders.py` nem no comportamento de número com um paciente só.

## Review Focus

- Falha na query de appointments (get_supabase/execute lança) → cai no comportamento atual (menu), sem quebrar o turno. (Task 1)
- Duas da casa com consulta amanhã e ambas com lembrete enviado e não confirmadas → NÃO auto-seleciona; mostra o menu. (Task 1)
- Mensagem não-afirmativa num número com uma consulta aguardando confirmação (ex.: "quero remarcar a consulta da Daniela") → NÃO auto-seleciona a do lembrete; comportamento atual. (Task 1)
- Texto digitado que casa só o sobrenome compartilhado (ex.: "passos") → ambíguo, reperguntar, nunca pegar a primeira da lista. (Task 2)
- Seleção pelo número da opção ("3") continua funcionando. (Task 2)

---

### Task 1: Auto-seleção pela consulta aguardando confirmação

**Files:**
- Modify: `app/graph/nodes.py` (bloco `len(all_users) > 1` em `collect_info_node`, ~905-923; hoistar o conjunto afirmativo de ~813 para constante de módulo)
- Test: `tests/test_process_message.py`

**Interfaces:**
- Consumes: `get_users_by_phone(phone) -> list[dict]` (cada dict tem `id`, `patient_name`/`name`); `get_supabase()` (cliente async com `.from_().select().in_().eq().not_.is_().is_().gte().lt().execute()`).
- Produces: nada novo exportado. Constante de módulo `_AFFIRMATIVE_WORDS: frozenset[str]` reutilizada pela desambiguação existente.

- [ ] **Step 1: Escrever os testes que falham**

```python
# tests/test_process_message.py

def _passos_users():
    # três pacientes adultas no mesmo número, sobrenome igual
    return [
        {"id": "dani", "patient_name": "Daniela de Souza Passos", "name": "Silvia de Souza Passos",
         "age": 43, "birth_date": "01/06/1983", "doctor_id": None, "is_patient": True,
         "is_returning_patient": True, "email": None, "guardian_name": None, "guardian_cpf": None,
         "guardian_relationship": None, "patient_cpf": None, "modality_restriction": None, "age_exception": None},
        {"id": "flavia", "patient_name": "Flavia Souza Passos", "name": "Silvia de Souza Passos",
         "age": 38, "birth_date": "11/04/1988", "doctor_id": None, "is_patient": True,
         "is_returning_patient": True, "email": None, "guardian_name": None, "guardian_cpf": None,
         "guardian_relationship": None, "patient_cpf": None, "modality_restriction": None, "age_exception": None},
        {"id": "silvia", "patient_name": "Silvia de Souza Passos", "name": "Silvia de Souza Passos",
         "age": 67, "birth_date": "09/03/1959", "doctor_id": None, "is_patient": True,
         "is_returning_patient": True, "email": None, "guardian_name": None, "guardian_cpf": None,
         "guardian_relationship": None, "patient_cpf": None, "modality_restriction": None, "age_exception": None},
    ]

def _appt_client(awaiting_patient_ids):
    """Cliente Supabase falso cuja query de appointments devolve uma linha por
    patient_id em awaiting_patient_ids (só patient_id importa aqui)."""
    # montar um mock encadeável que, no .execute(), devolve
    # SimpleNamespace(data=[{"patient_id": pid} for pid in awaiting_patient_ids])

async def test_affirmative_reply_autoselects_single_awaiting_confirmation():
    # Silvia é a única aguardando confirmação → afirmativa confirma direto, sem menu
    from app.graph.nodes import collect_info_node
    state = _base_multi_patient_state(messages=[
        AIMessage(content="... tem consulta online amanhã ... Consegue confirmar a presença?"),
        HumanMessage(content="Sim. Confirmado 👍"),
    ])
    with patch("app.graph.nodes.get_users_by_phone", new_callable=AsyncMock, return_value=_passos_users()), \
         patch("app.database.get_supabase", new_callable=AsyncMock, return_value=_appt_client(["silvia"])), \
         patch("app.graph.nodes.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.graph.nodes.save_message", new_callable=AsyncMock):
        result = await collect_info_node(state, {})
    assert result.get("stage") == "patient_agent"
    assert result.get("user_db_id") == "silvia"
    assert result.get("pending_patients") is None
    mock_send.assert_not_called()  # não mandou menu

async def test_affirmative_reply_two_awaiting_still_shows_menu():
    from app.graph.nodes import collect_info_node
    state = _base_multi_patient_state(messages=[
        AIMessage(content="... Consegue confirmar a presença?"),
        HumanMessage(content="Confirmado"),
    ])
    with patch("app.graph.nodes.get_users_by_phone", new_callable=AsyncMock, return_value=_passos_users()), \
         patch("app.database.get_supabase", new_callable=AsyncMock, return_value=_appt_client(["silvia", "dani"])), \
         patch("app.graph.nodes.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.graph.nodes.save_message", new_callable=AsyncMock):
        result = await collect_info_node(state, {})
    assert result.get("stage") != "patient_agent"
    assert result.get("pending_patients") is not None
    assert "Para qual paciente" in mock_send.call_args[0][1]

async def test_non_affirmative_message_does_not_autoselect_awaiting():
    # Silvia é a única aguardando confirmação, mas as duas têm consulta futura.
    # Mensagem não-afirmativa → a auto-seleção estreita NÃO dispara; cai na
    # seleção ampla, que vê duas consultas futuras e mostra o menu.
    from app.graph.nodes import collect_info_node
    state = _base_multi_patient_state(messages=[
        HumanMessage(content="quero remarcar a consulta da Daniela"),
    ])
    with patch("app.graph.nodes.get_users_by_phone", new_callable=AsyncMock, return_value=_passos_users()), \
         patch("app.database.get_supabase", new_callable=AsyncMock, return_value=_appt_client(["silvia", "dani"])), \
         patch("app.graph.nodes.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.graph.nodes.save_message", new_callable=AsyncMock):
        result = await collect_info_node(state, {})
    assert result.get("stage") != "patient_agent"
    assert result.get("pending_patients") is not None
    assert "Para qual paciente" in mock_send.call_args[0][1]

async def test_awaiting_query_failure_falls_back_to_menu():
    # Qualquer query de appointments falha → não auto-seleciona, não quebra o
    # turno, cai no menu. (Tanto a estreita quanto a ampla ficam protegidas.)
    from app.graph.nodes import collect_info_node
    failing = AsyncMock()
    failing.from_.side_effect = RuntimeError("db down")
    state = _base_multi_patient_state(messages=[HumanMessage(content="Confirmado")])
    with patch("app.graph.nodes.get_users_by_phone", new_callable=AsyncMock, return_value=_passos_users()), \
         patch("app.database.get_supabase", new_callable=AsyncMock, return_value=failing), \
         patch("app.graph.nodes.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.graph.nodes.save_message", new_callable=AsyncMock):
        result = await collect_info_node(state, {})
    assert result.get("stage") != "patient_agent"
    assert result.get("pending_patients") is not None
```

Nota de mock: `_appt_client` devolve a mesma `data` para qualquer query (ignora os
filtros), então a seleção estreita e a ampla enxergam o mesmo conjunto de
`patient_id`. Os cenários acima já levam isso em conta.

Nota: o `_base_multi_patient_state` usa `phone="558199999999@s.whatsapp.net"`. Ajustar/garantir que `get_users_by_phone` está mockado (não vai ao banco).

- [ ] **Step 2: Rodar e ver falhar**

Run: `uv run pytest tests/test_process_message.py -k "autoselect or awaiting" -v`
Expected: FAIL (a auto-seleção estreita ainda não existe).

- [ ] **Step 3: Implementar**

Em `app/graph/nodes.py`:
1. Hoistar para o topo do módulo uma constante `_AFFIRMATIVE_WORDS = frozenset({"sim", "s", "yes", "y", "isso", "correto", "certo", "exato", "confirmado", "confirmo", "ok"})` e passar o `_affirmative` local (~813) a usá-la.
2. No bloco `if len(all_users) > 1:` (~905), ANTES da auto-seleção ampla atual, inserir a auto-seleção estreita:
   - Pegar a última mensagem humana (`last_human`, minúsculo). Se nenhuma palavra de `_AFFIRMATIVE_WORDS` aparecer nela, pular esta auto-seleção (segue pro código atual).
   - Calcular a janela em Recife: `hoje 00:00` até `depois de amanhã 00:00`, como datetimes aware em `ZoneInfo("America/Recife")`, usados via `.isoformat()` (offset-aware) nos filtros `gte`/`lt` de `start_time`.
   - Query: `appointments` com `patient_id in _user_ids`, `status='scheduled'`, `reminder_day_before_sent_at` não nulo (`.not_.is_("reminder_day_before_sent_at", "null")`), `confirmed_at` nulo (`.is_("confirmed_at", "null")`), `start_time` na janela. Selecionar `patient_id`.
   - Envolver a query em try/except: exceção → não auto-seleciona (fail-open), segue pro código atual.
   - `_awaiting_ids = {r["patient_id"] for r in (res.data or [])}`. Se `len(_awaiting_ids) == 1`, fazer `all_users = [u for u in all_users if u["id"] in _awaiting_ids]` (fica com 1). Senão, não mexe.
3. A auto-seleção ampla atual (qualquer consulta futura) fica logo abaixo, mas guardada por um novo `if len(all_users) > 1:` para NÃO rodar quando a estreita já singularizou (evita query à toa e mantém a escolha da estreita).
4. Fail-open: tanto a query estreita quanto a ampla ficam dentro de try/except; qualquer exceção → não auto-seleciona (não mexe em `all_users`), seguindo para o ramo do menu. A ampla hoje não tem try/except; passa a ter.

- [ ] **Step 4: Rodar e ver passar**

Run: `uv run pytest tests/test_process_message.py -k "autoselect or awaiting" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/graph/nodes.py tests/test_process_message.py
git commit -m "fix(confirmacao): confirma a consulta do lembrete sem menu em numero multi-paciente"
```

---

### Task 2: Casamento por nome robusto a sobrenome compartilhado

**Files:**
- Modify: `app/graph/nodes.py` (seleção de `pending_patients`, ~875-880)
- Test: `tests/test_process_message.py`

**Interfaces:**
- Consumes: lista `pending` (dicts com `patient_name`/`name`), `last_human` (str minúscula).
- Produces: função auxiliar `_match_pending_patient(pending: list[dict], last_human: str) -> dict | None`.

- [ ] **Step 1: Escrever os testes que falham**

```python
def test_name_match_ignores_shared_surname_picks_right_patient():
    from app.graph.nodes import _match_pending_patient
    pending = _passos_users()  # Daniela, Flavia, Silvia "de Souza Passos"
    assert _match_pending_patient(pending, "silvia de souza passos")["id"] == "silvia"
    assert _match_pending_patient(pending, "daniela")["id"] == "dani"

def test_name_match_shared_token_only_is_ambiguous():
    from app.graph.nodes import _match_pending_patient
    pending = _passos_users()
    assert _match_pending_patient(pending, "passos") is None  # só sobrenome → ambíguo

def test_name_match_by_option_number():
    from app.graph.nodes import _match_pending_patient
    pending = _passos_users()
    assert _match_pending_patient(pending, "3")["id"] == "silvia"
```

- [ ] **Step 2: Rodar e ver falhar**

Run: `uv run pytest tests/test_process_message.py -k "name_match" -v`
Expected: FAIL (`_match_pending_patient` não existe).

- [ ] **Step 3: Implementar `_match_pending_patient(pending, last_human)` em `app/graph/nodes.py`**

Regra: se `last_human.strip()` é um número `1..len(pending)`, devolve esse candidato. Senão, para cada candidato, pegar os tokens do nome (`patient_name` ou `name`, minúsculo, só palavras com len>2). Um token é "distintivo" se aparece em exatamente um candidato (contar ocorrências entre todos os candidatos). Candidato casa se algum token distintivo dele está em `last_human`. Se exatamente um candidato casa, devolve-o; senão `None`. Trocar o bloco inline ~875-880 por uma chamada a esta função.

- [ ] **Step 4: Rodar e ver passar**

Run: `uv run pytest tests/test_process_message.py -k "name_match or patient_selection" -v`
Expected: PASS (inclui os testes de seleção já existentes, sem regressão).

- [ ] **Step 5: Rodar a suíte inteira e commitar**

```bash
uv run pytest --tb=short
git add app/graph/nodes.py tests/test_process_message.py
git commit -m "fix(desambiguacao): casa paciente pelo nome distintivo, ignora sobrenome igual"
```
