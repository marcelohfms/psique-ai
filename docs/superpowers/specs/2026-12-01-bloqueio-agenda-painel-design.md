# Bloqueio de agenda pelo painel (atendente)

Design doc. Data: 2026-12-01. Autoria: Ayexa + Claude.

## Intenção e o porquê

Hoje, bloquear a agenda de um médico depende da Ayexa. O bloqueio tem duas
metades: os eventos "🔒 Bloqueado" no Google Calendar (o que o médico vê) e a
regra que faz a Eva parar de oferecer o horário, escrita no dicionário
`SCHEDULE_EXCEPTIONS` em `app/google_calendar.py`. Mexer nessa segunda metade
exige editar código e dar deploy, então só a Ayexa faz.

A intenção é tirar a Ayexa desse caminho. A atendente passa a bloquear e liberar
a agenda sozinha, pelo painel, e o bloqueio continua aparecendo no Google
Calendar do médico.

## Metas

A atendente, pelo painel, consegue bloquear a agenda de um médico em três
alcances: dia inteiro, um turno (manhã ou tarde) ou apenas alguns horários de um
dia. O bloqueio também pode cobrir uma faixa de dias de uma vez (ex.: recesso de
segunda a sexta num clique).

Todo bloqueio feito pelo painel faz duas coisas, sem deploy: a Eva para de
oferecer aqueles horários na mesma hora, e os eventos "🔒 Bloqueado" aparecem no
Calendar do médico.

A atendente vê a lista de bloqueios que ela criou e consegue liberar qualquer um
deles, o que remove a regra e apaga os eventos do Calendar.

Os feriados nacionais e de Recife bloqueiam a agenda dos dois médicos
automaticamente, todo ano, sem ninguém redigitar. Isso inclui os feriados móveis
(Carnaval, Sexta-feira Santa, Corpus Christi), calculados a cada ano. Quando um
médico decidir atender num feriado, a atendente libera aquele feriado para aquele
médico pelo painel, e a liberação manual ganha do feriado automático.

## Não-metas

Não é objetivo dar à atendente o poder de abrir horário fora da grade. Pelo
painel ela só tira disponibilidade, nunca estende expediente. As exceções que
adicionam horário (ex.: Júlio atendendo numa terça, manhã estendida até 13h)
continuam existindo, mas são editadas pela Ayexa direto na tabela do Supabase,
não pela atendente.

Mudança permanente de grade (a grade semanal em si) continua sendo
`SCHEDULE_CHANGES` no código, fora deste escopo. O que migra para a tabela são as
exceções por data (`SCHEDULE_EXCEPTIONS`), não a grade base (`DOCTOR_SCHEDULES`).

Não é objetivo bloqueio recorrente semanal (ex.: "toda segunda"). O alcance é
por data ou faixa de datas.

## Anti-metas (o que seria fracasso mesmo funcionando)

Criar bloqueio em cima de consulta já marcada e sumir com ela da grade sem
avisar ninguém. A regra: antes de bloquear, pular os horários que já têm consulta
e devolver à atendente a lista do que foi pulado, para ela decidir se cancela à
parte.

Duas fontes de verdade que divergem (painel e Eva com regras próprias). A regra
de grade mora num lugar só.

A Eva passar a gastar token da OpenAI por causa do bloqueio. O caminho é código
determinístico, sem LLM.

## Restrições

O painel (`dashboard/`) e a Eva (`app/`) são serviços separados. O painel não
tem acesso ao Google Calendar e não importa `app.*`. Ele fala com a Eva por
`eva_client.post()` batendo em endpoints `/admin/panel/...`, com o segredo
`ADMIN_SECRET`. O Calendar e as regras de grade são da Eva.

O `SCHEDULE_EXCEPTIONS` é lido em vários pontos de `app/google_calendar.py`, não
só no `grid_violation`: na geração dos slots oferecidos, nos resumos em texto
para a LLM, e no caminho de remarcação em `app/graph/tools.py`. O bloqueio do
banco precisa ser visto por todos eles.

O deploy é por push na `main` (Easypanel). A Eva roda hoje como serviço único.

## Abordagens consideradas

