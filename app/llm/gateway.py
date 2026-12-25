"""Rodízio pelo ia-gateway: o mesmo `executar` do Rodizio, mas quem fala com os provedores é o gateway
(serviço separado, compartilhado com outros apps). Ver github.com/JonasHenriqueDev/ia-gateway.

- O validador continua aqui: se a resposta não serve, pede de novo ao gateway sem aquele provedor.
- Cada tentativa que o gateway fez volta na resposta e é gravada na LlmChamada daqui, então o histórico,
  a tela de execução e a página Integrações continuam funcionando.
- Sem IA_GATEWAY_URL/IA_GATEWAY_TOKEN (ou com llm.modo: direto) o vagas usa o Rodizio direto, como antes.
"""
from __future__ import annotations

import os
import time
from typing import Callable

import httpx

from .. import registro
from .cliente import RespostaLLM
from .rodizio import ProvedoresEsgotados, Rodizio

MAX_RECUSAS = 6  # respostas recusadas pelo validador antes de desistir


def config_gateway(config) -> tuple[str, str] | None:
    """(url, token) do gateway, ou None para o modo direto."""
    if str(config.obter("llm.modo", "auto")).lower() == "direto":
        return None
    url = os.environ.get("IA_GATEWAY_URL", "").strip()
    token = os.environ.get("IA_GATEWAY_TOKEN", "").strip()
    return (url.rstrip("/"), token) if url and token else None


class RodizioGateway(Rodizio):
    def __init__(self, config, fabrica, url: str, token: str, *, transporte: httpx.BaseTransport | None = None,
                 timeout: float = 600.0, **kwargs):
        super().__init__(config, fabrica, transporte=transporte, **kwargs)
        self.url, self._token, self._timeout = url.rstrip("/"), token, timeout
        self._avisados: set[str] = set()  # provedores desativados já avisados no Discord
        self.painel_url = os.environ.get("IA_GATEWAY_PAINEL", "").strip()

    def _pedir(self, corpo: dict) -> httpx.Response:
        with httpx.Client(transport=self._transporte, timeout=self._timeout) as http:
            return http.post(f"{self.url}/v1/chat", json=corpo, headers={"Authorization": f"Bearer {self._token}"})

    def _gravar_tentativas(self, tarefa: str, tentativas: list[dict], *, menos_a_ultima: bool) -> None:
        """Falhas que o gateway teve antes (ou em vez) de conseguir; a de sucesso é gravada depois do validador."""
        lista = tentativas[:-1] if menos_a_ultima else tentativas
        for t in lista:
            if t.get("tipo_erro") == "pulado":
                registro.log(f"LLM {t['provedor']} pulado [{tarefa}] (gateway): {t.get('erro', '')}", "info", "llm")
                # A chave pode ter falhado na chamada de outro app: avisa uma vez, até o provedor voltar.
                if str(t.get("erro", "")).startswith("desativado"):
                    self._avisar_desativado(t["provedor"], t["erro"])
                else:
                    self._avisados.discard(t["provedor"])
                continue
            self._registrar(t["provedor"], t["modelo"], tarefa, bool(t.get("sucesso")), t.get("erro", ""),
                            duracao_ms=int(t.get("duracao_ms") or 0), http_status=t.get("http_status"),
                            tipo_erro=t.get("tipo_erro", ""), tentativa=int(t.get("tentativa") or 1))
            if t.get("tipo_erro") == "auth":
                self._avisar_desativado(t["provedor"], f"Chave inválida no ia-gateway ({t.get('erro', '')[:200]})")

    def _avisar_desativado(self, provedor: str, motivo: str) -> None:
        if provedor in self._avisados:
            return
        self._avisados.add(provedor)
        if self._ao_desativar:
            self._ao_desativar(provedor, motivo[:300])

    def executar(self, tarefa: str, mensagens: list[dict], *, json_mode: bool = False,
                 validador: Callable[[str], object] | None = None, temperatura: float = 0.2,
                 max_tokens: int | None = None) -> tuple[RespostaLLM, object | None]:
        excluir: list[str] = []
        rejeitado: dict | None = None
        motivos: list[str] = []
        for _ in range(MAX_RECUSAS + 1):
            corpo = {"tarefa": tarefa, "mensagens": mensagens, "json": json_mode, "temperatura": temperatura,
                     "max_tokens": max_tokens, "excluir": excluir, "rejeitado": rejeitado}
            inicio = time.monotonic()
            try:
                r = self._pedir(corpo)
            except httpx.HTTPError as e:
                registro.log(f"ia-gateway fora do ar ({self.url}): {e}", "aviso", "llm")
                raise ProvedoresEsgotados(f"ia-gateway fora do ar: {e}") from e
            if r.status_code == 503:
                dados = r.json()
                self._gravar_tentativas(tarefa, dados.get("tentativas") or [], menos_a_ultima=False)
                resumo = "; ".join(motivos + [dados.get("detalhe", "")])
                registro.log(f"Nenhum provedor disponível para '{tarefa}' (gateway): {resumo[:800]}", "aviso", "llm")
                raise ProvedoresEsgotados(f"Nenhum provedor disponível para '{tarefa}': {resumo}")
            if r.status_code != 200:
                msg = f"ia-gateway respondeu HTTP {r.status_code}: {r.text[:300]}"
                registro.log(msg, "erro", "llm")
                raise ProvedoresEsgotados(msg)
            d = r.json()
            self._gravar_tentativas(tarefa, d.get("tentativas") or [], menos_a_ultima=True)
            resp = RespostaLLM(texto=d["texto"], tokens_in=int(d.get("tokens_in") or 0),
                               tokens_out=int(d.get("tokens_out") or 0), provedor=d["provedor"], modelo=d["modelo"])
            dur = int(d.get("duracao_ms") or (time.monotonic() - inicio) * 1000)
            try:
                valor = validador(resp.texto) if validador else None
            except ValueError as e:  # validador recusou: próximo provedor
                self._registrar(resp.provedor, resp.modelo, tarefa, False, f"saída inválida: {e}", resp,
                                duracao_ms=dur, tipo_erro="saida_invalida")
                motivos.append(f"{resp.provedor}: saída inválida ({e})")
                excluir.append(resp.provedor)
                rejeitado = {"provedor": resp.provedor, "modelo": resp.modelo, "motivo": str(e)[:300]}
                continue
            self._avisados.discard(resp.provedor)
            self._registrar(resp.provedor, resp.modelo, tarefa, True, resp=resp, duracao_ms=dur)
            return resp, valor
        raise ProvedoresEsgotados(f"Nenhuma resposta válida para '{tarefa}': " + "; ".join(motivos))
