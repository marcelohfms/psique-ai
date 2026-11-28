"""Tests for extract_message() and the /webhook endpoint (Meta Cloud API format)."""
import asyncio
import hashlib
import hmac
import json
import logging
import time
import os
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from tests.conftest import PHONE


@pytest.fixture(autouse=True)
def clear_dedup_cache():
    """Reset the global deduplication cache between tests."""
    import app.main as _main
    _main._seen_msg_ids.clear()
    yield
    _main._seen_msg_ids.clear()


@pytest.fixture
def mute_save_message():
    """Silencia save_message nos testes do caminho de saída da atendente que só
    verificam o espelhamento no checkpoint — sem este patch a gravação real em
    `messages` tentaria I/O e dormiria nos retries."""
    with patch("app.main.save_message", new_callable=AsyncMock) as m:
        yield m

# Strip @s.whatsapp.net to get the raw number Meta sends
_NUMBER = PHONE.replace("@s.whatsapp.net", "")


def _meta_payload(
    msg_type: str = "text",
    body: str = "olá",
    from_number: str = _NUMBER,
    include_messages: bool = True,
) -> dict:
    """Build a minimal Meta Cloud API webhook payload."""
    value: dict = {}
    if include_messages:
        msg: dict = {"from": from_number, "id": "wamid.test", "type": msg_type}
        if msg_type == "text":
            msg["text"] = {"body": body}
        elif msg_type == "audio":
            msg["audio"] = {"id": "media-123", "mime_type": "audio/ogg; codecs=opus"}
        elif msg_type == "image":
            msg["image"] = {"id": "media-456", "mime_type": "image/jpeg"}
        value["messages"] = [msg]

    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba-id", "changes": [{"value": value, "field": "messages"}]}],
    }


def _status_payload() -> dict:
    """Build a Meta delivery status payload (no messages key)."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba-id", "changes": [{"value": {"statuses": [{"id": "wamid.test", "status": "delivered"}]}, "field": "messages"}]}],
    }


# ── extract_message tests ─────────────────────────────────────────────────────

async def test_extracts_text_message():
    from app.main import extract_message
    result = await extract_message(_meta_payload(body="Quero marcar consulta"))
    assert result is not None
    phone, text = result
    assert phone == PHONE
    assert text == "Quero marcar consulta"


async def test_ignores_status_payload():
    from app.main import extract_message
    result = await extract_message(_status_payload())
    assert result is None


async def test_ignores_empty_messages():
    from app.main import extract_message
    result = await extract_message(_meta_payload(include_messages=False))
    assert result is None


async def test_ignores_empty_text():
    from app.main import extract_message
    result = await extract_message(_meta_payload(body="   "))
    assert result is None


async def test_ignores_unknown_message_type():
    from app.main import extract_message
    result = await extract_message(_meta_payload(msg_type="sticker"))
    assert result is None


async def test_ignores_missing_from():
    from app.main import extract_message
    result = await extract_message(_meta_payload(from_number=""))
    assert result is None


async def test_audio_message_sends_notice_and_returns_none():
    """Audio messages trigger a fixed reply and are not forwarded to Eva."""
    import app.main as _m
    _m._audio_notice_sent.clear()
    from app.main import extract_message
    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.main.save_message", new_callable=AsyncMock):
        result = await extract_message(_meta_payload(msg_type="audio"))
    assert result is None
    mock_send.assert_called_once()
    assert "áudio" in mock_send.call_args[0][1].lower()


async def test_extracts_image_payment_receipt():
    """Payment receipt images reach Eva (non-None text returned)."""
    from app.main import extract_message
    with patch("app.media.process_media", new_callable=AsyncMock, return_value="[imagem]: COMPROVANTE DE PAGAMENTO: R$100"):
        result = await extract_message(_meta_payload(msg_type="image"))
    assert result is not None
    _, text = result
    assert "COMPROVANTE" in text


async def test_medical_document_image_handled_directly():
    """Medical document images (exams, laudos) return None — Eva is skipped."""
    from app.main import extract_message
    # process_media returns None when document is already handled
    with patch("app.media.process_media", new_callable=AsyncMock, return_value=None):
        result = await extract_message(_meta_payload(msg_type="image"))
    assert result is None


async def test_medical_document_pdf_handled_directly():
    """Medical document PDFs return None — Eva is skipped."""
    from app.main import extract_message

    def _pdf_payload(from_number=_NUMBER):
        msg = {
            "from": from_number,
            "id": "wamid.pdf",
            "type": "document",
            "document": {"id": "pdf-789", "mime_type": "application/pdf"},
        }
        return {
            "object": "whatsapp_business_account",
            "entry": [{"id": "waba-id", "changes": [{"value": {"messages": [msg]}, "field": "messages"}]}],
        }

    with patch("app.whatsapp.download_media", new_callable=AsyncMock, return_value=b"fake-pdf"):
        with patch("app.media.describe_pdf_bytes", new_callable=AsyncMock, return_value=None):
            result = await extract_message(_pdf_payload())
    assert result is None


async def test_payment_receipt_pdf_reaches_eva():
    """Payment receipt PDFs (comprovante) still reach Eva."""
    from app.main import extract_message

    def _pdf_payload(from_number=_NUMBER):
        msg = {
            "from": from_number,
            "id": "wamid.pdf2",
            "type": "document",
            "document": {"id": "pdf-abc", "mime_type": "application/pdf"},
        }
        return {
            "object": "whatsapp_business_account",
            "entry": [{"id": "waba-id", "changes": [{"value": {"messages": [msg]}, "field": "messages"}]}],
        }

    comprovante_text = "[imagem]: COMPROVANTE DE PAGAMENTO: R$100 [drive_link:https://drive.google.com/test]"
    with patch("app.whatsapp.download_media", new_callable=AsyncMock, return_value=b"fake-pdf"):
        with patch("app.media.describe_pdf_bytes", new_callable=AsyncMock, return_value=comprovante_text):
            result = await extract_message(_pdf_payload())
    assert result is not None
    _, text = result
    assert "COMPROVANTE" in text


async def test_pdf_processing_failure_notifies_clinic_only():
    """If PDF processing raises, the clinic must be notified (to follow up via a
    private Chatwoot note) and the patient must NOT be messaged directly by the bot —
    the message must never vanish without a trace."""
    from app.main import extract_message

    def _pdf_payload(from_number=_NUMBER):
        msg = {
            "from": from_number,
            "id": "wamid.pdf3",
            "type": "document",
            "document": {"id": "pdf-broken", "mime_type": "application/pdf"},
        }
        return {
            "object": "whatsapp_business_account",
            "entry": [{"id": "waba-id", "changes": [{"value": {"messages": [msg]}, "field": "messages"}]}],
        }

    with patch("app.whatsapp.download_media", new_callable=AsyncMock, side_effect=Exception("boom")):
        with patch("app.main.send_text", new_callable=AsyncMock) as mock_send:
            with patch("app.email_sender.send_clinic_notification_email", new_callable=AsyncMock) as mock_email:
                result = await extract_message(_pdf_payload())
    assert result is None
    mock_send.assert_not_called()
    mock_email.assert_called_once()


async def test_unrecognized_document_mime_notifies_clinic_only():
    """Documents with an unexpected mime_type (not 'pdf') must not be silently dropped,
    but also must not trigger a direct bot reply to the patient."""
    from app.main import extract_message

    msg = {
        "from": _NUMBER,
        "id": "wamid.doc1",
        "type": "document",
        "document": {"id": "doc-xyz", "mime_type": "application/octet-stream"},
    }
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba-id", "changes": [{"value": {"messages": [msg]}, "field": "messages"}]}],
    }

    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send:
        with patch("app.email_sender.send_clinic_notification_email", new_callable=AsyncMock) as mock_email:
            result = await extract_message(payload)
    assert result is None
    mock_send.assert_not_called()
    mock_email.assert_called_once()


# ── _handle_payload dedup ordering ────────────────────────────────────────────
# Regression coverage for PR #77 (C2): dedup must run BEFORE extract_message,
# since extract_message has side effects (OpenAI vision, PDF description, the
# audio-not-supported auto-reply) that must not run twice on a Meta retry.

async def test_duplicate_image_webhook_processes_media_only_once():
    """A retried image webhook (same msg_id) must not run OpenAI vision twice."""
    from app.main import _handle_payload
    payload = _meta_payload(msg_type="image")  # id == "wamid.test"
    with patch("app.media.process_media", new_callable=AsyncMock, return_value="[imagem]: x") as mock_media, \
         patch("app.main.save_message", new_callable=AsyncMock), \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        await _handle_payload(payload)
        await _handle_payload(payload)  # duplicate retry from Meta
    assert mock_media.call_count == 1


async def test_text_waits_for_the_receipt_being_read_and_both_land_in_one_turn():
    """Caso 5581991320003 (03/08/2026): "Paciente Bernardo…" seguido do comprovante
    2 s depois. O Vision levou ~9 s para ler a imagem, o debounce do texto expirou
    antes disso, e a Eva abriu um turno sem o comprovante — respondendo com a
    cobrança da taxa que a paciente acabara de pagar.

    O hold de mídia tem que segurar o texto até a imagem entrar no buffer."""
    import asyncio
    import app.buffer as buf
    from app.main import _handle_payload

    turns: list[str] = []

    async def fake_process_message(_phone: str, text: str) -> None:
        turns.append(text)

    async def slow_vision(*_args, **_kwargs) -> str:
        await asyncio.sleep(0.2)  # leitura do comprovante pelo Vision
        return "[imagem]: COMPROVANTE DE PAGAMENTO R$ 100,00"

    buf._pending.clear()
    buf._holds.clear()
    try:
        with patch("app.media.process_media", new=slow_vision), \
             patch("app.main.save_message", new_callable=AsyncMock), \
             patch("app.main.process_message", new=fake_process_message), \
             patch("app.buffer.DEBOUNCE_SECONDS", 0.03), \
             patch("app.buffer._DEFER_RETRY_SECONDS", 0.01):
            text_payload = _meta_payload(body="Paciente Bernardo Rabelo Porto Ferreira")
            text_payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = "wamid.texto"
            await _handle_payload(text_payload)

            image_payload = _meta_payload(msg_type="image")
            image_payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = "wamid.imagem"
            await _handle_payload(image_payload)

            await asyncio.sleep(0.2)
    finally:
        buf._pending.clear()
        buf._holds.clear()

    assert len(turns) == 1, f"esperava 1 turno, veio {len(turns)}: {turns}"
    assert "Paciente Bernardo" in turns[0]
    assert "COMPROVANTE" in turns[0]


# ── Audio auto-reply dedup ─────────────────────────────────────────────────────
# Caso Carlos Cardozo (conv #501, 15/10/2026): um único áudio gerou TRÊS avisos
# idênticos "Não consigo processar áudios". O aviso é emitido por dois caminhos
# independentes (webhook Meta e webhook Chatwoot) e pode ser reenviado por qualquer
# um deles; a única trava era por msg_id, só no caminho da Meta. A dedup agora é
# por telefone e cobre os dois caminhos e os reenvios.

async def test_audio_notice_deduped_across_paths():
    """O mesmo áudio chegando pelos dois caminhos manda o aviso uma vez só."""
    import app.main as main
    main._audio_notice_sent.clear()
    phone = "5581999999999@s.whatsapp.net"
    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.main.save_message", new_callable=AsyncMock):
        await main._send_audio_not_supported(phone)  # caminho Meta
        await main._send_audio_not_supported(phone)  # caminho Chatwoot (mesmo áudio)
    mock_send.assert_called_once()
    assert "áudio" in mock_send.call_args[0][1].lower()


async def test_audio_received_marker_saved_once_without_content():
    """Chega um rastro '[áudio recebido]' em `messages`, sem conteúdo, e sem duplicar."""
    import app.main as main
    main._audio_notice_sent.clear()
    phone = "5581999999999@s.whatsapp.net"
    with patch("app.main.send_text", new_callable=AsyncMock), \
         patch("app.main.save_message", new_callable=AsyncMock) as mock_save:
        await main._send_audio_not_supported(phone)  # caminho Meta
        await main._send_audio_not_supported(phone)  # caminho Chatwoot (mesmo áudio)
    mock_save.assert_called_once_with(phone, "user", "[áudio recebido]")


async def test_audio_notice_sent_per_distinct_phone():
    """Telefones diferentes recebem cada um o seu aviso — a dedup é por telefone."""
    import app.main as main
    main._audio_notice_sent.clear()
    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.main.save_message", new_callable=AsyncMock):
        await main._send_audio_not_supported("5581999999999@s.whatsapp.net")
        await main._send_audio_not_supported("5581988888888@s.whatsapp.net")
    assert mock_send.call_count == 2


async def test_audio_notice_key_ignores_9th_digit_fork():
    """As formas de 12 e 13 dígitos do mesmo número colapsam num aviso só."""
    import app.main as main
    main._audio_notice_sent.clear()
    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.main.save_message", new_callable=AsyncMock):
        await main._send_audio_not_supported("5547984729628@s.whatsapp.net")  # com o 9
        await main._send_audio_not_supported("554784729628@s.whatsapp.net")   # sem o 9
    mock_send.assert_called_once()


async def test_duplicate_audio_webhook_sends_notice_only_once():
    """Áudio reentregue pela Meta (mesmo caminho, retry) manda o aviso uma vez só."""
    import app.main as main
    main._audio_notice_sent.clear()
    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send, \
         patch("app.main.save_message", new_callable=AsyncMock):
        await extract_message_audio(main)
        await extract_message_audio(main)
    mock_send.assert_called_once()


async def extract_message_audio(main):
    return await main.extract_message(_meta_payload(msg_type="audio"))


async def test_received_comprovante_is_persisted_to_messages():
    """Caso Fernanda 5587996373892 (01/09/2026): o comprovante recebido TEM que ser
    gravado em `messages`. Essa é a única fonte que as guardas de cancelamento
    (find_receipt_in_conversation no cron) leem; o evento e o Drive gravavam, mas a
    linha [imagem] do comprovante nem sempre. A gravação acontece no webhook, antes
    do buffer_push, e não pode ser removida por refactor."""
    from app.main import _handle_payload
    payload = _meta_payload(msg_type="image")
    receipt = "[imagem]: COMPROVANTE DE PAGAMENTO: R$ 100,00 [drive_link:https://drive/x]"
    with patch("app.media.process_media", new_callable=AsyncMock, return_value=receipt), \
         patch("app.main.save_message", new_callable=AsyncMock) as mock_save, \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        await _handle_payload(payload)

    mock_save.assert_awaited_once()
    phone_arg, role_arg, content_arg = mock_save.await_args.args
    assert role_arg == "user"
    assert "COMPROVANTE DE PAGAMENTO" in content_arg


async def test_duplicate_audio_webhook_sends_notice_only_once():
    """A retried audio webhook (same msg_id) must not send the notice twice."""
    from app.main import _handle_payload
    payload = _meta_payload(msg_type="audio")  # id == "wamid.test"
    with patch("app.main.send_text", new_callable=AsyncMock) as mock_send:
        await _handle_payload(payload)
        await _handle_payload(payload)  # duplicate retry from Meta
    assert mock_send.call_count == 1


# ── "digitando..." + visto (read receipt) ─────────────────────────────────────
# Assim que a mensagem do paciente chega, marcamos como lida (tique azul) e
# ligamos o indicador "digitando..." pela Meta Cloud API. O texto da Eva sai
# pelo Chatwoot, mas o indicador de digitação só existe na API direta da Meta.

async def test_incoming_text_marks_read_and_typing_with_msg_id():
    """Toda mensagem recebida deve disparar o read+typing com o id da mensagem."""
    from app.main import _handle_payload
    payload = _meta_payload(body="olá")  # id == "wamid.test"
    with patch("app.main.whatsapp.mark_read_and_typing", new_callable=AsyncMock) as mock_typing, \
         patch("app.main.save_message", new_callable=AsyncMock), \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        await _handle_payload(payload)
        await asyncio.sleep(0)  # deixa a task fire-and-forget rodar
    mock_typing.assert_awaited_once_with("wamid.test")


async def test_duplicate_webhook_does_not_mark_typing_twice():
    """Retry da Meta (mesmo msg_id) não pode reacender o "digitando" nem o visto."""
    from app.main import _handle_payload
    payload = _meta_payload(body="olá")  # id == "wamid.test"
    with patch("app.main.whatsapp.mark_read_and_typing", new_callable=AsyncMock) as mock_typing, \
         patch("app.main.save_message", new_callable=AsyncMock), \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        await _handle_payload(payload)
        await _handle_payload(payload)  # duplicate retry from Meta
        await asyncio.sleep(0)
    assert mock_typing.await_count == 1


async def test_status_payload_does_not_mark_typing():
    """Payload de status (sem id de mensagem) não pode disparar read+typing."""
    from app.main import _handle_payload
    payload = _status_payload()
    with patch("app.main.whatsapp.mark_read_and_typing", new_callable=AsyncMock) as mock_typing, \
         patch("app.main.save_message", new_callable=AsyncMock), \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        await _handle_payload(payload)
        await asyncio.sleep(0)
    mock_typing.assert_not_awaited()


async def test_mark_read_and_typing_posts_expected_payload_to_meta(monkeypatch):
    """mark_read_and_typing faz POST à Graph API com status=read e typing_indicator."""
    import app.whatsapp as wa
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "PN-123")
    monkeypatch.setenv("WHATSAPP_TOKEN", "tok-abc")

    captured: dict = {}

    class _Resp:
        is_success = True
        status_code = 200
        text = ""

    class _FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _Resp()

    monkeypatch.setattr(wa.httpx, "AsyncClient", _FakeClient)
    await wa.mark_read_and_typing("wamid.abc")

    assert captured["url"].endswith("/PN-123/messages")
    assert captured["json"] == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.abc",
        "typing_indicator": {"type": "text"},
    }
    assert captured["headers"]["Authorization"] == "Bearer tok-abc"


async def test_mark_read_and_typing_swallows_errors(monkeypatch):
    """Falha no indicador é cosmética: não pode subir exceção e travar o turno."""
    import app.whatsapp as wa

    class _FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k):
            raise RuntimeError("meta down")

    monkeypatch.setattr(wa.httpx, "AsyncClient", _FakeClient)
    # Não deve levantar.
    await wa.mark_read_and_typing("wamid.abc")


# ── /webhook endpoint tests ───────────────────────────────────────────────────

def _signed(body: bytes) -> str:
    secret = os.environ["META_APP_SECRET"]
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_webhook_post_returns_200(http_client):
    """POST /webhook must respond 200 immediately when the signature is valid."""
    body = json.dumps(_meta_payload()).encode()
    response = http_client.post(
        "/webhook", content=body, headers={"X-Hub-Signature-256": _signed(body)},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_webhook_post_rejects_missing_signature(http_client):
    """POST /webhook must respond 401 when X-Hub-Signature-256 is absent."""
    body = json.dumps(_meta_payload()).encode()
    response = http_client.post("/webhook", content=body)
    assert response.status_code == 401


def test_webhook_post_rejects_invalid_signature(http_client):
    """POST /webhook must respond 401 when the signature doesn't match the body."""
    body = json.dumps(_meta_payload()).encode()
    response = http_client.post(
        "/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert response.status_code == 401


def test_webhook_verify_get_returns_challenge(http_client):
    """GET /webhook must respond with the hub.challenge when token matches."""
    import os
    token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "test-verify-token")
    response = http_client.get(
        "/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": token, "hub.challenge": "abc123"},
    )
    assert response.status_code == 200
    assert response.text == "abc123"


