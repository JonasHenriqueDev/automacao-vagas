from app.curriculo import ats
from app.curriculo.personalizar import validar_saida
from app.match import taxonomia
from tests.test_curriculo import saida_valida

PERMITIDOS = taxonomia.com_implicacoes({"node.js", "typescript", "php", "laravel", "react"})


def test_cargo_da_vaga_tira_senioridade_local_e_empresa():
    assert ats.cargo_da_vaga("[Remoto] Desenvolvedor Backend Pleno - Node.js | Acme", PERMITIDOS) == "Desenvolvedor Backend"
    assert ats.cargo_da_vaga("Desenvolvedor(a) Full Stack Sr. (PHP/Laravel)", PERMITIDOS) == "Desenvolvedor Full Stack"
    assert ats.cargo_da_vaga("Dev Backend Node.js na Acme", PERMITIDOS) == "Dev Backend Node.js"
    assert ats.cargo_da_vaga("Software Engineer II", PERMITIDOS) == "Software Engineer"
    assert ats.cargo_da_vaga("Desenvolvedor(a) Back-end Node.js Pleno/Sênior", PERMITIDOS) == "Desenvolvedor Back-end Node.js"
    assert ats.cargo_da_vaga("Dev Pleno/Sênior Backend", PERMITIDOS) == "Dev Backend"


def test_cargo_da_vaga_recusa_tecnologia_que_o_candidato_nao_tem_e_cargo_fora_da_area():
    assert ats.cargo_da_vaga("Desenvolvedor Backend Python Pleno", PERMITIDOS) is None
    assert ats.cargo_da_vaga("Gerente de Vendas", PERMITIDOS) is None
    assert ats.cargo_da_vaga("Engenheiro de Dados", PERMITIDOS) is None
    assert ats.cargo_da_vaga("Desenvolvedor Mobile", PERMITIDOS) is None
    assert ats.cargo_da_vaga("", PERMITIDOS) is None


def test_cargo_da_vaga_pessoa_desenvolvedora_vira_o_genero_do_cargo_alvo():
    assert ats.cargo_da_vaga("Pessoa Desenvolvedora Back-end Júnior", PERMITIDOS,
                             "Desenvolvedor de Software") == "Desenvolvedor Back-end"


def test_grafia_da_vaga_so_quando_difere_e_e_so_a_tecnologia():
    assert ats.grafia_da_vaga("Node.js", {"node.js"}, ["NodeJS"]) == "NodeJS"
    assert ats.grafia_da_vaga("Node.js", {"node.js"}, ["Node"]) is None  # "node" já está em "node.js"
    assert ats.grafia_da_vaga("Node.js", {"node.js"}, ["Node.js e Express"]) is None
    assert ats.grafia_da_vaga("Node.js", {"node.js"}, ["Python"]) is None
    assert ats.grafia_da_vaga("PostgreSQL", {"postgresql"}, ["Postgres"]) == "Postgres"


def test_titulo_espelha_o_cargo_da_vaga_e_skills_trazem_grafia_da_vaga(mestre):
    c = validar_saida(saida_valida(), mestre, "pt", relevantes=["NodeJS", "NestJS"],
                      titulo_vaga="Desenvolvedor Backend Pleno - Remoto")
    assert c.titulo.startswith("Desenvolvedor Backend | ")
    itens = [i for g in c.skills for i in g.itens]
    assert "Node.js (NodeJS)" in itens
    assert any(i.startswith("NestJS") for i in itens)  # requisito atendido entra mesmo sem a LLM escolher


def test_titulo_sem_vaga_compativel_usa_o_cargo_alvo(mestre):
    c = validar_saida(saida_valida(), mestre, "pt", titulo_vaga="Engenheiro de Dados Scala Sênior")
    assert c.titulo.startswith("Desenvolvedor de Software Full Stack | ")


def test_datas_em_formato_numerico_no_pt(mestre):
    c = validar_saida({}, mestre, "pt")
    atual = next(e for e in c.experiencias if e.id == "emp_a")
    assert atual.periodo == "02/2026 – Atual"


def test_cobertura_separa_literal_sinonimo_e_ausente(mestre):
    c = validar_saida(saida_valida(), mestre, "pt")
    cob = ats.cobertura(c, ["Stripe", "nodejs", "Kubernetes"], ["Stripe"])
    assert cob["literal"] == ["Stripe"]
    assert cob["sinonimo"] == ["nodejs"]
    assert cob["ausentes"] == cob["obrigatorios_ausentes"] == ["Kubernetes"]
    assert cob["percentual"] == 67
    assert "Kubernetes" in ats.resumo_cobertura(cob)
