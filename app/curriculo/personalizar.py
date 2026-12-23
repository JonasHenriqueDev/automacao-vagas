"""Personalização do CV com LLM + validação anti-invenção (seções 3 e 7).

Privacidade: a LLM recebe só conteúdo profissional anonimizado (sem nome, e-mail, telefone, links e sem
nomes de empresas: as experiências vão como ids). Nome e contato entram apenas na montagem final do PDF.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from ..llm.rodizio import Rodizio
from ..match import taxonomia
from ..match.requisitos import RequisitosVaga
from ..match.seguranca import AVISO_PROMPT, DELIM_FIM, DELIM_INI, delimitar
from . import ats, traducao
from .mestre import Mestre, Pessoais

MAX_BULLETS = {"profissional": 5, "bolsa": 3, "monitoria": 2}
MAX_BULLETS_ATUAL = 8  # experiência profissional em andamento: a mais recente e a que mais pesa
MIN_SKILLS = 15  # a seção de competências é completada até aqui com as skills de maior nível
MAX_BULLET_CHARS = 420
MAX_TECNOLOGIAS_EXP = 10  # palavras-chave por experiência (linha "Tecnologias")
MAX_TECNOLOGIAS_TITULO = 4  # espelhamento: cargo | 3-4 tecnologias, como na headline do LinkedIn
# Ferramentas e práticas que todo dev usa: no título passam imagem de iniciante e ocupam o lugar da stack.
GENERICAS_TITULO = frozenset({
    "git", "github", "gitlab", "bitbucket", "jira", "postman", "swagger", "json", "xml", "html/css", "sql",
    "apis rest", "testes", "ai-assisted development tools", "scrum", "kanban", "metodologias ageis",
})


class ErroPrivacidade(RuntimeError):
    """Um dado pessoal apareceria em um prompt enviado à LLM."""


# ----------------------------- saída final -----------------------------
class BulletFinal(BaseModel):
    origem: str
    texto: str
    corrigido: bool = False
    mesclados: list[str] = Field(default_factory=list)  # outros bullets do mestre juntados neste


class ExperienciaFinal(BaseModel):
    id: str
    empresa: str
    cargo: str
    local: str = ""
    periodo: str
    bullets: list[BulletFinal]
    tecnologias: list[str] = Field(default_factory=list)


class GrupoSkills(BaseModel):
    categoria: str
    itens: list[str]


class ConteudoCV(BaseModel):
    idioma: str
    titulo: str
    experiencias: list[ExperienciaFinal]
    skills: list[GrupoSkills]
    formacao: list[dict] = Field(default_factory=list)
    certificacoes: list[str] = Field(default_factory=list)
    idiomas: list[str] = Field(default_factory=list)
    correcoes: list[str] = Field(default_factory=list)
    ats: dict = Field(default_factory=dict)  # cobertura dos requisitos da vaga no texto do CV (ats.cobertura)


# ----------------------------- entrada para a LLM -----------------------------
SISTEMA = (
    "Você personaliza currículos selecionando, reordenando e reescrevendo bullets de um currículo mestre para "
    "uma vaga. REGRA INEGOCIÁVEL: nunca invente. Use somente fatos, tecnologias e números presentes nos "
    "bullets de origem; não adicione tecnologias, empresas, cargos, resultados ou números novos. Responda "
    "SOMENTE com um objeto JSON válido. " + AVISO_PROMPT
)

_FORMATO = """Responda com este JSON:
{
  "experiencias": [
    {"id": "<id da experiência>",
     "bullets": [{"origem": "<id do bullet de origem>" ou ["<id>", "<id>"] ao juntar bullets, "texto": "bullet reescrito"}],
     "redundantes": ["ids de bullets que repetem o que outro bullet já diz (não use nem junte de novo)"]}
  ],
  "skills": ["skills do candidato mais relevantes para a vaga, na ordem de relevância, usando só nomes da lista de skills"]
}
Regras:
- Cada bullet reescrito deriva de um bullet de origem (campo "origem") e pode apenas reordenar/condensar/dar ênfase
  nas partes relevantes à vaga. Mantenha números exatamente como na origem.