def test_webhook_verify_get_rejects_wrong_token(http_client):
    """GET /webhook must respond 403 when token doesn't match."""
    response = http_client.get(
        "/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong-token", "hub.challenge": "abc123"},
    )
    assert response.status_code == 403


# ── Chatwoot webhook tests ────────────────────────────────────────────────────

def _chatwoot_payload(
    content: str = "olá",
    phone: str = "+5511999999999",
    conversation_id: int = 42,
    message_type: int | str = "incoming",
) -> dict:
    return {
        "id": 1,
        "content": content,
        "message_type": message_type,
        "event": "message_created",
        "conversation": {
            "id": conversation_id,
            "meta": {"sender": {"phone_number": phone}},
        },
        "sender": {"phone_number": phone, "type": "contact"},
    }


# ── Chatwoot webhook signature validation ─────────────────────────────────────
# Unlike /webhook (Meta), this validation is CONDITIONAL: only enforced when
# CHATWOOT_WEBHOOK_SECRET is set. It's unset in tests (see conftest.py), so the
# ten existing /chatwoot-webhook tests above and below keep working unsigned.

def _chatwoot_signed(body: bytes, secret: str, timestamp: str) -> str:
    """Reproduz o formato real do Chatwoot >= 4.11: `sha256=<hex>` sobre
    `{timestamp}.{body}` — não o hex puro do corpo sozinho."""
    message = timestamp.encode() + b"." + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _chatwoot_signed_headers(body: bytes, secret: str, timestamp: str | None = None) -> dict:
    ts = timestamp if timestamp is not None else str(int(time.time()))
    return {
        "X-Chatwoot-Signature": _chatwoot_signed(body, secret, ts),
        "X-Chatwoot-Timestamp": ts,
        "Content-Type": "application/json",
    }


async def test_chatwoot_webhook_skips_signature_check_when_secret_unset(async_client):
    """Backward-compat: no CHATWOOT_WEBHOOK_SECRET configured → accept without signature."""
    response = await async_client.post("/chatwoot-webhook", json=_chatwoot_payload())
    assert response.status_code == 200


async def test_chatwoot_webhook_rejects_missing_signature_when_secret_set(async_client, monkeypatch):
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    response = await async_client.post("/chatwoot-webhook", json=_chatwoot_payload())
    assert response.status_code == 403


