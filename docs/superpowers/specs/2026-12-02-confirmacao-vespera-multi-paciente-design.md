# Confirmação de véspera em número com vários pacientes — design (curto)

Data: 2026-12-02
Branch alvo: nova worktree a partir da `main`

## Intenção e porquê

Número com vários pacientes adultos (ex.: família de Souza Passos, 5581998483157:
Silvia, Daniela e Flavia no mesmo WhatsApp). O lembrete de véspera foi sobre a
consulta da Silvia (03/12). A pessoa respondeu "Confirmado" e a Eva, em vez de
confirmar a consulta da Silvia, abriu o menu "para qual paciente?" e entrou em loop.

Duas causas:

1. A auto-seleção de paciente em `collect_info_node` (app/graph/nodes.py, ~905-923)
   considera **qualquer** consulta futura marcada. Como Silvia (03/12) e Daniela
   (11/12) tinham consulta futura, empatou e caiu no menu — mesmo a confirmação
   sendo inequívoca (só a da Silvia tinha recebido lembrete e estava na véspera).
2. O casamento por nome na seleção (~875-880) casa por qualquer palavra do nome.
   Com sobrenome igual ("de Souza Passos") nas três, digitar "Silvia de Souza Passos"
   casou "souza"/"passos" na primeira da lista (Daniela). Daí o loop pedindo Daniela.

## Objetivo

Resposta afirmativa a um lembrete de confirmação, em número com vários pacientes,
confirma a consulta **do lembrete** direto, sem menu — igual já acontece hoje em
número de um paciente só. E, quando o menu precisar mesmo aparecer, escolher pelo
nome não pode pegar a primeira da lista por causa do sobrenome compartilhado.

## Não-objetivos / anti-objetivos

- Não mudar o comportamento de número com um paciente só.
- Não fazer a confirmação automática no código fora da Eva (era o Caminho 2, descartado).
- Não bloquear que o número confirme a consulta de outra pessoa da casa — as três
  dividem o mesmo WhatsApp, não dá pra saber qual delas digitou.
- Não mexer no cron de lembretes (`scripts/send_appointment_reminders.py`).

## Restrições

- Decisão de roteamento determinística, sem depender da LLM.
- Fail-open: se a consulta ao banco falhar, cai no comportamento atual (não trava).
- A guarda de propriedade de `confirm_attendance` (`_appt_belongs_to_sender`) continua
  valendo — ninguém confirma consulta de um paciente que não é do número.
- Testes em `tests/test_process_message.py`, conforme CLAUDE.md.

## Caminhos considerados

1. **Escolhido.** Restringir a auto-seleção ao contexto do lembrete de confirmação e
   consertar o casamento por nome. Mudança pequena, num ponto só, e reaproveita o
   fluxo de confirmação que já funciona (patient_agent → `confirm_attendance`).
2. Confirmação determinística no código, sem a Eva. Mais à prova de falha, porém novo
   caminho de código e duplica a lógica de modalidade que já existe. Descartado por
   custo alto pra ganho pequeno.
3. Gravar o `appointment_id` do lembrete no checkpoint quando o cron envia, e consumir
   na resposta. Amarra exato, mas cron escrevendo no checkpoint é frágil (checkpoint
   stale/ausente quebra). Descartado.

## Como vai ser feito (Caminho 1)

1. **Auto-seleção pelo lembrete de confirmação** em `collect_info_node`
   (app/graph/nodes.py), no bloco de `len(all_users) > 1`. Antes da seleção ampla
   atual (qualquer consulta futura), calcular o conjunto "aguardando confirmação":
   consultas dos pacientes do número com `status='scheduled'`,
   `reminder_day_before_sent_at` não nulo, `confirmed_at` nulo e `start_time` entre
   hoje 00:00 e depois de amanhã 00:00 (fuso Recife — cobre a véspera e a resposta na
   manhã do dia). Essa auto-seleção só dispara quando a última mensagem humana é
   afirmativa (reusar o conjunto `_affirmative` já existente) e exatamente **um**
   paciente tem consulta nesse estado. Nesse caso, seleciona esse paciente e segue pro
   `patient_agent`, que confirma via `confirm_attendance`. Se não for afirmativa, ou se
   não houver (ou houver mais de um) aguardando confirmação, cai no comportamento atual
   (seleção ampla / menu). Assim, pedido comum sobre outra paciente da casa não é
   sequestrado.

2. **Casamento por nome robusto a sobrenome igual**, na seleção de `pending_patients`
   (~875-880). Ao casar pelo texto digitado, ignorar as palavras que aparecem em mais
   de um candidato (sobrenomes comuns) e casar só pelas palavras que distinguem um
   paciente dos outros (ex.: o primeiro nome). Se o texto bater exatamente um candidato,
   seleciona; senão, repergunta. Continua aceitando o número da opção (1/2/3).

3. **Testes** em `tests/test_process_message.py`:
   - Número com vários pacientes, só uma consulta aguardando confirmação, resposta
     afirmativa → auto-seleciona esse paciente, sem menu.
   - Número com duas consultas futuras, nenhuma aguardando confirmação → ainda mostra
     o menu (sem regressão).
   - Seleção por nome com sobrenome igual → digitar o nome completo seleciona o
     paciente certo, não a primeira da lista.

## O que fica a cargo de quem implementar

- Limites exatos da janela de tempo (hoje 00:00 até depois de amanhã 00:00, Recife).
- Implementação exata do casamento por palavra que distingue (token único entre os
  candidatos).
