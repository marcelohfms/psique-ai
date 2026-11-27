# Design: sincronizar edições de consulta no Calendar, Drive e planilha

Data: 2026-11-27
Autor: Ayexa + Claude

## Intenção e o porquê

Hoje, quando a atendente corrige o nome de um paciente no painel, a mudança grava só na
tabela `patients`. O nome velho fica congelado no evento do Google Calendar, no nome do
arquivo do comprovante no Drive e na linha da planilha Pagamentos. Foi exatamente o caso do
Arthur (26/11/2026): o paciente estava gravado com o nome da mãe, Thassia, e a correção teve
que ser feita à mão em quatro frentes por script one-off.

O objetivo é acabar com essa correção manual. Toda edição de consulta feita pela clínica
(nome do paciente, data, hora, duração, médico) deve se refletir sozinha nas três frentes
externas: Google Calendar, arquivo do comprovante no Drive e linha(s) da planilha Pagamentos.

## Goals

- Editar o nome do paciente no painel atualiza, sem ação manual, o evento do Calendar, o nome
  do arquivo do comprovante no Drive e a(s) linha(s) da planilha Pagamentos de todas as
  consultas daquele paciente que ainda carregam o nome antigo.
- Remarcar (data, hora, duração, médico) atualiza o Calendar (já faz) e também renomeia o
  comprovante e ajusta a linha da planilha, que hoje ficam com a data antiga.
- Existir um botão no painel para ressincronizar uma consulta na hora, que faz o mesmo que a
  correção manual de hoje, para casos antigos ou quando uma sincronização automática falhar.
- A lógica de sincronização ser única, idempotente e testável; rodar duas vezes seguidas dá o
  mesmo resultado e não cria duplicatas.

## Non-goals

- Não vamos reconciliar automaticamente mudanças feitas direto no banco ou por script
  (sem passar pelo painel). A fonte dos disparos é a edição no painel e o botão manual.
- Não vamos mexer em entradas manuais da clínica no Calendar nem na planilha. Só tocamos o
  que o bot criou e o que casa com a consulta.
- Não vamos trocar o nome do contato (o responsável). O contato continua sendo dele; só o
  nome do paciente se propaga.
- Não é um cron de reconciliação periódica (descartado abaixo).

## Anti-goals

- Nada de renomear arquivo do Drive que não foi o bot que criou (dá 404 e é de outra conta).
- Nada de apagar linha da planilha nem recriar evento do Calendar quando um simples patch
  resolve. Recriar evento gera duplicata.
- A sincronização nunca pode travar o salvamento da edição no banco. Se uma frente externa
  falhar, a edição permanece salva e a atendente é avisada do que ficou pendente.

## Constraints (o que o código impõe hoje)

- Dois serviços separados. O painel da atendente é o pacote `psique-dashboard` (pasta
  `dashboard/`), que NÃO importa de `app/` e tem cópias próprias de `build_receipt_filename`,
  `_set_hyperlink_cell`, `_append_payment_sheet`, `upload_comprovante`. A edição de nome mora
  em `dashboard/attendant_db.py::update_patient`. A remarcação mora em
  `app/panel_appointments.py::apply_edit`.
- O evento do Calendar é ancorado em `appointments.appointment_id`. Sólido: dá para dar
  `events().patch` direto.
- O comprovante NÃO guarda o id da consulta. O evento `payment_receipt_registered` tem
  `patient_name`, `amount`, `payment_type`, `drive_link`, `appointment_dt` e `file_md5`, mas
  nenhum `appointment_id`. A planilha Pagamentos tem as colunas Data do Pagamento, Paciente,
  Médico, Data da Consulta, Valor, Telefone, Tipo, Forma de Pagamento, Comprovante,
  Conferência Humana; também sem id da consulta.
- Logo, o vínculo comprovante → consulta hoje é pelo par (telefone + data da consulta). O
  arquivo é identificável pelo `drive_link`; a linha da planilha, pelo mesmo link na coluna
  Comprovante (hyperlink).
- Uma consulta pode ter mais de uma linha e mais de um comprovante (taxa de reserva e valor
  da consulta). Todas precisam ser ajustadas.
- O nome do arquivo do comprovante embute nome, data e valor. Então mudar nome OU data obriga
  a renomear o arquivo e reescrever a coluna Comprovante com o mesmo texto novo.
- `_set_hyperlink_cell` (textFormatRuns) preserva o hyperlink; `values().update` apagaria o
  link.

## Approaches consideradas

1. Sync inline em cada ação de edição. Cada função de edição dispara a correção nas três
   frentes na hora de salvar, reusando a lógica da correção manual. Rápido, mas a lógica fica
   espalhada entre os dois serviços, duplicada, e sem um ponto único de conserto.

