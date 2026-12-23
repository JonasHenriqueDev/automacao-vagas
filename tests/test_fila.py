"""Fila do Claude: a rodada enfileira, a rotina responde pela API e a rodada seguinte usa a resposta."""
import json
import time
from datetime import timedelta

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import pipeline
from app.llm import fila
from app.db.models import CurriculoGerado, LlmChamada, TarefaFila, Vaga, agora_utc
from app.painel.app import criar_app
from tests.test_curriculo import saida_valida
from tests.test_pipeline import EXTRACAO, preparar, servidor_falso

TOKEN = "segredo-de-teste"
H = {"Authorization": f"Bearer {TOKEN}"}


def _sv(fabrica_servicos, monkeypatch, hosts=None):
    monkeypatch.setenv("FILA_TOKEN", TOKEN)
    return preparar(fabrica_servicos, monkeypatch, servidor_falso(chamadas=hosts))


def _responder_tudo(c: TestClient) -> list[str]:
    tarefas = c.get("/api/fila?limite=20", headers=H).json()["tarefas"]
    for t in tarefas:
        if t["tarefa"] == "extracao":
            go = "Kubernetes" in t["mensagens"][1]["content"]
            texto = json.dumps({**EXTRACAO, "obrigatorios": ["Go", "Kubernetes"], "desejaveis": []} if go else EXTRACAO)
        else:
            texto = json.dumps(saida_valida())
        r = c.post(f"/api/fila/{t['id']}", headers=H, json={"texto": texto, "modelo": "claude-teste"})
        assert r.status_code == 200, r.text
    return [t["tarefa"] for t in tarefas]


def test_fluxo_completo_pela_fila(fabrica_servicos, monkeypatch):
    hosts = []
    sv = _sv(fabrica_servicos, monkeypatch, hosts)
    c = TestClient(criar_app(sv, com_agendador=False))

    ex = pipeline.rodar(sv)  # coleta + enfileira as extrações; nenhuma LLM chamada
    assert not ex.erros, ex.erros
    assert not {"generativelanguage.googleapis.com", "api.groq.com"} & set(hosts)
    with sv.fabrica() as s:
        assert all(v.match is None for v in s.scalars(select(Vaga).where(Vaga.eliminada_motivo.is_(None))))
    assert _responder_tudo(c) == ["extracao", "extracao"]

    pipeline.rodar(sv, "fila", coletar=False)  # pontua com as respostas e enfileira o CV
    assert _responder_tudo(c) == ["reescrita_cv"]

    pipeline.rodar(sv, "fila", coletar=False)  # gera o PDF com a resposta do Claude
    with sv.fabrica() as s:
        cv = s.scalars(select(CurriculoGerado)).one()
        assert (cv.provedor_llm, cv.modelo_llm) == ("claude", "claude-teste")
        assert cv.vaga.match.modo == "llm" and cv.vaga.match.notificado
        assert {t.status for t in s.scalars(select(TarefaFila))} == {"usada"}
        assert s.scalars(select(LlmChamada).where(LlmChamada.provedor == "claude")).all()
    assert not {"generativelanguage.googleapis.com", "api.groq.com"} & set(hosts)
    assert c.get("/api/fila/estado", headers=H).json() == {"rodando": False, "pendentes": 0}


def test_api_exige_token_e_some_sem_ele(fabrica_servicos, monkeypatch):
    sv = preparar(fabrica_servicos, monkeypatch, servidor_falso())
    c = TestClient(criar_app(sv, com_agendador=False))
    assert c.get("/api/fila", headers=H).status_code == 404  # sem FILA_TOKEN no servidor
    monkeypatch.setenv("FILA_TOKEN", TOKEN)
    assert c.get("/api/fila").status_code == 401
    assert c.get("/api/fila", headers={"Authorization": "Bearer errado"}).status_code == 401
    assert c.post("/api/fila/processar", headers={"Authorization": "Bearer errado"}).status_code == 401
    assert c.get("/api/fila", headers=H).status_code == 200


def test_resposta_invalida_e_recusada_na_entrega(fabrica_servicos, monkeypatch):
    sv = _sv(fabrica_servicos, monkeypatch)
    c = TestClient(criar_app(sv, com_agendador=False))
    pipeline.rodar(sv)
    t = c.get("/api/fila", headers=H).json()["tarefas"][0]
    r = c.post(f"/api/fila/{t['id']}", headers=H, json={"texto": "não é json"})
    assert r.status_code == 422 and "inválida" in r.json()["detail"]
    assert c.post("/api/fila/99999", headers=H, json={"texto": "{}"}).status_code == 404
    ok = c.post(f"/api/fila/{t['id']}", headers=H, json={"texto": json.dumps(EXTRACAO)})
    assert ok.status_code == 200
    assert c.post(f"/api/fila/{t['id']}", headers=H, json={"texto": json.dumps(EXTRACAO)}).status_code == 422


