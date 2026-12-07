"""Otimizações para ATS (Gupy, Greenhouse, Lever, Workday...): o que os parsers e o ranqueamento procuram.

O que se sabe de como funcionam:
- o PDF vira texto e um parser separa seções pelos títulos conhecidos ("Experiência", "Formação"...),
  e em cada experiência procura cargo, empresa e datas (datas inconsistentes quebram o cálculo de tempo);
- o ranqueamento compara os campos de Experiência e Habilidades com os requisitos da vaga: sistemas antigos
  e as buscas do recrutador são literais ("Postgres" não acha "PostgreSQL"), os novos (Gupy IA) são
  semânticos, mas a grafia da vaga continua sendo o caminho mais seguro;
- o cargo da vaga escrito no currículo é um dos sinais mais fortes (o recrutador busca pelo cargo).

Nada aqui inventa: só se espelha a grafia/cargo da vaga quando o candidato já tem a tecnologia no mestre.
"""
from __future__ import annotations

import re

from ..match import taxonomia

#: palavras de senioridade/ruído que saem do cargo da vaga antes de virar título do CV
_RUIDO_TITULO = re.compile(
    r"(?<!\w)(j[uú]nior|jr|pleno|pl|s[eê]nior|sr|mid|mid-level|entry-level|trainee|i{1,3}|iv|"
    r"vaga|remot[oa]|remote|home ?office|h[ií]brido|hybrid|100%|urgente)(?!\w)\.?",
    re.I,
)
_PAPEL = re.compile(
    r"desenvolvedor|desenvolvedora|developer|engenheir|engineer|programador|analista|software|"
    r"full ?stack|back-?end|front-?end|devops|\bdev\b",
    re.I,
)
#: palavras aceitas no cargo espelhado além das tecnologias do candidato: um cargo com outra palavra
#: ("Engenheiro de Dados", "Analista de QA", "Desenvolvedor Mobile") é de outra área e fica de fora
_PALAVRAS_CARGO = set(
    "desenvolvedor desenvolvedora developer engenheiro engenheira engineer programador programadora analista "
    "dev pessoa de do da e and of software sistemas systems web backend back-end back end full stack fullstack "
    "full-stack api apis integracoes integracao integration integrations aplicacoes applications application "
    "desenvolvimento development".split())
MAX_TITULO = 60
MAX_GRAFIA = 30


def cargo_da_vaga(titulo_vaga: str, permitidos: set[str], cargo_padrao: str = "") -> str | None:
    """Cargo da vaga limpo (sem senioridade, local, códigos e empresa) para o título do CV, ou None.

    Só é aceito se for um cargo de desenvolvimento e se toda tecnologia citada nele estiver em `permitidos`
    (canônicos do candidato, com implicações): "Desenvolvedor Backend Python" não vira título de quem não
    tem Python."""
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}", " ", titulo_vaga or "")
    partes = [p for p in re.split(r"\s+[-–—|@:/]\s+|\s*\|\s*|\s+na\s+|\s+at\s+|\s+em\s+", t) if p.strip()]
    papel = next((p for p in partes if _PAPEL.search(p)), None)
    if not papel:
        return None
    papel = _RUIDO_TITULO.sub(" ", papel)
    papel = re.sub(r"(?:(?<=\s)|^)[/&](?=\s|$)", " ", papel)  # sobra de "Pleno/Sênior", "Jr & Pleno"
    papel = re.sub(r"^\s*[-–—,./&]+|[-–—,./&]+\s*$", "", re.sub(r"\s+", " ", papel)).strip()
    if cargo_padrao.lower().startswith("desenvolvedor") and re.match(r"pessoa\s+desenvolvedora", papel, re.I):
        papel = re.sub(r"^pessoa\s+desenvolvedora", "Desenvolvedor", papel, flags=re.I)
    if not 5 <= len(papel) <= MAX_TITULO or not re.search(r"[a-zà-ú]", papel, re.I):
        return None
    if any(c not in permitidos for c in taxonomia.encontrar(papel)):
        return None
    for palavra in re.findall(r"[\w.#+-]+", taxonomia.norm(papel)):
        if palavra not in _PALAVRAS_CARGO and not taxonomia.encontrar(palavra):
            return None
    return papel[0].upper() + papel[1:]


