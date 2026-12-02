from app.graph.prompts import (
    CANCELLATION_RULES,
    EXISTING_PATIENT_SYSTEM,
    NEW_PATIENT_SYSTEM,
    get_booking_fee_rule,
)


def test_collect_prompt_asks_for_address():
    from app.graph.prompts import COLLECT_SYSTEM
    low = COLLECT_SYSTEM.lower()
    assert "cep" in low
    assert "endereço" in low or "endereco" in low


def test_booking_rule_has_managed_patient_rule():
    # A regra do agendamento é injetada nos dois prompts via {booking_fee_rule}.
    assert "{booking_fee_rule}" in EXISTING_PATIENT_SYSTEM
    assert "{booking_fee_rule}" in NEW_PATIENT_SYSTEM
    text = get_booking_fee_rule()
    assert "register_managed_patient" in text
    assert "menor" in text.lower()
    assert "patient_name_override" in text


def test_relative_day_mirror_rule_in_both_prompts():
    # Caso Sandra (5581981963813, 02/12/2026): a Eva espelhou o "hoje" errado do
    # paciente e tratou a consulta de amanhã como se já tivesse passado.
    for prompt in (EXISTING_PATIENT_SYSTEM, NEW_PATIENT_SYSTEM):
        assert "NUNCA espelhe o" in prompt
        # Não tratar consulta futura como já ocorrida.
        assert "ela NÃO aconteceu" in prompt
        assert "recebeu o link" in prompt


def test_payment_difficulty_is_not_reschedule_rule():
    # Dificuldade de pagamento da taxa ("só pago no início de dezembro", "repassar depois")
    # NÃO pode virar remarcação. A regra vive em CANCELLATION_RULES e é injetada nos dois prompts.
    rule = CANCELLATION_RULES
    low = rule.lower()
    # Deve existir uma regra explícita separando pagamento de remarcação...
    assert "dificuldade de pagamento não é remarcação" in low
    # ...reconhecer o gatilho "repassar" que causou o bug (caso Ana Luiza / Girlyanna)...
    assert "repassar" in low
    # ...mandar para o prazo de pagamento e proibir a ferramenta de remarcação.
    assert "extend_payment_deadline" in rule
    assert "mark_reschedule_in_progress" in rule
    # E a regra tem que chegar aos dois prompts via placeholder.
    assert "{cancellation_rules}" in EXISTING_PATIENT_SYSTEM
    assert "{cancellation_rules}" in NEW_PATIENT_SYSTEM


def test_existing_patient_rule_confirms_relative_appointment_already_correct():
    """Quando o contato esclarece que a consulta é de um parente e já existe uma
    consulta no nome desse parente (parentesco ao lado do nome), a Eva deve confirmar
    que está tudo certo, sem oferecer transferir nem reagendar — e NÃO afirmar quando
    o parentesco declarado não casa com nenhum paciente da lista (caso Helder,
    02/12/2026)."""
    rule = EXISTING_PATIENT_SYSTEM
    assert "CONSULTA DE UM FAMILIAR JÁ NO NOME CERTO" in rule
    # confirma em vez de oferecer transferir/reagendar
    assert "oferecer transferir a consulta nem agendar uma nova" in rule
    # trava de segurança: só afirma quando o parentesco casa com um paciente da lista
    assert "SÓ afirme isso quando o parentesco declarado casar com um paciente da lista" in rule
    # quando não casa, não confirma — transfere para conferência
    assert "transfer_to_human" in rule