- Bullets da MESMA experiência que descrevem o mesmo trabalho com outras palavras (ex.: "desenvolvimento de SaaS B2B
  com 1000 usuários" e "sistemas em produção com 1000 usuários") devem virar UM bullet: ponha os ids juntos em
  "origem" (lista) e escreva um texto que combine os fatos deles, sem repetir. Nunca junte fatos sem relação só para
  economizar espaço. Bullets que só repetem outro vão em "redundantes".
- Máximo de bullets por experiência: {limites}. Use o máximo sempre que a experiência tiver bullets
  suficientes (o currículo não pode ficar ralo); ordene do mais ao menos relevante para a vaga.
- Preserve as tecnologias e os números da origem (são as palavras-chave que os filtros de currículo procuram),
  valorize o que o candidato fez e o resultado e não economize detalhes técnicos relevantes à vaga.
- ATS: quando a vaga escreve uma tecnologia que o candidato tem com outra grafia ou sigla (ex.: "Postgres" para
  PostgreSQL, "REST APIs" para APIs REST), use a grafia da vaga no bullet; filtros e buscas de recrutador
  costumam ser literais. Sem pronomes. Mantenha a forma gramatical da origem: em português, comece com
  substantivo de ação ("Desenvolvimento de…", "Integração de…", "Otimização de…"), nunca no infinitivo
  ("Desenvolver", "Integrar"); todos os bullets do currículo no mesmo estilo.
- Escreva todo o texto em {idioma_nome}."""


def montar_mensagens(mestre: Mestre, req: RequisitosVaga, titulo: str, descricao: str, idioma: str) -> list[dict]:
    limites = ", ".join(f"{k}: {v}" for k, v in MAX_BULLETS.items()) + f"; profissional atual: {MAX_BULLETS_ATUAL}"
    candidato = {
        "alvo": mestre.cargo_alvo.em(idioma),
        "experiencias": [
            {
                "id": e.id,
                "tipo": e.tipo,
                "cargo": e.cargo.em("pt"),
                "tecnologias": e.tecnologias,
                "bullets": [{"id": b.id, "texto": b.texto} for b in e.bullets],
            }
            for e in mestre.experiencias
        ],
        "skills": [s.nome + (" (acadêmico)" if s.academico else "") for s in mestre.skills],
    }
    vaga = {"titulo": titulo, "requisitos_extraidos": req.model_dump(), "descricao": descricao[:7000]}
    usuario = (
        _FORMATO.replace("{limites}", limites).replace("{idioma_nome}", "inglês" if idioma == "en" else "português do Brasil")
        + "\n\nCURRÍCULO MESTRE (JSON):\n"
        + json.dumps(candidato, ensure_ascii=False)
        + "\n\nVAGA:\n"
        + delimitar(json.dumps(vaga, ensure_ascii=False))
    )
    return [{"role": "system", "content": SISTEMA}, {"role": "user", "content": usuario}]


def verificar_privacidade(mensagens: list[dict], pessoais: Pessoais, mestre: Mestre) -> None:
    """Falha se qualquer dado pessoal ou nome de empresa do candidato estiver no prompt (seção 6 > Privacidade).

    O trecho da vaga (texto de terceiros, entre os delimitadores) fica de fora da checagem: o que importa é
    que NOSSOS dados não saiam, e a vaga pode citar, por exemplo, a cidade de Santos.
    """
    texto = "\n".join(m["content"] for m in mensagens)
    texto = re.sub(re.escape(DELIM_INI) + r".*?" + re.escape(DELIM_FIM), " ", texto, flags=re.S).lower()
    proibidos = pessoais.valores_sensiveis() + [n for e in mestre.experiencias for n in (e.empresa, e.empresa_en)]
    for valor in proibidos:
        if valor and re.search(rf"(?<!\w){re.escape(valor.lower())}(?!\w)", texto):
            raise ErroPrivacidade(f"Dado pessoal/identificável no prompt: {valor[:20]}…")


# ----------------------------- validação anti-invenção -----------------------------
_NUM = re.compile(r"\d+(?:[.,]\d+)?")


def _infinitivo(texto: str) -> bool:
    """Bullet em português começando com verbo no infinitivo ("Desenvolver", "Integrar")."""
    m = re.match(r"\W*([A-Za-zÀ-ú]+)", texto)
    return bool(m) and re.fullmatch(r"[A-Za-zÀ-ú]{3,}(ar|er|ir|or)", m.group(1)) is not None


def _numeros(texto: str) -> set[str]:
    # separador de milhar não muda o número: "1.000" (pt) e "1,000" (en) são o mesmo que "1000"
    texto = re.sub(r"(?<![\d.,])[1-9]\d{0,2}(?:[.,]\d{3})+(?![\d]|[.,]\d)", lambda m: re.sub(r"[.,]", "", m.group()), texto)
    return {n.replace(",", ".") for n in _NUM.findall(texto)}


def _termos_ok(texto: str, permitidos: set[str]) -> list[str]:
    """Tecnologias citadas no texto que não estão no conjunto permitido (já com implicações)."""
    citados = set(taxonomia.encontrar(texto))
    return sorted(c for c in citados if c not in permitidos)


def _periodo(inicio: str, fim: str | None, idioma: str) -> str:
    meses_pt = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
    meses_en = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    meses = meses_en if idioma == "en" else meses_pt

    def fmt(v: str) -> str:
        # pt: MM/AAAA, o formato que todo parser de ATS entende (abreviações em português nem sempre)
        a, m = v.split("-")
        return f"{int(m):02d}/{a}" if idioma != "en" else f"{meses[int(m) - 1]} {a}"

    atual = "Present" if idioma == "en" else "Atual"
    return f"{fmt(inicio)} – {fmt(fim) if fim else atual}"


def _limite_bullets(exp) -> int:
    if exp.tipo == "profissional" and not exp.fim:
        return MAX_BULLETS_ATUAL
    return MAX_BULLETS.get(exp.tipo, 3)


def _relevancia(bullet, alvo: set[str]) -> int:
    """Quantas tecnologias da vaga (ou das skills escolhidas) o bullet cita, no texto ou nas tags."""
    citados = set(taxonomia.encontrar(bullet.texto))
    for t in bullet.tags:
        citados |= set(taxonomia.encontrar(t))
    return len(taxonomia.com_implicacoes(citados) & alvo)


def validar_saida(saida: dict, mestre: Mestre, idioma: str, sem_limites: bool = False,
                  relevantes: list[str] | None = None, titulo_vaga: str = "") -> ConteudoCV:
    """Compara a saída da LLM com o mestre; corrige ou descarta o que não existir lá.

    Cada experiência é completada com os bullets do mestre que a LLM não usou, até o limite, os mais
    ligados à vaga primeiro (`relevantes` = requisitos da vaga; somados às skills escolhidas pela LLM).
    sem_limites=True (CV completo) não corta bullets por experiência nem tecnologias por experiência.
    titulo_vaga: com ele, o título do CV espelha o cargo da vaga (ats.cargo_da_vaga), como os ATS ranqueiam."""
    correcoes: list[str] = []
    skills_mestre = mestre.canonicos_skills()
    alvo_vaga: set[str] = set()
    for termo in relevantes or []:
        alvo_vaga |= set(taxonomia.encontrar(termo))
    alvo: set[str] = set(alvo_vaga)
    for termo in [str(x) for x in (saida.get("skills") or [])]:
        alvo |= set(taxonomia.encontrar(termo))

    # --- experiências e bullets ---
    por_id = {str(e.get("id")): e for e in (saida.get("experiencias") or []) if isinstance(e, dict)}
    exps: list[ExperienciaFinal] = []
    for exp in mestre.experiencias:  # ordem do mestre (cronológica inversa)
        proposta = por_id.get(exp.id)
        if proposta is None and exp.tipo not in ("profissional", "bolsa"):
            continue  # monitoria só entra se a LLM a escolheu
        permitidos = taxonomia.com_implicacoes(mestre.canonicos_experiencia(exp))
        limite = len(exp.bullets) if sem_limites else _limite_bullets(exp)
        finais: list[BulletFinal] = []
        usados: set[str] = set()
        # bullets que a LLM apontou como repetição de outro: não voltam no preenchimento
        redundantes = {str(r) for r in (proposta or {}).get("redundantes") or [] if mestre.bullet(exp.id, str(r))}
        for b in (proposta or {}).get("bullets", []) if proposta else []:
            if not isinstance(b, dict):
                continue
            ids = b.get("origem") if isinstance(b.get("origem"), list) else [b.get("origem")]
            origens = []
            for i in ids:
                o = mestre.bullet(exp.id, str(i))
                if o is None:
                    correcoes.append(f"{exp.id}: origem inexistente ignorada ({i!r})")
                elif o.id not in usados and o not in origens:
                    origens.append(o)
            if not origens:
                continue
            origem = origens[0]
            texto = re.sub(r"\s+", " ", str(b.get("texto") or "")).strip()
            # a reescrita pode citar o que os bullets de origem já citam (ex.: "SOLID" no texto do bullet)
            invalidos = _termos_ok(texto, permitidos.union(*(taxonomia.encontrar(o.texto) for o in origens)))
            novos_numeros = _numeros(texto) - set().union(*(_numeros(o.texto) for o in origens))
            # estilo: em pt os bullets do mestre são nominais ("Desenvolvimento de…"); infinitivo destoa
            infinitivo = idioma == "pt" and _infinitivo(texto) and not _infinitivo(origem.texto)
            if not texto or len(texto) > MAX_BULLET_CHARS or invalidos or novos_numeros or infinitivo:
                motivo = (f"tecnologias fora do mestre: {', '.join(invalidos)}" if invalidos else
                          f"números inventados: {', '.join(sorted(novos_numeros))}" if novos_numeros else
                          "verbo no infinitivo, fora do estilo dos outros bullets" if infinitivo else
                          "texto vazio ou longo demais")
                correcoes.append(f"{origem.id}: reescrita rejeitada ({motivo}); mantido o texto original")
                finais.append(BulletFinal(origem=origem.id, texto=" ".join(origem.texto.split()), corrigido=True))
                usados.add(origem.id)  # numa mescla recusada, os outros bullets continuam livres
            else:
                finais.append(BulletFinal(origem=origem.id, texto=texto, mesclados=[o.id for o in origens[1:]]))
                usados.update(o.id for o in origens)
            if len(finais) >= limite:
                break
        if not finais and proposta is not None:
            correcoes.append(f"{exp.id}: sem bullets válidos da LLM; usados os do mestre")
        # completa até o limite com os bullets do mestre que sobraram, os mais ligados à vaga primeiro
        # (sorted é estável: empate mantém a ordem do mestre)
        sobras = sorted((b for b in exp.bullets if b.id not in usados and b.id not in redundantes),
                        key=lambda b: -_relevancia(b, alvo))
        for b in sobras[: max(0, limite - len(finais))]:
            finais.append(BulletFinal(origem=b.id, texto=" ".join(b.texto.split())))
        exps.append(ExperienciaFinal(
            id=exp.id, empresa=exp.empresa, cargo=exp.cargo.em(idioma), local=exp.local,
            periodo=_periodo(exp.inicio, exp.fim, idioma), bullets=finais,
        ))

    # --- skills ---
    escolhidas: list[str] = []
    por_nome = {taxonomia.norm(s.nome): s for s in mestre.skills}
    for nome in saida.get("skills") or []:
        s = por_nome.get(taxonomia.norm(re.sub(r"\s*\(acad[eê]mico\)", "", str(nome), flags=re.I)))
        if s is None:
            canon_nome = set(taxonomia.canonizar(str(nome)))
            s = next((x for x in mestre.skills if canon_nome & x.canonicos), None)
            if s is None or not canon_nome <= skills_mestre:
                correcoes.append(f"skill inexistente no mestre removida: {nome!r}")
                continue
        if s.nome not in escolhidas:
            escolhidas.append(s.nome)
    # ATS: toda skill que atende a um requisito da vaga entra, mesmo que a LLM a tenha esquecido
    for s in sorted(mestre.skills, key=lambda x: (x.academico, -x.nivel)):
        if s.canonicos & alvo_vaga and s.nome not in escolhidas:
            escolhidas.append(s.nome)
    # completa com as ligadas à vaga e depois as de maior nível, para não ficar uma seção rala
    for s in sorted(mestre.skills, key=lambda x: (not (x.canonicos & alvo), -x.nivel)):
        if len(escolhidas) >= MIN_SKILLS:
            break
        if s.nome not in escolhidas and not s.academico:
            escolhidas.append(s.nome)
    grupos: dict[str, list[str]] = {}
    for nome in escolhidas:
        s = por_nome[taxonomia.norm(nome)]
        # ATS: a grafia da vaga ao lado da do CV ("PostgreSQL (Postgres)") casa com busca literal
        grafia = ats.grafia_da_vaga(s.nome, s.canonicos, relevantes or [])
        rotulo = f"{s.nome} ({grafia})" if grafia else s.nome
        if s.academico:
            rotulo += " (academic)" if idioma == "en" else " (acadêmico)"
        grupos.setdefault(s.categoria or "Outras", []).append(rotulo)
    skills = [GrupoSkills(categoria=c, itens=i) for c, i in grupos.items()]

    # --- título no estilo da headline do LinkedIn: cargo | 3-4 tecnologias mais relevantes à vaga ---
    # ATS: o cargo da vaga (sem senioridade) quando é compatível com o candidato; senão, o cargo-alvo do mestre
    cargo_padrao = mestre.cargo_alvo.em(idioma).split("|")[0].strip()
    permitidos = taxonomia.com_implicacoes(skills_mestre.union(
        *(mestre.canonicos_experiencia(e) for e in mestre.experiencias)))
    cargo = ats.cargo_da_vaga(titulo_vaga, permitidos, cargo_padrao) if titulo_vaga else None
    cargo = cargo or cargo_padrao
    no_cargo = set(taxonomia.encontrar(cargo))
    destaque = [n for n in escolhidas if not por_nome[taxonomia.norm(n)].academico
                and not (por_nome[taxonomia.norm(n)].canonicos & no_cargo)
                and not set(taxonomia.canonizar(n)) <= GENERICAS_TITULO][:MAX_TECNOLOGIAS_TITULO]
    titulo = " | ".join([cargo, *destaque])

    # --- palavras-chave de cada experiência (só as do mestre), as relevantes à vaga primeiro ---
    ordem = {taxonomia.norm(n): i for i, n in enumerate(escolhidas)}
    for exp_final in exps:
        tecs = sorted(mestre.experiencia(exp_final.id).tecnologias, key=lambda t: ordem.get(taxonomia.norm(t), len(ordem)))  # sorted é estável
        exp_final.tecnologias = tecs if sem_limites else tecs[:MAX_TECNOLOGIAS_EXP]

    return ConteudoCV(
        idioma=idioma,
        titulo=titulo,
        experiencias=exps,
        skills=skills,
        formacao=[
            {
                "instituicao": f.instituicao,
                "curso": f.curso.em(idioma),
                "local": f.local,
                "periodo": _periodo(f.inicio, f.fim, idioma),
                "detalhes": f.detalhes.em(idioma) if f.detalhes else "",
            }
            for f in mestre.formacao
        ],
        certificacoes=[c.em(idioma) for c in mestre.certificacoes],
        idiomas=[i.em(idioma) for i in mestre.idiomas],
        correcoes=correcoes,
    )


def conteudo_completo(mestre: Mestre, idioma: str) -> ConteudoCV:
    """CV sem LLM com tudo o que está ativo no mestre: todas as experiências (monitorias também), todos os
    bullets com o texto original e todas as skills (as de maior nível primeiro)."""
    saida = {
        "experiencias": [{"id": e.id, "bullets": [{"origem": b.id, "texto": b.texto} for b in e.bullets]}
                         for e in mestre.experiencias],
        "skills": [s.nome for s in sorted(mestre.skills, key=lambda x: (-x.nivel, x.academico))],
    }
    conteudo = validar_saida(saida, mestre, idioma, sem_limites=True)
    if idioma == "en":
        traducao.aplicar_dicionario(conteudo, mestre)  # os bullets são traduzidos por quem chama (traduzir_bullets)
    return conteudo


# ----------------------------- orquestração -----------------------------
@dataclass
class ResultadoPersonalizacao:
    conteudo: ConteudoCV
    provedor: str
    modelo: str
    avisos: list[str] = field(default_factory=list)


def _json_saida(texto: str) -> dict:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto.strip(), flags=re.I)
    try:
        dados = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise ValueError("resposta sem JSON")
        dados = json.loads(m.group(0))
    if not isinstance(dados, dict) or not isinstance(dados.get("experiencias"), list):
        raise ValueError("JSON sem a lista 'experiencias'")
    return dados


def personalizar(rodizio: Rodizio, mestre: Mestre, pessoais: Pessoais, req: RequisitosVaga,
                 titulo: str, descricao: str, idioma: str) -> ResultadoPersonalizacao:
    mensagens = montar_mensagens(mestre, req, titulo, descricao, idioma)
    verificar_privacidade(mensagens, pessoais, mestre)
    resp, saida = rodizio.executar("reescrita_cv", mensagens, json_mode=True, validador=_json_saida,
                                   temperatura=0.3, max_tokens=4000)
    conteudo = validar_saida(saida, mestre, idioma,  # type: ignore[arg-type]
                             relevantes=[*req.obrigatorios, *req.desejaveis], titulo_vaga=titulo)
    if idioma == "en":  # nada em português num CV em inglês: rótulos por dicionário, bullets do mestre traduzidos
        traducao.aplicar_dicionario(conteudo, mestre)
        traducao.traduzir_bullets(rodizio, conteudo, mestre, pessoais)
    conteudo.ats = ats.cobertura(conteudo, req.obrigatorios, req.desejaveis)
    return ResultadoPersonalizacao(conteudo=conteudo, provedor=resp.provedor, modelo=resp.modelo)