async def test_chatwoot_webhook_rejects_invalid_signature_when_secret_set(async_client, monkeypatch):
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    response = await async_client.post(
        "/chatwoot-webhook", content=body,
        headers={
            "X-Chatwoot-Signature": "sha256=deadbeef",
            "X-Chatwoot-Timestamp": str(int(time.time())),
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 403


async def test_chatwoot_webhook_accepts_valid_signature_when_secret_set(async_client, monkeypatch):
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    with patch("app.main.buffer_push"), patch("app.main.save_message"), \
         patch("app.chatwoot.register_conversation"):
        response = await async_client.post(
            "/chatwoot-webhook", content=body,
            headers=_chatwoot_signed_headers(body, "cw-test-secret"),
        )
    assert response.status_code == 200


async def test_chatwoot_webhook_rejects_signature_without_sha256_prefix(async_client, monkeypatch):
    """O hex puro (formato antigo, errado) não pode ser aceito."""
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    ts = str(int(time.time()))
    bare_hex = _chatwoot_signed(body, "cw-test-secret", ts)[len("sha256="):]
    response = await async_client.post(
        "/chatwoot-webhook", content=body,
        headers={
            "X-Chatwoot-Signature": bare_hex,
            "X-Chatwoot-Timestamp": ts,
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 403


async def test_chatwoot_webhook_rejects_body_signed_without_timestamp(async_client, monkeypatch):
    """Assinar só o corpo (o que o código fazia antes) tem de ser rejeitado —
    é o que o timestamp no HMAC protege contra replay."""
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    body_only = hmac.new(b"cw-test-secret", body, hashlib.sha256).hexdigest()
    response = await async_client.post(
        "/chatwoot-webhook", content=body,
        headers={
            "X-Chatwoot-Signature": "sha256=" + body_only,
            "X-Chatwoot-Timestamp": str(int(time.time())),
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 403


async def test_chatwoot_webhook_rejects_missing_timestamp_header(async_client, monkeypatch):
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    headers = _chatwoot_signed_headers(body, "cw-test-secret")
    del headers["X-Chatwoot-Timestamp"]
    response = await async_client.post("/chatwoot-webhook", content=body, headers=headers)
    assert response.status_code == 403


async def test_chatwoot_webhook_rejects_stale_timestamp(async_client, monkeypatch):
    """Assinatura válida mas antiga = replay. Rejeita."""
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    stale = str(int(time.time()) - 3600)
    response = await async_client.post(
        "/chatwoot-webhook", content=body,
        headers=_chatwoot_signed_headers(body, "cw-test-secret", timestamp=stale),
    )
    assert response.status_code == 403


async def test_chatwoot_webhook_dryrun_never_rejects_on_mismatch(async_client, monkeypatch):
    """Modo observação: secret errado, assinatura não bate — mas o webhook passa.
    É o que permite descobrir em produção se o secret da UI é o de assinatura
    sem arriscar derrubar a Eva."""
    monkeypatch.delenv("CHATWOOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET_DRYRUN", "secret-que-nao-bate")
    body = json.dumps(_chatwoot_payload()).encode()
    with patch("app.main.buffer_push"), patch("app.main.save_message"), \
         patch("app.chatwoot.register_conversation"):
        response = await async_client.post(
            "/chatwoot-webhook", content=body,
            headers=_chatwoot_signed_headers(body, "outro-secret"),
        )
    assert response.status_code == 200


async def test_chatwoot_webhook_accepts_any_of_multiple_secrets(async_client, monkeypatch):
    """Dois emissores entregam no mesmo /chatwoot-webhook — o webhook de conta e o
    agent bot da Eva — cada um com secret próprio (verificado em produção: são
    diferentes). A env var aceita lista, e QUALQUER um deles precisa validar."""
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "secret-do-webhook, secret-do-agent-bot")
    body = json.dumps(_chatwoot_payload()).encode()
    for emissor in ("secret-do-webhook", "secret-do-agent-bot"):
        with patch("app.main.buffer_push"), patch("app.main.save_message"), \
             patch("app.chatwoot.register_conversation"):
            response = await async_client.post(
                "/chatwoot-webhook", content=body,
                headers=_chatwoot_signed_headers(body, emissor),
            )
        assert response.status_code == 200, f"emissor {emissor} foi rejeitado"


async def test_chatwoot_webhook_rejects_secret_outside_the_list(async_client, monkeypatch):
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "secret-do-webhook,secret-do-agent-bot")
    body = json.dumps(_chatwoot_payload()).encode()
    response = await async_client.post(
        "/chatwoot-webhook", content=body,
        headers=_chatwoot_signed_headers(body, "secret-de-terceiro"),
    )
    assert response.status_code == 403


async def test_chatwoot_secrets_parsing_ignores_blanks_and_spaces():
    from app.main import _chatwoot_secrets
    assert _chatwoot_secrets(" a , b ,, c ") == ["a", "b", "c"]
    assert _chatwoot_secrets("") == []
    assert _chatwoot_secrets("  ,  ") == []


async def test_chatwoot_webhook_dryrun_reports_which_secret_matched(async_client, monkeypatch, caplog):
    """O log precisa dizer QUAL secret bateu, senão não dá para saber se algum
    emissor ficou descoberto antes de promover para o modo enforce."""
    monkeypatch.delenv("CHATWOOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET_DRYRUN", "secret-do-webhook,secret-do-agent-bot")
    body = json.dumps(_chatwoot_payload()).encode()
    with caplog.at_level(logging.WARNING, logger="app.main"), \
         patch("app.main.buffer_push"), patch("app.main.save_message"), \
         patch("app.chatwoot.register_conversation"):
        response = await async_client.post(
            "/chatwoot-webhook", content=body,
            headers=_chatwoot_signed_headers(body, "secret-do-agent-bot"),
        )
    assert response.status_code == 200
    assert "match=True secret_n=2 de 2" in caplog.text


async def test_chatwoot_webhook_dryrun_reports_uncovered_emitter(async_client, monkeypatch, caplog):
    """Emissor não coberto aparece como match=False — é este o sinal de que ainda
    NÃO se pode promover para CHATWOOT_WEBHOOK_SECRET."""
    monkeypatch.delenv("CHATWOOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET_DRYRUN", "so-o-secret-do-webhook")
    body = json.dumps(_chatwoot_payload()).encode()
    with caplog.at_level(logging.WARNING, logger="app.main"), \
         patch("app.main.buffer_push"), patch("app.main.save_message"), \
         patch("app.chatwoot.register_conversation"):
        response = await async_client.post(
            "/chatwoot-webhook", content=body,
            headers=_chatwoot_signed_headers(body, "secret-do-agent-bot-nao-configurado"),
        )
    assert response.status_code == 200
    assert "match=False secret_n=None" in caplog.text


async def test_chatwoot_webhook_dryrun_logs_match_result(async_client, monkeypatch, caplog):
    monkeypatch.delenv("CHATWOOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET_DRYRUN", "cw-test-secret")
    body = json.dumps(_chatwoot_payload()).encode()
    with caplog.at_level(logging.WARNING, logger="app.main"), \
         patch("app.main.buffer_push"), patch("app.main.save_message"), \
         patch("app.chatwoot.register_conversation"):
        response = await async_client.post(
            "/chatwoot-webhook", content=body,
            headers=_chatwoot_signed_headers(body, "cw-test-secret"),
        )
    assert response.status_code == 200
    assert "CHATWOOT_SIGNATURE_DRYRUN match=True" in caplog.text


async def test_chatwoot_webhook_enforcing_secret_wins_over_dryrun(async_client, monkeypatch):
    """Com os dois setados, o modo enforce manda — dryrun não afrouxa nada."""
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "cw-test-secret")
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET_DRYRUN", "qualquer-coisa")
    response = await async_client.post("/chatwoot-webhook", json=_chatwoot_payload())
    assert response.status_code == 403


async def test_chatwoot_webhook_processes_incoming_message(async_client):
    """Incoming patient messages via Chatwoot trigger Eva and register the conversation."""
    with patch("app.main.buffer_push") as mock_push, \
         patch("app.main.save_message") as mock_save, \
         patch("app.chatwoot.register_conversation") as mock_register:
        mock_push.return_value = None
        mock_save.return_value = None
        mock_register.return_value = None

        response = await async_client.post(
            "/chatwoot-webhook",
            json=_chatwoot_payload(content="Quero marcar consulta"),
        )
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_register.assert_called_once_with("5511999999999@s.whatsapp.net", 42)
        mock_push.assert_called_once()


async def test_chatwoot_webhook_ignores_outgoing_messages(async_client):
    with patch("app.main.buffer_push") as mock_push:
        mock_push.return_value = None
        response = await async_client.post(
            "/chatwoot-webhook",
            json=_chatwoot_payload(message_type=1),
        )
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_push.assert_not_called()


async def test_chatwoot_webhook_ignores_activity_messages(async_client):
    with patch("app.main.buffer_push") as mock_push:
        mock_push.return_value = None
        response = await async_client.post(
            "/chatwoot-webhook",
            json=_chatwoot_payload(message_type=2),
        )
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_push.assert_not_called()


async def test_chatwoot_webhook_ignores_missing_content(async_client):
    payload = _chatwoot_payload()
    payload["content"] = ""
    with patch("app.main.buffer_push") as mock_push:
        mock_push.return_value = None
        response = await async_client.post("/chatwoot-webhook", json=payload)
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_push.assert_not_called()


async def test_chatwoot_webhook_processes_audio_attachment(async_client):
    payload = _chatwoot_payload(content="")
    payload["attachments"] = [
        {"file_type": "audio", "data_url": "https://storage.example.com/audio.ogg"}
    ]
    with patch("app.main.buffer_push") as mock_push, \
         patch("app.main.save_message") as mock_save, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock, return_value=("[áudio transcrito]: consulta amanhã", False)) as mock_att:
        mock_push.return_value = None
        mock_save.return_value = None
        response = await async_client.post("/chatwoot-webhook", json=payload)
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_att.assert_called_once()
        mock_push.assert_called_once()


async def test_chatwoot_webhook_processes_attachment_with_caption(async_client):
    """Regression guard: a comprovante/document sent WITH a caption (e.g. 'segue o
    comprovante') must still have its attachment processed — not just the caption
    text. Previously the attachment was only processed when the message had no
    caption at all, silently dropping the image/PDF whenever text was present."""
    payload = _chatwoot_payload(content="segue o comprovante")
    payload["attachments"] = [
        {"file_type": "image", "data_url": "https://storage.example.com/img.jpg"}
    ]
    with patch("app.main.buffer_push") as mock_push, \
         patch("app.main.save_message") as mock_save, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock,
               return_value=("[imagem]: COMPROVANTE DE PAGAMENTO: R$ 100,00 [drive_link:https://drive.google.com/file/d/x/view]", False)) as mock_att:
        mock_push.return_value = None
        mock_save.return_value = None
        response = await async_client.post("/chatwoot-webhook", json=payload)
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_att.assert_called_once()
        mock_push.assert_called_once()
        pushed_text = mock_push.call_args[0][1]
        assert "segue o comprovante" in pushed_text
        assert "[drive_link:" in pushed_text


async def test_chatwoot_webhook_document_with_caption_falls_back_to_caption(async_client):
    """When the attachment is a medical document already fully handled (thank-you
    sent, clinic notified — describe_image_bytes returns None), the caption sent
    alongside it should still reach Eva instead of being silently discarded."""
    payload = _chatwoot_payload(content="segue meu exame, pode encaminhar?")
    payload["attachments"] = [
        {"file_type": "image", "data_url": "https://storage.example.com/exame.jpg"}
    ]
    with patch("app.main.buffer_push") as mock_push, \
         patch("app.main.save_message") as mock_save, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock, return_value=(None, False)) as mock_att:
        mock_push.return_value = None
        mock_save.return_value = None
        response = await async_client.post("/chatwoot-webhook", json=payload)
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_att.assert_called_once()
        mock_push.assert_called_once()
        pushed_text = mock_push.call_args[0][1]
        assert pushed_text == "segue meu exame, pode encaminhar?"


async def test_process_chatwoot_attachments_forwards_phone_for_image():
    """Image attachments must carry the patient's phone into describe_image_bytes —
    otherwise a comprovante gets filed under a generic 'paciente' name and, worse, a
    medical document's thank-you/clinic-notify block (which requires phone) silently
    does nothing."""
    from app.main import _process_chatwoot_attachments
    attachments = [{"file_type": "image", "data_url": "https://storage.example.com/img.jpg"}]

    with patch("httpx.AsyncClient") as mock_client_cls, \
         patch("app.media.describe_image_bytes", new_callable=AsyncMock, return_value="[imagem]: ok") as mock_describe:
        mock_resp = AsyncMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.content = b"fake-image-bytes"
        mock_client = mock_client_cls.return_value.__aenter__.return_value
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await _process_chatwoot_attachments(attachments, phone="5511999999999@s.whatsapp.net")

    assert result == ("[imagem]: ok", False)
    mock_describe.assert_awaited_once_with(b"fake-image-bytes", phone="5511999999999@s.whatsapp.net")


async def test_process_chatwoot_attachments_forwards_phone_for_pdf():
    """PDF attachments must also carry phone into describe_pdf_bytes (same reasoning
    as the image case: medical-document handling depends on phone being present)."""
    from app.main import _process_chatwoot_attachments
    attachments = [{"file_type": "file", "content_type": "application/pdf",
                     "data_url": "https://storage.example.com/doc.pdf"}]

    with patch("httpx.AsyncClient") as mock_client_cls, \
         patch("app.media.describe_pdf_bytes", new_callable=AsyncMock, return_value="[imagem]: ok") as mock_describe:
        mock_resp = AsyncMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.content = b"fake-pdf-bytes"
        mock_client = mock_client_cls.return_value.__aenter__.return_value
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await _process_chatwoot_attachments(attachments, phone="5511999999999@s.whatsapp.net")

    assert result == ("[imagem]: ok", False)
    mock_describe.assert_awaited_once_with(b"fake-pdf-bytes", phone="5511999999999@s.whatsapp.net")


# ── Detecção de PDF em anexo ──────────────────────────────────────────────────
# Formatos conferidos contra anexos reais da instância (Chatwoot 4.16.2): o campo
# é `extension` (não `file_extension`), vem None na maioria dos anexos, e o
# data_url é sempre uma URL de redirect do ActiveStorage, sem extensão.


def test_attachment_is_pdf_by_content_type():
    from app.main import _attachment_is_pdf
    assert _attachment_is_pdf({
        "content_type": "application/pdf", "extension": None,
        "data_url": "https://cw.example.com/rails/active_storage/blobs/redirect/eyJfcmFpbHMi",
    })


def test_attachment_is_pdf_by_extension_when_content_type_is_generic():
    """O ganho real do campo `extension`: WhatsApp entregando PDF como
    application/octet-stream, caso em que o content_type não salva."""
    from app.main import _attachment_is_pdf
    assert _attachment_is_pdf({
        "content_type": "application/octet-stream", "extension": "pdf",
        "data_url": "https://cw.example.com/rails/active_storage/blobs/redirect/eyJfcmFpbHMi",
    })


def test_attachment_is_pdf_accepts_extension_with_leading_dot():
    from app.main import _attachment_is_pdf
    assert _attachment_is_pdf({"content_type": "", "extension": ".PDF", "data_url": ""})


def test_attachment_is_pdf_rejects_non_pdf():
    from app.main import _attachment_is_pdf
    assert not _attachment_is_pdf({
        "content_type": "image/jpeg", "extension": None,
        "data_url": "https://cw.example.com/rails/active_storage/blobs/redirect/eyJfcmFpbHMi",
    })


def test_attachment_is_pdf_tolerates_missing_fields():
    from app.main import _attachment_is_pdf
    assert not _attachment_is_pdf({})


def test_looks_like_eva_command():
    from app.main import _looks_like_eva_command

    assert _looks_like_eva_command("Eva, agende para 24/09") is True
    assert _looks_like_eva_command("eva: agenda amanhã") is True
    assert _looks_like_eva_command("Eva agende o paciente") is True
    assert _looks_like_eva_command("  Eva, com espaços") is True
    assert _looks_like_eva_command("Evaristo ligou reclamando") is False
    assert _looks_like_eva_command("Evangelina confirmou") is False
    assert _looks_like_eva_command("paciente pediu retorno") is False
    assert _looks_like_eva_command("") is False
    assert _looks_like_eva_command(None) is False


async def test_process_chatwoot_attachments_detects_pdf_via_extension():
    """PDF com content_type genérico é processado como PDF, não cai no
    fallback '[pdf-recebido]'."""
    from app.main import _process_chatwoot_attachments
    attachments = [{
        "file_type": "file", "content_type": "application/octet-stream", "extension": "pdf",
        "data_url": "https://cw.example.com/rails/active_storage/blobs/redirect/eyJfcmFpbHMi",
    }]

    with patch("httpx.AsyncClient") as mock_client_cls, \
         patch("app.media.describe_pdf_bytes", new_callable=AsyncMock, return_value="[pdf]: ok") as mock_describe:
        mock_resp = AsyncMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.content = b"fake-pdf-bytes"
        mock_client = mock_client_cls.return_value.__aenter__.return_value
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await _process_chatwoot_attachments(attachments, phone="5511999999999@s.whatsapp.net")

    assert result == ("[pdf]: ok", False)
    mock_describe.assert_awaited_once()


