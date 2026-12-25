"""Uma rodada completa: coletar → normalizar/deduplicar → filtrar → pontuar → gerar CV → notificar.

Tudo em sequência (uma fonte por vez, um CV por vez), conforme as restrições de recurso da VM.
Cada passo escreve no log da execução (`registro.log`) e atualiza a barra de progresso.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import traceback
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Callable

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from . import registro
from .coletores.apis_remotas import (
    ColetorArbeitnow,
    ColetorHimalayas,
    ColetorJobicy,
    ColetorRemoteOK,
    ColetorRemotive,
    ColetorWWR,
)
from .coletores.ats import COLETORES as COLETORES_QUADRO
from .coletores.ats import parse_quadro
from .coletores.base import Coletor, VagaBruta, calcular_hash, detectar_idioma, idade_horas
from .coletores.email_imap import ColetorEmail
from .coletores.github_issues import ColetorGithubIssues
from .coletores.gupy import ColetorGupy
from .coletores.scraping import ColetorProgramaThor, ColetorVagasCom
from .config import Config
from .curriculo import ats, render
from .curriculo.mestre import Mestre, Pessoais, carregar_mestre, carregar_pessoais
from .curriculo.personalizar import personalizar
from .db.models import (
    CurriculoGerado,
    Execucao,
    FonteEstado,
    Match,
    Vaga,
    agora_utc,
)
from .llm import fila
from .llm.fila import AguardandoFila, RodizioComFila
from .llm.gateway import RodizioGateway, config_gateway
from .llm.rodizio import ProvedoresEsgotados, Rodizio
from .match import extracao_llm, filtros, score
from .match.requisitos import RequisitosVaga, extrair_por_palavras
from .match.seguranca import detectar_instrucoes
from .notificacao.discord import Discord

log = logging.getLogger(__name__)

#: vagas coladas pelo usuário na aba Gerar CV (fora da rodada agendada e dos filtros eliminatórios)
FONTE_MANUAL = "manual"

#: nunca duas execuções ao mesmo tempo (agendada + "Rodar agora")
TRAVA = threading.Lock()

# Faixas da barra de progresso (%): coleta, pontuação, CVs, notificação
FAIXA_COLETA = (2, 40)
FAIXA_PONTUACAO = (40, 65)
FAIXA_CV = (65, 95)


def _faixa(faixa: tuple[float, float], i: int, n: int) -> float:
    ini, fim = faixa
    return ini + (fim - ini) * (i / n if n else 1)


class Servicos:
    """Dependências compartilhadas por pipeline, CLI e painel."""

    def __init__(self, config: Config, fabrica: sessionmaker[Session],
                 transporte: httpx.BaseTransport | None = None):
        self.config = config
        self.fabrica = fabrica
        self.transporte = transporte
        self.discord = Discord(config, transporte)
        ao_desativar = lambda p, m: self.discord.erro(  # noqa: E731
            f"Chave de LLM inválida: {p}", f"O provedor foi desativado. {m}")
        gateway = config_gateway(config)
        # Com o ia-gateway configurado no .env, as LLMs passam por ele (rodízio compartilhado entre os apps);
        # sem ele (ou com llm.modo: direto), o rodízio direto de sempre.
        base = (RodizioGateway(config, fabrica, *gateway, transporte=transporte, ao_desativar=ao_desativar)
                if gateway else Rodizio(config, fabrica, transporte=transporte, ao_desativar=ao_desativar))
        # Com FILA_TOKEN, as rodadas pedem primeiro ao Claude (rotina na nuvem) e usam `base` como plano B.
        self.rodizio = RodizioComFila(base, config, fabrica)

    def mestre(self) -> Mestre:
        """Currículo mestre só com os itens ATIVOS (o que o match e o CV podem usar)."""
        return carregar_mestre(self.config.caminho("mestre")).somente_ativos()

    def pessoais(self) -> Pessoais:
        return carregar_pessoais(self.config.caminho("pessoais"))

    def idade_maxima_horas(self) -> float | None:
        v = self.config.obter("filtros.idade_maxima_horas", 24)
        return float(v) if v else None

    def corte_idade(self) -> datetime | None:
        """Vagas publicadas antes disto são velhas demais. None = sem limite."""
        h = self.idade_maxima_horas()
        return agora_utc() - timedelta(hours=h) if h else None


def _recente(corte: datetime | None):
    """Condição SQL: publicada depois do corte (ou sem data conhecida)."""
    if corte is None:
        return Vaga.id > 0
    return or_(Vaga.data_publicacao.is_(None), Vaga.data_publicacao >= corte)


# ------------------------------------------------------------------ coleta
# A última execução é marcada segundos ou minutos depois do início da rodada. Sem esta folga, um intervalo igual
# ao do agendamento (3 h) nunca fecha na rodada seguinte e a fonte só é lida uma rodada sim, outra não.
FOLGA_INTERVALO = timedelta(minutes=30)


def _intervalo_ok(s: Session, fonte: str, horas: float) -> bool:
    est = s.get(FonteEstado, fonte)
    if est is None or est.ultima_execucao is None:
        return True
    minimo = timedelta(hours=horas)
    return agora_utc() - est.ultima_execucao >= minimo - min(FOLGA_INTERVALO, minimo / 4)


def montar_coletores(sv: Servicos) -> list[tuple[str, float, Coletor]]:
    """(nome do estado, intervalo mínimo em horas, coletor) para cada fonte ativa."""
    cfg = sv.config
    resultado: list[tuple[str, float, Coletor]] = []
    cliente = httpx.Client(transport=sv.transporte, timeout=30)

    gh = cfg.obter("fontes.github_issues") or {}
    if gh.get("ativo"):
        token = cfg.segredos.obter("GITHUB_TOKEN")
        repos = cfg.obter("fontes.github_issues.repos") or gh.get("repos", [])
        for item in repos:
            nome = f"github:{item['repo']}"
            resultado.append((nome, float(gh.get("min_intervalo_horas", 3)), ColetorGithubIssues(
                item["repo"], item.get("labels", []), gh.get("labels_excluir", []), token=token,
                max_paginas=int(gh.get("max_paginas", 3)), cliente=cliente,
                idade_maxima_horas=sv.idade_maxima_horas())))

    em = dict(cfg.obter("fontes.email") or {})
    for chave in ("ativo", "servidor", "porta", "usuario", "pasta"):
        em[chave] = cfg.obter(f"fontes.email.{chave}", em.get(chave))
    senha = cfg.segredos.obter("EMAIL_SENHA")
    if em.get("ativo") and em.get("usuario") and senha:
        resultado.append(("email", float(em.get("min_intervalo_horas", 3)), ColetorEmail(
            em["servidor"], int(em["porta"]), em["usuario"], senha, em.get("pasta", "INBOX"),
            em.get("remetentes", []), em.get("marcar_como_lido", True), int(em.get("max_emails", 50)))))

    idade = sv.idade_maxima_horas()
    internacional = bool(cfg.obter("fontes.incluir_internacional", False))

    def ativa(nome: str) -> tuple[dict, float] | None:
        f = _fonte(cfg, nome)
        return (f, float(f.get("min_intervalo_horas", 3))) if f.get("ativo") else None

    if g := ativa("gupy"):
        resultado.append(("gupy", g[1], ColetorGupy(
            g[0].get("termos", []), int(g[0].get("max_paginas", 3)), cliente=cliente, idade_maxima_horas=idade)))
    if q := ativa("quadros"):
        for linha in q[0].get("lista", []):
            quadro = parse_quadro(str(linha))
            if quadro is None:
                registro.log(f"Quadro ignorado (use plataforma:nome): {linha!r}", "aviso", "coleta")
                continue
            c = COLETORES_QUADRO[quadro[0]](quadro[1], internacional=internacional, cliente=cliente,
                                            idade_maxima_horas=idade)
            resultado.append((c.nome, q[1], c))
    if p := ativa("programathor"):
        resultado.append(("programathor", p[1], ColetorProgramaThor(cliente, idade)))
    if v := ativa("vagas_com"):
        resultado.append(("vagas.com", v[1], ColetorVagasCom(
            v[0].get("termos", []), cliente, idade, url_conhecida=lambda url: _url_conhecida(sv, url))))
    if internacional:
        for nome, classe in (("remotive", ColetorRemotive), ("remoteok", ColetorRemoteOK),
                             ("jobicy", ColetorJobicy), ("himalayas", ColetorHimalayas),
                             ("arbeitnow", ColetorArbeitnow), ("weworkremotely", ColetorWWR)):
            if f := ativa(nome):
                resultado.append((nome, f[1], classe(cliente, idade)))
    elif h := ativa("himalayas"):  # o Himalayas marca vagas do Brasil: valem mesmo sem as internacionais
        resultado.append(("himalayas", h[1], ColetorHimalayas(cliente, idade, so_brasil=True)))
    return resultado


def _fonte(cfg: Config, nome: str) -> dict:
    """Seção `fontes.<nome>` já com os valores salvos pelo painel (que valem mais que o config.yaml)."""
    base = cfg.obter(f"fontes.{nome}") or {}
    return {k: cfg.obter(f"fontes.{nome}.{k}", v) for k, v in base.items()}


def _url_conhecida(sv: Servicos, url: str) -> bool:
    with sv.fabrica() as s:
        return s.scalar(select(Vaga.id).where(Vaga.url == url).limit(1)) is not None


def _assume_remoto(config: Config, fonte: str) -> bool:
    return fonte.startswith("email") and bool(config.obter("fontes.email.assume_remoto", True))


def _chave_fraca(s: Session, v: VagaBruta) -> bool:
    """Mesma empresa + mesmo título já registrados (ex.: a vaga chegou por outra fonte/URL)."""
    if not v.empresa.strip():
        return False
    return s.scalar(select(Vaga.id).where(
        func.lower(Vaga.empresa) == v.empresa.strip().lower(),
        func.lower(Vaga.titulo) == v.titulo.strip().lower()).limit(1)) is not None


def salvar_se_nova(s: Session, v: VagaBruta) -> Vaga | None:
    """Insere a vaga se for inédita (hash ou empresa+título). Devolve a vaga nova ou None."""
    h = calcular_hash(v)
    if s.scalar(select(Vaga.id).where(Vaga.hash == h)) is not None or _chave_fraca(s, v):
        return None
    vaga = Vaga(
        fonte=v.fonte, url=v.url, empresa=v.empresa, titulo=v.titulo, descricao=v.descricao, local=v.local,
        modelo_trabalho=v.modelo_trabalho, salario=v.salario, data_publicacao=v.data_publicacao, hash=h,
        labels_json=json.dumps(v.labels, ensure_ascii=False), descricao_completa=v.descricao_completa,
        idioma=v.idioma or detectar_idioma(f"{v.titulo}\n{v.descricao}"),
        avisos_json=json.dumps(detectar_instrucoes(v.descricao), ensure_ascii=False),
    )
    s.add(vaga)
    s.flush()
    return vaga


def coletar_tudo(sv: Servicos) -> tuple[int, int, list[str]]:
    """Roda cada fonte (uma por vez, respeitando o intervalo mínimo). Devolve (coletadas, novas, erros).

    Vagas abertas há mais que `filtros.idade_maxima_horas` (padrão 24 h) nem chegam a ser gravadas.
    """
    coletadas = novas = 0
    erros: list[str] = []
    fontes = montar_coletores(sv)
    maxima = sv.idade_maxima_horas()
    cfg_filtros = sv.config.obter("filtros")
    cfg_filtros["palavras_bloqueadas"] = sv.config.obter("filtros.palavras_bloqueadas", [])
    registro.log(f"Coleta: {len(fontes)} fonte(s) ativa(s); idade máxima da vaga: "
                 f"{f'{maxima:g} h' if maxima else 'sem limite'}.", "info", "coleta")
    for i, (nome, intervalo, coletor) in enumerate(fontes):
        registro.progresso(_faixa(FAIXA_COLETA, i, len(fontes)), f"Coletando {nome} ({i + 1}/{len(fontes)})")
        with sv.fabrica() as s:
            if not _intervalo_ok(s, nome, intervalo):
                registro.log(f"{nome}: pulada (intervalo mínimo de {intervalo:g} h ainda não passou).", "info", "coleta")
                continue
        inicio = agora_utc()
        try:
            vagas = coletor.coletar()
        except Exception as e:  # noqa: BLE001 - um coletor quebrado não derruba os outros
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
                # O site pediu para ir mais devagar: conta como leitura e só volta depois do intervalo da fonte.
                registro.log(f"{nome}: o site limitou os acessos (HTTP 429); nova tentativa em {intervalo:g} h.",
                             "aviso", "coleta")
                with sv.fabrica() as s:
                    est = s.get(FonteEstado, nome) or FonteEstado(fonte=nome)
                    est.ultima_execucao = inicio
                    s.add(est)
                    s.commit()
                continue
            msg = f"{nome}: {e}"
            registro.log(f"{nome}: FALHOU — {e}", "erro", "coleta")
            erros.append(msg)
            sv.discord.erro("Coletor com falha", msg)
            continue
        antigas = duplicadas = novas_fonte = fora_da_area = 0
        prefiltrar = getattr(coletor, "prefiltrar_titulo", False)
        with sv.fabrica() as s:
            for v in vagas:
                coletadas += 1
                idade = idade_horas(v.data_publicacao)
                if maxima and idade is not None and idade > maxima:
                    antigas += 1
                    continue
                if prefiltrar and filtros.prefiltro_titulo(v, cfg_filtros):
                    fora_da_area += 1  # fonte ampla: nem grava o que o filtro eliminaria só pelo título
                    continue
                if salvar_se_nova(s, v) is not None:
                    novas_fonte += 1
                else:
                    duplicadas += 1
            est = s.get(FonteEstado, nome) or FonteEstado(fonte=nome)
            est.ultima_execucao = inicio
            s.add(est)
            s.commit()
        novas += novas_fonte
        stats = getattr(coletor, "stats", {})
        if "prs" in stats:  # GitHub
            detalhe = (f"issues lidas {stats.get('lidas', '?')} em {stats.get('paginas', '?')} página(s); "
                       f"{stats.get('antigas', 0)} velhas demais no coletor, {stats.get('label_excluida', 0)} com label "
                       f"excluída, {stats.get('prs', 0)} PRs; ")
        elif stats:
            detalhe = (f"{stats.get('lidas', '?')} lida(s) em {stats.get('paginas', '?')} chamada(s)"
                       + (f", {stats['fora_do_pais']} fora do país elegível" if stats.get("fora_do_pais") else "")
                       + (f", {stats['tipo_ignorado']} de tipo ignorado" if stats.get("tipo_ignorado") else "") + "; ")
        else:
            detalhe = ""
        extra = f", {fora_da_area} fora da área/senioridade pelo título" if fora_da_area else ""
        registro.log(f"{nome}: {detalhe}{len(vagas)} candidata(s) → {novas_fonte} NOVA(S), {duplicadas} já conhecida(s), "
                     f"{antigas} velha(s) demais{extra}.", "info", "coleta")
    registro.log(f"Coleta concluída: {coletadas} candidata(s), {novas} nova(s).", "info", "coleta")
    return coletadas, novas, erros


# ------------------------------------------------------------------ processamento
def requisitos_da_vaga(sv: Servicos, vaga: Vaga) -> tuple[RequisitosVaga, str]:
    """Extração com LLM quando há descrição completa e provedor disponível; senão, por palavras."""
    if vaga.requisitos_json:
        try:
            return RequisitosVaga.model_validate_json(vaga.requisitos_json), "llm"
        except Exception:  # noqa: BLE001
            pass
    labels = json.loads(vaga.labels_json or "[]")
    if vaga.descricao_completa and sv.config.obter("match.usar_llm_na_extracao", True):
        try:
            req, prov, modelo = extracao_llm.extrair(sv.rodizio, vaga.titulo, vaga.empresa, vaga.descricao)
            vaga.requisitos_json = req.model_dump_json()
            return req, "llm"
        except AguardandoFila:
            raise  # a vaga espera a resposta do Claude em vez de cair nas palavras-chave
        except ProvedoresEsgotados:
            registro.log("Extração por LLM indisponível; usando palavras-chave.", "info", "match")
    return extrair_por_palavras(vaga.titulo, vaga.descricao, labels), "palavras"


def pontuar(sv: Servicos, s: Session, vaga: Vaga, mestre: Mestre) -> Match | None:
    """Aplica os filtros eliminatórios e, se passar, calcula e salva o match."""
    cfg_f = sv.config.obter("filtros")
    cfg_f["palavras_bloqueadas"] = sv.config.obter("filtros.palavras_bloqueadas", [])
    cfg_f["stack_alvo"] = sv.config.obter("filtros.stack_alvo", [])
    bruta = VagaBruta(
        fonte=vaga.fonte, url=vaga.url, titulo=vaga.titulo, empresa=vaga.empresa, descricao=vaga.descricao,
        local=vaga.local, modelo_trabalho=vaga.modelo_trabalho, labels=json.loads(vaga.labels_json or "[]"),
        descricao_completa=vaga.descricao_completa)
    res = filtros.avaliar(bruta, cfg_f, assume_remoto=_assume_remoto(sv.config, vaga.fonte))
    vaga.modelo_trabalho = res.modelo_trabalho
    if not res.aprovada:
        vaga.eliminada_motivo = res.motivo
        return None

    s.commit()  # a chamada à LLM grava o log em outra sessão: libera o lock de escrita antes
    req, modo = requisitos_da_vaga(sv, vaga)
    if req.senioridade == "desconhecida" and res.senioridade in ("junior", "pleno"):
        req.senioridade = res.senioridade
    if req.modelo_trabalho == "desconhecido":
        req.modelo_trabalho = res.modelo_trabalho
    elif req.modelo_trabalho in ("hibrido", "presencial"):
        vaga.eliminada_motivo = f"LLM identificou modelo {req.modelo_trabalho}"
        return None
    if req.senioridade == "senior":
        vaga.eliminada_motivo = "LLM identificou senioridade sênior"
        return None

    perfil = score.Perfil(mestre, float(sv.config.obter("match.peso_academico", 0.5)))
    det = score.calcular(req, perfil, sv.config.obter("match.pesos"), preliminar=not vaga.descricao_completa,
                         modo=modo, local=vaga.local)
    vaga.idioma = req.idioma if modo == "llm" else vaga.idioma
    m = vaga.match or Match(vaga_id=vaga.id, score=det.score)
    m.score, m.preliminar, m.modo = det.score, det.preliminar, modo
    m.detalhamento_json = json.dumps(det.como_dict(), ensure_ascii=False)
    s.add(m)
    return m


def gerar_cv(sv: Servicos, s: Session, vaga: Vaga, mestre: Mestre, pessoais: Pessoais) -> CurriculoGerado | None:
    """Gera o PDF da vaga. Levanta ProvedoresEsgotados se não houver LLM disponível."""
    try:
        req = RequisitosVaga.model_validate_json(vaga.requisitos_json) if vaga.requisitos_json else \
            extrair_por_palavras(vaga.titulo, vaga.descricao, json.loads(vaga.labels_json or "[]"))
    except Exception:  # noqa: BLE001
        req = extrair_por_palavras(vaga.titulo, vaga.descricao)
    idioma = vaga.idioma if vaga.idioma in ("pt", "en") else "pt"
    resultado = personalizar(sv.rodizio, mestre, pessoais, req, vaga.titulo, vaga.descricao, idioma)
    for correcao in resultado.conteudo.correcoes:
        registro.log(f"Validação anti-invenção: {correcao}", "aviso", "cv")
    if resultado.conteudo.ats:
        registro.log(f"CV da vaga #{vaga.id}: {ats.resumo_cobertura(resultado.conteudo.ats)}", "info", "cv")
    versao = len(vaga.curriculos) + 1
    # o nome do arquivo aparece para o recrutador no ATS: nome do candidato + CV + empresa
    nome = (f"{render.slug(pessoais.nome) or 'cv'}-cv-{render.slug(vaga.empresa or vaga.titulo)}"
            f"-{vaga.id}v{versao}.pdf")
    destino = sv.config.caminho("saida") / nome
    render.renderizar(resultado.conteudo, pessoais, sv.config.caminho("templates_cv"), destino)
    cv = CurriculoGerado(
        vaga_id=vaga.id, caminho_pdf=str(destino), conteudo_json=resultado.conteudo.model_dump_json(),
        provedor_llm=resultado.provedor, modelo_llm=resultado.modelo, versao=versao)
    s.add(cv)
    s.flush()
    return cv


def processar_pendentes(sv: Servicos) -> tuple[list[str], list[Match]]:
    """Pontua vagas sem match nem eliminação e gera CVs pendentes acima do limite. Devolve (erros, novos matches)."""
    erros: list[str] = []
    novos: list[Match] = []
    mestre, pessoais = sv.mestre(), sv.pessoais()
    limite = float(sv.config.obter("match.limite", 70))
    corte = sv.corte_idade()

    with sv.fabrica() as s:
        ids = s.scalars(select(Vaga.id).where(Vaga.eliminada_motivo.is_(None), ~Vaga.match.has(), _recente(corte),
                                              Vaga.fonte != FONTE_MANUAL)  # manuais só pontuam pela aba Gerar CV
                        .order_by(Vaga.data_coleta)).all()
    registro.log(f"Pontuação: {len(ids)} vaga(s) pendente(s) (filtros eliminatórios + score).", "info", "match")
    eliminadas = aguardando = 0
    for i, vid in enumerate(ids):
        with sv.fabrica() as s:
            vaga = s.get(Vaga, vid)
            registro.progresso(_faixa(FAIXA_PONTUACAO, i, len(ids)), f"Pontuando vaga {i + 1}/{len(ids)}: {vaga.titulo[:60]}")
            registro.definir_vaga(vid)
            rotulo = f"Vaga #{vid} «{vaga.titulo[:70]}» ({vaga.fonte})"
            try:
                m = pontuar(sv, s, vaga, mestre)
                s.commit()
                if m is None:
                    eliminadas += 1
                    registro.log(f"{rotulo}: ELIMINADA — {vaga.eliminada_motivo}", "info", "match")
                else:
                    novos.append(m)
                    det = json.loads(m.detalhamento_json or "{}")
                    registro.log(
                        f"{rotulo}: score {m.score:.0f}% ({m.modo}{', preliminar' if m.preliminar else ''}); "
                        f"bateu: {', '.join(det.get('bateram', [])) or '—'}; faltou: {', '.join(det.get('faltaram', [])) or '—'}",
                        "info", "match")
            except AguardandoFila:
                s.rollback()
                aguardando += 1
                registro.log(f"{rotulo}: aguardando o Claude para extrair os requisitos.", "info", "match")
            except Exception as e:  # noqa: BLE001
                s.rollback()
                erros.append(f"pontuar vaga {vid}: {e}")
                registro.log(f"{rotulo}: ERRO ao pontuar — {e}", "erro", "match")
                log.exception("Falha ao pontuar a vaga %s", vid)
            finally:
                registro.definir_vaga(None)
    registro.log(f"Pontuação concluída: {len(novos)} com score, {eliminadas} eliminada(s) pelos filtros"
                 + (f", {aguardando} aguardando o Claude." if aguardando else "."), "info", "match")

    if not bool(sv.config.obter("match.gerar_cv_automatico", False)):
        registro.log("Currículos: geração automática desligada (gere pelo botão \"Gerar CV\" na vaga).", "info", "cv")
        return erros, novos
    # CVs: vagas recentes, com descrição completa, acima do limite, sem CV ainda e não descartadas
    with sv.fabrica() as s:
        pend = s.scalars(
            select(Vaga.id).join(Match).where(
                Match.score >= limite, Match.status == "novo", Vaga.descricao_completa.is_(True),
                ~Vaga.curriculos.any(), _recente(corte)).order_by(Match.score.desc())).all()
    registro.log(f"Currículos: {len(pend)} vaga(s) acima de {limite:g}% sem CV.", "info", "cv")
    for i, vid in enumerate(pend):
        with sv.fabrica() as s:
            vaga = s.get(Vaga, vid)
            registro.progresso(_faixa(FAIXA_CV, i, len(pend)), f"Gerando CV {i + 1}/{len(pend)}: {vaga.titulo[:60]}")
            registro.definir_vaga(vid)
            try:
                cv = gerar_cv(sv, s, vaga, mestre, pessoais)
                s.commit()
                registro.log(f"Vaga #{vid}: CV v{cv.versao} gerado por {cv.provedor_llm}/{cv.modelo_llm} → "
                             f"{cv.caminho_pdf}", "info", "cv")
            except AguardandoFila:
                s.rollback()
                registro.log(f"Vaga #{vid}: CV aguardando o Claude.", "info", "cv")
            except ProvedoresEsgotados as e:
                registro.log(f"Vaga #{vid}: CV adiado, sem provedor de LLM disponível ({str(e)[:300]}). "
                             f"Restantes ficam para a próxima rodada.", "aviso", "cv")
                break  # sem LLM agora: o resto também fica para a próxima rodada
            except Exception as e:  # noqa: BLE001
                s.rollback()
                erros.append(f"gerar CV da vaga {vid}: {e}")
                registro.log(f"Vaga #{vid}: ERRO ao gerar CV — {e}", "erro", "cv")
                log.exception("Falha ao gerar CV da vaga %s", vid)
            finally:
                registro.definir_vaga(None)
    return erros, novos


def gerar_cvs_da_fila(sv: Servicos) -> list[str]:
    """CVs pedidos pelo botão "Gerar com o Claude" que o Claude já respondeu: gera os PDFs e avisa no Discord."""
    pendentes = fila.respondidas_sem_uso(sv.fabrica)
    if not pendentes:
        return []
    erros: list[str] = []
    mestre, pessoais = sv.mestre(), sv.pessoais()
    url = sv.config.obter("painel.url_publica", "").rstrip("/")
    for t_id, vid in pendentes:
        registro.definir_vaga(vid)
        try:
            with sv.fabrica() as s, fila.forcar_fila():
                vaga = s.get(Vaga, vid)
                if vaga is None:
                    fila.marcar(sv.fabrica, t_id, "expirada", "vaga apagada")
                    continue
                try:
                    cv = gerar_cv(sv, s, vaga, mestre, pessoais)
                    s.commit()
                except AguardandoFila:  # o mestre mudou depois do pedido: o pedido novo já foi para a fila
                    s.rollback()
                    fila.marcar(sv.fabrica, t_id, "expirada", "o currículo mestre mudou depois do pedido")
                    registro.log(f"Vaga #{vid}: o mestre mudou depois do pedido; CV pedido de novo ao Claude.",
                                 "info", "cv")
                    continue
                except ProvedoresEsgotados as e:  # faltou LLM para traduzir: a resposta do Claude continua valendo
                    s.rollback()
                    fila.marcar(sv.fabrica, t_id, "respondida")
                    registro.log(f"Vaga #{vid}: CV adiado para a próxima rodada — {e}", "aviso", "cv")
                    continue
                except Exception as e:  # noqa: BLE001
                    s.rollback()
                    fila.marcar(sv.fabrica, t_id, "invalida", str(e))
                    erros.append(f"gerar CV (Claude) da vaga {vid}: {e}")
                    registro.log(f"Vaga #{vid}: ERRO ao gerar o CV com a resposta do Claude — {e}", "erro", "cv")
                    continue
                registro.log(f"Vaga #{vid}: CV v{cv.versao} gerado pelo Claude → {cv.caminho_pdf}", "info", "cv")
                sv.discord.enviar(f"✅ CV gerado pelo Claude: **{vaga.titulo[:120]}**"
                                  + (f" — {vaga.empresa[:80]}" if vaga.empresa else "")
                                  + (f"\n{url}/vaga/{vid}" if url else ""))
        finally:
            registro.definir_vaga(None)
    return erros


def notificar(sv: Servicos) -> int:
    """Avisa no Discord das vagas recentes acima do limite ainda não notificadas."""
    limite = float(sv.config.obter("match.limite", 70))
    corte = sv.corte_idade()
    with sv.fabrica() as s:
        ms = s.scalars(select(Match).join(Vaga).where(
            Match.score >= limite, Match.status == "novo", Match.notificado.is_(False), _recente(corte))
            .order_by(Match.score.desc())).all()
        if not ms:
            registro.log("Notificação: nenhuma vaga nova acima do limite.", "info", "discord")
            return 0
        top = [(m.score, m.vaga.titulo, m.vaga.empresa, m.vaga.fonte)
               for m in ms[: int(sv.config.obter("discord.maximo_top", 3))]]
        enviado = sv.discord.vagas_novas(len(ms), top, sv.config.obter("painel.url_publica", ""))
        if enviado or not sv.discord.ativo:
            for m in ms:
                m.notificado = True
            s.commit()
        registro.log(f"Notificação Discord: {len(ms)} vaga(s) — "
                     f"{'enviada' if enviado else 'NÃO enviada (webhook ausente/inativo ou erro)'}.",
                     "info" if enviado else "aviso", "discord")
        return len(ms)


# ------------------------------------------------------------------ rodada completa
def criar_execucao(sv: Servicos, origem: str) -> int:
    """Cria o registro da execução (para o painel já poder mostrar a barra de progresso)."""
    with sv.fabrica() as s:
        ex = Execucao(origem=origem, status="rodando", etapa="Na fila", progresso=0.0)
        s.add(ex)
        s.commit()
        return ex.id


def iniciar_em_segundo_plano(sv: Servicos, origem: str = "manual", coletar: bool = True) -> int | None:
    """Cria a execução e a roda numa thread. Devolve o id, ou None se já houver outra em andamento."""
    if TRAVA.locked():
        return None
    exec_id = criar_execucao(sv, origem)
    threading.Thread(target=rodar, args=(sv, origem, exec_id, coletar), daemon=True,
                     name=f"rodada-{exec_id}").start()
    return exec_id


def rodar(sv: Servicos, origem: str = "agendada", exec_id: int | None = None,
          coletar: bool = True) -> Execucao | None:
    """Uma rodada completa (coletar=False: só pontua/gera CVs/notifica, usado quando o Claude responde a
    fila). Devolve None se já houver outra em andamento."""
    if not TRAVA.acquire(blocking=False):
        log.warning("Já existe uma execução em andamento; ignorando.")
        if exec_id is not None:
            with sv.fabrica() as s:
                ex = s.get(Execucao, exec_id)
                if ex:
                    ex.status, ex.fim, ex.etapa = "erro", agora_utc(), "Outra execução já estava em andamento"
                    s.commit()
        return None
    token = None
    try:
        if exec_id is None:
            exec_id = criar_execucao(sv, origem)
        token = registro.iniciar(sv.fabrica, exec_id)
        registro.log(f"Execução #{exec_id} iniciada ({origem}).", "info", "rodada")
        registro.progresso(1, "Iniciando")
        erros: list[str] = []
        coletadas = novas = 0
        falhou = False
        try:
            if coletar:
                coletadas, novas, erros_c = coletar_tudo(sv)
                erros += erros_c
            else:
                registro.log("Rodada sem coleta: só processa as respostas que chegaram.", "info", "rodada")
            erros += gerar_cvs_da_fila(sv)  # antes: os CVs do botão "Gerar com o Claude" saem com aviso próprio
            erros_p, _ = processar_pendentes(sv)
            erros += erros_p
            registro.progresso(96, "Enviando notificação")
            notificar(sv)
        except Exception:  # noqa: BLE001
            falhou = True
            erros.append(traceback.format_exc(limit=3))
            registro.log("Execução interrompida por erro inesperado:\n" + erros[-1], "erro", "rodada")
            sv.discord.erro("Execução com falha", erros[-1])
        with sv.fabrica() as s:
            ex = s.get(Execucao, exec_id)
            ex.fim, ex.vagas_coletadas, ex.vagas_novas = agora_utc(), coletadas, novas
            ex.erros = "\n".join(erros)[:4000]
            ex.status = "erro" if falhou else "concluida"
            ex.progresso = 100.0
            ex.etapa = "Interrompida por erro" if falhou else ("Concluída com avisos" if erros else "Concluída")
            s.commit()
            s.refresh(ex)
        registro.log(f"Execução #{exec_id} terminada: {coletadas} candidata(s), {novas} nova(s), "
                     f"{len(erros)} erro(s).", "erro" if falhou else "info", "rodada")
        return ex
    finally:
        if token is not None:
            registro.encerrar(token)
        TRAVA.release()


# ------------------------------------------------------------------ ações manuais (painel)
def _pedir_ao_claude(sv: Servicos, vaga: Vaga) -> str:
    ok, detalhe = fila.disparar_rotina(sv.config, f"CV pedido no painel: vaga #{vaga.id}", sv.transporte)
    registro.log(f"Vaga #{vaga.id}: CV pedido ao Claude ({detalhe}).", "info" if ok else "aviso", "cv")
    return ("CV pedido ao Claude: fica pronto em alguns minutos (a página atualiza sozinha)." if ok
            else f"CV pedido ao Claude, mas {detalhe}.")


def reprocessar_vaga(sv: Servicos, vaga_id: int, descricao: str | None = None, com_claude: bool = False) -> str:
    """Re-pontua uma vaga (opcionalmente com a descrição colada pelo usuário) e tenta gerar o CV
    (com_claude=True: o CV vai para a fila do Claude e a rotina é disparada).

    Devolve uma mensagem curta de resultado para o painel.
    """
    mestre, pessoais = sv.mestre(), sv.pessoais()
    token = registro.iniciar(sv.fabrica, None)  # vincula as chamadas de LLM a esta vaga
    registro.definir_vaga(vaga_id)
    try:
        with sv.fabrica() as s:
            vaga = s.get(Vaga, vaga_id)
            if vaga is None:
                return "Vaga não encontrada."
            if descricao is not None:
                vaga.descricao = descricao.strip()
                vaga.descricao_completa = bool(vaga.descricao)
                vaga.avisos_json = json.dumps(detectar_instrucoes(vaga.descricao), ensure_ascii=False)
                vaga.idioma = detectar_idioma(f"{vaga.titulo}\n{vaga.descricao}")
                vaga.requisitos_json = None
            vaga.eliminada_motivo = None
            if vaga.match is not None and vaga.match.status == "descartado":
                vaga.match.status = "novo"
            s.commit()  # SQLite: não segurar transação de escrita enquanto o rodízio grava em outra sessão
            m = pontuar(sv, s, vaga, mestre)
            s.commit()
            if m is None:
                return f"Vaga eliminada pelos filtros: {vaga.eliminada_motivo}"
            if not vaga.descricao_completa:
                return f"Score preliminar {m.score:.0f}%. Cole a descrição completa para gerar o CV."
            try:
                with fila.forcar_fila() if com_claude else nullcontext():
                    gerar_cv(sv, s, vaga, mestre, pessoais)
                s.commit()
            except AguardandoFila:
                s.rollback()
                return f"Score {m.score:.0f}%. " + _pedir_ao_claude(sv, vaga)
            except ProvedoresEsgotados as e:
                return f"Score {m.score:.0f}%. CV adiado: {e}"
            except Exception as e:  # noqa: BLE001
                s.rollback()
                return f"Score {m.score:.0f}%, mas o CV falhou: {e}"
            return f"Score {m.score:.0f}%. CV gerado."
    finally:
        registro.encerrar(token)


# ------------------------------------------------------------------ vaga colada (aba Gerar CV)
def requisitos_locais(vaga: Vaga) -> tuple[RequisitosVaga, str]:
    """Requisitos já guardados (LLM) ou extraídos por palavras, sem chamar LLM: usado para desenhar telas."""
    if vaga.requisitos_json:
        try:
            return RequisitosVaga.model_validate_json(vaga.requisitos_json), "llm"
        except Exception:  # noqa: BLE001
            pass
    return extrair_por_palavras(vaga.titulo, vaga.descricao, json.loads(vaga.labels_json or "[]")), "palavras"


def criar_vaga_manual(sv: Servicos, titulo: str, empresa: str, url: str, descricao: str,
                      idioma: str = "") -> tuple[int, bool]:
    """Guarda uma vaga colada pelo usuário. Devolve (id, nova); a mesma descrição colada de novo reaproveita a vaga."""
    descricao = descricao.strip()
    h = hashlib.sha256(("manual|" + " ".join(descricao.lower().split())).encode("utf-8")).hexdigest()
    with sv.fabrica() as s:
        existente = s.scalar(select(Vaga).where(Vaga.hash == h))
        if existente is not None:
            return existente.id, False
        titulo = titulo.strip() or next((l.strip() for l in descricao.splitlines() if l.strip()), "Vaga colada")[:120]
        vaga = Vaga(
            fonte=FONTE_MANUAL, url=url, empresa=empresa.strip(), titulo=titulo[:300], descricao=descricao, hash=h,
            descricao_completa=True, data_publicacao=None,
            idioma=idioma if idioma in ("pt", "en") else detectar_idioma(f"{titulo}\n{descricao}"),
            avisos_json=json.dumps(detectar_instrucoes(descricao), ensure_ascii=False))
        s.add(vaga)
        s.commit()
        return vaga.id, True


def analisar_vaga_manual(sv: Servicos, vaga_id: int, refazer: bool = False) -> str:
    """Extrai e guarda os requisitos (LLM se houver provedor, senão palavras). Devolve o modo usado."""
    token = registro.iniciar(sv.fabrica, None)  # vincula as chamadas de LLM a esta vaga
    registro.definir_vaga(vaga_id)
    try:
        with sv.fabrica() as s:
            vaga = s.get(Vaga, vaga_id)
            if vaga is None:
                return "palavras"
            if refazer:
                vaga.requisitos_json = None
                s.commit()  # SQLite: sem escrita pendente enquanto o rodízio grava o log em outra sessão
            _, modo = requisitos_da_vaga(sv, vaga)
            s.commit()
            return modo
    finally:
        registro.encerrar(token)


def gerar_cv_manual(sv: Servicos, vaga_id: int, com_claude: bool = False) -> tuple[bool, str]:
    """Pontua (sem filtros eliminatórios: o usuário pediu esta vaga) e gera o CV com o mestre atual
    (com_claude=True: o CV vai para a fila do Claude e a rotina é disparada).

    Devolve (gerado, mensagem para o painel)."""
    mestre, pessoais = sv.mestre(), sv.pessoais()
    token = registro.iniciar(sv.fabrica, None)
    registro.definir_vaga(vaga_id)
    try:
        with sv.fabrica() as s:
            vaga = s.get(Vaga, vaga_id)
            if vaga is None or vaga.fonte != FONTE_MANUAL:
                return False, "Vaga não encontrada."
            req, modo = requisitos_da_vaga(sv, vaga)
            s.commit()
            perfil = score.Perfil(mestre, float(sv.config.obter("match.peso_academico", 0.5)))
            det = score.calcular(req, perfil, sv.config.obter("match.pesos"), modo=modo, local=vaga.local)
            m = vaga.match or Match(vaga_id=vaga.id, score=det.score, notificado=True)  # sem aviso no Discord
            m.score, m.preliminar, m.modo, m.status = det.score, False, modo, "novo"
            m.detalhamento_json = json.dumps(det.como_dict(), ensure_ascii=False)
            s.add(m)
            s.commit()
            try:
                with fila.forcar_fila() if com_claude else nullcontext():
                    gerar_cv(sv, s, vaga, mestre, pessoais)
                s.commit()
            except AguardandoFila:
                s.rollback()
                return True, f"Score {det.score:.0f}%. " + _pedir_ao_claude(sv, vaga)
            except ProvedoresEsgotados as e:
                return False, f"Score {det.score:.0f}%. CV adiado, sem provedor de LLM disponível: {e}"
            except Exception as e:  # noqa: BLE001
                s.rollback()
                log.exception("Falha ao gerar o CV da vaga manual %s", vaga_id)
                return False, f"Score {det.score:.0f}%, mas o CV falhou: {e}"
            return True, f"Score {det.score:.0f}%. CV gerado."
    finally:
        registro.encerrar(token)
