"""CV em inglês sem nada em português.

O mestre guarda os bullets só em português. A LLM reescreve em inglês os que escolhe, mas os bullets que voltam ao
texto original (reescrita recusada pela checagem anti-invenção) e os que completam cada experiência vêm do mestre,
em português. Aqui eles são traduzidos numa chamada só e passam pela mesma checagem (sem tecnologia nem número
novo); o que não tiver tradução válida sai do CV em vez de aparecer em português. Rótulos de categoria, nomes de
skills em português e locais vão por dicionário, sem LLM.
"""
from __future__ import annotations

import json
import re

from ..llm.fila import RodizioComFila
from ..llm.rodizio import Rodizio
from ..match import taxonomia
from .mestre import Mestre, Pessoais

#: categorias de skills do mestre -> inglês (chave normalizada por taxonomia.norm)
CATEGORIAS = {
    "back-end": "Back-end", "backend": "Back-end", "front-end": "Front-end", "frontend": "Front-end",
    "bancos e cache": "Databases & Caching", "bancos de dados": "Databases", "banco de dados": "Databases",
    "ferramentas": "Tools", "ia": "AI", "infra e devops": "Infrastructure & DevOps", "infra": "Infrastructure",
    "integracoes": "Integrations", "linguagens": "Languages", "mensageria": "Messaging", "mobile": "Mobile",
    "outras": "Other", "outros": "Other", "qualidade": "Quality", "metodologias": "Methodologies",
    "seguranca": "Security", "arquitetura": "Architecture", "pagamentos": "Payments", "cloud": "Cloud",
}

#: nomes de skills/tecnologias em português -> inglês
TERMOS = {
    "apis rest": "REST APIs", "api rest": "REST API", "arquitetura hexagonal": "Hexagonal Architecture",
    "idempotencia": "Idempotency", "testes": "Testing", "testes automatizados": "Automated testing",
    "qualidade de software": "Software Quality", "ia generativa": "Generative AI",
    "arquitetura de microsservicos": "Microservices Architecture", "microsservicos": "Microservices",
    "ferramentas de mensageria": "Messaging tools", "monitoramento": "Monitoring", "refatoracao": "Refactoring",
    "metodologias ageis": "Agile methodologies", "integracoes": "Integrations", "pagamentos": "Payments",
    "arquitetura limpa": "Clean Architecture", "modelagem de dados": "Data modeling",
    "levantamento de requisitos": "Requirements gathering", "multilocacao": "Multitenancy",
}

LOCAIS = {"remoto": "Remote", "home office": "Remote", "hibrido": "Hybrid", "presencial": "On-site"}

_PT_FORTE = re.compile(r"ção|ções|ão\b|ões\b|[ãõ]", re.I)
_PT_PALAVRAS = re.compile(
    r"\b(de|da|do|das|dos|com|para|pela|pelo|em|no|na|nos|nas|um|uma|e|ou|sistemas?|desenvolvimento|"
    r"integra[cç][aã]o|aplica[cç][oõ]es|usu[aá]rios|dados|testes|cria[cç][aã]o|implementa[cç][aã]o|"
    r"manuten[cç][aã]o|constru[cç][aã]o|atendendo|utilizando|incluindo|al[eé]m|mais)\b", re.I)


def parece_portugues(texto: str) -> bool:
    """Heurística para texto de bullet: acentos típicos do português ou 2+ palavras funcionais do português."""
    if _PT_FORTE.search(texto or ""):
        return True
    return len(_PT_PALAVRAS.findall(texto or "")) >= 2


def termo_en(texto: str) -> str:
    """'APIs REST (REST API)' -> 'REST APIs (REST API)': traduz o nome e o que vem entre parênteses (a grafia da
    vaga, que a extração pode devolver em português); um parêntese em português sem tradução sai."""
    m = re.match(r"^(.*?)(\s*\(.*\))?$", texto.strip())
    nome, resto = (m.group(1), m.group(2) or "") if m else (texto, "")
    final = TERMOS.get(taxonomia.norm(nome)) or nome
    for grupo in re.findall(r"\(([^()]*)\)", resto):
        grafia = TERMOS.get(taxonomia.norm(grupo)) or grupo
        # "Testes (Testing)" não vira "Testing (Testing)"
        if taxonomia.norm(grafia) != taxonomia.norm(final) and not parece_portugues(grafia):
            final += f" ({grafia})"
    return final


def aplicar_dicionario(conteudo, mestre: Mestre) -> None:
    """Rótulos, skills, tecnologias, locais e nomes de empresa (`empresa_en`) em inglês, sem LLM."""
    for g in conteudo.skills:
        g.categoria = CATEGORIAS.get(taxonomia.norm(g.categoria), g.categoria)
        g.itens = [termo_en(i) for i in g.itens]
    partes = [p.strip() for p in conteudo.titulo.split("|")]
    conteudo.titulo = " | ".join([partes[0], *(termo_en(p) for p in partes[1:])])
    for e in conteudo.experiencias:
        e.tecnologias = [termo_en(t) for t in e.tecnologias]
        e.local = LOCAIS.get(taxonomia.norm(e.local), e.local)
        origem = mestre.experiencia(e.id)
        if origem is not None and origem.empresa_en:
            e.empresa = origem.empresa_en