async def test_chatwoot_webhook_passes_phone_to_attachment_processing(async_client):
    """The webhook handler must pass the extracted phone through to
    _process_chatwoot_attachments (regression guard for the missing-phone bug)."""
    payload = _chatwoot_payload(content="", phone="+5511999999999")
    payload["attachments"] = [{"file_type": "audio", "data_url": "https://storage.example.com/audio.ogg"}]
    with patch("app.main.buffer_push") as mock_push, \
         patch("app.main.save_message") as mock_save, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock, return_value=("[áudio transcrito]: consulta amanhã", False)) as mock_att:
        mock_push.return_value = None
        mock_save.return_value = None
        response = await async_client.post("/chatwoot-webhook", json=payload)
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        _, kwargs = mock_att.call_args
        assert kwargs.get("phone")


async def test_chatwoot_webhook_ignores_empty_attachment(async_client):
    payload = _chatwoot_payload(content="")
    payload["attachments"] = [{"file_type": "audio", "data_url": ""}]
    with patch("app.main.buffer_push") as mock_push, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock, return_value=(None, False)) as mock_att:
        mock_push.return_value = None
        response = await async_client.post("/chatwoot-webhook", json=payload)
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_push.assert_not_called()


def _chatwoot_private_note_payload(
    content: str = "Marque a consulta com Dra. Bruna",
    phone: str = "+5511999999999",
    conversation_id: int = 42,
    sender_type: str = "user",
    private: bool = True,
) -> dict:
    return {
        "id": 2,
        "content": content,
        "message_type": "outgoing",
        "private": private,
        "event": "message_created",
        "conversation": {
            "id": conversation_id,
            "meta": {"sender": {"phone_number": phone}},
        },
        "sender": {"phone_number": phone, "type": sender_type},
    }


async def test_chatwoot_private_note_from_agent_triggers_attendant_note(async_client):
    """A private note from a human agent (sender.type == 'user'/'agent') must be
    routed to Eva as an instruction and recorded in events for traceability."""
    with patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.log_event", new_callable=AsyncMock) as mock_log:
        response = await async_client.post(
            "/chatwoot-webhook",
            json=_chatwoot_private_note_payload(sender_type="user"),
        )
        assert response.status_code == 200
        await asyncio.sleep(0.05)
        mock_note.assert_called_once()
        mock_log.assert_not_called()  # only the ignored-sender path logs directly here


async def test_chatwoot_private_note_unexpected_sender_is_logged_not_dropped():
    """A private note whose sender.type isn't 'user'/'agent' (e.g. an unexpected
    Chatwoot sender shape) must not be silently dropped — it's persisted to the
    events table so the incident is diagnosable from the DB, without server logs."""
    from app.main import _handle_chatwoot_payload

    payload = _chatwoot_private_note_payload(sender_type="something_unexpected")
    with patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.log_event", new_callable=AsyncMock) as mock_log:
        await _handle_chatwoot_payload(payload)
    mock_note.assert_not_called()
    mock_log.assert_called_once()
    args = mock_log.call_args[0]
    assert args[0] == "attendant_note_ignored_unexpected_sender"
    assert args[1] == "5511999999999@s.whatsapp.net"


async def test_attendant_note_suppressed_when_eva_paused():
    """Uma nota privada da atendente NÃO pode disparar a Eva quando a conversa está
    pausada (eva-inativa / active=False). Nesse estado a atendente assumiu o
    atendimento e a nota é coordenação interna. A nota é registrada para rastreio,
    mas a Eva não fala com o paciente. Caso Rayssa 558399495410, 03/09/2026."""
    from datetime import datetime, timezone
    from app.main import _handle_attendant_note

    inactive_user = {
        "id": "u1",
        "active": False,
        "deactivated_at": datetime.now(timezone.utc).isoformat(),
    }
    payload = _chatwoot_private_note_payload(sender_type="user")
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[inactive_user]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push, \
         patch("app.main.log_event", new_callable=AsyncMock) as mock_log:
        await _handle_attendant_note(payload)

    mock_push.assert_not_called()
    logged = [c.args[0] for c in mock_log.call_args_list]
    assert "attendant_note_suppressed_paused" in logged
    assert "attendant_note_received" not in logged


async def test_suppressed_note_event_stores_full_content():
    """O evento de supressão guarda o texto completo (sem corte de 300 chars), porque a
    trava de pendência casa por conteúdo exato."""
    from app.main import _handle_attendant_note

    long_note = ("Eva, " + ("agende " * 100)).strip()  # > 300 chars
    payload = _chatwoot_private_note_payload(content=long_note, sender_type="user")
    with patch("app.main._eva_paused_for_phone", new_callable=AsyncMock, return_value=True), \
         patch("app.main.log_event", new_callable=AsyncMock) as mock_log:
        await _handle_attendant_note(payload)

    calls = {c.args[0]: c.args[2] for c in mock_log.await_args_list}
    assert "attendant_note_suppressed_paused" in calls
    assert calls["attendant_note_suppressed_paused"]["content"] == long_note


async def test_attendant_note_triggers_eva_when_active():
    """Regressão: com a conversa ATIVA, a nota privada continua steerando a Eva."""
    from app.main import _handle_attendant_note

    active_user = {"id": "u1", "active": True}
    payload = _chatwoot_private_note_payload(sender_type="user")
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[active_user]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push, \
         patch("app.main.log_event", new_callable=AsyncMock) as mock_log:
        await _handle_attendant_note(payload)

    mock_push.assert_called_once()
    logged = [c.args[0] for c in mock_log.call_args_list]
    assert "attendant_note_received" in logged


async def test_pause_does_not_expire_after_24h():
    """A pausa (active=False) vale até reativação explícita — não expira mais por
    tempo. Antes, passadas 24 h a Eva se auto-reativava enquanto a etiqueta
    eva-inativa continuava no Chatwoot, e a atendente achava a conversa pausada
    (casos Wayne #320 e Renata #206, 08/09/2026). _eva_paused_for_phone tem que
    seguir True mesmo com deactivated_at antigo, e NÃO pode reescrever o registro."""
    from datetime import datetime, timezone, timedelta
    from app.main import _eva_paused_for_phone

    long_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    stale_user = {"id": "u1", "active": False, "deactivated_at": long_ago}
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[stale_user]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.database.upsert_user", new_callable=AsyncMock) as mock_upsert:
        assert await _eva_paused_for_phone("5581999597907@s.whatsapp.net") is True

    # A pausa não pode se auto-reativar reescrevendo o registro.
    mock_upsert.assert_not_called()


async def test_pause_silences_loose_contact_without_patient():
    """Contato solto (sem paciente vinculado, ex.: psicólogo externo) pausado com
    eva-inativa grava active=False só em `contacts`; get_users_by_phone volta []
    e o portão deixava passar. A nota da atendente fazia a Eva responder com a
    conversa pausada (caso Marcos Júlio, 5581996662187, 05/10/2026)."""
    from app.main import _eva_paused_for_phone

    loose = {"id": "c1", "phone": "5581996662187", "active": False, "manual_hold": False}
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=loose):
        assert await _eva_paused_for_phone("5581996662187@s.whatsapp.net") is True

    loose["active"] = True
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=loose):
        assert await _eva_paused_for_phone("5581996662187@s.whatsapp.net") is False


def _chatwoot_public_agent_payload(
    message_id: int = 501,
    content: str = "Bom dia! Aqui é a Débora, secretária da clínica.",
    event: str | None = "message_created",
    phone: str = "+5511999999999",
    conversation_id: int = 42,
) -> dict:
    """A public (non-private) message sent by a human attendant in Chatwoot."""
    payload = {
        "id": message_id,
        "content": content,
        "message_type": "outgoing",
        "private": False,
        "conversation": {
            "id": conversation_id,
            "meta": {"sender": {"phone_number": phone}},
        },
        "sender": {"phone_number": phone, "type": "user"},
    }
    if event is not None:
        payload["event"] = event
    return payload


async def test_chatwoot_public_agent_message_is_saved_once(mock_chatbot, mute_save_message):
    """A public message from the attendant is mirrored into the checkpoint so Eva has
    the context — exactly once."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    await _handle_chatwoot_payload(_chatwoot_public_agent_payload(message_id=1001))

    mock_chatbot.aupdate_state.assert_called_once()
    injected = mock_chatbot.aupdate_state.call_args[0][1]["messages"]
    assert injected[0].content.startswith("Bom dia!")


async def test_chatwoot_public_agent_message_deduped_across_deliveries(mock_chatbot, mute_save_message):
    """The same message_created reaches /chatwoot-webhook twice — once via the account
    webhook and once via the agent bot's outgoing_url, both pointing at the same URL.
    Only the first delivery may be written to the checkpoint."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    payload = _chatwoot_public_agent_payload(message_id=1002)
    await _handle_chatwoot_payload(payload)
    await _handle_chatwoot_payload(dict(payload))

    mock_chatbot.aupdate_state.assert_called_once()


async def test_chatwoot_public_agent_message_updated_is_not_resaved(mock_chatbot, mute_save_message):
    """Chatwoot fires message_updated on every delivery-status change (sent → delivered
    → read). Those must never append another copy of the same text to the thread."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    await _handle_chatwoot_payload(_chatwoot_public_agent_payload(message_id=1003))
    for _ in range(3):
        await _handle_chatwoot_payload(
            _chatwoot_public_agent_payload(message_id=1003, event="message_updated")
        )

    mock_chatbot.aupdate_state.assert_called_once()


async def test_chatwoot_public_agent_message_updated_alone_is_ignored(mock_chatbot, mute_save_message):
    """A message_updated whose message_created was never seen (e.g. bot restarted) must
    not be synced either — status updates are not new content."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    await _handle_chatwoot_payload(
        _chatwoot_public_agent_payload(message_id=1004, event="message_updated")
    )

    mock_chatbot.aupdate_state.assert_not_called()


async def test_chatwoot_distinct_public_agent_messages_are_both_saved(mock_chatbot, mute_save_message):
    """Dedup is per Chatwoot message id — two different messages from the attendant,
    even with identical text, must both reach the checkpoint."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    await _handle_chatwoot_payload(_chatwoot_public_agent_payload(message_id=1005, content="Oi"))
    await _handle_chatwoot_payload(_chatwoot_public_agent_payload(message_id=1006, content="Oi"))

    assert mock_chatbot.aupdate_state.call_count == 2


async def test_chatwoot_public_agent_message_persisted_to_messages(mock_chatbot):
    """A mensagem pública da atendente precisa ser gravada em `messages` com o papel
    'attendant'. Antes ela ia só para o checkpoint da Eva e sumia do painel e do
    monitoramento, que leem a tabela `messages` (caso Dário, 14/10/2026)."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    with patch("app.main.save_message", new_callable=AsyncMock) as mock_save:
        await _handle_chatwoot_payload(
            _chatwoot_public_agent_payload(message_id=1007, content="Já resolvi aqui pra você.")
        )

    mock_save.assert_awaited_once()
    _phone, role, content = mock_save.call_args[0]
    assert role == "attendant"
    assert content == "Já resolvi aqui pra você."


