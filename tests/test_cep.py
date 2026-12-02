import httpx
import pytest
from unittest.mock import AsyncMock, patch

from app.cep import lookup_cep, _normalize_cep


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _router(viacep=None, brasilapi=None):
    """AsyncMock side_effect roteando por URL. Um valor None para um serviço faz
    a chamada daquele serviço levantar httpx.ConnectError (serviço fora)."""
    async def _side(url):
        if "viacep" in url:
            if viacep is None:
                raise httpx.ConnectError("down")
            return viacep
        if brasilapi is None:
            raise httpx.ConnectError("down")
        return brasilapi
    return AsyncMock(side_effect=_side)


def test_normalize_cep_strips_mask():
    assert _normalize_cep(" 50000-000 ") == "50000000"


def test_normalize_cep_rejects_short():
    assert _normalize_cep("123") is None


@pytest.mark.asyncio
async def test_lookup_cep_viacep_ok():
    viacep = _Resp(200, {"logradouro": "Rua X", "bairro": "Boa Viagem",
                         "localidade": "Recife", "uf": "PE"})
    with patch("app.cep._get", _router(viacep=viacep)):
        out = await lookup_cep("50000-000")
    assert out == {"address_street": "Rua X", "address_neighborhood": "Boa Viagem",
                   "address_city": "Recife", "address_state": "PE"}


@pytest.mark.asyncio
async def test_lookup_cep_not_found_returns_none():
    viacep = _Resp(200, {"erro": True})
    brasilapi = _Resp(404, {})
    with patch("app.cep._get", _router(viacep=viacep, brasilapi=brasilapi)):
        assert await lookup_cep("00000000") is None


@pytest.mark.asyncio
async def test_lookup_cep_falls_back_to_brasilapi():
    brasilapi = _Resp(200, {"street": "Rua Y", "neighborhood": "Centro",
                            "city": "Recife", "state": "PE"})
    # viacep=None -> levanta erro; cai na BrasilAPI
    with patch("app.cep._get", _router(viacep=None, brasilapi=brasilapi)):
        out = await lookup_cep("50000000")
    assert out["address_street"] == "Rua Y"
    assert out["address_city"] == "Recife"


@pytest.mark.asyncio
async def test_lookup_cep_both_down_returns_none():
    with patch("app.cep._get", _router(viacep=None, brasilapi=None)):
        assert await lookup_cep("50000000") is None


class _BadJson:
    status_code = 200

    def json(self):
        raise ValueError("resposta não é JSON (página de manutenção HTML, etc.)")


@pytest.mark.asyncio
async def test_lookup_cep_non_json_body_returns_none():
    """HTTP 200 com corpo que não é JSON (manutenção, interstitial) não pode
    levantar exceção — senão derruba o turno do cadastro."""
    with patch("app.cep._get", _router(viacep=_BadJson(), brasilapi=_BadJson())):
        assert await lookup_cep("50000000") is None


@pytest.mark.asyncio
async def test_lookup_cep_invalid_cep_skips_network():
    mock = _router()
    with patch("app.cep._get", mock):
        assert await lookup_cep("abc") is None
    mock.assert_not_awaited()