2. (ESCOLHIDA) Função única de ressincronizar consulta, com o banco como verdade, chamada por
   todos os caminhos de edição e por um botão manual no painel. Uma lógica só, idempotente,
   testável, que também substitui os scripts one-off. Melhoria durável: passar a carimbar o
   `appointment_id` no evento de pagamento daqui pra frente, deixando o vínculo determinístico;
   registros antigos continuam no par telefone + data.

3. Cron de reconciliação periódica que compara banco com Calendar, Drive e planilha e conserta
   o que divergir. Pega erro de qualquer origem, mas tem atraso e corre risco de mexer em
   entradas manuais legítimas da clínica. Descartado por risco e complexidade.

A Ayexa escolheu a 2.

## O design (abordagem 2)

### Função única

Criar `sync_appointment_external(appointment_id)` que, a partir do estado atual do banco,
deixa as três frentes batendo com a verdade:

- Lê a consulta (`appointments` por `appointment_id`), o paciente (`patients.name`,
  `social_name`), o médico e a agenda (`doctors.agenda_id`), a data/hora e a duração.
- Calendar: `events().patch` no `appointment_id`, reescrevendo `summary` e a linha
  `Paciente:` da descrição com o nome atual, e start/end quando a data ou a duração mudaram.
  Nunca recria o evento quando o patch resolve. Preserva médico, modalidade, número, e-mail do
  responsável e as notas (1ª/2ª hora).
- Comprovantes: acha os eventos `payment_receipt_registered` da consulta (ver vínculo abaixo).
  Para cada um, recalcula o nome canônico com `build_receipt_filename(nome, data, valor)`,
  renomeia o arquivo no Drive com `rename_file` (só se o bot criou e casa com a consulta), e
  reescreve a coluna Comprovante da linha correspondente com `_set_hyperlink_cell`, usando o
  mesmo texto que o Drive passou a ter.
- Planilha: na(s) linha(s) da consulta, ajusta Paciente (coluna B), Data da Consulta (coluna
  D) e Médico (coluna C) conforme o banco, além da coluna Comprovante já citada.

A função é idempotente: se já está tudo certo, ela confere e não muda nada. Rodar de novo é
seguro.

### Vínculo comprovante → consulta

- Daqui pra frente: carimbar `appointment_id` no metadata do evento
  `payment_receipt_registered` (nos dois pontos que gravam, `app/graph/tools.py` e
  `dashboard/payments.py`). A sincronização passa a casar por id, determinístico.
- Para o passado: cair no par (telefone + data da consulta). Numa mudança de data, a busca é
  pela data ANTIGA (a nova ainda não existe em lugar nenhum); por isso a função que dispara na
  remarcação passa a data antiga junto. A linha da planilha é localizada pelo telefone + Data
  da Consulta antiga + o `drive_link` na coluna Comprovante, que é a âncora estável do arquivo.

### Onde a função mora (os dois serviços)

Decisão do builder: a lógica precisa ser chamável pelo bot (`app/`) e pelo painel
(`dashboard/`), que hoje não importa `app`. Opções: (a) criar um módulo compartilhado que os
dois importam; (b) o `dashboard` passar a importar `app`; (c) duplicar (rejeitado, é a dor
atual). Recomendo (a): um módulo pequeno e sem dependências pesadas com a função de sync e os
helpers de nome/planilha/Drive, importado pelos dois. Esta escolha fica marcada como decisão
do builder e deve ser confirmada no design.

### Disparos

- Edição de nome do paciente (`dashboard/attendant_db.py::update_patient`): depois de gravar
  `patients.name`, se o nome mudou, chamar o sync para todas as consultas daquele paciente que
  ainda carregam o nome antigo (passado e futuro, porque comprovante e planilha são registro
  financeiro).
- Remarcação / edição de consulta (`app/panel_appointments.py::apply_edit`): já mexe no
  Calendar; passar a chamar o sync (com a data antiga em mãos) para renomear comprovante e
  ajustar a linha.
- Botão manual "Ressincronizar" no painel, por consulta: chama a mesma função na hora.

### Falha parcial

A edição no banco salva primeiro. A sincronização externa roda em seguida, best-effort. Se
uma frente falhar (API do Drive, Sheets ou Calendar fora), a edição continua salva e a
atendente vê um aviso claro dizendo qual frente ficou pendente, com o botão para tentar de
novo. Nunca travar o save por causa de uma API externa.

### Casos de borda

- Vários comprovantes na mesma consulta (taxa + consulta): ajustar todos.
- `file_md5` repetido / arquivo reusado entre pacientes: só renomear se o arquivo casa
  unicamente com esta consulta; senão pular e avisar.
- Arquivo de outra conta no Drive (sem permissão): pular e avisar; não dá 404 na cara da
  atendente.