async def test_chatwoot_public_agent_message_persisted_once_across_deliveries(mock_chatbot):
    """A dedup por message id vale também para a gravação em `messages`: o mesmo
    message_created chega duas vezes (webhook da conta + outgoing_url do agent bot) e
    não pode virar duas linhas."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    payload = _chatwoot_public_agent_payload(message_id=1008)
    with patch("app.main.save_message", new_callable=AsyncMock) as mock_save:
        await _handle_chatwoot_payload(payload)
        await _handle_chatwoot_payload(dict(payload))

    mock_save.assert_awaited_once()


async def test_chatwoot_private_note_not_persisted_as_attendant_message(mock_chatbot):
    """Nota privada é instrução interna para a Eva, não é fala para o paciente. Ela não
    pode virar uma mensagem de papel 'attendant' em `messages`."""
    from app.main import _handle_chatwoot_payload

    payload = _chatwoot_public_agent_payload(message_id=1009)
    payload["private"] = True
    with patch("app.main._handle_attendant_note", new_callable=AsyncMock), \
         patch("app.main.save_message", new_callable=AsyncMock) as mock_save:
        await _handle_chatwoot_payload(payload)

    mock_save.assert_not_called()


async def test_chatwoot_public_agent_message_without_id_still_saved(mock_chatbot, mute_save_message):
    """Payloads without a message id (older/agent-bot shapes) must keep the previous
    behaviour — better a rare duplicate than losing the attendant's message. Vale tanto
    para o checkpoint quanto para a gravação em `messages`."""
    from app.main import _handle_chatwoot_payload

    mock_chatbot.aupdate_state = AsyncMock()
    payload = _chatwoot_public_agent_payload(message_id=1007)
    payload.pop("id")
    await _handle_chatwoot_payload(payload)

    mock_chatbot.aupdate_state.assert_called_once()
    mute_save_message.assert_awaited_once()
    assert mute_save_message.call_args[0][1] == "attendant"


def _chatwoot_delivery_status_payload(
    status: str = "failed",
    content: str = "Olá! Esperamos que a consulta tenha sido boa!",
    phone: str = "+5511999999999",
    conversation_id: int = 42,
    sender_type: str = "agent_bot",
    private: bool = False,
    external_error: str | None = "131049 - This message was not delivered to maintain healthy ecosystem engagement.",
) -> dict:
    return {
        "id": 99,
        "content": content,
        "message_type": "outgoing",
        "private": private,
        "status": status,
        "event": "message_updated",
        "content_attributes": {"external_error": external_error} if external_error else {},
        "conversation": {
            "id": conversation_id,
            "meta": {"sender": {"phone_number": phone}},
        },
        "sender": {"phone_number": phone, "type": sender_type},
    }


async def test_chatwoot_delivery_failure_logs_event_and_notifies_agent():
    """When Meta rejects a template send asynchronously (e.g. error 131049), Chatwoot
    reports it later via message_updated/status=failed. Since the original send call
    already got a 200 from Chatwoot and moved on (see app/chatwoot.py send_template_message),
    this is the only place such failures can be caught — it must log the event and alert
    the clinic via a private note instead of silently dropping it."""
    from app.main import _handle_chatwoot_payload

    payload = _chatwoot_delivery_status_payload()
    with patch("app.main.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock) as mock_note:
        await _handle_chatwoot_payload(payload)

    mock_log.assert_called_once()
    args = mock_log.call_args[0]
    assert args[0] == "outbound_message_delivery_failed"
    assert args[1] == "5511999999999@s.whatsapp.net"
    assert args[2]["conversation_id"] == 42
    assert "131049" in args[2]["error"]

    mock_note.assert_called_once()
    note_args = mock_note.call_args[0]
    assert note_args[0] == 42
    assert "131049" in note_args[1]


async def test_chatwoot_delivery_status_sent_is_not_flagged():
    """A normal status update (e.g. status=sent/delivered) must not be treated as a
    failure — only status=failed triggers the alert."""
    from app.main import _handle_chatwoot_payload

    payload = _chatwoot_delivery_status_payload(status="delivered", external_error=None)
    with patch("app.main.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock) as mock_note:
        await _handle_chatwoot_payload(payload)

    mock_log.assert_not_called()
    mock_note.assert_not_called()


async def test_chatwoot_delivery_failure_ignores_human_agent_messages():
    """A failed status on a message sent by a human agent (not our automation) should
    not trigger the alert — the agent already knows their own message failed."""
    from app.main import _handle_chatwoot_payload

    payload = _chatwoot_delivery_status_payload(sender_type="agent")
    with patch("app.main.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.chatwoot.add_private_note", new_callable=AsyncMock) as mock_note:
        await _handle_chatwoot_payload(payload)

    mock_log.assert_not_called()
    mock_note.assert_not_called()


# ── conversation_updated label changes (eva-ativa / eva-inativa) ───────────────

_LABEL_PHONE = "+5511999999999"
_LABEL_PHONE_JID = "5511999999999@s.whatsapp.net"


def _conv_updated_payload(
    previous_labels: list[str],
    current_labels: list[str],
    conversation_id: int = 42,
    include_label_list: bool = True,
) -> dict:
    """Real conversation_updated shape: the conversation IS the payload (no nested
    "conversation" key), and label changes arrive as label_list/cached_label_list
    entries inside changed_attributes — never as "labels"."""
    changed: list[dict] = [
        {"updated_at": {"previous_value": 1753723751, "current_value": 1753723752}},
        {"cached_label_list": {
            "previous_value": ",".join(previous_labels),
            "current_value": ",".join(current_labels),
        }},
    ]
    if include_label_list:
        changed.append({"label_list": {
            "previous_value": previous_labels,
            "current_value": current_labels,
        }})

    return {
        "event": "conversation_updated",
        "id": conversation_id,
        "inbox_id": 1,
        "status": "open",
        "can_reply": True,
        "channel": "Channel::Whatsapp",
        "additional_attributes": {},
        "contact_inbox": {"source_id": _LABEL_PHONE},
        "messages": [],
        "labels": current_labels,
        "meta": {"sender": {"phone_number": _LABEL_PHONE}},
        "changed_attributes": changed,
    }


async def test_conv_updated_eva_inativa_added_pauses():
    """Adding eva-inativa via conversation_updated must pause Eva for that patient."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-inativa"])
    with patch("app.main._pause_bot_for_patient", new_callable=AsyncMock) as mock_pause, \
         patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume:
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_pause.assert_awaited_once_with(_LABEL_PHONE_JID)
    mock_resume.assert_not_awaited()


async def test_conv_updated_eva_inativa_removed_resumes():
    """Removing eva-inativa via conversation_updated must resume Eva — this is the
    resume path that was silently dropped, leaving contacts.active False."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=["eva-inativa"], current_labels=[])
    with patch("app.main._pause_bot_for_patient", new_callable=AsyncMock) as mock_pause, \
         patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume:
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_resume.assert_awaited_once_with(_LABEL_PHONE_JID)
    mock_pause.assert_not_awaited()


async def test_removing_eva_inativa_reactivates_eva_end_to_end():
    """Remover a label eva-inativa faz a Eva voltar a reagir à próxima mensagem.

    Roda o resume DE VERDADE (só upsert_user é mockado): a remoção grava
    active=True + deactivated_at=None, e com isso o portão de pausa
    (_eva_paused_for_phone) passa a liberar o paciente."""
    from app.main import _handle_label_change, _eva_paused_for_phone

    payload = _conv_updated_payload(previous_labels=["eva-inativa"], current_labels=[])

    # 1) A remoção da label executa o resume real e grava a reativação.
    with patch("app.database.upsert_user", new_callable=AsyncMock) as mock_upsert:
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_upsert.assert_awaited_once()
    written_phone = mock_upsert.call_args[0][0]
    written_data = mock_upsert.call_args[0][1]
    assert written_phone == _LABEL_PHONE_JID
    assert written_data == {"active": True, "deactivated_at": None}

    # 2) Com o contato reativado, o portão de pausa libera a próxima mensagem.
    reactivated_user = {"id": "u1", "active": True, "deactivated_at": None}
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[reactivated_user]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=None):
        assert await _eva_paused_for_phone(_LABEL_PHONE_JID) is False


async def test_conv_updated_eva_ativa_added_resumes_and_reprocesses():
    """Adding eva-ativa resumes Eva and reprocesses the last patient message; the
    conversation id must be read from the top level of the payload."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"])
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume, \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "oi, tudo bem?", "attachments": [], "created_at": 100, "last_note_at": None,
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_resume.assert_awaited_once_with(_LABEL_PHONE_JID)
    mock_last.assert_awaited_once_with(42)
    assert mock_push.await_args[0][0] == _LABEL_PHONE_JID
    assert mock_push.await_args[0][1] == "oi, tudo bem?"


async def test_conv_updated_eva_ativa_skips_replay_when_note_is_newer():
    """A atendente respondeu o paciente na mão e deixou uma nota (recado interno) mais
    nova que a mensagem do paciente. Reprocessar a mensagem antiga mandaria a confirmação
    e o PIX duas vezes (caso 5581979037093). A nota não começa com "Eva", então nada roda
    e nada é reproduzido."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=4201)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume, \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "Presencial", "attachments": [], "created_at": 100,
            "last_note_at": 112, "last_note_content": "respondi por telefone, tudo certo",
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_resume.assert_awaited_once_with(_LABEL_PHONE_JID)
    mock_note.assert_not_awaited()
    mock_push.assert_not_awaited()


async def test_conv_updated_eva_ativa_executes_pending_command_note():
    """Nota-comando é a última coisa e está pendente → a Eva executa (via
    _handle_attendant_note) e NÃO reproduz a mensagem do paciente."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=5001)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._note_command_pending", new_callable=AsyncMock, return_value=True), \
         patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "obrigada!", "attachments": [], "created_at": 100,
            "last_note_at": 130, "last_note_content": "Eva, agende 24/09 às 14h presencial",
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_push.assert_not_awaited()
    mock_note.assert_awaited_once()
    sent = mock_note.await_args[0][0]
    assert sent["content"] == "Eva, agende 24/09 às 14h presencial"
    assert sent["conversation"]["id"] == 5001
    assert sent["sender"]["type"] == "user"
    assert any(c.args[0] == "attendant_note_resumed_executed" for c in mock_log.await_args_list)


async def test_conv_updated_eva_ativa_command_note_but_patient_spoke_after():
    """Paciente falou DEPOIS da nota-comando → a mensagem do paciente vence: reproduz o
    paciente e NÃO executa o comando."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=5002)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._note_command_pending", new_callable=AsyncMock, return_value=True), \
         patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "na verdade prefiro online", "attachments": [], "created_at": 200,
            "last_note_at": 130, "last_note_content": "Eva, agende 24/09 às 14h presencial",
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_note.assert_not_awaited()
    assert mock_push.await_args[0][1] == "na verdade prefiro online"


async def test_conv_updated_eva_ativa_internal_note_not_a_command():
    """Última nota não começa com "Eva" (recado interno) → não executa nem reproduz."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=5003)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._note_command_pending", new_callable=AsyncMock, return_value=True) as mock_pending, \
         patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "ok", "attachments": [], "created_at": 100,
            "last_note_at": 130, "last_note_content": "paciente ligou reclamando",
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_note.assert_not_awaited()
    mock_push.assert_not_awaited()
    mock_pending.assert_not_awaited()  # nem chega a checar pendência


async def test_conv_updated_eva_ativa_command_note_not_pending_is_skipped():
    """Nota-comando é a última mas NÃO está pendente (já rodou / rodou ao vivo) → não
    executa de novo e não reproduz o paciente. Regressão do PIX em dobro (5581979037093)."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=5004)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._note_command_pending", new_callable=AsyncMock, return_value=False), \
         patch("app.main._handle_attendant_note", new_callable=AsyncMock) as mock_note, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "Presencial", "attachments": [], "created_at": 100,
            "last_note_at": 130, "last_note_content": "Eva, agende 24/09 às 14h",
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_note.assert_not_awaited()
    mock_push.assert_not_awaited()


async def test_conv_updated_eva_ativa_replays_when_note_is_older():
    """Nota antiga não bloqueia nada: se o paciente escreveu DEPOIS dela, a mensagem
    continua sem resposta e é exatamente o que a reativação existe para recuperar."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=4202)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "Pode ser amanhã?", "attachments": [], "created_at": 200, "last_note_at": 112,
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    assert mock_push.await_args[0][1] == "Pode ser amanhã?"


async def test_conv_updated_eva_ativa_skipped_replay_does_not_read_attachments():
    """O comprovante já foi tratado no turno da nota — reprocessá-lo aqui gastaria uma
    leitura do Vision e ainda produziria a segunda resposta."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=4203)
    attachments = [{"file_type": "image", "data_url": "https://cw.example/comprovante.jpg"}]
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock) as mock_process, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "", "attachments": attachments, "created_at": 100, "last_note_at": 112,
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_process.assert_not_awaited()
    mock_push.assert_not_awaited()


async def test_conv_updated_eva_ativa_added_reprocesses_attachment_only_receipt():
    """A comprovante sent with no caption has empty `content` in Chatwoot — reactivating
    Eva via eva-ativa must still pick it up and reclassify the attachment, not just the
    (empty) text. Regression test for a receipt from 5581994358739 that was never
    recovered after the attendant added the eva-ativa label."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"])
    attachments = [{"file_type": "image", "data_url": "https://cw.example/comprovante.jpg"}]
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock) as mock_process, \
         patch("app.main.get_last_user_message", new_callable=AsyncMock, return_value=None), \
         patch("app.main.save_message", new_callable=AsyncMock), \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "", "attachments": attachments, "created_at": 100, "last_note_at": None,
        }
        mock_process.return_value = ("[imagem]: COMPROVANTE DE PAGAMENTO: R$100 [drive_link:https://drive/x]", False)
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_process.assert_awaited_once_with(attachments, phone=_LABEL_PHONE_JID)
    assert mock_push.await_args[0][0] == _LABEL_PHONE_JID
    assert mock_push.await_args[0][1] == "[imagem]: COMPROVANTE DE PAGAMENTO: R$100 [drive_link:https://drive/x]"