# ----------------------------- bullets via LLM -----------------------------
SISTEMA = (
    "Você traduz bullets de currículo do português para o inglês profissional de currículo (estilo conciso, "
    "verbo de ação no passado ou substantivo, sem pronomes). REGRA INEGOCIÁVEL: traduza fielmente, sem "
    "acrescentar nem remover fatos, tecnologias, números ou resultados; mantenha os nomes de tecnologias como "
    "estão. Responda SOMENTE com um objeto JSON válido."
)


def _mensagens(pendentes: dict[str, str]) -> list[dict]:
    pedido = (
        "Traduza cada bullet abaixo para o inglês. Devolva {\"traducoes\": {\"<id>\": \"<texto em inglês>\"}} "
        "com exatamente os mesmos ids.\n\n" + json.dumps(pendentes, ensure_ascii=False, indent=1)
    )
    return [{"role": "system", "content": SISTEMA}, {"role": "user", "content": pedido}]


def _json_traducoes(texto: str) -> dict[str, str]:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto.strip(), flags=re.I)
    try:
        dados = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise ValueError("resposta sem JSON")
        dados = json.loads(m.group(0))
    trad = dados.get("traducoes") if isinstance(dados, dict) else None
    if not isinstance(trad, dict) or not trad:
        raise ValueError("JSON sem o objeto 'traducoes'")
    return {str(k): str(v) for k, v in trad.items() if isinstance(v, str)}


def _motivo_invalida(original: str, traducao: str, permitidos: set[str], max_chars: int) -> str | None:
    from .personalizar import _numeros, _termos_ok  # import tardio: personalizar importa este módulo

    if not traducao or len(traducao) > max_chars:
        return "tradução vazia ou longa demais"
    if invalidos := _termos_ok(traducao, permitidos | set(taxonomia.encontrar(original))):
        return f"tecnologias novas na tradução: {', '.join(invalidos)}"
    if novos := _numeros(traducao) - _numeros(original):
        return f"números novos na tradução: {', '.join(sorted(novos))}"
    if parece_portugues(traducao):
        return "tradução ainda em português"
    return None


def traduzir_bullets(rodizio: Rodizio, conteudo, mestre: Mestre, pessoais: Pessoais) -> None:
    """Traduz os bullets que ainda estão em português; os sem tradução válida saem do CV (nunca em pt).

    Conta como português todo bullet com o texto original do mestre, mesmo que a heurística não o reconheça
    ("Monitoramento de logs"). A tradução nunca vai para a fila do Claude: um segundo pedido na fila, feito com a
    primeira resposta já em uso, fazia o CV pedido voltar para a fila sem fim.
    Levanta ProvedoresEsgotados como a personalização: o CV fica para depois em vez de sair misto."""
    from .personalizar import MAX_BULLET_CHARS, verificar_privacidade

    def em_portugues(exp_id: str, b) -> bool:
        origem = mestre.bullet(exp_id, b.origem)
        return parece_portugues(b.texto) or (origem is not None and b.texto == " ".join(origem.texto.split()))

    pendentes = {f"{e.id}#{i}": b.texto for e in conteudo.experiencias for i, b in enumerate(e.bullets)
                 if em_portugues(e.id, b)}
    if not pendentes:
        return
    mensagens = _mensagens(pendentes)
    verificar_privacidade(mensagens, pessoais, mestre)
    # proporcional ao texto: o Groq soma max_tokens ao limite por minuto (8000) e recusa pedidos folgados demais
    limite = min(6000, 1500 + sum(map(len, pendentes.values())) // 3)
    direto = rodizio.base if isinstance(rodizio, RodizioComFila) else rodizio
    _resp, traducoes = direto.executar("reescrita_cv", mensagens, json_mode=True, validador=_json_traducoes,
                                        temperatura=0.1, max_tokens=limite)
    for e in conteudo.experiencias:
        origem = mestre.experiencia(e.id)
        permitidos = taxonomia.com_implicacoes(mestre.canonicos_experiencia(origem)) if origem else set()
        finais = []
        for i, b in enumerate(e.bullets):
            chave = f"{e.id}#{i}"
            if chave not in pendentes:
                finais.append(b)
                continue
            texto = re.sub(r"\s+", " ", (traducoes or {}).get(chave, "")).strip()  # type: ignore[union-attr]
            motivo = _motivo_invalida(b.texto, texto, permitidos, MAX_BULLET_CHARS + 120)
            if motivo:
                conteudo.correcoes.append(f"{b.origem}: bullet em português removido do CV em inglês ({motivo})")
                continue
            b.texto = texto
            finais.append(b)
        e.bullets = finais
