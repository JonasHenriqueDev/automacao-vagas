"""Modo ia-gateway: o Rodizio vira cliente HTTP do gateway, com a mesma interface e o mesmo histórico local."""
import json

import httpx
import pytest
from sqlalchemy import select

from app.db.models import LlmChamada
from app.llm.gateway import RodizioGateway
from app.llm.rodizio import ProvedoresEsgotados, Rodizio

MSG = [{"role": "user", "content": "oi"}]


def tentativa(provedor, modelo, sucesso=True, tipo="", erro="", http=None):
    return {"provedor": provedor, "modelo": modelo, "sucesso": sucesso, "tipo_erro": tipo, "erro": erro,
            "http_status": http, "duracao_ms": 120, "tokens_in": 10, "tokens_out": 5, "tentativa": 1}


def ok(provedor, modelo, texto, antes=()):
    return httpx.Response(200, json={"texto": texto, "provedor": provedor, "modelo": modelo, "tokens_in": 10,
                                     "tokens_out": 5, "duracao_ms": 120,
                                     "tentativas": [*antes, tentativa(provedor, modelo)]})


@pytest.fixture
def com_gateway(fabrica_servicos, monkeypatch):
    def criar(handler, ajustes=None):
        monkeypatch.setenv("IA_GATEWAY_URL", "http://127.0.0.1:8092")
        monkeypatch.setenv("IA_GATEWAY_TOKEN", "iag_teste")
        return fabrica_servicos(handler, ajustes)
    return criar


def chamadas(sv):
    with sv.fabrica() as s:
        return [(c.provedor, c.sucesso, c.tipo_erro) for c in s.scalars(select(LlmChamada).order_by(LlmChamada.id))]


def test_sem_gateway_no_env_usa_o_rodizio_direto(fabrica_servicos):
    sv = fabrica_servicos(lambda r: httpx.Response(500))
    assert type(sv.rodizio.base) is Rodizio


def test_llm_modo_direto_ignora_o_gateway(com_gateway):
    sv = com_gateway(lambda r: httpx.Response(500), {"llm": {"modo": "direto"}})
    assert type(sv.rodizio.base) is Rodizio


def test_pede_ao_gateway_e_grava_o_historico_local(com_gateway):
    pedidos = []

    def h(req):
        pedidos.append(req)
        return ok("gemini", "m-gemini", '{"a": 1}', antes=[tentativa("groq", "m-groq", False, "cota", "HTTP 429", 429),
                                                         tentativa("mistral", "s", False, "pulado", "sem chave")])

    sv = com_gateway(h)
    assert isinstance(sv.rodizio.base, RodizioGateway)
    resp, valor = sv.rodizio.executar("extracao", MSG, json_mode=True, validador=json.loads, max_tokens=900)
    assert (resp.provedor, resp.modelo, valor) == ("gemini", "m-gemini", {"a": 1})
    corpo = json.loads(pedidos[0].content)
    assert pedidos[0].url == "http://127.0.0.1:8092/v1/chat"
    assert pedidos[0].headers["authorization"] == "Bearer iag_teste"
    assert (corpo["tarefa"], corpo["json"], corpo["max_tokens"], corpo["excluir"]) == ("extracao", True, 900, [])
    # a falha do groq e o sucesso do gemini ficam no histórico daqui; o "pulado" só no log
    assert chamadas(sv) == [("groq", False, "cota"), ("gemini", True, "")]


def test_validador_recusa_e_pede_de_novo_sem_aquele_provedor(com_gateway):
    pedidos = []

    def h(req):
        pedidos.append(json.loads(req.content))
        return ok("groq", "m-groq", "isso não é json") if len(pedidos) == 1 else ok("gemini", "m-gemini", '{"ok": true}')

    sv = com_gateway(h)
    resp, valor = sv.rodizio.executar("extracao", MSG, validador=json.loads)
    assert resp.provedor == "gemini" and valor == {"ok": True}
    assert pedidos[1]["excluir"] == ["groq"]
    assert pedidos[1]["rejeitado"]["provedor"] == "groq"
    assert chamadas(sv) == [("groq", False, "saida_invalida"), ("gemini", True, "")]


def test_gateway_sem_provedor_ou_fora_do_ar_levanta_provedores_esgotados(com_gateway):
    sv = com_gateway(lambda r: httpx.Response(503, json={
        "erro": "esgotado", "detalhe": "todos em cooldown",
        "tentativas": [tentativa("groq", "m", False, "auth", "HTTP 401", 401)]}))
    with pytest.raises(ProvedoresEsgotados, match="todos em cooldown"):
        sv.rodizio.executar("extracao", MSG)
    assert chamadas(sv) == [("groq", False, "auth")]

    def fora(req):
        raise httpx.ConnectError("recusado", request=req)

    sv2 = com_gateway(fora)
    with pytest.raises(ProvedoresEsgotados, match="fora do ar"):
        sv2.rodizio.executar("extracao", MSG)
