# Endereço do paciente no cadastro e no painel

Data: 2026-12-02
Tipo: mudança pequena

## Intenção e o porquê

A clínica precisa do endereço completo do paciente para emitir receita, principalmente a de controle especial (receituário de medicamento controlado), que exige por lei o endereço completo de quem vai usar o medicamento. Hoje a Eva não coleta endereço em lugar nenhum, e a atendente não tem onde registrar isso na ficha. A ideia é incluir o pedido de endereço na coleta de dados cadastrais da Eva e adicionar um campo no painel da atendente para ela editar.

## Objetivos

Coletar o endereço completo do paciente durante o cadastro, no estilo da Zoe: o paciente manda o CEP e o número, a Eva consulta o CEP e preenche sozinha rua, bairro, cidade e estado. Quando a consulta não der certo, a Eva pede o endereço completo numa linha e separa o que der. Guardar essas partes na ficha do paciente. Deixar a atendente ver e corrigir cada parte no painel.

## Não objetivos

Não vamos fazer o paciente responder uma pergunta por campo. Não vamos montar nem formatar a receita a partir desses campos; eles só guardam o dado para quem emite a receita usar. A consulta de CEP preenche o endereço, mas não bloqueia nem rejeita o cadastro quando falha.

## Anti objetivos

Travar o agendamento por falta de endereço seria um fracasso. A Eva pede o endereço mas não bloqueia o cadastro se o paciente não quiser informar na hora, igual já acontece com o CPF. A rede de segurança é a atendente preencher no painel depois.

## Restrições

Padrão de parágrafos corridos e tom acolhedor nas mensagens da Eva. A gravação final passa pelo `upsert_user` (shim) que já roteia qualquer campo que não seja de contato nem de responsável para a tabela `patients`, então basta a coluna existir. A consulta de CEP é uma chamada externa, então precisa de timeout curto e de tratar falha sem derrubar o cadastro; na consulta sai só o CEP, nada que identifique o paciente. Toda mudança precisa de testes passando no CI, conforme o CLAUDE.md, e o teste da consulta de CEP vai com a chamada externa mockada. O trabalho nasce numa git worktree própria, nunca direto na main.

## Abordagens consideradas

Campo único de texto livre. Uma coluna `address` só, com a resposta inteira do paciente. Simples, mas deixa pra atendente o trabalho de ler e separar na hora de emitir a receita.

Campos estruturados com uma pergunta por campo. Precisão máxima, mas vira muita pergunta no WhatsApp e cansa o paciente.

Pergunta única com separação automática, estilo Zoe (escolhida). A Eva faz uma pergunta só, e a própria saída estruturada dela quebra o endereço em partes (CEP, rua, número, complemento, bairro, cidade, estado). Guardamos também o texto cru que o paciente mandou, como rede de segurança pra quando a separação falhar. No painel, a atendente vê as partes já preenchidas e corrige campo a campo. Junta a conversa leve do campo único com os dados limpos dos campos estruturados. Custa mais colunas no banco e mais campos no painel, o que vale a pena pra receita de controlado.

Consulta de CEP por cima da separação automática (escolhida). Reforça a opção acima: em vez de depender só da separação feita pela Eva, o CEP informado pelo paciente é consultado num serviço público dos Correios, que devolve rua, bairro, cidade e estado da base oficial. O paciente passa a mandar CEP e número, e a Eva completa o resto. É mais confiável pra receita e exige menos do paciente. O custo é a dependência externa e o caminho de falha, que cai de volta na separação automática.

A Ayexa escolheu a pergunta única com separação automática mais a consulta de CEP, com todas as partes. Serviço de CEP: ViaCEP, com a BrasilAPI como reserva.

## O que foi decidido

O endereço vira oito colunas novas em `patients`: o texto cru que o paciente mandou mais as sete partes separadas. Os nomes propostos são `address_raw`, `address_zip` (CEP), `address_street` (rua), `address_number` (número), `address_complement` (complemento), `address_neighborhood` (bairro), `address_city` (cidade) e `address_state` (estado/UF). Os nomes exatos ficam a cargo de quem implementa.

A Eva pede o endereço para todo paciente no cadastro, novo ou retornante, porque receita serve para os dois. A pergunta pede o CEP e o número, mais o complemento se houver. Com o CEP, a Eva consulta o serviço público e preenche rua, bairro, cidade e estado. Quando a consulta falha, o CEP não existe ou o paciente não sabe o CEP, a Eva pede o endereço completo numa linha e a própria saída estruturada dela separa o que der. O texto cru do paciente é sempre guardado junto. Se o paciente não informar nada, a Eva aceita e segue, sem travar o agendamento. Posição na ordem da coleta: logo depois do e-mail. Essa posição e a condição de ser opcional são decisões minhas, dentro do que combinamos.

A consulta de CEP usa o ViaCEP, com a BrasilAPI como reserva quando o ViaCEP não responder. Timeout curto, e qualquer falha cai no caminho de pedir o endereço completo, sem derrubar o cadastro. Sai só o CEP na consulta.

No painel da atendente, o endereço entra na ficha do paciente como um bloco próprio com as sete partes já preenchidas pela Eva, cada uma editável. O texto cru não aparece como campo editável; ele é só a rede de segurança por trás. Todas as colunas de endereço entram na lista de campos que o painel pode gravar.

A correção de endereço que o paciente pedir pela Eva depois do cadastro continua seguindo o fluxo atual de alteração cadastral, que avisa a atendente. A atendente então ajusta pelo painel. Não criamos ferramenta nova para a Eva alterar endereço sozinha.

## O que fica a cargo de quem implementa

Onde o endereço é tocado no código: migração nova em `supabase/migrations` criando as colunas de endereço em `patients`; módulo novo de consulta de CEP (ViaCEP com BrasilAPI de reserva, timeout curto, retorno vazio em caso de falha) em `app/`; os campos das partes no schema `CollectInfoOutput` (`app/graph/schemas.py`), para a Eva devolver o endereço já separado; os mesmos campos no estado do grafo (`app/graph/state.py`); novo item e regra na FASE 2 do prompt de coleta (`app/graph/prompts.py`), pedindo CEP e número e instruindo o caminho de reserva do endereço completo; a chamada da consulta de CEP e a inclusão dos campos de endereço no laço que lê a saída da LLM, na gravação incremental por turno e na gravação final do cadastro (`app/graph/nodes.py`), seguindo o mesmo caminho do `consultation_reason`; as colunas de endereço na lista `_PATIENT_FIELDS` do painel (`dashboard/attendant_db.py`); bloco novo de endereço no formulário da ficha (`dashboard/templates/atendente.html`); e testes cobrindo a consulta de CEP mockada, a coleta com separação e a gravação pelo painel, conforme o CLAUDE.md.

Onde a consulta de CEP é disparada (dentro do nó de coleta ou num passo próprio) fica a cargo de quem implementa.

O texto exato da pergunta da Eva e os rótulos dos campos no painel ficam a cargo de quem implementa, dentro do tom da clínica.