async def test_conv_updated_eva_ativa_saves_receipt_when_not_yet_persisted():
    """A brecha de persistência: um comprovante que chegou só pelo Chatwoot enquanto a
    conversa estava eva-inativa nunca virou linha em `messages` (o handler chatwoot
    retorna cedo antes do save). Ao reativar a Eva pelo label eva-ativa, o replay
    re-lê o anexo (evento + Drive) mas antes NÃO gravava a mensagem — cegando
    find_receipt_in_conversation no cron de cobrança. Agora grava, uma única vez."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=4210)
    attachments = [{"file_type": "image", "data_url": "https://cw.example/comprovante.jpg"}]
    receipt = "[imagem]: COMPROVANTE DE PAGAMENTO: R$100 [drive_link:https://drive/x]"
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock) as mock_process, \
         patch("app.main.get_last_user_message", new_callable=AsyncMock) as mock_last_saved, \
         patch("app.main.save_message", new_callable=AsyncMock) as mock_save, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "", "attachments": attachments, "created_at": 100, "last_note_at": None,
        }
        mock_process.return_value = (receipt, False)
        # última mensagem "user" gravada NÃO é um comprovante → o comprovante do
        # replay ainda não está em `messages`.
        mock_last_saved.return_value = "boa tarde"
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_save.assert_awaited_once_with(_LABEL_PHONE_JID, "user", receipt)
    assert mock_push.await_args[0][1] == receipt


async def test_conv_updated_eva_ativa_does_not_resave_receipt_already_persisted():
    """Caminho comum: o comprovante já foi gravado na primeira entrega (webhook Meta
    ou chatwoot). O replay re-roda o Vision e gera um novo drive_link a cada vez, então
    comparar texto exato não serve — o sinal robusto é "a última mensagem 'user' já é
    um comprovante". Nesse caso NÃO gravamos de novo, senão criaríamos uma segunda
    linha [imagem] duplicada."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=4211)
    attachments = [{"file_type": "image", "data_url": "https://cw.example/comprovante.jpg"}]
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock) as mock_process, \
         patch("app.main.get_last_user_message", new_callable=AsyncMock) as mock_last_saved, \
         patch("app.main.save_message", new_callable=AsyncMock) as mock_save, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "", "attachments": attachments, "created_at": 100, "last_note_at": None,
        }
        # novo drive_link, texto diferente do que já está salvo...
        mock_process.return_value = ("[imagem]: COMPROVANTE DE PAGAMENTO: R$100 [drive_link:https://drive/NEW]", False)
        # ...mas a última mensagem "user" já é um comprovante (drive_link antigo).
        mock_last_saved.return_value = "[imagem]: COMPROVANTE DE PAGAMENTO: R$100 [drive_link:https://drive/OLD]"
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_save.assert_not_awaited()
    assert mock_push.await_args[0][1].startswith("[imagem]: COMPROVANTE DE PAGAMENTO")


async def test_conv_updated_eva_ativa_does_not_save_plain_text_replay():
    """O save do replay é limitado a comprovantes de propósito: é a única perda que cega
    o cron de cobrança. Uma mensagem de texto comum reprocessada não deve ser gravada
    (evita duplicar histórico), só encaminhada ao buffer."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["eva-ativa"], conversation_id=4212)
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.get_last_user_message", new_callable=AsyncMock) as mock_last_saved, \
         patch("app.main.save_message", new_callable=AsyncMock) as mock_save, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {
            "content": "pode ser amanhã?", "attachments": [], "created_at": 100, "last_note_at": None,
        }
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_save.assert_not_awaited()
    mock_last_saved.assert_not_awaited()
    assert mock_push.await_args[0][1] == "pode ser amanhã?"


async def test_conv_updated_falls_back_to_cached_label_list():
    """Older/agent-bot payloads may carry only cached_label_list (comma-separated)."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(
        previous_labels=["eva-inativa"], current_labels=[], include_label_list=False
    )
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume:
        handled = await _handle_label_change(payload)

    assert handled is True
    mock_resume.assert_awaited_once_with(_LABEL_PHONE_JID)


async def test_conv_updated_unrelated_label_change_is_ignored():
    """A label change that doesn't touch the eva-* control labels changes nothing."""
    from app.main import _handle_label_change

    payload = _conv_updated_payload(previous_labels=[], current_labels=["urgente"])
    with patch("app.main._pause_bot_for_patient", new_callable=AsyncMock) as mock_pause, \
         patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume:
        handled = await _handle_label_change(payload)

    assert handled is False
    mock_pause.assert_not_awaited()
    mock_resume.assert_not_awaited()


# ── Attendant changing priority/status must not wake Eva up ────────────────────


@pytest.fixture(autouse=True)
def _clear_conv_labels():
    """The label tracker is process-global; each test starts from a clean slate."""
    from app.main import _conv_labels
    _conv_labels.clear()
    yield
    _conv_labels.clear()


def _conv_updated_non_label_payload(changed_key: str, current_labels: list[str],
                                    conversation_id: int = 42) -> dict:
    """conversation_updated fired by a priority/status change: changed_attributes
    names the field that changed and never mentions labels, while the payload still
    carries the conversation's (unchanged) labels."""
    payload = _conv_updated_payload(previous_labels=current_labels, current_labels=current_labels,
                                    conversation_id=conversation_id)
    payload["changed_attributes"] = [
        {"updated_at": {"previous_value": 1753723751, "current_value": 1753723752}},
        {changed_key: {"previous_value": None, "current_value": "urgent"}},
    ]
    return payload


@pytest.mark.parametrize("changed_key", ["priority", "status"])
async def test_conv_updated_priority_or_status_change_does_not_replay(changed_key):
    """A atendente mudou só a prioridade/status de uma conversa que já tinha a label
    eva-ativa: nada mudou nas labels, então Eva não pode reprocessar nada."""
    from app.main import _handle_label_change

    payload = _conv_updated_non_label_payload(changed_key, current_labels=["eva-ativa"])
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume, \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        handled = await _handle_label_change(payload)

    assert handled is False
    mock_resume.assert_not_awaited()
    mock_last.assert_not_awaited()
    mock_push.assert_not_awaited()


async def test_conversation_resolved_does_not_replay_labels_seen_for_the_first_time():
    """Regressão da conversa 344: a atendente marcou como resolvida e Eva respondeu
    ao comprovante do dia anterior. Labels vistas pela primeira vez são estado inicial,
    não labels recém-adicionadas."""
    from app.main import _handle_label_change

    payload = {
        "event": "conversation_resolved",
        "id": 344,
        "status": "resolved",
        "labels": ["eva-ativa"],
        "meta": {"sender": {"phone_number": _LABEL_PHONE}},
    }
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume, \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        handled = await _handle_label_change(payload)

    assert handled is False
    mock_resume.assert_not_awaited()
    mock_last.assert_not_awaited()
    mock_push.assert_not_awaited()