- Entrada manual da clínica no Calendar ou linha manual na planilha: não tocar; a função só
  age no evento ancorado no `appointment_id` e na linha cujo link casa.

## Tests

Seguindo o CLAUDE.md: um arquivo por camada, integração mockando Supabase, Google Calendar,
Drive e Sheets.

- `sync_appointment_external`: nome mudou (renomeia Drive, reescreve colunas B e I, patch no
  Calendar), data mudou (coluna D, nome do arquivo com data nova, start/end no Calendar),
  idempotência (segunda rodada não muda nada), falha parcial (Sheets fora, Calendar e Drive
  ok, retorna aviso), vários comprovantes, arquivo de outra conta (pula e avisa).
- Disparo no `update_patient`: nome mudou chama o sync para as consultas do paciente; nome
  igual não dispara.
- Disparo no `apply_edit`: remarcação renomeia o comprovante com a data nova.
- Carimbo do `appointment_id`: novos eventos `payment_receipt_registered` saem com o id.

## Decisões tomadas no builder-check (2026-11-27)

Estas são chamadas minhas, confirmadas aqui para o builder não precisar adivinhar:

- Âncora da linha da planilha: o id do arquivo no Drive, lido do URI do hyperlink dentro de
  `textFormatRuns` da coluna Comprovante (format.link.uri), não o texto da célula. O sync lê o
  `gridData` da coluna Comprovante para localizar a(s) linha(s) cujo link casa com o
  `drive_link` do evento de pagamento. Ler a coluna inteira a cada sync é aceitável (uma
  chamada). Quando telefone + data casam com mais de uma linha, são os vários comprovantes da
  MESMA consulta (taxa + consulta): ajustar todas.
- Forma canônica do nome: a mesma que a gravação usa hoje, `_display(patient)`, que é
  "Nome (nome_social)" quando há nome social e só o nome quando não há. Vale nas três frentes,
  inclusive dentro de `build_receipt_filename`, para a sincronização ser idempotente e casar o
  nome antigo.
- Formato canônico da data da consulta, daqui pra frente: "%d/%m/%Y %H:%M" (ex.
  "25/11/2026 15:00"), que é o que a planilha já mostra. Para casar registros antigos gravados
  em formatos diferentes, casar pela parte da data (antes do espaço) mais o telefone, que é
  robusto aos formatos. A 1ª consulta dividida (duas partes) casa pelo prefixo de data.
- Nome antigo no gatilho de edição: `update_patient` passa a ler `patients.name` ANTES de
  gravar e entrega o nome antigo ao sync, para localizar e recalcular os registros antigos.
- Carimbo do `appointment_id` daqui pra frente: gravar também em
  `app/graph/tools.py::register_payment` (hoje não grava; o dashboard já grava). O matcher
  aceita id único, ids separados por vírgula (1ª consulta dividida, como o dashboard já faz) e
  ausência total (cai no par telefone + data). Sem backfill dos eventos antigos; o passado usa
  o fallback telefone + data.
- Acesso do dashboard ao Calendar: o módulo compartilhado resolve o `agenda_id` do médico pela
  tabela `doctors` no Supabase e usa o mesmo `GOOGLE_REFRESH_TOKEN` (o bot já fala com o
  Calendar com esse token). O builder confirma a concessão do escopo calendar antes de fechar a
  opção do módulo compartilhado.

## Decisão da Ayexa sobre completeza da planilha (2026-11-27)

A Ayexa escolheu varrer a planilha por telefone mais data da consulta. O sync não depende do
evento de comprovante para achar a linha. Ele procura na planilha todas as linhas que casam com
o telefone e a data daquela consulta e corrige só essas. Isso pega também as linhas que não têm
comprovante nenhum: dinheiro, taxa isenta, cortesia, pagamento por link sem comprovante e linhas
antigas anteriores aos eventos. A varredura olha todas as linhas para encontrar as certas, mas
só altera as linhas daquela consulta daquele paciente; o resto da planilha fica intocado. Numa
mudança de data, a busca usa a data antiga, que é a que está gravada na linha.

Consequência para o design: a frente da planilha deixa de ser guiada só pelo evento de
comprovante. A âncora do arquivo no Drive (o link na coluna Comprovante) continua valendo para
renomear o arquivo, mas a correção das colunas Paciente, Data da Consulta e Médico passa a valer
para toda linha que case com telefone mais data, tenha ou não comprovante.

## O que fica a cargo do builder

- Confirmar onde a função mora (recomendação: módulo compartilhado importado pelos dois
  serviços) e como os dois serviços passam a compartilhar os helpers hoje duplicados.
- A forma exata do aviso de falha parcial na interface do painel.
- O lugar e o rótulo do botão "Ressincronizar" na tela da consulta.