**Forma 1 (escolhida): tudo pela Eva, com fonte única.** O painel chama um
endpoint novo na Eva. A Eva grava o bloqueio numa tabela do Supabase e cria/apaga
os eventos no Calendar. Dentro dessa forma, decidimos unificar: a tabela vira a
fonte única das exceções por data, o `SCHEDULE_EXCEPTIONS` do código é migrado
para ela e sai do código. As funções de grade passam a ler só a tabela.
Reaproveita o trilho painel→Eva e o acesso ao Calendar que a Eva já tem, sem
duplicar regra e sem duas fontes que possam divergir.

**Forma 2: painel direto no Supabase e no Calendar.** O painel grava sozinho e
ganha credencial própria do Google. Descartada: duplica o acesso ao Calendar e a
regra de pular horário ocupado em dois serviços, com risco de divergir.

**Forma 3: Calendar como fonte única.** A Eva lê o próprio Calendar ao vivo para
saber o que está bloqueado, aposentando o dicionário. Descartada: faz toda
consulta de horário bater na API do Google e exige interpretar eventos; mais
pesada e mexe mais do que o necessário.

## Como fica (as decisões já tomadas)

### Tela no painel

Rota nova no `dashboard/` (ex.: `/agenda`), protegida pela mesma autenticação
das outras páginas. A atendente escolhe o médico, uma data inicial e uma data
final (iguais quando é um dia só), e o alcance: dia inteiro, só a manhã, só a
tarde, ou horários específicos (marcando as horas). Abaixo, a lista de bloqueios
ativos criados pelo painel, cada um com botão "Liberar".

Esboço:

```
Bloquear agenda
  Médico:  ( ) Dr. Júlio   (•) Dra. Bruna
  De:   [ 28/12/2026 ]   Até: [ 31/12/2026 ]
  Bloquear:  (•) Dia inteiro
             ( ) Só a manhã
             ( ) Só a tarde
             ( ) Horários específicos:  [ ]9h [ ]10h [x]11h [x]14h ...
                              [ Bloquear ]

Bloqueios ativos
  Dra. Bruna · 28/12 a 31/12 · dia inteiro        [ Liberar ]
  Dr. Júlio  · 18/12 · 11h, 14h                   [ Liberar ]
```

A faixa de dias (De/Até diferentes) vale para dia inteiro, manhã ou tarde.
"Horários específicos" é sempre de um dia só, porque dias da semana diferentes
têm grades diferentes e marcar horas para uma faixa seria ambíguo. Nesse modo, a
tela desabilita o campo "Até" e a lista de horas oferecidas vem da grade do
médico naquele dia. Decisão de design, para manter a tela sem armadilha.

A tela também mostra os feriados que estão chegando (no horizonte), já marcados
como bloqueados para os dois médicos, cada um com um botão de liberar por médico,
para o caso de um deles decidir atender naquele feriado. Liberar ali é o override
descrito na seção de feriados.

### Tabela nova no Supabase (fonte única)

Uma linha por (médico, data) com exceção. É a tradução fiel do
`SCHEDULE_EXCEPTIONS` de hoje: cada linha diz quais são as janelas efetivas
daquele dia, no mesmo formato de tuplas que o código já usa. Janelas vazias quer
dizer que o médico não atende naquele dia.

| coluna | tipo | papel |
|---|---|---|
| `id` | uuid | chave |
| `doctor_key` | text | `"julio"` ou `"bruna"` |
| `date` | date | a data da exceção |
| `windows` | jsonb | janelas efetivas do dia: lista de `[sh,sm,eh,em,modality]`; `[]` = não atende |
| `source` | text | `code` (migrada do código), `holiday` (feriado materializado) ou `panel` (criada pela atendente) |
| `note` | text | descrição legível (ex.: `feriado Finados`, `bloqueio 11h,14h`, `atende no feriado`) |
| `calendar_event_ids` | jsonb | ids dos eventos "🔒 Bloqueado" criados, para apagar depois |
| `created_by` | text | login do painel, ou `scheduler`/`migration` (auditoria) |
| `created_at` | timestamptz | quando |

Pode haver mais de uma linha para o mesmo (médico, data), de origens diferentes. A
leitura resolve por prioridade de origem: `panel` ganha de `holiday`, que ganha de
`code`, e qualquer linha ganha da grade semanal. Liberar um bloqueio ou um feriado
é só apagar a linha `panel` daquele dia, e o que estava embaixo (o feriado, uma
exceção de código, ou a grade) volta a valer sozinho. Não guardamos estado
anterior. Reabrir um feriado para um médico é gravar uma linha `panel` com as
janelas da grade normal daquele dia e a `note` "atende no feriado"; por prioridade
ela vence o feriado.

