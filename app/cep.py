"""Consulta de CEP para preencher o endereço do paciente na coleta da Eva.

Fonte primária ViaCEP, reserva BrasilAPI. Qualquer falha (serviço fora, CEP
inexistente, timeout) devolve None — o cadastro nunca trava por causa do CEP.
Na consulta sai só o CEP, nada que identifique o paciente.
"""
import logging
import re

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = 5  # segundos por serviço


def _normalize_cep(raw: str | None) -> str | None:
    """Só os 8 dígitos do CEP, sem máscara. None quando não tem 8 dígitos."""
    digits = re.sub(r"\D", "", raw or "")
    return digits if len(digits) == 8 else None


async def _get(url: str) -> httpx.Response:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        return await client.get(url)


async def _viacep(cep: str) -> dict | None:
    try:
        r = await _get(f"https://viacep.com.br/ws/{cep}/json/")
        if r.status_code != 200:
            return None
        data = r.json()  # dentro do try: um 200 com HTML (manutenção) quebraria json()
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("erro"):
        return None
    return {
        "address_street": data.get("logradouro") or None,
        "address_neighborhood": data.get("bairro") or None,
        "address_city": data.get("localidade") or None,
        "address_state": data.get("uf") or None,
    }


async def _brasilapi(cep: str) -> dict | None:
    try:
        r = await _get(f"https://brasilapi.com.br/api/cep/v1/{cep}")
        if r.status_code != 200:
            return None
        data = r.json()  # dentro do try: um 200 com HTML (manutenção) quebraria json()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return {
        "address_street": data.get("street") or None,
        "address_neighborhood": data.get("neighborhood") or None,
        "address_city": data.get("city") or None,
        "address_state": data.get("state") or None,
    }


async def lookup_cep(cep: str) -> dict | None:
    """Rua, bairro, cidade e estado a partir do CEP, ou None quando não dá.

    Chaves canônicas: address_street, address_neighborhood, address_city,
    address_state. Normaliza o CEP; sem 8 dígitos nem consulta a rede.
    """
    norm = _normalize_cep(cep)
    if not norm:
        return None
    out = await _viacep(norm)
    if out is None:
        out = await _brasilapi(norm)
    if out is None:
        logger.warning("CEP_LOOKUP_FAILED cep=%s", norm)
    return out
