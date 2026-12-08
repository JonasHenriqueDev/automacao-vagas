"""Renderização do PDF com Typst. Usa o pacote `typst` (compilador embutido, sem binário externo);
se não estiver instalado, tenta o executável `typst` do PATH."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..match import taxonomia
from .mestre import Pessoais
from .personalizar import ConteudoCV

ROTULOS = {
    "pt": {"tecnologias": "Tecnologias", "experiencia": "Experiência profissional", "skills": "Competências técnicas",
           "formacao": "Formação acadêmica", "certificacoes": "Certificações", "idiomas": "Idiomas"},
    "en": {"tecnologias": "Technologies", "experiencia": "Professional experience", "skills": "Technical skills",
           "formacao": "Education", "certificacoes": "Certifications", "idiomas": "Languages"},
}


#: do layout normal ao mais compacto: fonte (pt), margens x/y (cm) e fator dos espaçamentos
NIVEIS_LAYOUT = [
    {"fonte": 10.0, "mx": 1.9, "my": 1.3, "esp": 1.0},
    {"fonte": 9.75, "mx": 1.7, "my": 1.15, "esp": 0.9},
    {"fonte": 9.5, "mx": 1.5, "my": 1.0, "esp": 0.8},
    {"fonte": 9.25, "mx": 1.4, "my": 0.9, "esp": 0.72},
    {"fonte": 9.0, "mx": 1.3, "my": 0.85, "esp": 0.65},
]
MAX_CORTES = 6  # bullets que podem sair para caber em uma página
MIN_BULLETS_EXP = 2


class ErroRender(RuntimeError):
    pass


def _url(valor: str) -> str:
    """Garante o esquema (https://) em links sem ele."""
    valor = valor.strip()
    return valor if re.match(r"^[a-z][a-z0-9+.-]*:", valor, re.I) else f"https://{valor}"


def _contatos(p: Pessoais, idioma: str = "pt") -> list[dict]:
    """Itens de contato; os que têm destino viram hiperlinks clicáveis no PDF (sem cor azul)."""
    itens: list[dict] = []
    if p.email:
        itens.append({"texto": p.email, "url": f"mailto:{p.email.strip()}"})
    if p.telefone:
        digitos = re.sub(r"\D", "", p.telefone)
        itens.append({"texto": p.telefone, "url": f"tel:{digitos}" if digitos else ""})
    if p.localizacao:
        local = re.sub(r"\bBrasil\b", "Brazil", p.localizacao) if idioma == "en" else p.localizacao
        itens.append({"texto": local, "url": ""})
    for l in p.links:
        if l.get("url"):
            itens.append({"texto": l["url"], "url": _url(l["url"])})
    return itens


def _dados_template(c: ConteudoCV, p: Pessoais) -> dict:
    contato = _contatos(p, c.idioma)
    return {
        "nome": p.nome,
        "titulo": c.titulo,
        "idioma": c.idioma,
        "contato": contato,
        "rotulos": ROTULOS.get(c.idioma, ROTULOS["pt"]),
        "experiencias": [e.model_dump() for e in c.experiencias],
        "skills": [g.model_dump() for g in c.skills],
        "formacao": c.formacao,
        "certificacoes": c.certificacoes,
        "idiomas": c.idiomas,
        "palavras_chave": list(dict.fromkeys(i for g in c.skills for i in g.itens))[:40],
    }


def _compilar(typ: Path, pdf: Path) -> None:
    try:
        import typst  # type: ignore

        typst.compile(str(typ), output=str(pdf))
        return
    except ImportError:
        pass
    exe = shutil.which("typst")
    if not exe:
        raise ErroRender("Typst não encontrado: instale o pacote Python `typst` ou o binário no PATH.")
    r = subprocess.run([exe, "compile", str(typ), str(pdf)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise ErroRender(r.stderr[-500:])


def _paginas(typ: Path, pdf: Path) -> int:
    """Total de páginas (metadado <paginas> do template); sem o pacote, conta no PDF."""
    try:
        import typst  # type: ignore

        return int(json.loads(typst.query(str(typ), "<paginas>", field="value", one=True)))
    except ImportError:
        return max(1, len(re.findall(rb"/Type\s*/Page(?!s)", pdf.read_bytes())))


def _cortar_um_bullet(c: ConteudoCV) -> str | None:
    """Tira o último bullet (o menos relevante) da experiência com mais bullets; empate: a mais antiga."""
    candidatas = [e for e in c.experiencias if len(e.bullets) > MIN_BULLETS_EXP]
    if not candidatas:
        return None
    alvo = max(reversed(candidatas), key=lambda e: len(e.bullets))
    return alvo.bullets.pop().origem


def validar_pdf(caminho: Path) -> None:
    dados = caminho.read_bytes()
    if not dados.startswith(b"%PDF") or b"%%EOF" not in dados[-1024:] or len(dados) < 2000:
        raise ErroRender("PDF gerado é inválido ou truncado.")


def slug(texto: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", taxonomia.sem_acento(texto).lower()).strip("-")[:40] or "vaga"


def renderizar(conteudo: ConteudoCV, pessoais: Pessoais, pasta_templates: Path, destino: Path,
               uma_pagina: bool = True) -> Path:
    """Gera o PDF em `destino` e o valida. Os arquivos temporários ficam fora da pasta de saída.

    uma_pagina=True: se passar de uma página, compacta o layout em níveis e, se ainda não couber, tira os
    bullets menos relevantes (até MAX_CORTES, deixando MIN_BULLETS_EXP por experiência; anotado em
    `conteudo.correcoes`). Se nada disso bastar, o CV é longo de verdade e sai no layout normal."""
    destino.parent.mkdir(parents=True, exist_ok=True)
    modelo = pasta_templates / "cv.typ"
    if not modelo.exists():
        raise ErroRender(f"Template não encontrado: {modelo}")
    with tempfile.TemporaryDirectory(prefix="cv_") as tmp:
        tmp_dir = Path(tmp)
        typ = tmp_dir / "cv.typ"
        shutil.copy(modelo, typ)
        saida = tmp_dir / "cv.pdf"

        def compilar(c: ConteudoCV, layout: dict) -> int:
            (tmp_dir / "dados.json").write_text(
                json.dumps({**_dados_template(c, pessoais), "layout": layout}, ensure_ascii=False), encoding="utf-8")
            try:
                _compilar(typ, saida)
                return _paginas(typ, saida)
            except ErroRender:
                raise
            except Exception as e:
                raise ErroRender(f"Falha ao compilar o Typst: {e}") from e

        if compilar(conteudo, NIVEIS_LAYOUT[0]) > 1 and uma_pagina:
            if not any(compilar(conteudo, layout) == 1 for layout in NIVEIS_LAYOUT[1:]):
                tentativa = conteudo.model_copy(deep=True)
                cortados: list[str] = []
                while len(cortados) < MAX_CORTES and (corte := _cortar_um_bullet(tentativa)):
                    cortados.append(corte)
                    if compilar(tentativa, NIVEIS_LAYOUT[-1]) == 1:
                        conteudo.experiencias = tentativa.experiencias
                        conteudo.correcoes.append(
                            f"para caber em uma página, saíram {len(cortados)} bullet(s): {', '.join(cortados)}")
                        break
                else:
                    compilar(conteudo, NIVEIS_LAYOUT[0])  # longo de verdade: duas páginas no layout normal
        validar_pdf(saida)
        shutil.move(str(saida), destino)
    return destino