### Endpoints novos na Eva

`POST /admin/panel/schedule/block` recebe médico, `date_from`, `date_to`, `scope`
e `hours`. A Eva: expande a faixa em dias; para cada dia, parte das janelas
efetivas atuais ignorando linhas `panel` (feriado, exceção de código, ou a grade
do dia) e subtrai o alcance pedido, gerando as janelas novas; lista os eventos
existentes no Calendar e pula os horários que já têm consulta; cria os eventos
"🔒 Bloqueado" nos horários efetivamente retirados (helper `_create_event`);
insere a linha `panel` com `windows` novas, `note` e os `calendar_event_ids`;
invalida o cache em memória (abaixo). Devolve ao painel a lista de horários
pulados por já terem consulta.

`POST /admin/panel/schedule/unblock` recebe o `id` da linha `panel`. A Eva apaga
os eventos pelos `calendar_event_ids` (helper `_cancel_event`), apaga a linha e
invalida o cache. O que estava embaixo (feriado, exceção de código, grade) volta
a valer por prioridade.

A listagem o painel lê direto do Supabase: os bloqueios `panel` e os feriados
`holiday` que estão chegando (é só leitura, não toca no Calendar). Reabrir um
feriado para um médico chama o mesmo endpoint `block` com uma flag indicando
"atende no feriado", que grava a linha `panel` com as janelas da grade.

### Como as exceções do banco entram nas regras de grade

Ponto central do lado da Eva. Hoje cada função lê `SCHEDULE_EXCEPTIONS[doctor]`
cru. Entra uma função só, `_effective_exceptions(doctor_key)`, que monta o mapa de
exceções por data a partir das linhas da tabela (do cache), escolhendo para cada
data a linha de maior prioridade (`panel` > `holiday` > `code`), e todos os pontos
de leitura passam a chamá-la no lugar do dicionário. Qualquer linha ganha da grade
semanal. Como a tabela já guarda as janelas efetivas por data, o resultado sai no
mesmo formato de tuplas que o código espera, então nada abaixo precisa mudar de
forma. Como feriados também são linhas (materializadas, abaixo), a leitura é só
cache, sem chamar biblioteca de feriado na hora, o que importa porque
`grid_violation` é síncrona.

A conta de subtração (dia inteiro vira `[]`; manhã remove o que termina até 12h;
tarde remove o que começa a partir das 12h; horas específicas recortam aquelas
horas das janelas, podendo partir uma janela em duas) acontece uma vez, na hora
em que a atendente bloqueia, e o resultado fica gravado em `windows`. Ela não se
repete a cada leitura.

Pontos de leitura a migrar para `_effective_exceptions`: `grid_violation`, a
geração de slots em `get_available_slots` e suas auxiliares, os resumos em texto
(`format_doctor_days_summary` e a função de resumo da grade), e o caminho de
remarcação em `app/graph/tools.py`.

### Cache e confiabilidade

Ler o Supabase a cada cálculo de slot é I/O demais. As exceções ficam num cache
em memória no processo da Eva, carregado no startup e com TTL curto de segurança
(ex.: 60s). Como o endpoint de bloquear roda no mesmo processo que atende o
paciente, ele invalida o cache na hora após gravar, então o efeito é imediato sem
esperar o TTL. Se um dia a Eva escalar para vários workers, trocar por
invalidação compartilhada; registrar essa ressalva no código (espelha a nota que
já existe no rate-limit do painel).

Com a fonte única, as exceções passam a depender do Supabase, onde antes eram
constante em memória. Na prática a Eva já não funciona sem Supabase (pacientes,
consultas, checkpoint), então não é uma dependência nova crítica. Ainda assim, se
a carga das exceções no startup falhar, a Eva serve o último cache conhecido e, no
primeiro boot sem cache, trata como "sem exceções" e loga o erro, em vez de
derrubar o atendimento.

### Migração do SCHEDULE_EXCEPTIONS para a tabela

