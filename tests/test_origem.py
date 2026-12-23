import pytest

from app.match.origem import vaga_internacional


@pytest.mark.parametrize("fonte, local, titulo, salario, idioma, esperado", [
    ("himalayas", "Brazil", "Desenvolvedor Fullstack", "", "en", False),  # inglês não basta
    ("himalayas", "Argentina, Brazil, Chile", "Full Stack Engineer", "", "en", True),
    ("himalayas", "", "Full Stack Developer", "", "en", True),
    ("himalayas", "Brazil", "Backend Engineer", "USD 45–60", "en", True),
    ("jobicy", "LATAM,  Canada,  USA", "GTM AI Engineer", "", "en", True),
    ("jobicy", "Anywhere", "Engineer", "", "en", True),
    ("jobicy", "Brazil", "Backend Engineer (Java, PIX)", "", "en", False),
    ("arbeitnow", "Homeoffice", "Data Engineer (m/f/d)", "", "en", True),
    ("weworkremotely", "Anywhere in the World", "AI Engineer", "", "en", True),
    ("ashby:supabase", "Remote, Global", "Container Engineer", "", "en", True),
    ("ashby:posthog", "Remote", "Engineer", "", "en", True),
    ("workable:zipdev", "Mexico, Colombia, Brazil, Argentina, Remote", "DevOps", "", "en", True),
    ("greenhouse:stone", "Remoto", "SOFTWARE ENGINEER .NET II", "", "en", False),
    ("greenhouse:ebanx", "Curitiba | On-site", "Security Engineer", "", "en", False),
    ("greenhouse:inter", "Belo Horizonte, MG", "DATA ENGINEER III", "", "en", False),
    ("greenhouse:x", "El Salvador", "Dev", "", "en", True),
    ("lever:jobgether", "Brazil, BR", "React + Python Engineer", "", "en", False),
    ("gupy", "Remoto", "Desenvolvedor .NET", "", "pt", False),
    ("programathor", "Remoto", "AI Engineer LLM (USD-based pay)", "", "pt", True),
    ("vagas.com", "Santiago / RS", "Programador", "", "pt", False),
    ("github:backend-br/vagas", "", "Back-end Developer", "", "en", False),
    ("manual", "", "Desenvolvedor(a) Backend", "", "pt", False),
    ("manual", "", "Jr. Web Developer", "", "en", True),
    ("manual", "Brasil, Remoto", "Software Engineer", "", "en", False),
])
def test_origem_da_vaga(fonte, local, titulo, salario, idioma, esperado):
    assert vaga_internacional(fonte, local, titulo, salario, idioma) is esperado
