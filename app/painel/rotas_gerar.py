"""Aba Gerar CV: cola a descrição de uma vaga, pergunta sobre o que falta no mestre e gera o CV.

As vagas encontradas pela coleta usam o mesmo formulário de lacunas (/gerar/{id}) antes de gerar o CV."""
from __future__ import annotations

import json
from collections import OrderedDict
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from ..curriculo import edicao, lacunas
from ..curriculo.melhorar import melhorar_bullet
from ..curriculo.mestre import carregar_mestre
from ..curriculo.personalizar import ErroPrivacidade
from ..db.models import Vaga
from ..llm import fila
from ..llm.rodizio import ProvedoresEsgotados
from ..match import score
from ..pipeline import (
    FONTE_MANUAL,
    analisar_vaga_manual,
    criar_vaga_manual,
    gerar_cv_manual,
    reprocessar_vaga,
    requisitos_locais,
)
from .auth import checar_csrf, exigir_login
from .rotas import avisar, contexto, pagina, sv_de, templates, voltar

router = APIRouter(dependencies=[Depends(exigir_login)])

MIN_DESCRICAO = 80
MAX_DESCRICAO = 30000


def _url_http(url: str) -> str:
    p = urlsplit(url.strip())
    return url.strip()[:2000] if p.scheme in ("http", "https") and p.netloc else ""


def _vaga(s, vaga_id: int) -> Vaga:
    """Vaga colada (manual) ou encontrada pela coleta: as duas passam pelo formulário de lacunas."""
    v = s.get(Vaga, vaga_id)
    if v is None:
        raise HTTPException(404, "Vaga não encontrada.")
    return v


@router.get("/gerar", response_class=HTMLResponse)
def formulario(request: Request):
    sv = sv_de(request)
    with sv.fabrica() as s:
        recentes = [{"v": v, "n_cv": len(v.curriculos)} for v in s.scalars(
            select(Vaga).where(Vaga.fonte == FONTE_MANUAL).order_by(Vaga.id.desc()).limit(10)).all()]
    return pagina(request, "gerar.html", etapa="colar", recentes=recentes, min_descricao=MIN_DESCRICAO,
                  max_descricao=MAX_DESCRICAO)


@router.post("/gerar/analisar", dependencies=[Depends(checar_csrf)])
def analisar(request: Request, titulo: str = Form(""), empresa: str = Form(""), url: str = Form(""),
             idioma: str = Form("auto"), descricao: str = Form("")):
    if len(descricao.strip()) < MIN_DESCRICAO:
        avisar(request, f"Cole a descrição completa da vaga (mínimo de {MIN_DESCRICAO} caracteres).")
        return voltar("/gerar")
    sv = sv_de(request)
    vaga_id, nova = criar_vaga_manual(sv, titulo[:300], empresa[:200], _url_http(url), descricao[:MAX_DESCRICAO], idioma)
    if nova:
        analisar_vaga_manual(sv, vaga_id)
    else:
        avisar(request, "Esta descrição já tinha sido colada; reaproveitei a análise.")
    return voltar(f"/gerar/{vaga_id}")


@router.get("/gerar/{vaga_id}", response_class=HTMLResponse)
def revisar_lacunas(request: Request, vaga_id: int):
    return _tela_lacunas(request, vaga_id)


def _tela_lacunas(request: Request, vaga_id: int, previo: dict[str, str] | None = None, status: int = 200):
    """Formulário de lacunas; `previo` = campos já enviados (erro de validação), para não perder o que foi digitado."""
    sv = sv_de(request)
    try:
        completo = carregar_mestre(sv.config.caminho("mestre"))
    except FileNotFoundError as e:
        return pagina(request, "gerar.html", etapa="erro", erro_arquivo=str(e))
    with sv.fabrica() as s:
        v = _vaga(s, vaga_id)
        req, modo = requisitos_locais(v)
        peso_aca = float(sv.config.obter("match.peso_academico", 0.5))
        pendentes = lacunas.encontrar(req, completo, peso_aca)
        det = score.calcular(req, score.Perfil(completo.somente_ativos(), peso_aca), sv.config.obter("match.pesos"),
                             modo=modo)
        categorias = list(OrderedDict.fromkeys(sk.categoria or "Outras" for sk in completo.skills))
        if "Outras" not in categorias:
            categorias.append("Outras")
        return templates.TemplateResponse(request, "gerar.html", contexto(
            request, etapa="lacunas", v=v, req=req, modo=modo, det=det.como_dict(),
            lacunas=pendentes, categorias=categorias, manual=v.fonte == FONTE_MANUAL,
            experiencias=[{"id": e.id, "rotulo": f"{e.empresa} — {e.cargo.pt} ({e.inicio} → {e.fim or 'atual'})"
                           + ("" if e.ativo else " [desativada]")} for e in completo.experiencias],
            curriculos=v.curriculos, avisos=json.loads(v.avisos_json or "[]"),
            claude=fila.disponivel(sv.config), previo=previo or {}), status_code=status)


