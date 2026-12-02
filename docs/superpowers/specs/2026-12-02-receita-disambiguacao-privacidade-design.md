# Receita: perguntar de quem é sem cuspir nome de paciente

Data: 2026-12-02

## Intenção e porquê

Quando um número tem mais de um paciente e alguém pede uma receita (ou qualquer
documento), a Eva devolvia os nomes completos de todos os pacientes daquele contato
para confirmar de quem é. Isso expõe dado de paciente sem necessidade. Caso real:
558196332827 (Natalia), 02/12/2026, a Eva respondeu "é para qual paciente: Natalia
Camara Lima Alves de Souza Pimentel, Leticia Camara Lima Alves de Souza Pimentel ou
Leonardo Jose de Sousa Pimentel?".

A Eva passa a perguntar sem revelar nome de outro paciente, dando à pessoa a chance
de dizer ela mesma de quem é.

## Objetivos

Quando o contato tem vários pacientes e a receita não dá pra singularizar:

1. Se quem escreve também é paciente (is_self), a Eva pergunta se é pra ela mesma ou
   pra outro paciente, oferecendo "é pra você mesma?".
2. Se for pra ela mesma, registra no nome dela.
3. Se for pra outro, pede o nome completo e a própria pessoa diz quem é; só então
   registra.
4. Se quem escreve não é paciente (só cuida de outros), pergunta direto pra qual
   paciente é e pede o nome completo, sem listar ninguém.

A Eva nunca cita nem lista nome de outro paciente, nem mascarado.

## Não-objetivos

Não mexer no fluxo de pagamento (register_payment), que já mascara os nomes e já
oferece "a sua consulta". Fica débito conhecido de uniformizar os dois, se quiser.
Não mudar o comportamento de contato com um único paciente, nem quando
patient_name_override já identifica o paciente.

## Restrições

A garantia é por código mais instrução interna à LLM. Nada é gravado enquanto a Eva
não singularizar o paciente e re-chamar request_document com sucesso. Vale pra todos
os document_type, porque é o mesmo trecho compartilhado.

## Abordagens consideradas

Primeira: copiar o pagamento, mascarando o nome dos outros ("Leticia C**** L****").
Protege na tela mas ainda revela que existem outros pacientes ligados ao número.

Segunda (escolhida): a Eva não cita nenhum outro nome. Oferece "é pra você mesma?"
quando quem escreve é paciente e pede o nome completo quando for pra outro. Protege
melhor contra vazamento, que é a preocupação central. Escolhida pela Ayexa em
02/12/2026.

## Como ficou

Em `register_document_request` (app/graph/tools.py), no ramo `len(all_users) > 1`
sem `resolved`: em vez de montar a lista de nomes, descobre se algum paciente é o
próprio contato (`is_patient` nos dicts de `get_users_by_phone`) e passa só esse
nome (ou None) para o helper.

O helper `_document_patient_disambiguation_message` passou a receber
`self_patient_name: str | None`. Com nome próprio: instrui a Eva a oferecer "é pra
você mesma?" e, pra outro, pedir o nome completo, usando o nome próprio como
patient_name_override quando for pra ela mesma. Sem nome próprio: pede o nome
completo sem citar ninguém. Em ambos: nada registrado, nunca cite outro paciente,
nunca diga que registrou antes do sucesso.

## Testes

Em `tests/test_tools.py`: fixtures `_LEANDRO`/`_CATARINA` ganharam `is_patient`;
`test_request_document_multi_patient_without_override_asks_which_patient` passou a
exigir "é pra você mesma?" e a proibir o nome da filha no retorno; novo
`test_request_document_multi_patient_guardian_only_asks_fullname_no_names` cobre o
contato que não é paciente; override que singulariza e contato de um paciente só
seguem registrando normal. Suíte inteira passa (2066).
