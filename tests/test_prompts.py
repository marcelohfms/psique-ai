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
