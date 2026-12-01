"""API da fila do Claude (rotina agendada na nuvem). Autenticada só por token (Authorization: Bearer
FILA_TOKEN): não usa a sessão do painel, então não há cookie nem CSRF. Sem FILA_TOKEN configurado,
responde 404 como se não existisse."""
from __future__ import annotations

import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import pipeline
from ..llm import fila

router = APIRouter(prefix="/api/fila")


def _sv(request: Request) -> pipeline.Servicos:
    return request.app.state.sv


async def exigir_token(request: Request) -> None:
    esperado = fila.token(_sv(request).config)
    if not esperado:
        raise HTTPException(404)
    enviado = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(enviado.encode(), esperado.encode()):
        raise HTTPException(401, "token inválido")


class Resposta(BaseModel):
    texto: str = Field(max_length=60_000)
    modelo: str = Field(default="claude", max_length=120)


@router.get("", dependencies=[Depends(exigir_token)])
def listar(request: Request, limite: int = 5):
    sv = _sv(request)
    itens, total = fila.pendentes(sv.fabrica, sv.config, max(1, min(limite, 20)))
    return {
        "pendentes": total,
        "tarefas": [{"id": t.id, "tarefa": t.tarefa, "json": t.json_mode, "max_tokens": t.max_tokens,
                     "mensagens": json.loads(t.mensagens_json)} for t in itens],
    }


@router.get("/estado", dependencies=[Depends(exigir_token)])
def estado(request: Request):
    sv = _sv(request)
    _, total = fila.pendentes(sv.fabrica, sv.config, 0)
    return {"rodando": pipeline.TRAVA.locked(), "pendentes": total}


@router.post("/processar", dependencies=[Depends(exigir_token)])
async def processar(request: Request):
    """Roda pontuação + CVs + notificação (sem coleta) para usar as respostas que acabaram de chegar."""
    exec_id = await run_in_threadpool(pipeline.iniciar_em_segundo_plano, _sv(request), "fila", False)
    if exec_id is None:
        raise HTTPException(409, "já há uma execução em andamento")
    return {"execucao": exec_id}


@router.post("/{t_id}", dependencies=[Depends(exigir_token)])
def responder(request: Request, t_id: int, corpo: Resposta):
    motivo = fila.responder(_sv(request).fabrica, t_id, corpo.texto, corpo.modelo)
    if motivo:
        raise HTTPException(404 if motivo == "pedido inexistente" else 422, motivo)
    return {"ok": True}