@router.post("/gerar/{vaga_id}/reanalisar", dependencies=[Depends(checar_csrf)])
def reanalisar(request: Request, vaga_id: int):
    sv = sv_de(request)
    with sv.fabrica() as s:
        _vaga(s, vaga_id)
    modo = analisar_vaga_manual(sv, vaga_id, refazer=True)
    avisar(request, "Requisitos reanalisados com a LLM." if modo == "llm"
           else "A LLM continua indisponível; mantive a análise por palavras-chave.")
    return voltar(f"/gerar/{vaga_id}")


@router.post("/gerar/{vaga_id}/gerar", dependencies=[Depends(checar_csrf)])
async def gerar(request: Request, vaga_id: int):
    sv = sv_de(request)
    with sv.fabrica() as s:
        manual = _vaga(s, vaga_id).fonte == FONTE_MANUAL
    form = await request.form()
    campos = {k: str(v) for k, v in form.items()}
    com_claude = campos.pop("com_claude", "") == "1" and fila.disponivel(sv.config)
    mensagens: list[str] = []
    if any(campos.get(k) in ("sim", "reativar") for k in campos if k.startswith("resp_")):
        try:
            mensagens.append(edicao.aplicar(sv.config.caminho("mestre"), "conhecimentos_aplicar", campos))
        except (ValueError, FileNotFoundError) as e:
            # devolve a própria página preenchida (sem redirect) para não perder o que foi digitado
            avisar(request, f"Nada foi salvo: {e}")
            return _tela_lacunas(request, vaga_id, previo=campos, status=422)
    # chamadas à LLM são síncronas e podem levar minutos: fora do event loop, senão o painel inteiro trava
    if manual:
        gerado, resultado = await run_in_threadpool(gerar_cv_manual, sv, vaga_id, com_claude)
    else:  # vaga da coleta: re-pontua com os filtros eliminatórios, como o antigo botão «Gerar CV agora»
        gerado, resultado = True, await run_in_threadpool(reprocessar_vaga, sv, vaga_id, None, com_claude)
    mensagens.append(resultado)
    avisar(request, " ".join(mensagens))
    return voltar(f"/vaga/{vaga_id}" if gerado else f"/gerar/{vaga_id}")


@router.post("/gerar/{vaga_id}/melhorar-texto", response_class=HTMLResponse, dependencies=[Depends(checar_csrf)])
async def melhorar_texto(request: Request, vaga_id: int):
    """Fragmento HTMX: devolve o campo «O que você fez com isso?» com o texto melhorado pela LLM (nada é gravado)."""
    sv = sv_de(request)
    with sv.fabrica() as s:
        _vaga(s, vaga_id)
    form = await request.form()
    try:
        i = int(str(form.get("i", "")))
        if not 0 <= i < edicao.MAX_CONHECIMENTOS:
            raise ValueError
    except ValueError:
        raise HTTPException(400, "Item inválido.") from None
    original = str(form.get(f"texto_{i}", ""))[:edicao.MAX_TEXTO]
    nome = " ".join(str(form.get(f"nome_{i}", "")).split())[:60] or str(form.get(f"termo_{i}", ""))[:60]
    ctx = {"request": request, "i": i, "vaga_id": vaga_id, "texto": original, "mensagem": "", "sucesso": False, "erro": False}
    try:
        mestre = carregar_mestre(sv.config.caminho("mestre"))
        # a LLM é chamada de forma síncrona (até ~90 s por tentativa): fora do event loop para não travar o painel
        ctx["texto"] = await run_in_threadpool(melhorar_bullet, sv.rodizio, mestre, sv.pessoais(), nome, original)
        ctx.update(mensagem="Sugestão da LLM: confira se os fatos estão corretos, edite à vontade e salve.", sucesso=True)
    except ValueError as e:
        ctx.update(mensagem=str(e), erro=True)
    except ErroPrivacidade:
        ctx.update(mensagem="O texto cita nome de empresa ou dado pessoal; tire isso e tente de novo.", erro=True)
    except ProvedoresEsgotados:
        ctx.update(mensagem="A LLM está indisponível ou não devolveu uma sugestão válida; mantive o seu texto.", erro=True)
    return templates.TemplateResponse(request, "_texto_lacuna.html", ctx)