def test_sem_resposta_no_prazo_usa_os_outros_provedores(fabrica_servicos, monkeypatch):
    hosts = []
    sv = _sv(fabrica_servicos, monkeypatch, hosts)
    pipeline.rodar(sv)
    with sv.fabrica() as s:  # a rotina não respondeu: os pedidos ficam velhos
        for t in s.scalars(select(TarefaFila)):
            t.criado_em = agora_utc() - timedelta(hours=10)
        s.commit()
    pipeline.rodar(sv, "fila", coletar=False)
    with sv.fabrica() as s:
        assert {t.status for t in s.scalars(select(TarefaFila)) if t.tarefa == "extracao"} == {"expirada"}
        assert any(v.match and v.match.modo == "llm" for v in s.scalars(select(Vaga)))
    assert "api.groq.com" in hosts  # extração pelo rodízio normal


def test_fluxo_interativo_nao_usa_a_fila(fabrica_servicos, monkeypatch):
    sv = _sv(fabrica_servicos, monkeypatch)
    assert sv.rodizio.ativa("extracao") is False  # fora de rodar(): o usuário está esperando
    vid, _ = pipeline.criar_vaga_manual(sv, "Dev Backend", "Acme", "", "Node.js, NestJS e PostgreSQL. Remoto.")
    pipeline.analisar_vaga_manual(sv, vid)
    with sv.fabrica() as s:
        assert s.scalars(select(TarefaFila)).all() == []


def test_processar_pela_api_roda_sem_coletar(fabrica_servicos, monkeypatch):
    hosts = []
    sv = _sv(fabrica_servicos, monkeypatch, hosts)
    c = TestClient(criar_app(sv, com_agendador=False))
    r = c.post("/api/fila/processar", headers=H)
    assert r.status_code == 200
    for _ in range(100):
        if not pipeline.TRAVA.locked():
            break
        time.sleep(0.05)
    assert "api.github.com" not in hosts  # sem coleta


# ----------------------------- botão "Gerar com o Claude" -----------------------------
def _sv_com_rotina(fabrica_servicos, monkeypatch, disparos):
    monkeypatch.setenv("FILA_TOKEN", TOKEN)
    monkeypatch.setenv("ROTINA_ID", "trig_teste")
    monkeypatch.setenv("ROTINA_TOKEN", "sk-ant-oat01-teste")
    base = servidor_falso()

    def h(req):
        if req.url.host == "api.anthropic.com":
            disparos.append((req.url.path, req.headers["authorization"], req.headers.get("anthropic-beta")))
            return httpx.Response(200, json={"claude_code_session_id": "s1", "claude_code_session_url": "u"})
        if req.url.host == "discord.com":
            disparos.append(("discord", json.loads(req.content)["content"], None))
        return base(req)

    return preparar(fabrica_servicos, monkeypatch, h)


def test_gerar_com_claude_enfileira_dispara_e_gera_quando_chega(fabrica_servicos, monkeypatch):
    disparos = []
    sv = _sv_com_rotina(fabrica_servicos, monkeypatch, disparos)
    c = TestClient(criar_app(sv, com_agendador=False))
    vid, _ = pipeline.criar_vaga_manual(sv, "Dev Backend", "Acme", "", "Node.js, NestJS, PostgreSQL e Stripe. Remoto, pleno. " * 3)
    pipeline.analisar_vaga_manual(sv, vid)  # extração na hora, pelos provedores de sempre

    gerado, msg = pipeline.gerar_cv_manual(sv, vid, com_claude=True)
    assert gerado and "pedido ao Claude" in msg
    assert disparos[0] == ("/v1/claude_code/routines/trig_teste/fire", "Bearer sk-ant-oat01-teste",
                           "experimental-cc-routine-2026-04-01")
    assert fila.aguardando_da_vaga(sv.fabrica, sv.config, vid) is not None
    with sv.fabrica() as s:
        assert s.get(Vaga, vid).curriculos == []

    assert _responder_tudo(c) == ["reescrita_cv"]
    pipeline.rodar(sv, "fila", coletar=False)
    with sv.fabrica() as s:
        cvs = s.get(Vaga, vid).curriculos
        assert len(cvs) == 1 and cvs[0].provedor_llm == "claude"
    assert fila.aguardando_da_vaga(sv.fabrica, sv.config, vid) is None
    assert any(d[0] == "discord" and "CV gerado pelo Claude" in d[1] for d in disparos)


