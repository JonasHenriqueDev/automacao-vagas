"""Quadros públicos de vagas por empresa: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Teamtailor,
Recruitee e InHire (APIs JSON/RSS abertas, sem login).

Cada quadro é uma fonte (`greenhouse:quintoandar`). Empresas globais publicam vagas do mundo todo, então a
localização decide: com "incluir vagas internacionais" desligado ficam só as do Brasil/LATAM; ligado, entram
também as sem restrição de país ("Remote", "Worldwide").
"""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx

from .. import registro
from .base import (USER_AGENT, VagaBruta, data_epoch, data_iso, elegivel_do_brasil, html_para_texto,
                   idade_horas, local_brasil)

PLATAFORMAS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "teamtailor", "recruitee", "inhire")


class _ColetorQuadro:
    plataforma = ""
    prefiltrar_titulo = True

    def __init__(self, quadro: str, internacional: bool = False, cliente: httpx.Client | None = None,
                 idade_maxima_horas: float | None = None):
        self.quadro = quadro
        self.nome = f"{self.plataforma}:{quadro}"
        self.internacional = False  # o quadro roda sempre; `incluir_internacional` só afina o filtro de local
        self.aceita_internacional = internacional
        self.idade_maxima = idade_maxima_horas
        self._cliente = cliente
        self.stats: dict[str, int] = {"lidas": 0, "fora_do_pais": 0, "antigas": 0, "paginas": 0}

    def _requisicao(self, url: str, params: dict | None = None, corpo: dict | None = None) -> httpx.Response:
        if self._cliente is None:
            self._cliente = httpx.Client(timeout=30, follow_redirects=True)
        cab = {"User-Agent": USER_AGENT}
        self.stats["paginas"] += 1
        if corpo is not None:
            return self._cliente.post(url, params=params or None, json=corpo, headers=cab)
        return self._cliente.get(url, params=params or None, headers=cab)

    def _baixar(self, url: str, corpo: dict | None = None, texto: bool = False, **params: str) -> object | None:
        r = self._requisicao(url, params, corpo)
        if r.status_code == 404:  # a empresa trocou/desativou o quadro: avisa no log, sem alarmar o Discord
            registro.log(f"{self.nome}: quadro não encontrado (404); confira o nome em Configurações.",
                         "aviso", "coleta")
            return None
        r.raise_for_status()
        return r.text if texto else r.json()

    def _passa(self, local: str, publicada) -> bool:
        self.stats["lidas"] += 1
        if not (local_brasil(local) or (self.aceita_internacional and elegivel_do_brasil(local))):
            self.stats["fora_do_pais"] += 1
            return False
        idade = idade_horas(publicada)
        if self.idade_maxima is not None and idade is not None and idade > self.idade_maxima:
            self.stats["antigas"] += 1
            return False
        return True

    def coletar(self) -> list[VagaBruta]:  # pragma: no cover - interface
        raise NotImplementedError