async def test_message_updated_still_reacts_to_a_real_eva_ativa_add():
    """Depois que as labels da conversa já são conhecidas, adicionar eva-ativa continua
    reativando Eva e reprocessando a última mensagem do paciente."""
    from app.main import _handle_label_change

    def _payload(labels: list[str]) -> dict:
        return {
            "event": "message_updated",
            "id": 999,
            "conversation": {"id": 42, "labels": labels,
                             "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
        }

    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume, \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push:
        mock_last.return_value = {"content": "oi", "attachments": []}
        assert await _handle_label_change(_payload([])) is False   # primeira vez: só registra
        handled = await _handle_label_change(_payload(["eva-ativa"]))

    assert handled is True
    mock_resume.assert_awaited_once_with(_LABEL_PHONE_JID)
    mock_push.assert_awaited_once()


async def test_payload_without_labels_key_does_not_reset_the_tracker():
    """Um evento que não carrega `labels` não diz nada sobre as labels da conversa —
    zerar o tracker faria o próximo evento parecer que tudo foi adicionado."""
    from app.main import _handle_label_change, _conv_labels

    seed = {
        "event": "message_updated",
        "id": 999,
        "conversation": {"id": 42, "labels": ["eva-ativa"],
                         "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
    }
    no_labels = {
        "event": "message_updated",
        "id": 1000,
        "conversation": {"id": 42, "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
    }
    with patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock), \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        await _handle_label_change(seed)
        await _handle_label_change(no_labels)

    assert _conv_labels["42"] == frozenset({"eva-ativa"})


async def test_seed_carrying_a_control_label_is_logged_as_event():
    """A primeira observação de uma conversa não age — mas se ela já chega com eva-ativa
    ou eva-inativa, é exatamente o caso em que uma reativação de verdade PODE ter sido
    engolida (tracker vazio depois de um restart). Precisa virar evento no Supabase, e
    não só linha de log no container: sem isso a única forma de medir a frequência é SSH
    no VPS, dentro da janela de retenção do Docker."""
    from app.main import _handle_label_change

    payload = {
        "event": "message_updated",
        "id": 999,
        "conversation": {"id": 42, "labels": ["eva-ativa"],
                         "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
    }
    with patch("app.main.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.main._resume_bot_for_patient", new_callable=AsyncMock) as mock_resume:
        assert await _handle_label_change(payload) is False

    mock_resume.assert_not_awaited()
    _names = [c.args[0] for c in mock_log.await_args_list]
    assert "label_tracker_seeded" in _names
    _meta = next(c.args[2] for c in mock_log.await_args_list if c.args[0] == "label_tracker_seeded")
    assert sorted(_meta["labels"]) == ["eva-ativa"]
    assert _meta["conversation_id"] == "42"


async def test_seed_without_control_labels_is_not_logged():
    """Semear conversa sem eva-ativa/eva-inativa é o caso comum e inofensivo — logar
    todas encheria a tabela de events com ruído e esconderia justamente as que importam."""
    from app.main import _handle_label_change

    payload = {
        "event": "message_updated",
        "id": 999,
        "conversation": {"id": 42, "labels": ["financeiro"],
                         "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
    }
    with patch("app.main.log_event", new_callable=AsyncMock) as mock_log:
        assert await _handle_label_change(payload) is False

    assert "label_tracker_seeded" not in [c.args[0] for c in mock_log.await_args_list]


async def test_real_delta_from_tracker_is_logged_as_event():
    """Quando o caminho do tracker (e não o changed_attributes do Chatwoot) é quem
    detecta um add real de eva-ativa, isso vira evento. É a medida que responde se o
    fallback está em uso de verdade — e portanto se o risco do restart é real."""
    from app.main import _handle_label_change

    def _payload(labels: list[str]) -> dict:
        return {
            "event": "message_updated",
            "id": 999,
            "conversation": {"id": 42, "labels": labels,
                             "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
        }

    with patch("app.main.log_event", new_callable=AsyncMock) as mock_log, \
         patch("app.main._resume_bot_for_patient", new_callable=AsyncMock), \
         patch("app.chatwoot.get_last_patient_message", new_callable=AsyncMock) as mock_last, \
         patch("app.main.buffer_push", new_callable=AsyncMock):
        mock_last.return_value = {"content": "oi", "attachments": []}
        await _handle_label_change(_payload([]))                 # semeia
        await _handle_label_change(_payload(["eva-ativa"]))      # add real via tracker

    _meta = next(c.args[2] for c in mock_log.await_args_list
                 if c.args[0] == "label_delta_from_tracker")
    assert _meta["added"] == ["eva-ativa"]
    assert _meta["conversation_id"] == "42"


async def test_message_created_seeds_the_label_tracker():
    """Mensagens comuns registram as labels da conversa, para que uma label realmente
    adicionada depois seja vista como mudança e não como primeira observação."""
    from app.main import _handle_chatwoot_payload, _conv_labels

    payload = {
        "event": "message_created",
        "id": 1,
        "message_type": 0,
        "content": "oi",
        "conversation": {"id": 42, "labels": ["eva-inativa"], "status": "open",
                         "meta": {"sender": {"phone_number": _LABEL_PHONE}}},
    }
    await _handle_chatwoot_payload(payload)

    assert _conv_labels["42"] == frozenset({"eva-inativa"})


def test_security_headers_present(http_client):
    """A API expõe nosniff, Referrer-Policy e HSTS em toda resposta."""
    r = http_client.get("/health")
    assert r.status_code == 200
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert "max-age=" in r.headers["Strict-Transport-Security"]


async def test_get_events_by_type_queries_stripped_phone():
    """get_events_by_type é o lado de leitura de log_event: filtra por phone (sem o
    sufixo @s.whatsapp.net, como é gravado) e por event_type, mais novos primeiro."""
    from app.database import get_events_by_type

    captured = {}

    class _Resp:
        data = [{"event_type": "x", "phone": "5581999", "metadata": {"content": "Eva, oi"}}]

    class _Q:
        def select(self, *a, **k): return self
        def eq(self, col, val):
            captured[col] = val
            return self
        def order(self, *a, **k): return self
        def limit(self, *a, **k): return self
        async def execute(self): return _Resp()

    class _Client:
        def from_(self, name):
            captured["table"] = name
            return _Q()

    with patch("app.database.get_supabase", new_callable=AsyncMock, return_value=_Client()):
        rows = await get_events_by_type("5581999@s.whatsapp.net", "attendant_note_suppressed_paused")

    assert captured["table"] == "events"
    assert captured["phone"] == "5581999"
    assert captured["event_type"] == "attendant_note_suppressed_paused"
    assert rows == [{"event_type": "x", "phone": "5581999", "metadata": {"content": "Eva, oi"}}]


async def test_note_command_pending_true_when_suppressed_and_not_executed():
    from app.main import _note_command_pending

    async def fake_events(phone, event_type, limit=50):
        if event_type == "attendant_note_suppressed_paused":
            return [{"metadata": {"content": "Eva, agende 24/09"}}]
        return []  # nada em attendant_note_resumed_executed

    with patch("app.database.get_events_by_type", side_effect=fake_events):
        assert await _note_command_pending("5581999@s.whatsapp.net", "Eva, agende 24/09") is True


async def test_note_command_pending_false_when_already_executed():
    from app.main import _note_command_pending

    async def fake_events(phone, event_type, limit=50):
        return [{"metadata": {"content": "Eva, agende 24/09"}}]  # aparece nos dois tipos

    with patch("app.database.get_events_by_type", side_effect=fake_events):
        assert await _note_command_pending("5581999@s.whatsapp.net", "Eva, agende 24/09") is False


async def test_note_command_pending_false_when_never_suppressed():
    """Nota executada ao vivo (Eva ativa) grava attendant_note_received, nunca
    suppressed_paused → nunca é considerada pendente. Protege o PIX em dobro."""
    from app.main import _note_command_pending

    async def fake_events(phone, event_type, limit=50):
        return []

    with patch("app.database.get_events_by_type", side_effect=fake_events):
        assert await _note_command_pending("5581999@s.whatsapp.net", "Eva, agende 24/09") is False


# ── POST /admin/panel/appointments ────────────────────────────────────────────

_PANEL_BODY = {
    "phone": "5581999998888", "patient_id": "p1", "doctor": "julio", "modality": "presencial",
    "parts": [{"start": "2026-10-05T09:00", "minutes": 60}], "split": False, "split_of": None,
    "session_note": "", "first_consultation": False, "billing": "normal",
    "encaixe_confirmed": False, "dry_run": False, "agent": "Maria",
}
_PANEL_PATIENT = {
    "id": "p1", "name": "Ana Souza", "birth_date": "01/01/1990", "modality_restriction": None,
    "custom_price": None, "booking_fee_waived": False, "social_name": None, "email": None,
}
_PANEL_CREATED = {
    "kind": "normal", "lines": ["l"], "pending_part2": False,
    "appointments": [{"appointment_id": "e1", "start": "2026-11-12T09:00:00-03:00"}],
}
_PANEL_SENT = {"sent": ["Ana"], "not_delivered": [], "held": []}
# Relógio congelado antes de 2026-10-05: build_request recusa horário no passado.
_PANEL_NOW = datetime(2026, 9, 27, 9, 0, tzinfo=ZoneInfo("America/Recife"))


def _panel_patches(check=(), created=None, patient=None):
    return [
        patch("app.panel_booking.get_contact_by_phone", new_callable=AsyncMock, return_value={"id": "c1"}),
        patch("app.panel_booking.get_patient_by_id", new_callable=AsyncMock, return_value=patient or _PANEL_PATIENT),
        patch("app.panel_booking.check_slot", new_callable=AsyncMock, return_value=list(check)),
        patch("app.panel_booking.create_appointments", new_callable=AsyncMock, return_value=created or _PANEL_CREATED),
        patch("app.panel_booking.send_booking_message", new_callable=AsyncMock, return_value=_PANEL_SENT),
        patch("app.panel_booking.message_preview", new_callable=AsyncMock,
              return_value={"text": "t", "recipients": [], "held": []}),
        patch("app.panel_booking._now", return_value=_PANEL_NOW),
    ]


def _post_panel(http_client, monkeypatch, body, secret="s3cr3t", check=(), created=None, patient=None):
    from contextlib import ExitStack
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")
    with ExitStack() as st:
        mocks = [st.enter_context(p) for p in _panel_patches(check=check, created=created, patient=patient)]
        r = http_client.post("/admin/panel/appointments", json=body, headers={"X-Admin-Secret": secret})
    return r, mocks


def _set_secret(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")


def test_panel_requires_secret(http_client, monkeypatch):
    r, _ = _post_panel(http_client, monkeypatch, _PANEL_BODY, secret="errado")
    assert r.status_code == 403


def test_panel_creates_when_slot_free(http_client, monkeypatch):
    r, mocks = _post_panel(http_client, monkeypatch, _PANEL_BODY)
    assert r.status_code == 200
    assert r.json()["message"]["sent"] == ["Ana"]
    mocks[3].assert_awaited_once()


def test_panel_send_booking_message_called_with_display_name_and_doctor(http_client, monkeypatch):
    """A mensagem tem que ir com o nome do paciente (não do contato) e o médico
    do pedido — se o `handle` chamar send_booking_message errado, um mock solto
    não pegaria; a asserção nos argumentos exatos pega."""
    r, mocks = _post_panel(http_client, monkeypatch, _PANEL_BODY)
    assert r.status_code == 200
    send_mock = mocks[4]
    send_mock.assert_awaited_once_with(
        "p1", "c1", "normal", ["l"], False, "Ana Souza", "julio",
        "quinta-feira, 12/11/2026 às 09:00",
    )


def test_panel_encaixe_needs_confirmation(http_client, monkeypatch):
    r, mocks = _post_panel(http_client, monkeypatch, _PANEL_BODY, check=["fora do horário de atendimento"])
    assert r.status_code == 409
    assert r.json()["detail"] == {"needs_encaixe": True, "reasons": ["fora do horário de atendimento"]}
    mocks[3].assert_not_awaited()


def test_panel_encaixe_confirmed_skips_check(http_client, monkeypatch):
    r, mocks = _post_panel(http_client, monkeypatch, {**_PANEL_BODY, "encaixe_confirmed": True},
                            check=["fora do horário de atendimento"])
    assert r.status_code == 200
    mocks[2].assert_not_awaited()
    assert mocks[3].call_args[0][0]["encaixe"] is True


def test_panel_dry_run_writes_nothing(http_client, monkeypatch):
    r, mocks = _post_panel(http_client, monkeypatch, {**_PANEL_BODY, "dry_run": True})
    assert r.status_code == 200
    assert set(r.json()) == {"encaixe_reasons", "message"}
    mocks[3].assert_not_awaited()
    mocks[4].assert_not_awaited()


def test_panel_rejects_40min_for_julio(http_client, monkeypatch):
    body = {**_PANEL_BODY, "parts": [{"start": "2026-10-05T09:00", "minutes": 40}]}
    r, _ = _post_panel(http_client, monkeypatch, body)
    assert r.status_code == 400


def test_panel_rejects_split_for_adult(http_client, monkeypatch):
    body = {**_PANEL_BODY, "split": True, "first_consultation": True}
    r, _ = _post_panel(http_client, monkeypatch, body)
    assert r.status_code == 400


def test_panel_rejects_modality_against_restriction(http_client, monkeypatch):
    r, _ = _post_panel(http_client, monkeypatch, _PANEL_BODY,
                        patient={**_PANEL_PATIENT, "modality_restriction": "online"})
    assert r.status_code == 400


def test_panel_rejects_two_parts_without_split(http_client, monkeypatch):
    body = {**_PANEL_BODY, "parts": [
        {"start": "2026-10-05T09:00", "minutes": 60},
        {"start": "2026-10-08T09:00", "minutes": 60},
    ]}
    r, _ = _post_panel(http_client, monkeypatch, body)
    assert r.status_code == 400


def test_panel_split_of_not_found_rejected(http_client, monkeypatch):
    body = {**_PANEL_BODY, "split_of": "evtX"}
    with patch("app.panel_booking.get_supabase", new_callable=AsyncMock) as mock_sb:
        client = MagicMock()
        table = MagicMock()
        table.select.return_value = table
        table.eq.return_value = table
        table.limit.return_value = table
        table.execute = AsyncMock(return_value=MagicMock(data=[]))
        client.from_.return_value = table
        mock_sb.return_value = client
        r, _ = _post_panel(http_client, monkeypatch, body)
    assert r.status_code == 400


def test_panel_split_of_other_patient_rejected(http_client, monkeypatch):
    body = {**_PANEL_BODY, "split_of": "evtX"}
    row = {"appointment_id": "evtX", "patient_id": "p9", "booking_fee_paid_at": None,
           "booking_fee_waived": False, "is_courtesy": False,
           "session_note": "1ª consulta · parte 1 de 2", "status": "scheduled"}
    with patch("app.panel_booking.get_supabase", new_callable=AsyncMock) as mock_sb:
        client = MagicMock()
        table = MagicMock()
        table.select.return_value = table
        table.eq.return_value = table
        table.limit.return_value = table
        table.execute = AsyncMock(return_value=MagicMock(data=[row]))
        client.from_.return_value = table
        mock_sb.return_value = client
        r, _ = _post_panel(http_client, monkeypatch, body)
    assert r.status_code == 400


def test_panel_split_of_not_part1_note_rejected(http_client, monkeypatch):
    body = {**_PANEL_BODY, "split_of": "evtX"}
    row = {"appointment_id": "evtX", "patient_id": "p1", "booking_fee_paid_at": None,
           "booking_fee_waived": False, "is_courtesy": False,
           "session_note": "Domiciliar", "status": "scheduled"}
    with patch("app.panel_booking.get_supabase", new_callable=AsyncMock) as mock_sb:
        client = MagicMock()
        table = MagicMock()
        table.select.return_value = table
        table.eq.return_value = table
        table.limit.return_value = table
        table.execute = AsyncMock(return_value=MagicMock(data=[row]))
        client.from_.return_value = table
        mock_sb.return_value = client
        r, _ = _post_panel(http_client, monkeypatch, body)
    assert r.status_code == 400


def test_panel_booking_error_returns_502(http_client, monkeypatch):
    from app import panel_booking
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")
    from contextlib import ExitStack
    with ExitStack() as st:
        for p in _panel_patches():
            st.enter_context(p)
        st.enter_context(patch("app.panel_booking.create_appointments", new_callable=AsyncMock,
                                side_effect=panel_booking.BookingError("falhou")))
        r = http_client.post("/admin/panel/appointments", json=_PANEL_BODY,
                              headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 502


def test_panel_unexpected_exception_returns_502_with_friendly_detail(http_client, monkeypatch):
    """Uma exceção que não é PanelInputError nem BookingError (ex.: Supabase caiu
    dentro de check_slot) não pode virar 500 opaco."""
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")
    from contextlib import ExitStack
    with ExitStack() as st:
        for p in _panel_patches():
            st.enter_context(p)
        st.enter_context(patch("app.panel_booking.check_slot", new_callable=AsyncMock,
                                side_effect=RuntimeError("db down")))
        r = http_client.post("/admin/panel/appointments", json=_PANEL_BODY,
                              headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 502
    assert r.json()["detail"] == "A Eva não conseguiu concluir. Confira a agenda antes de tentar de novo."


# ── POST /admin/panel/appointments/edit e /cancel ─────────────────────────────

@pytest.mark.parametrize("path,handler", [
    ("/admin/panel/appointments/edit", "handle_edit"),
    ("/admin/panel/appointments/cancel", "handle_cancel"),
])
def test_panel_edit_cancel_require_secret(http_client, monkeypatch, path, handler):
    _set_secret(monkeypatch)
    with patch(f"app.panel_appointments.{handler}", new_callable=AsyncMock) as mock_h:
        r = http_client.post(path, json={}, headers={"X-Admin-Secret": "errado"})
    assert r.status_code == 403
    mock_h.assert_not_called()


@pytest.mark.parametrize("path,handler", [
    ("/admin/panel/appointments/edit", "handle_edit"),
    ("/admin/panel/appointments/cancel", "handle_cancel"),
])
def test_panel_edit_cancel_pass_status_and_payload(http_client, monkeypatch, path, handler):
    _set_secret(monkeypatch)
    with patch(f"app.panel_appointments.{handler}", new_callable=AsyncMock,
               return_value=(409, {"detail": {"needs_encaixe": True, "reasons": ["x"]}})):
        r = http_client.post(path, json={"a": 1}, headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 409 and r.json()["detail"]["reasons"] == ["x"]


def test_panel_edit_input_error_400(http_client, monkeypatch):
    from app import panel_booking
    _set_secret(monkeypatch)
    with patch("app.panel_appointments.handle_edit", new_callable=AsyncMock,
               side_effect=panel_booking.PanelInputError("nada mudou")):
        r = http_client.post("/admin/panel/appointments/edit", json={}, headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 400 and r.json()["detail"] == "nada mudou"


def test_panel_cancel_booking_error_502(http_client, monkeypatch):
    from app import panel_booking
    _set_secret(monkeypatch)
    with patch("app.panel_appointments.handle_cancel", new_callable=AsyncMock,
               side_effect=panel_booking.BookingError("não foi possível tirar a consulta da agenda; nada foi alterado")):
        r = http_client.post("/admin/panel/appointments/cancel", json={}, headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 502 and "nada foi alterado" in r.json()["detail"]


def test_panel_cancel_unexpected_error_friendly_502(http_client, monkeypatch):
    _set_secret(monkeypatch)
    with patch("app.panel_appointments.handle_cancel", new_callable=AsyncMock, side_effect=RuntimeError("boom")):
        r = http_client.post("/admin/panel/appointments/cancel", json={}, headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 502 and "Confira a agenda" in r.json()["detail"]


# ── Checkpointer: pool que se recupera de conexão caída (30/09/2026) ──────────

def test_checkpointer_pool_checks_connection_before_use():
    """A conexão única morria e a Eva ficava muda até reiniciar. O pool precisa
    testar a conexão antes de entregá-la e reciclar as ociosas."""
    from psycopg_pool import AsyncConnectionPool
    from app.main import _checkpointer_pool

    pool = _checkpointer_pool("postgresql://u:p@localhost:1/db")
    assert isinstance(pool, AsyncConnectionPool)
    assert pool._check == AsyncConnectionPool.check_connection
    assert pool.max_idle <= 600
    assert pool.max_lifetime <= 3600
    assert pool.closed  # só abre no lifespan
    assert pool.kwargs["autocommit"] is True
    assert pool.kwargs["prepare_threshold"] is None


async def test_lifespan_builds_fresh_pool_after_failed_open(monkeypatch):
    """Pool cujo open() falhou fica fechado e não reabre: cada tentativa usa um novo."""
    import app.main as _main

    pools = []

    def _fake_pool(conn_string):
        p = MagicMock()
        p.open = AsyncMock(side_effect=Exception("boom") if not pools else None)
        p.__aenter__ = AsyncMock(return_value=p)
        p.__aexit__ = AsyncMock(return_value=False)
        pools.append(p)
        return p

    saver = MagicMock()
    saver.setup = AsyncMock()
    monkeypatch.setenv("SUPABASE_CONNECTION_STRING", "postgresql://x")
    monkeypatch.setattr(_main, "_checkpointer_pool", _fake_pool)
    monkeypatch.setattr(_main.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(_main, "_recover_messages_lost_to_restart", AsyncMock())
    monkeypatch.setattr(_main, "_drain_buffer_on_shutdown", AsyncMock())

    with patch("langgraph.checkpoint.postgres.aio.AsyncPostgresSaver", return_value=saver) as saver_cls, \
         patch("app.graph.graph.build_graph", return_value=MagicMock()), \
         patch("app.graph.graph.chatbot", MagicMock()):
        async with _main.lifespan(_main.app):
            pass

    assert len(pools) == 2
    saver_cls.assert_called_once_with(pools[1])
    saver.setup.assert_awaited_once()


# ── POST /admin/panel/payment-confirmation ────────────────────────────────────

_PAY_CONFIRM_BODY = {"phone": "5581999998888", "template": "pagamento_taxa_recebido",
                     "params": {"1": "Ana", "2": "R$ 100,00", "3": "sua consulta"}, "text": "Olá, Ana!"}


def test_panel_payment_confirmation_requires_secret(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")
    r = http_client.post("/admin/panel/payment-confirmation", json=_PAY_CONFIRM_BODY,
                         headers={"X-Admin-Secret": "errado"})
    assert r.status_code == 403


def test_panel_payment_confirmation_ok(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")
    with patch("app.panel_booking.send_payment_confirmation", new_callable=AsyncMock,
               return_value=(200, {"sent": True, "via": "texto"})) as m:
        r = http_client.post("/admin/panel/payment-confirmation", json=_PAY_CONFIRM_BODY,
                             headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 200
    assert r.json() == {"sent": True, "via": "texto"}
    m.assert_awaited_once_with(_PAY_CONFIRM_BODY)


def test_panel_payment_confirmation_falha_no_envio_vira_502(http_client, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "s3cr3t")
    with patch("app.panel_booking.send_payment_confirmation", new_callable=AsyncMock,
               side_effect=RuntimeError("chatwoot fora")):
        r = http_client.post("/admin/panel/payment-confirmation", json=_PAY_CONFIRM_BODY,
                             headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 502


async def test_attendant_note_keeps_marker_for_graph():
    """Regressão do fix de injeção: a nota privada LEGÍTIMA da atendente continua
    chegando ao grafo COM o marcador '[Instrução da atendente]:' (o servidor a
    injeta por _run_silent, fora do process_message, então não é sanitizada)."""
    from app.main import _handle_attendant_note

    active_user = {"id": "u1", "active": True}
    payload = _chatwoot_private_note_payload(content="pode dispensar a taxa", sender_type="user")
    with patch("app.main.get_users_by_phone", new_callable=AsyncMock, return_value=[active_user]), \
         patch("app.main.get_contact_by_phone", new_callable=AsyncMock, return_value=None), \
         patch("app.main.buffer_push", new_callable=AsyncMock) as mock_push, \
         patch("app.main.log_event", new_callable=AsyncMock):
        await _handle_attendant_note(payload)

    instruction = mock_push.call_args[0][1]
    assert instruction.startswith("[Instrução da atendente]:")


# ── Achado 5: resumo do payload sem dado pessoal no log do webhook ─────────────

def test_payload_log_summary_omits_message_text_and_phone():
    """O resumo de log do payload não pode conter o texto da mensagem nem o telefone
    (antes o payload inteiro ia pro log em DEBUG)."""
    from app.main import _payload_log_summary
    payload = {"entry": [{"changes": [{"value": {"messages": [{
        "id": "wamid.ABC123", "from": "5581999998888", "type": "text",
        "text": {"body": "segredo do paciente sobre medicação"},
    }]}}]}]}
    s = _payload_log_summary(payload)
    assert "wamid.ABC123" in s
    assert "text" in s
    assert "segredo do paciente" not in s
    assert "5581999998888" not in s


def test_payload_log_summary_handles_status_and_malformed():
    from app.main import _payload_log_summary
    status = {"entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.S1", "status": "delivered"}]}}]}]}
    s = _payload_log_summary(status)
    assert "wamid.S1" in s and "delivered" in s
    # malformado não pode estourar
    assert isinstance(_payload_log_summary({}), str)
    assert isinstance(_payload_log_summary({"entry": "x"}), str)


async def test_image_only_drop_is_logged(caplog):
    """Imagem sem legenda cujo process_media volta vazio é descartada; antes do PR
    dela não sobrava rastro nenhum. Agora deixa ao menos uma linha de log com o
    media_id, para auditar na produção (comprovante mudo)."""
    from app.main import extract_message
    with patch("app.media.process_media", new_callable=AsyncMock, return_value=None):
        with caplog.at_level(logging.WARNING):
            result = await extract_message(_meta_payload(msg_type="image"))
    assert result is None
    assert any(
        "IMAGE_ONLY_DROPPED" in r.getMessage() and "media-456" in r.getMessage()
        for r in caplog.records
    )


# ── Resgate do comprovante na chegada (Chatwoot) ──────────────────────────────

def _rescue_payload(attachment_id: int = 2242, inbox_id: int = 7, event: str = "message_created") -> dict:
    payload = _chatwoot_payload(content="", conversation_id=542)
    payload["event"] = event
    payload["inbox"] = {"id": inbox_id}
    payload["created_at"] = 1763560000
    payload["attachments"] = [
        {"id": attachment_id, "file_type": "image", "data_url": "https://storage.example.com/comp.jpg"}
    ]
    return payload


async def _run_rescue_payload(payload: dict, monkeypatch, process_result=(None, True)) -> AsyncMock:
    from app.main import _handle_chatwoot_payload
    monkeypatch.setenv("CHATWOOT_INBOX_ID", "7")
    with patch("app.main.rescue_incoming_attachment", new_callable=AsyncMock) as rescue, \
         patch("app.main.buffer_push", new_callable=AsyncMock), \
         patch("app.main.save_message", new_callable=AsyncMock), \
         patch("app.main._process_chatwoot_attachments", new_callable=AsyncMock, return_value=process_result):
        await _handle_chatwoot_payload(payload)
        await _handle_chatwoot_payload(payload) if payload.pop("_twice", False) else None
        await asyncio.sleep(0.05)
    return rescue


async def test_schedules_rescue_when_arrival_read_fails(monkeypatch):
    rescue = await _run_rescue_payload(_rescue_payload(attachment_id=9101), monkeypatch)
    rescue.assert_called_once()
    kwargs = rescue.call_args.kwargs
    assert kwargs["attachment_id"] == 9101 and kwargs["conversation_id"] == 542
    assert kwargs["data_url"] == "https://storage.example.com/comp.jpg"
    assert kwargs["created_at"] == 1763560000


async def test_no_rescue_for_other_inbox(monkeypatch):
    rescue = await _run_rescue_payload(_rescue_payload(attachment_id=9102, inbox_id=99), monkeypatch)
    rescue.assert_not_called()


async def test_no_double_schedule_same_attachment(monkeypatch):
    payload = _rescue_payload(attachment_id=9103)
    payload["_twice"] = True
    rescue = await _run_rescue_payload(payload, monkeypatch)
    assert rescue.call_count == 1


async def test_no_rescue_when_not_message_created(monkeypatch):
    rescue = await _run_rescue_payload(
        _rescue_payload(attachment_id=9104, event="message_updated"), monkeypatch
    )
    rescue.assert_not_called()


async def test_no_rescue_when_download_ok_but_image_handled_or_ignored(monkeypatch):
    """Download deu certo e a imagem foi ignorada/tratada (describe devolveu None):
    nada a resgatar, senão cada imagem irrelevante re-roda o Vision."""
    rescue = await _run_rescue_payload(
        _rescue_payload(attachment_id=9105), monkeypatch, process_result=(None, False)
    )
    rescue.assert_not_called()


async def test_process_attachments_flags_download_failure():
    from app.main import _process_chatwoot_attachments
    attachments = [{"file_type": "image", "data_url": "https://storage.example.com/x.jpg"}]
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__aenter__.return_value
        mock_client.get = AsyncMock(side_effect=RuntimeError("404"))
        result = await _process_chatwoot_attachments(attachments, phone="5511999999999@s.whatsapp.net")
    assert result == (None, True)


async def test_process_attachments_download_ok_describe_none_not_failed():
    from app.main import _process_chatwoot_attachments
    attachments = [{"file_type": "image", "data_url": "https://storage.example.com/x.jpg"}]
    with patch("httpx.AsyncClient") as mock_client_cls, \
         patch("app.media.describe_image_bytes", new_callable=AsyncMock, return_value=None):
        mock_resp = AsyncMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.content = b"img"
        mock_client = mock_client_cls.return_value.__aenter__.return_value
        mock_client.get = AsyncMock(return_value=mock_resp)
        result = await _process_chatwoot_attachments(attachments, phone="5511999999999@s.whatsapp.net")
    assert result == (None, False)


# ── Endpoint interno de sync de consulta (Calendar, Drive, planilha) ──────────

def test_sync_endpoint_requires_admin_secret(http_client, monkeypatch):
    _set_secret(monkeypatch)
    with patch("app.appointment_sync.sync_appointment_external", new_callable=AsyncMock) as mock_s:
        r = http_client.post("/admin/panel/appointments/sync", json={"appointment_id": "a1"},
                             headers={"X-Admin-Secret": "errado"})
        r2 = http_client.post("/admin/panel/appointments/sync", json={"appointment_id": "a1"})
    assert r.status_code == 403
    assert r2.status_code in (401, 403)
    mock_s.assert_not_called()


def test_sync_endpoint_by_appointment_id(http_client, monkeypatch):
    _set_secret(monkeypatch)
    res = {"appointment_id": "a1", "fronts": {"calendar": "ok"}, "warnings": ["w1"]}
    with patch("app.appointment_sync.sync_appointment_external", new_callable=AsyncMock,
               return_value=res) as mock_s:
        r = http_client.post("/admin/panel/appointments/sync", json={"appointment_id": "a1"},
                             headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 200
    assert r.json() == {"results": [res], "warnings": ["w1"]}
    mock_s.assert_awaited_once_with("a1")


def test_sync_endpoint_by_patient_id(http_client, monkeypatch):
    _set_secret(monkeypatch)
    results = [
        {"appointment_id": "a1", "fronts": {}, "warnings": ["w1"]},
        {"appointment_id": "a2", "fronts": {}, "warnings": ["w2", "w3"]},
        {"appointment_id": "a3", "fronts": {}},
    ]
    with patch("app.appointment_sync.sync_patient_external", new_callable=AsyncMock,
               return_value=results) as mock_s:
        r = http_client.post("/admin/panel/appointments/sync",
                             json={"patient_id": "p1", "old_name": "Nome Velho"},
                             headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 200
    assert r.json() == {"results": results, "warnings": ["w1", "w2", "w3"]}
    mock_s.assert_awaited_once_with("p1", old_name="Nome Velho")


@pytest.mark.parametrize("body", [{}, {"patient_id": "p1"}, {"old_name": "x"}, [1, 2]])
def test_sync_endpoint_bad_body(http_client, monkeypatch, body):
    _set_secret(monkeypatch)
    r = http_client.post("/admin/panel/appointments/sync", json=body,
                         headers={"X-Admin-Secret": "s3cr3t"})
    assert r.status_code == 400
    assert "appointment_id" in r.json()["detail"]


def test_sync_endpoint_invalid_json_400(http_client, monkeypatch):
    _set_secret(monkeypatch)
    r = http_client.post("/admin/panel/appointments/sync", content=b"nao-json",
                         headers={"X-Admin-Secret": "s3cr3t", "Content-Type": "application/json"})
    assert r.status_code == 400