def _pedir_cv_en(sv, c):
    vid, _ = pipeline.criar_vaga_manual(sv, "Backend Developer", "Acme", "",
                                        "Node.js, NestJS, PostgreSQL and Stripe. Remote, mid-level. " * 3, "en")
    pipeline.analisar_vaga_manual(sv, vid)
    with sv.fabrica() as s:
        s.get(Vaga, vid).idioma = "en"
        s.commit()
    pipeline.gerar_cv_manual(sv, vid, com_claude=True)
    assert _responder_tudo(c) == ["reescrita_cv"]
    return vid


def test_cv_em_ingles_pelo_claude_sai_de_primeira_e_traduzido(fabrica_servicos, monkeypatch):
    """Regressão: a tradução virava outro pedido na fila e o CV em inglês nunca ficava pronto."""
    from app.curriculo.traducao import parece_portugues
    sv = _sv_com_rotina(fabrica_servicos, monkeypatch, [])
    c = TestClient(criar_app(sv, com_agendador=False))
    vid = _pedir_cv_en(sv, c)
    pipeline.rodar(sv, "fila", coletar=False)
    with sv.fabrica() as s:
        cv, = s.get(Vaga, vid).curriculos
        conteudo = json.loads(cv.conteudo_json)
        assert cv.provedor_llm == "claude" and conteudo["idioma"] == "en"
        assert any("Delivered the work" in b["texto"] for e in conteudo["experiencias"] for b in e["bullets"])
        # mestre em pt: nenhum texto original do mestre pode ter sobrado
        originais = {" ".join(b.texto.split()) for e in sv.mestre().experiencias for b in e.bullets}
        assert not originais & {b["texto"] for e in conteudo["experiencias"] for b in e["bullets"]}
        assert {t.status for t in s.scalars(select(TarefaFila).where(TarefaFila.tarefa == "reescrita_cv"))} == {"usada"}


def test_sem_provedor_para_traduzir_a_resposta_do_claude_e_reaproveitada(fabrica_servicos, monkeypatch):
    from app.llm.rodizio import ProvedoresEsgotados
    sv = _sv_com_rotina(fabrica_servicos, monkeypatch, [])
    c = TestClient(criar_app(sv, com_agendador=False))
    vid = _pedir_cv_en(sv, c)

    def esgotado(*a, **k):
        raise ProvedoresEsgotados("sem cota")
    with monkeypatch.context() as m:
        m.setattr(sv.rodizio.base, "executar", esgotado)
        pipeline.rodar(sv, "fila", coletar=False)
    with sv.fabrica() as s:
        assert s.get(Vaga, vid).curriculos == []
    pipeline.rodar(sv, "fila", coletar=False)
    with sv.fabrica() as s:
        cv, = s.get(Vaga, vid).curriculos
        assert cv.provedor_llm == "claude"


def test_sem_rotina_configurada_o_pedido_fica_para_a_proxima_execucao(fabrica_servicos, monkeypatch):
    sv = _sv(fabrica_servicos, monkeypatch)  # FILA_TOKEN sem ROTINA_ID/ROTINA_TOKEN
    vid, _ = pipeline.criar_vaga_manual(sv, "Dev Backend", "Acme", "", "Node.js, NestJS e PostgreSQL. Remoto. " * 4)
    gerado, msg = pipeline.gerar_cv_manual(sv, vid, com_claude=True)
    assert gerado and "próxima execução" in msg


def test_painel_mostra_botao_e_andamento(fabrica_servicos, monkeypatch):
    from app.painel.auth import definir_credenciais
    from tests.test_painel import SENHA, logar, token as csrf

    disparos = []
    sv = _sv_com_rotina(fabrica_servicos, monkeypatch, disparos)
    definir_credenciais(sv, "admin", SENHA)
    vid, _ = pipeline.criar_vaga_manual(sv, "Dev Backend", "Acme", "", "Node.js, NestJS e PostgreSQL. Remoto. " * 4)
    with TestClient(criar_app(sv, com_agendador=False), base_url="http://testserver") as c:
        logar(c)
        assert "Gerar com o Claude" in c.get(f"/gerar/{vid}").text
        pagina_vaga = c.get(f"/vaga/{vid}").text
        assert 'name="com_claude"' in pagina_vaga and f'action="/gerar/{vid}/gerar"' in pagina_vaga
        r = c.post(f"/gerar/{vid}/gerar", data={"csrf": csrf(c), "com_claude": "1"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/vaga/{vid}"
        pagina_vaga = c.get(f"/vaga/{vid}").text
        assert "CV sendo gerado pelo Claude" in pagina_vaga and 'name="com_claude"' not in pagina_vaga
        frag = c.get(f"/vaga/{vid}/claude")
        assert "every 10s" in frag.text and "HX-Refresh" not in frag.headers
        _responder_tudo(c)
        pipeline.rodar(sv, "fila", coletar=False)
        assert c.get(f"/vaga/{vid}/claude").headers.get("HX-Refresh") == "true"
