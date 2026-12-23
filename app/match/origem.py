"""Vaga internacional ou do Brasil? Calculado na hora (sem coluna no banco), para a regra valer também
para as vagas já coletadas.

O sinal principal é o local anunciado. O idioma quase não conta, porque empresa brasileira também anuncia em
inglês. Limite conhecido: empresa estrangeira que contrata só no Brasil ("Brazil") conta como vaga do Brasil.
"""
from __future__ import annotations

import re

from ..coletores.base import local_brasil

#: agregadores de fora: sem local que diga "Brasil", a vaga é internacional
FONTES_EXTERIOR = {"remotive", "remoteok", "jobicy", "himalayas", "arbeitnow", "weworkremotely"}
#: sites brasileiros: o local é sempre uma cidade daqui ou "Remoto"
FONTES_BRASIL = {"gupy", "programathor", "vagas.com"}

_FORA = re.compile(
    r"\b(?:worldwide|anywhere|global|everywhere|whole world|latam|latin america|south america|north america|"
    r"central america|am[eé]rica latina|americas|europe|europa|emea|apac|asia|africa|oceania|european union|"
    r"argentina|bol[ií]via|chile|col[oô]mbia|costa rica|cuba|ecuador|equador|el salvador|guatemala|honduras|"
    r"m[eé]xico|nicaragua|panam[aá]|paraguay|paraguai|peru|per[uú]|dominican republic|puerto rico|uruguay|uruguai|venezuela|"
    r"united states|estados unidos|canad[aá]|united kingdom|reino unido|england|scotland|ireland|irlanda|"
    r"portugal|spain|espanha|france|fran[cç]a|germany|deutschland|alemanha|italy|it[aá]lia|netherlands|holanda|"
    r"belgium|switzerland|austria|poland|pol[oô]nia|czechia|romania|bulgaria|serbia|croatia|hungary|ukraine|"
    r"greece|sweden|norway|denmark|finland|estonia|latvia|lithuania|turkey|israel|"
    r"united arab emirates|dubai|india|pakistan|bangladesh|philippines|indonesia|vietnam|thailand|malaysia|"
    r"singapore|japan|china|hong kong|taiwan|south korea|australia|new zealand|south africa|nigeria|kenya|egypt|"
    r"london|berlin|lisbon|lisboa|madrid|barcelona|amsterdam|new york|san francisco|toronto|buenos aires|bogot[aá]|"
    r"medell[ií]n|santiago)\b", re.I)
_FORA_SIGLA = re.compile(r"\b(?:USA?|UK|EU|UAE)\b|\bU\.S\.")  # só maiúsculas
_MOEDA = re.compile(r"\b(?:USD|EUR|GBP|CAD|AUD|CHF|INR)\b|US\$|€|£")
_REMOTO_GENERICO = re.compile(r"^\W*(?:(?:fully|100%)\s+)?(?:remote|home ?office|telecommute)?\W*$", re.I)


def vaga_internacional(fonte: str, local: str = "", titulo: str = "", salario: str = "", idioma: str = "") -> bool:
    """True se a vaga é de empresa/mercado de fora, inclusive remota aberta ao Brasil ou à LATAM."""
    fonte, local = (fonte or "").strip(), (local or "").strip()
    if _MOEDA.search(titulo or "") or _MOEDA.search(salario or ""):
        return True  # paga em moeda estrangeira
    if fonte in FONTES_BRASIL or fonte.startswith("github:"):
        return False
    if _FORA.search(local) or _FORA_SIGLA.search(local):
        return True  # cita outro país, região ou "global", mesmo que o Brasil esteja na lista
    if local_brasil(local):
        return False
    if fonte in FONTES_EXTERIOR:
        return True
    if ":" in fonte and not fonte.startswith("email:"):  # quadro de empresa: "Remote" é de fora, "Remoto" é daqui
        return bool(local) and bool(_REMOTO_GENERICO.match(local))
    # vaga colada à mão ou de e-mail sem local: só resta o idioma
    return not local and idioma == "en"