Script one-off que lê o `SCHEDULE_EXCEPTIONS` atual e grava uma linha por (médico,
data) na tabela, com `source = code`, `windows` iguais às do dicionário e `note`
vinda do comentário de cada entrada. Depois de migrado e conferido, o dicionário
sai de `app/google_calendar.py`. As exceções futuras que adicionam horário a
Ayexa passa a gravar direto na tabela (ou por um controle de admin futuro, fora
deste escopo). Os eventos "🔒 Bloqueado" já existentes no Calendar das datas
antigas ficam como estão; as linhas migradas não os possuem, e a atendente só
libera bloqueios que ela mesma criou (`source = panel`).

Os feriados que já estão hoje no `SCHEDULE_EXCEPTIONS` não precisam ser migrados
como linhas, porque o calendário de feriados (abaixo) passa a cobri-los
sozinho. A migração pode pular as entradas marcadas como feriado, ou migrá-las e
deixar o calendário automático prevalecer. Fica a cargo de quem implementa,
desde que um feriado não apareça duplicado.

### Feriados (recorrência anual, automática)

A Eva conhece os feriados nacionais e de Recife por uma biblioteca de calendário
(ex.: o pacote `holidays`, com país `BR` e subdivisão `PE`), que calcula também os
móveis a cada ano. Feriados municipais de Recife que a biblioteca não traga (ex.:
Nossa Senhora do Carmo, 16/07) entram numa pequena lista fixa complementar no
código.

Os feriados são materializados como linhas `source = holiday` na tabela, não
calculados a cada leitura. Uma rotina periódica (o `app/scheduler.py` já existe)
roda num horizonte à frente (ex.: 18 meses), e para cada feriado garante uma linha
`holiday` com `windows = []` e a `note` do nome, para os dois médicos, e cria os
eventos "🔒 Bloqueado" no Calendar, pulando horário com consulta e sem duplicar
evento já criado. A rotina é idempotente: rodar de novo não duplica linha nem
evento. Assim a leitura (`_effective_exceptions`) continua sendo só cache, e o
painel enxerga os feriados lendo a própria tabela, sem precisar da biblioteca.

Reabrir um feriado para um médico grava uma linha `source = panel` com as janelas
da grade normal daquele dia; por prioridade ela ganha do feriado. Liberar essa
reabertura (apagar a linha `panel`) devolve o feriado. A atendente só reabre a
grade normal, nunca estende além dela.

## O que fica a cargo de quem implementar

Formato exato do payload e dos erros dos dois endpoints, seguindo o padrão dos
`/admin/panel/appointments/*` que já existem.

Layout fino da tela e validações do formulário (data final não antes da inicial,
pelo menos uma hora marcada quando o alcance é "horários específicos").

Detalhe da regra de recorte de horas quando o bloqueio parte uma janela ao meio,
cuidando do caso do Dr. Júlio, em que o bloco de 2h precisa caber inteiro numa
janela (`estoura_expediente` / `merge_adjacent_windows`): bloquear uma hora do
meio pode, de propósito, impedir um bloco de 2h ali.

Nome final da rota e da tabela.

Escolha e fixação da versão da biblioteca de feriados, e a lista complementar dos
feriados municipais de Recife que ela não cobrir, conferida contra as entradas de
feriado que já existem hoje no `SCHEDULE_EXCEPTIONS`. O horizonte de materialização
dos eventos de feriado no Calendar e a cadência da rotina em `app/scheduler.py`,
cuidando para a rotina ser idempotente (não duplicar evento já criado).

## Testes (exigência do CLAUDE.md)

Lado Eva, teste unitário da conta de subtração (os quatro alcances, faixa de
dias, o recorte que parte janela, e a composição em cima de uma exceção já
existente); testes dos endpoints com Supabase e Calendar mockados (bloquear
pulando horário ocupado e gravando `restore_windows`; liberar apagando eventos e
restaurando o dia). Teste de fidelidade da migração: o `_effective_exceptions`
lendo as linhas migradas devolve o mesmo mapa que o `SCHEDULE_EXCEPTIONS` devolvia
antes. Testes dos feriados: um feriado fixo e um móvel bloqueiam o dia dos dois
médicos; a liberação manual de um médico reabre o dia só para ele; a precedência
(liberação ganha de feriado, feriado ganha de exceção do banco) vale. Lado
painel, teste da rota e do cliente da Eva mockado, no arquivo de testes do
dashboard. Garantir que `grid_violation`, `get_available_slots` e o caminho de
remarcação continuam passando lendo da tabela.

Rodar `uv run pytest --tb=short`. Trabalhar numa worktree própria
(`.worktrees/<branch>`), nunca na `main`.
