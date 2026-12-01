"""Fila de pedidos de LLM respondidos pelo Claude numa rotina agendada na nuvem (assinatura do usuário).

Como funciona, dentro de uma rodada (`rodar()`):
- o pedido (tarefa + mensagens, já anonimizadas e checadas por `verificar_privacidade` no caso do CV) vira
  uma linha em `llm_fila` e a vaga fica para depois (`AguardandoFila`);
- a rotina busca os pendentes em GET /api/fila, responde e devolve em POST /api/fila/{id}
  (scripts/fila_claude.py faz a parte HTTP), depois pede POST /api/fila/processar;
- na rodada seguinte o mesmo pedido encontra a resposta, que passa pelo MESMO validador de sempre
  (e o CV ainda passa por `validar_saida`). Resposta inválida ou espera maior que `llm.fila.espera_max_horas`
  → cai no rodízio normal (gateway/provedores), que segue como plano B.

Fora de uma rodada (aba Gerar CV, reprocessar, melhorar texto: o usuário está esperando) a fila não é usada,
a menos que o usuário peça "Gerar com o Claude" (`forcar_fila()`): aí o pedido entra na fila e a rotina é
disparada na hora pela API de rotinas (segredos ROTINA_ID + ROTINA_TOKEN), sem esperar o horário dela.
A fila só liga com o segredo FILA_TOKEN configurado (e `llm.fila.ativo` diferente de false).
"""
from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from typing import Callable

import httpx
from sqlalchemy import select

from .. import registro
from ..db.models import TarefaFila, agora_utc
from .cliente import RespostaLLM
from .rodizio import ProvedoresEsgotados

log = logging.getLogger(__name__)

PROVEDOR = "claude"
TAREFAS_PADRAO = ["extracao", "reescrita_cv"]
URL_ROTINAS = "https://api.anthropic.com/v1/claude_code/routines"

_forcada: ContextVar[bool] = ContextVar("fila_forcada", default=False)


@contextmanager
def forcar_fila():
    """Usa a fila mesmo fora de uma rodada (botão "Gerar com o Claude")."""
    t = _forcada.set(True)
    try:
        yield
    finally:
        _forcada.reset(t)


class AguardandoFila(ProvedoresEsgotados):
    """O pedido está na fila do Claude: a vaga é retomada quando a resposta chegar."""