def _nome_empresa(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").title()


class ColetorGreenhouse(_ColetorQuadro):
    plataforma = "greenhouse"

    def coletar(self) -> list[VagaBruta]:
        dados = self._baixar(f"https://boards-api.greenhouse.io/v1/boards/{self.quadro}/jobs", content="true")
        vagas = []
        for j in (dados or {}).get("jobs", []):  # type: ignore[union-attr]
            local = (j.get("location") or {}).get("name", "")
            publicada = data_iso(j.get("first_published")) or data_iso(j.get("updated_at"))
            if not self._passa(local, publicada):
                continue
            vagas.append(VagaBruta(
                fonte=self.nome, url=j["absolute_url"], titulo=(j.get("title") or "").strip(),
                empresa=j.get("company_name") or _nome_empresa(self.quadro),
                descricao=html_para_texto(j.get("content", "")), local=local, data_publicacao=publicada,
                labels=[d["name"] for d in j.get("departments", []) if d.get("name")][:4],
                idioma=j.get("language") or ""))
        return vagas


class ColetorLever(_ColetorQuadro):
    plataforma = "lever"

    @staticmethod
    def _descricao(j: dict) -> str:
        partes = [j.get("descriptionPlain") or html_para_texto(j.get("description", ""))]
        for lista in j.get("lists", []):
            partes.append(f"{lista.get('text', '')}\n{html_para_texto(lista.get('content', ''))}")
        partes.append(j.get("additionalPlain") or html_para_texto(j.get("additional", "")))
        return "\n\n".join(p.strip() for p in partes if p and p.strip())

    def coletar(self) -> list[VagaBruta]:
        dados = self._baixar(f"https://api.lever.co/v0/postings/{self.quadro}", mode="json")
        vagas = []
        for j in dados or []:  # type: ignore[union-attr]
            cat = j.get("categories") or {}
            local = ", ".join([*(cat.get("allLocations") or [cat.get("location", "")]), j.get("country") or ""])
            publicada = data_epoch(j.get("createdAt"))
            if not self._passa(local, publicada):
                continue
            modelo = {"remote": "remoto", "hybrid": "hibrido", "on-site": "presencial"}.get(
                j.get("workplaceType", ""), "desconhecido")
            vagas.append(VagaBruta(
                fonte=self.nome, url=j["hostedUrl"], titulo=(j.get("text") or "").strip(),
                empresa=_nome_empresa(self.quadro), descricao=self._descricao(j), local=local,
                modelo_trabalho=modelo, data_publicacao=publicada,
                labels=[x for x in (cat.get("team"), cat.get("department"), cat.get("commitment")) if x]))
        return vagas


class ColetorAshby(_ColetorQuadro):
    plataforma = "ashby"

    def coletar(self) -> list[VagaBruta]:
        dados = self._baixar(f"https://api.ashbyhq.com/posting-api/job-board/{self.quadro}",
                             includeCompensation="true")
        vagas = []
        for j in (dados or {}).get("jobs", []):  # type: ignore[union-attr]
            if j.get("isListed") is False:
                continue
            local = ", ".join([j.get("location") or "",
                               *(s.get("location", "") for s in j.get("secondaryLocations", []))]).strip(", ")
            publicada = data_iso(j.get("publishedAt"))
            if not self._passa(local, publicada):
                continue
            modelo = {"remote": "remoto", "hybrid": "hibrido", "onsite": "presencial"}.get(
                str(j.get("workplaceType", "")).lower(), "remoto" if j.get("isRemote") else "desconhecido")
            vagas.append(VagaBruta(
                fonte=self.nome, url=j["jobUrl"], titulo=(j.get("title") or "").strip(),
                empresa=_nome_empresa(self.quadro),
                descricao=j.get("descriptionPlain") or html_para_texto(j.get("descriptionHtml", "")),
                local=local, modelo_trabalho=modelo, data_publicacao=publicada,
                salario=((j.get("compensation") or {}).get("compensationTierSummary") or ""),
                labels=[x for x in (j.get("department"), j.get("team"), j.get("employmentType")) if x]))
        return vagas


def _modelo(valor: object, mapa: dict[str, str], remoto: bool = False) -> str:
    return mapa.get(str(valor or "").lower(), "remoto" if remoto else "desconhecido")


def _juntar(*partes: object) -> str:
    """Junta trechos de local com vírgula, sem repetir ('Remote, Brazil' + 'Brazil' -> 'Remote, Brazil')."""
    vistos: list[str] = []
    for parte in partes:
        for p in str(parte or "").split(","):
            p = p.strip()
            if p and p.lower() not in (v.lower() for v in vistos):
                vistos.append(p)
    return ", ".join(vistos)


class ColetorSmartRecruiters(_ColetorQuadro):
    """API pública `/v1/companies/{empresa}/postings` (lista paginada, mais nova primeiro) + detalhe de cada
    vaga que passou no local e na idade (a descrição só vem no detalhe)."""
    plataforma = "smartrecruiters"
    MAX_PAGINAS = 5
    MAX_DETALHES = 25

    def coletar(self) -> list[VagaBruta]:
        base = f"https://api.smartrecruiters.com/v1/companies/{self.quadro}/postings"
        escolhidas: list[tuple[dict, str, object]] = []
        for pagina in range(self.MAX_PAGINAS):
            dados = self._baixar(base, limit="100", offset=str(pagina * 100))
            lista = (dados or {}).get("content") or []  # type: ignore[union-attr]
            for j in lista:
                loc = j.get("location") or {}
                pais = {"br": "Brazil"}.get(str(loc.get("country", "")).lower(), loc.get("country", ""))
                cheio = ", ".join(x.strip() for x in str(loc.get("fullLocation") or "").split(",") if x.strip())
                local = _juntar(cheio or _juntar(loc.get("city"), pais), "Remote" if loc.get("remote") else "")
                publicada = data_iso(j.get("releasedDate"))
                if self._passa(local, publicada):
                    escolhidas.append((j, local, publicada))
            total = int((dados or {}).get("totalFound") or 0)  # type: ignore[union-attr]
            if not lista or (pagina + 1) * 100 >= total:
                break
            ultima = data_iso(lista[-1].get("releasedDate"))
            if self.idade_maxima is not None and (idade_horas(ultima) or 0) > self.idade_maxima:
                break  # a lista vem da mais nova para a mais velha
        vagas = []
        for j, local, publicada in escolhidas[:self.MAX_DETALHES]:
            det = self._baixar(f"{base}/{j['id']}") or {}
            secoes = (det.get("jobAd") or {}).get("sections") or {}  # type: ignore[union-attr]
            descricao = "\n\n".join(
                f"{s.get('title', '')}\n{html_para_texto(s.get('text', ''))}".strip()
                for k in ("jobDescription", "qualifications", "additionalInformation", "companyDescription")
                if (s := secoes.get(k)) and s.get("text"))
            loc = j.get("location") or {}
            modelo = "remoto" if loc.get("remote") else "hibrido" if loc.get("hybrid") else "desconhecido"
            vagas.append(VagaBruta(
                fonte=self.nome,
                url=det.get("postingUrl") or f"https://jobs.smartrecruiters.com/{self.quadro}/{j['id']}",  # type: ignore[union-attr]
                titulo=(j.get("name") or "").strip(),
                empresa=(j.get("company") or {}).get("name") or _nome_empresa(self.quadro),
                descricao=descricao, local=local, modelo_trabalho=modelo, data_publicacao=publicada,
                descricao_completa=bool(descricao),  # idioma: o do anúncio costuma vir "en" mesmo em vaga em pt
                labels=[x for x in ((j.get("department") or {}).get("label"),
                                    (j.get("experienceLevel") or {}).get("label")) if x and x != "Not Applicable"]))
        return vagas


class ColetorWorkable(_ColetorQuadro):
    """`apply.workable.com/api/v3/accounts/{conta}/jobs` (POST, paginado por token) + detalhe v2 de cada vaga
    que passou. O Workable limita requisições: poucos detalhes por rodada e, num 429, a vaga fica só com o título."""
    plataforma = "workable"
    MAX_PAGINAS = 5
    MAX_DETALHES = 10

    def coletar(self) -> list[VagaBruta]:
        base = f"https://apply.workable.com/api/v3/accounts/{self.quadro}/jobs"
        escolhidas: list[tuple[dict, str, object]] = []
        corpo: dict = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        for _ in range(self.MAX_PAGINAS):
            dados = self._baixar(base, corpo=corpo) or {}
            for j in dados.get("results") or []:  # type: ignore[union-attr]
                locais = j.get("locations") or [j.get("location") or {}]
                local = _juntar(*(_juntar(l.get("city"), l.get("region"), l.get("country")) for l in locais),
                                "Remote" if j.get("remote") else "")
                publicada = data_iso(j.get("published"))
                if self._passa(local, publicada):
                    escolhidas.append((j, local, publicada))
            token = dados.get("nextPage")  # type: ignore[union-attr]
            if not token:
                break
            corpo = {**corpo, "token": token}
        vagas, bloqueado = [], False
        for i, (j, local, publicada) in enumerate(escolhidas):
            descricao = ""
            if not bloqueado and i < self.MAX_DETALHES:
                r = self._requisicao(f"https://apply.workable.com/api/v2/accounts/{self.quadro}/jobs/{j['shortcode']}")
                if r.status_code == 429:
                    bloqueado = True
                    registro.log(f"{self.nome}: limite de requisições do Workable; descrições ficam para depois.",
                                 "aviso", "coleta")
                elif r.status_code == 200:
                    det = r.json()
                    descricao = "\n\n".join(html_para_texto(det.get(k) or "")
                                             for k in ("description", "requirements", "benefits") if det.get(k))
            vagas.append(VagaBruta(
                fonte=self.nome, url=f"https://apply.workable.com/{self.quadro}/j/{j['shortcode']}/",
                titulo=(j.get("title") or "").strip(), empresa=_nome_empresa(self.quadro), descricao=descricao,
                local=local, data_publicacao=publicada, descricao_completa=bool(descricao),
                modelo_trabalho=_modelo(j.get("workplace"), {"remote": "remoto", "hybrid": "hibrido",
                                                              "on_site": "presencial"}, bool(j.get("remote"))),
                labels=list(j.get("department") or [])[:4], idioma=j.get("language") or ""))
        return vagas


_TT = "{https://teamtailor.com/locations}"


def _data_rfc822(texto: str | None):
    try:
        d = parsedate_to_datetime(texto or "")
    except (TypeError, ValueError):
        return None
    return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d


class ColetorTeamtailor(_ColetorQuadro):
    """RSS público `https://{conta}.teamtailor.com/jobs.rss` (descrição completa no próprio feed). A conta pode
    ter região no nome, como `empresa.na`."""
    plataforma = "teamtailor"

    def coletar(self) -> list[VagaBruta]:
        texto = self._baixar(f"https://{self.quadro}.teamtailor.com/jobs.rss", texto=True)
        if not texto:
            return []
        try:
            raiz = ET.fromstring(str(texto))
        except ET.ParseError as e:
            raise RuntimeError(f"{self.nome}: RSS inválido ({e})") from e
        empresa = (raiz.findtext("channel/title") or "").strip() or _nome_empresa(self.quadro.split(".")[0])
        vagas = []
        for item in raiz.iter("item"):
            remoto = (item.findtext("remoteStatus") or "").strip().lower()
            locais = [_juntar(l.findtext(f"{_TT}city"), l.findtext(f"{_TT}country") or l.findtext(f"{_TT}name"))
                      for l in item.iter(f"{_TT}location")]
            local = _juntar(*locais, "Remote" if remoto == "fully" else "")
            publicada = _data_rfc822(item.findtext("pubDate"))
            if not self._passa(local, publicada):
                continue
            depto = (item.findtext(f"{_TT}department") or "").strip()
            vagas.append(VagaBruta(
                fonte=self.nome, url=(item.findtext("link") or "").strip(),
                titulo=(item.findtext("title") or "").strip(), empresa=empresa,
                descricao=html_para_texto(item.findtext("description") or ""), local=local,
                modelo_trabalho=_modelo(remoto, {"fully": "remoto", "hybrid": "hibrido", "onsite": "presencial"}),
                data_publicacao=publicada, labels=[depto] if depto else []))
        return [v for v in vagas if v.url]


class ColetorRecruitee(_ColetorQuadro):
    """API pública `https://{conta}.recruitee.com/api/offers/` (descrição e requisitos completos)."""
    plataforma = "recruitee"

    def coletar(self) -> list[VagaBruta]:
        dados = self._baixar(f"https://{self.quadro}.recruitee.com/api/offers/")
        vagas = []
        for o in (dados or {}).get("offers", []):  # type: ignore[union-attr]
            if o.get("status") not in (None, "published"):
                continue
            local = _juntar(o.get("location"), o.get("city"), o.get("country"),
                            *(_juntar(l.get("city"), l.get("country")) for l in o.get("locations") or []))
            publicada = data_iso(str(o.get("published_at") or o.get("created_at") or "").replace(" UTC", "+00:00"))
            if not self._passa(local, publicada):
                continue
            modelo = ("remoto" if o.get("remote") else "hibrido" if o.get("hybrid")
                      else "presencial" if o.get("on_site") else "desconhecido")
            descricao = "\n\n".join(html_para_texto(o.get(k) or "") for k in ("description", "requirements")
                                     if o.get(k))
            vagas.append(VagaBruta(
                fonte=self.nome, url=o.get("careers_url") or f"https://{self.quadro}.recruitee.com/o/{o.get('slug')}",
                titulo=(o.get("title") or "").strip(), empresa=o.get("company_name") or _nome_empresa(self.quadro),
                descricao=descricao, local=local, modelo_trabalho=modelo, data_publicacao=publicada,
                salario=_salario_recruitee(o.get("salary")),
                labels=[x for x in (o.get("department"), o.get("employment_type_code")) if x]))
        return vagas


def _salario_recruitee(s: object) -> str:
    if not isinstance(s, dict) or not (s.get("min") or s.get("max")):
        return ""
    faixa = "–".join(str(x) for x in (s.get("min"), s.get("max")) if x)
    return " ".join(x for x in (s.get("currency") or "", faixa, s.get("period") or "") if x).strip()


#: título de vaga de tecnologia: o InHire não dá data na lista, então só essas ganham a chamada de detalhe
_TITULO_DEV = re.compile(r"desenvolv|developer|engenh|engineer|programad|software|full.?stack|back.?end|front.?end|"
                         r"dev|ti|tech|arquitet|sistemas", re.I)


def _slug(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-") or "vaga"


class ColetorInHire(_ColetorQuadro):
    """API pública do InHire (`api.inhire.app/job-posts/public/pages`, header `X-Tenant: <empresa>`). A lista não
    traz data nem descrição: só as vagas de tecnologia no Brasil ganham a chamada de detalhe (com `publishedAt`)."""
    plataforma = "inhire"
    MAX_DETALHES = 40
    API = "https://api.inhire.app/job-posts/public/pages"

    def _baixar_tenant(self, url: str) -> dict | None:
        if self._cliente is None:
            self._cliente = httpx.Client(timeout=30, follow_redirects=True)
        r = self._cliente.get(url, headers={"User-Agent": USER_AGENT, "X-Tenant": self.quadro})
        self.stats["paginas"] += 1
        if r.status_code in (403, 404):
            registro.log(f"{self.nome}: empresa não encontrada no InHire ({r.status_code}); confira o nome.",
                         "aviso", "coleta")
            return None
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _local(j: dict) -> str:
        local = str(j.get("location") or "").strip()
        brasil = not local or local == "BR" or local.endswith(", BR")
        return _juntar(local.removesuffix("BR").strip(", "), "Brasil" if brasil else local,
                       "Remoto" if j.get("workplaceType") == "Remote" else "")

    def coletar(self) -> list[VagaBruta]:
        dados = self._baixar_tenant(self.API) or {}
        empresa = dados.get("tenantName") or _nome_empresa(self.quadro)
        vagas, detalhes = [], 0
        for j in dados.get("jobsPage") or []:
            if j.get("status") not in (None, "published") or not _TITULO_DEV.search(j.get("displayName") or ""):
                continue
            if detalhes >= self.MAX_DETALHES:
                break
            detalhes += 1
            det = self._baixar_tenant(f"{self.API}/{j['jobId']}") or {}
            local = self._local({**j, **det})
            publicada = data_iso(det.get("publishedAt") or det.get("createdAt"))
            if not self._passa(local, publicada):
                continue
            titulo = (det.get("displayName") or j.get("displayName") or "").strip()
            vagas.append(VagaBruta(
                fonte=self.nome, url=f"https://{self.quadro}.inhire.app/vagas/{j['jobId']}/{_slug(titulo)}",
                titulo=titulo, empresa=empresa, descricao=html_para_texto(det.get("description") or ""),
                local=local, data_publicacao=publicada, descricao_completa=bool(det.get("description")),
                modelo_trabalho=_modelo(det.get("workplaceType") or j.get("workplaceType"),
                                        {"remote": "remoto", "hybrid": "hibrido", "on-site": "presencial"}),
                labels=list(det.get("contractType") or [])[:3]))
        return vagas


COLETORES = {"greenhouse": ColetorGreenhouse, "lever": ColetorLever, "ashby": ColetorAshby,
             "smartrecruiters": ColetorSmartRecruiters, "workable": ColetorWorkable,
             "teamtailor": ColetorTeamtailor, "recruitee": ColetorRecruitee, "inhire": ColetorInHire}


def parse_quadro(linha: str) -> tuple[str, str] | None:
    """'greenhouse:quintoandar' -> ('greenhouse', 'quintoandar'); None se inválido."""
    plataforma, _, quadro = linha.strip().partition(":")
    plataforma, quadro = plataforma.strip().lower(), quadro.strip()
    if plataforma not in COLETORES or not quadro or not all(c.isalnum() or c in "-_." for c in quadro):
        return None
    return plataforma, quadro