def _contem_palavra(texto_norm: str, termo_norm: str) -> bool:
    """O termo aparece como palavra inteira (como numa busca de ATS), com texto e termo já normalizados."""
    return bool(re.search(rf"(?<![\w+#]){re.escape(termo_norm)}(?![\w+#])", texto_norm))


def grafia_da_vaga(nome_skill: str, canonicos_skill: set[str], termos_vaga: list[str]) -> str | None:
    """Grafia que a vaga usa para esta skill quando difere da do CV (ex.: skill "PostgreSQL", vaga "Postgres"),
    para escrever "PostgreSQL (Postgres)" e casar com buscas literais. None se já casa ou não é citada."""
    base = taxonomia.norm(nome_skill)
    for termo in termos_vaga:
        termo = re.sub(r"\s+", " ", str(termo)).strip()
        if not termo or len(termo) > MAX_GRAFIA:
            continue
        canon = set(taxonomia.encontrar(termo))
        # o termo tem que ser só esta tecnologia (não "Node.js e Express" nem "experiência com X")
        if not canon or canon - canonicos_skill or len(termo.split()) > 3:
            continue
        if _contem_palavra(base, taxonomia.norm(termo)):
            continue  # "Node" já casa com "Node.js"; "Postgres" não casa com "PostgreSQL" numa busca por palavra
        return termo
    return None


def texto_do_cv(conteudo) -> str:
    """Todo o texto que o ATS vai extrair do CV (sem contato)."""
    partes = [conteudo.titulo]
    for e in conteudo.experiencias:
        partes += [e.cargo, *(b.texto for b in e.bullets), ", ".join(e.tecnologias)]
    for g in conteudo.skills:
        partes += g.itens
    for f in conteudo.formacao:
        partes += [str(f.get("curso", "")), str(f.get("detalhes", ""))]
    partes += conteudo.certificacoes
    return "\n".join(partes)


def cobertura(conteudo, obrigatorios: list[str], desejaveis: list[str]) -> dict:
    """Quais requisitos da vaga aparecem no texto do CV: literal (como a vaga escreve) ou só por sinônimo.

    `literal` é o que passa até em busca booleana; `sinonimo` só em ATS semântico; `ausentes` são o que o
    candidato não tem (ou não está no CV) e só um humano decide."""
    texto = texto_do_cv(conteudo)
    t_norm = taxonomia.norm(texto)
    no_cv = taxonomia.com_implicacoes(set(taxonomia.encontrar(texto)))
    res = {"literal": [], "sinonimo": [], "ausentes": [], "obrigatorios_ausentes": []}
    vistos: set[str] = set()
    for termo, obrigatorio in [*((o, True) for o in obrigatorios), *((d, False) for d in desejaveis)]:
        termo = re.sub(r"\s+", " ", str(termo)).strip()
        chave = taxonomia.norm(termo)
        if not termo or chave in vistos:
            continue
        vistos.add(chave)
        canon = set(taxonomia.encontrar(termo))
        if _contem_palavra(t_norm, chave):
            res["literal"].append(termo)
        elif canon and canon <= no_cv:
            res["sinonimo"].append(termo)
        else:
            res["ausentes"].append(termo)
            if obrigatorio:
                res["obrigatorios_ausentes"].append(termo)
    total = len(res["literal"]) + len(res["sinonimo"]) + len(res["ausentes"])
    res["percentual"] = round(100 * (len(res["literal"]) + len(res["sinonimo"])) / total) if total else 100
    return res


def resumo_cobertura(c: dict) -> str:
    total = len(c["literal"]) + len(c["sinonimo"]) + len(c["ausentes"])
    txt = f"cobertura ATS {c['percentual']}% ({len(c['literal']) + len(c['sinonimo'])}/{total} requisitos)"
    if c["ausentes"]:
        txt += f"; fora do CV: {', '.join(c['ausentes'][:8])}"
    return txt