def chave(tarefa: str, mensagens: list[dict], json_mode: bool) -> str:
    bruto = json.dumps([tarefa, mensagens, bool(json_mode)], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(bruto.encode("utf-8")).hexdigest()


def token(config) -> str:
    return (config.segredos.obter("FILA_TOKEN") or "").strip()


def disponivel(config) -> bool:
    """Fila ligada (FILA_TOKEN e llm.fila.ativo)."""
    return config.obter("llm.fila.ativo", True) is not False and bool(token(config))


def rotina_configurada(config) -> bool:
    return disponivel(config) and bool(config.segredos.obter("ROTINA_ID")) and bool(config.segredos.obter("ROTINA_TOKEN"))


def disparar_rotina(config, motivo: str, transporte: httpx.BaseTransport | None = None) -> tuple[bool, str]:
    """Pede à Anthropic para rodar a rotina agora (API /fire, máx. 30 por hora). Nunca levanta exceção."""
    rid, tok = config.segredos.obter("ROTINA_ID").strip(), config.segredos.obter("ROTINA_TOKEN").strip()
    if not (rid and tok):
        return False, "rotina sem ROTINA_ID/ROTINA_TOKEN; o pedido sai na próxima execução de hora em hora"
    try:
        with httpx.Client(transport=transporte, timeout=20) as http:
            r = http.post(f"{URL_ROTINAS}/{rid}/fire", json={"text": motivo[:500]}, headers={
                "Authorization": f"Bearer {tok}", "anthropic-version": "2023-06-01",
                "anthropic-beta": "experimental-cc-routine-2026-04-01"})
    except httpx.HTTPError as e:
        log.warning("Falha ao disparar a rotina: %s", e)
        return False, f"não consegui disparar a rotina ({e}); o pedido sai na próxima execução de hora em hora"
    if r.status_code == 200:
        return True, "rotina disparada"
    if r.status_code == 429:
        return False, "limite de disparos da rotina atingido nesta hora; o pedido sai na próxima execução"
    log.warning("Disparo da rotina: HTTP %s %s", r.status_code, r.text[:300])
    return False, f"a rotina recusou o disparo (HTTP {r.status_code}); o pedido sai na próxima execução"


def aguardando_da_vaga(fabrica, config, vaga_id: int, agora: Callable = agora_utc) -> TarefaFila | None:
    """Pedido de CV dessa vaga ainda esperando o Claude, dentro do prazo (a página da vaga mostra o andamento)."""
    with fabrica() as s:
        t = s.scalar(select(TarefaFila).where(TarefaFila.vaga_id == vaga_id, TarefaFila.tarefa == "reescrita_cv",
                                              TarefaFila.status.in_(("pendente", "respondida")),
                                              TarefaFila.criado_em >= agora() - espera_maxima(config))
                     .order_by(TarefaFila.id.desc()))
        if t is not None:
            s.expunge(t)
        return t


def respondidas_sem_uso(fabrica) -> list[tuple[int, int]]:
    """(id do pedido, vaga) de CVs que o Claude já respondeu e ninguém usou ainda (pedidos manuais)."""
    with fabrica() as s:
        return [(t.id, t.vaga_id) for t in s.scalars(select(TarefaFila).where(
            TarefaFila.tarefa == "reescrita_cv", TarefaFila.status == "respondida", TarefaFila.vaga_id.is_not(None)))]


def marcar(fabrica, t_id: int, status: str, erro: str = "") -> None:
    with fabrica() as s:
        t = s.get(TarefaFila, t_id)
        if t is not None:
            t.status = status
            if erro:
                t.erro = erro[:2000]
            s.commit()


def espera_maxima(config) -> timedelta:
    return timedelta(hours=float(config.obter("llm.fila.espera_max_horas", 3)))


class RodizioComFila:
    """Envolve o rodízio (direto ou gateway); tudo que não é `executar` vai direto para ele."""

    def __init__(self, base, config, fabrica, agora: Callable = agora_utc):
        self.base = base
        self.config = config
        self.fabrica = fabrica
        self._agora = agora

    def __getattr__(self, nome):  # disponivel, reativar, cliente, url, painel_url...
        return getattr(self.base, nome)

    def ativa(self, tarefa: str) -> bool:
        if registro.execucao_atual() is None and not _forcada.get():  # fluxo interativo: responde na hora
            return False
        if not disponivel(self.config):
            return False
        return tarefa in (self.config.obter("llm.fila.tarefas") or TAREFAS_PADRAO)

    def executar(self, tarefa: str, mensagens: list[dict], *, json_mode: bool = False,
                 validador: Callable[[str], object] | None = None, temperatura: float = 0.2,
                 max_tokens: int | None = None) -> tuple[RespostaLLM, object | None]:
        def plano_b():
            return self.base.executar(tarefa, mensagens, json_mode=json_mode, validador=validador,
                                      temperatura=temperatura, max_tokens=max_tokens)

        if not self.ativa(tarefa):
            return plano_b()
        k = chave(tarefa, mensagens, json_mode)
        with self.fabrica() as s:
            t = s.scalar(select(TarefaFila).where(TarefaFila.chave == k))
            if t is None:
                s.add(TarefaFila(chave=k, tarefa=tarefa, mensagens_json=json.dumps(mensagens, ensure_ascii=False),
                                 json_mode=json_mode, max_tokens=max_tokens, vaga_id=registro.vaga_atual(),
                                 criado_em=self._agora()))
                s.commit()
                registro.log(f"LLM [{tarefa}] enfileirado para o Claude (rotina na nuvem).", "info", "llm")
                raise AguardandoFila(f"'{tarefa}' na fila do Claude")
            t_id, status, resposta, modelo, criado = t.id, t.status, t.resposta, t.modelo, t.criado_em

        if status in ("respondida", "usada"):
            resp = RespostaLLM(texto=resposta, provedor=PROVEDOR, modelo=modelo or "claude")
            try:
                valor = validador(resposta) if validador else None
            except ValueError as e:
                self._marcar(t_id, "invalida", erro=str(e))
                self.base._registrar(PROVEDOR, resp.modelo, tarefa, False, f"saída inválida: {e}", resp,
                                     tipo_erro="saida_invalida")
                return plano_b()
            self._marcar(t_id, "usada")
            self.base._registrar(PROVEDOR, resp.modelo, tarefa, True, resp=resp)
            return resp, valor
        if status == "pendente":
            if self._agora() - criado < espera_maxima(self.config):
                registro.log(f"LLM [{tarefa}] ainda aguardando o Claude (pedido #{t_id}).", "info", "llm")
                raise AguardandoFila(f"'{tarefa}' aguardando o Claude (pedido #{t_id})")
            self._marcar(t_id, "expirada")
            registro.log(f"LLM [{tarefa}] o Claude não respondeu a tempo (pedido #{t_id}); usando os outros "
                         f"provedores.", "aviso", "llm")
        return plano_b()  # invalida/expirada: provedores de sempre

    def _marcar(self, t_id: int, status: str, erro: str = "") -> None:
        marcar(self.fabrica, t_id, status, erro)


# ----------------------------- lado da API (/api/fila) -----------------------------
def pendentes(fabrica, config, limite: int, agora: Callable = agora_utc) -> tuple[list[TarefaFila], int]:
    """Pedidos pendentes ainda dentro do prazo (extração antes do CV, mais antigos primeiro) e o total."""
    corte = agora() - espera_maxima(config)
    with fabrica() as s:
        filtro = (TarefaFila.status == "pendente", TarefaFila.criado_em >= corte)
        todos = s.scalars(select(TarefaFila).where(*filtro).order_by(TarefaFila.criado_em)).all()
        todos = sorted(todos, key=lambda t: t.tarefa != "extracao")  # estável: extração primeiro
        for t in todos:
            s.expunge(t)
        return todos[:limite], len(todos)


def validador_da(tarefa: str) -> Callable[[str], object] | None:
    """Mesmo validador que o pipeline usa, para recusar já na entrega (a rotina pode corrigir e reenviar)."""
    if tarefa == "extracao":
        from ..match.extracao_llm import validar
        return validar
    if tarefa == "reescrita_cv":
        from ..curriculo.personalizar import _json_saida
        return _json_saida
    return None


def responder(fabrica, t_id: int, texto: str, modelo: str, agora: Callable = agora_utc) -> str:
    """Grava a resposta. Devolve "" se aceitou, ou o motivo da recusa."""
    with fabrica() as s:
        t = s.get(TarefaFila, t_id)
        if t is None:
            return "pedido inexistente"
        if t.status != "pendente":
            return f"pedido não está pendente (status: {t.status})"
        validador = validador_da(t.tarefa)
        if validador:
            try:
                validador(texto)
            except ValueError as e:
                return f"resposta inválida: {e}"
        t.status, t.resposta, t.modelo, t.respondido_em = "respondida", texto, (modelo or "claude")[:120], agora()
        s.commit()
        return ""
