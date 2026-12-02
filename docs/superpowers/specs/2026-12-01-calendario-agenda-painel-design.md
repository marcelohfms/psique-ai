# Calendário de bloqueio de agenda no painel — Design

Design doc. Data: 2026-12-01. Autoria: Ayexa + Claude. Segue a feature já mergeada (PR #374); ver `2026-12-01-bloqueio-agenda-painel-design.md`.

## Intenção e o porquê

A primeira versão deu à atendente uma tela simples de bloqueio (formulário + listas). A Ayexa quer uma tela de calendário de verdade, no estilo do Google Calendar, para achar datas e editar com facilidade, enxergando a disponibilidade real (livre, ocupado, bloqueado). E quer poder mexer também nos bloqueios que já existem (os migrados do código), não só nos que a atendente criou.

## Metas

A tela `/agenda` vira um calendário com duas visões, alternáveis: Mês (visão geral, cada dia colorido pelo que está em vigor) e Semana (grade de horas mostrando, por slot, livre, ocupado por consulta, ou bloqueado). Seletor de mês e ano. Um médico por vez, por aba.

Ao clicar num horário (ou dia), abre um menu de ação: bloquear só aquele horário, a manhã, a tarde, o dia inteiro, ou adicionar à seleção; num slot já bloqueado, liberar; num dia de exceção vinda do código, remover a exceção.

Um quadro separado de seleção múltipla: com ele ligado, clicar em vários horários ou dias (dia inteiro pelo cabeçalho) junta tudo e bloqueia de uma vez, útil para recesso.

Os bloqueios já em vigor (origem `code`) passam a aparecer e a ser editáveis. Como nem toda linha `code` é bloqueio (algumas adicionam horário fora da grade), cada uma é rotulada pelo que faz: bloqueia o dia, bloqueia parte, ou adiciona horário. O botão para desfazer é neutro ("Remover exceção").

Visual: estilo Google Calendar com a identidade da Psique (Fira Sans, roxo `#6d5b8f` no chrome), flat, ícones em SVG (não emoji). Cores de status determinísticas e semânticas: verde = livre, azul = ocupado (consulta), vermelho = bloqueado, âmbar = feriado, cinza hachurado = fora da grade, roxo = selecionado. Mockup aprovado: `.superpowers/brainstorm/.../calendario-v3.html`.

## Não-metas

Não é objetivo editar a grade semanal base nem criar horário extra pela atendente (ela só tira disponibilidade; os `code` aditivos existentes aparecem e podem ser removidos, mas não criados pelo painel). Edição fina de evento de consulta continua no fluxo normal, fora daqui.

## Restrições

Painel e Eva seguem serviços separados; o painel chama a Eva por `eva_client` e lê o Supabase. A grade e o Calendar são da Eva. `grid_violation` é síncrona (leitura só por cache). PT-BR, sem travessão. Worktree, nunca na main.

## Decisões de construção

### Limpeza final (cutover do dicionário)

A migração já rodou em produção (49 linhas `code` na tabela). Agora é seguro remover o `SCHEDULE_EXCEPTIONS` e os reads de fallback (`_day_override`/`_merged_exceptions`) de `app/google_calendar.py`, deixando a tabela como fonte única. Sem isso, remover um bloqueio `code` cairia no fallback e não surtiria efeito. O script `scripts/migrate_schedule_exceptions.py` e seu teste são aposentados (dados vivem no banco); se quisermos reseed futuro, guardamos os dados dentro do próprio script. Testes que dependiam do dicionário passam a semear a tabela/cache.

### Endpoints novos na Eva (quem conhece grade + Calendar)

`GET /admin/panel/schedule/month?doctor=&year=&month=` devolve, por dia do mês, o tipo em vigor: `dia_bloqueado`, `bloqueio_parcial`, `feriado`, `horario_extra` ou `nenhum`, mais o `id` da linha quando houver. Deriva de `effective_override` (cache) vs grade; não toca no Calendar, então é rápido.

`GET /admin/panel/schedule/week?doctor=&start=` devolve, por dia e por hora da grade daquele dia, o status: `free`, `busy` (consulta no Calendar), `blocked` (com o `id` da linha) ou fora da grade (ausente). Lê o Calendar do médico na semana para o `busy`.

Bloqueio em lote: o endpoint de bloquear passa a aceitar uma lista de itens `{date, scope, hours?}` (ou o painel chama o atual item a item). Decisão: lista única no endpoint, devolvendo resultado por item e os horários pulados por já terem consulta. Reaproveita a composição numa linha `panel` por dia.

Liberar/remover continua no `/unblock` por `id` da linha (agora também para linhas `code`).

### Painel (reescrita da tela /agenda)

Calendário Mês/Semana no estilo do mockup aprovado, com seletor de mês/ano, abas por médico, menu de ação por slot/dia, quadro de seleção múltipla, e as cores de status determinísticas. Segue o padrão das outras telas (CSS no template + JS, como `retornos.html`). Busca dados dos endpoints `month`/`week` via `eva_client`; bloquear/liberar via os endpoints de block/unblock. Trata `EvaUnavailable`/`EvaTimeout` como as demais rotas.

## O que fica a cargo de quem implementa

Estrutura fina do JS do calendário (navegação, render, estado de seleção). Formato exato dos payloads dos endpoints novos. Cache leve no painel para não re-bater a Eva a cada clique. Acessibilidade do mockup (foco de teclado, contraste ≥ 4.5:1, `prefers-reduced-motion`), seguindo o checklist da skill ui-ux-pro-max.

## Testes

Eva: unit do cálculo de status por dia (month) e por slot (week), incluindo `busy` mockado do Calendar; bloqueio em lote pulando consulta; cutover (grade lê só a tabela). Painel: rotas e render mockando `eva_client`/Supabase, na suíte do dashboard. Rodar `uv run pytest` (app) e a suíte do dashboard.
