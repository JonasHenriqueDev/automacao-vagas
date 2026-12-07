# automacao-vagas

> Encontra vagas de desenvolvimento recém-abertas, calcula o quanto cada uma combina com o meu currículo e gera um
> CV em PDF personalizado para a vaga, sem inventar nada. A candidatura continua sendo feita por mim.

**Python · FastAPI · SQLAlchemy/Alembic · SQLite · HTMX · LLMs (APIs compatíveis com OpenAI) · Typst · pytest**

Roda em produção numa VM pequena (Oracle Cloud Always Free, ~1 GB de RAM), atrás do Caddy, com systemd. Todo o
projeto foi desenvolvido com agentes de IA (Claude Code) no fluxo de código, revisão e testes.

## Telas

![Painel: vagas recém-abertas ordenadas pela compatibilidade com o currículo](docs/screenshots/automacao-vagas-painel.webp)
*Painel: vagas recém-abertas ordenadas pela compatibilidade com o currículo*

![Detalhe da vaga: requisitos atendidos e faltantes e as versões do CV gerado](docs/screenshots/automacao-vagas-vaga.webp)
*Detalhe da vaga: requisitos atendidos e faltantes e as versões do CV gerado*

## O que ele faz

```
coletores ─► filtro de idade ─► deduplicação ─► filtros eliminatórios ─► score ─► CV personalizado ─► Discord
(APIs, e-mail, scraping)        (URL e empresa+título)   (remoto, senioridade…)      (LLM + validação)
```

- **Coleta de várias fontes:** issues de repositórios de vagas no GitHub, e-mail (IMAP), Gupy, quadros
  de empresas (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Teamtailor, Recruitee e InHire), ProgramaThor, Vagas.com e APIs de vagas remotas (Remotive, RemoteOK, Jobicy,
  Himalayas, Arbeitnow, We Work Remotely). As fontes internacionais são opcionais e só ficam com vagas que aceitam
  quem mora no Brasil.
- **Só vagas novas:** guarda apenas vagas abertas há menos de 24 h (configurável), pela data de **criação**, e
  descarta duplicadas da mesma vaga vindas de fontes diferentes.
- **Match com o currículo:** uma taxonomia própria de tecnologias (nomes canônicos, sinônimos e implicações) é o
  vocabulário comum da extração de requisitos, do score ponderado e da checagem do CV.
- **CV personalizado sem invenção:** a LLM só seleciona, reordena e reescreve bullets do currículo mestre. Depois, um
  validador compara a saída com o mestre e descarta tecnologias, números ou skills que não estejam lá. Os anos de
  experiência vêm das datas, nunca da LLM. O PDF é gerado com Typst e tem links clicáveis.
- **Privacidade:** a LLM recebe o currículo anonimizado (sem nome, contatos e nomes de empresas). Um teste garante
  que nenhum dado pessoal entre no prompt, e o texto da vaga é tratado como dado não confiável, com varredura de
  instruções escondidas (prompt injection).
- **Rodízio de LLMs:** um ranking de provedores por tarefa. Erro 429 deixa o provedor em espera, 401/403 o desativa
  com alerta, e 5xx ou timeout fazem nova tentativa com espera crescente. Cada chamada fica registrada com provedor,
  modelo, status HTTP, duração, tokens e o erro completo. Se todos falharem, a vaga simplesmente espera a próxima
  rodada.
- **Painel web** (FastAPI + Jinja + HTMX, CSRF em todo POST e CSP sem script inline):
  - lista de vagas e candidaturas;
  - execução ao vivo com barra de progresso e log;
  - histórico de chamadas às LLMs;
  - edição do currículo mestre (com backup e itens ativos/inativos);
  - aba **Gerar CV**: cola-se a descrição de qualquer vaga e o sistema lista os requisitos que o currículo não
    cobre, pergunta "você tem conhecimento nisso?" e gera o CV.
- **Notificações** das vagas compatíveis no Discord.

## Rodando localmente

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"   # Linux: .venv/bin/pip
cp .env.example .env                    # preencha as chaves de LLM que tiver
cp config.example.yaml config.yaml      # opcional
cp data/curriculo_mestre.example.yaml data/curriculo_mestre.yaml
cp data/dados_pessoais.example.yaml   data/dados_pessoais.yaml
python -m app gerar-chave               # gera CHAVE_MESTRA e SEGREDO_SESSAO para o .env
python -m app criar-usuario             # usuário e senha do painel
python -m app servir                    # painel em http://127.0.0.1:8090 + agendador
```

Outros comandos: `rodar` (uma rodada agora), `listar` (vagas compatíveis no terminal), `agendar` (só o agendador)
e `cron`.

```bash
python -m pytest -q                     # testes (HTTP simulado, só dados fictícios)
```

## Configuração e dados

- Prioridade da configuração: valor salvo pelo painel (banco) > `config.yaml` > padrão. Os segredos ficam
  criptografados no banco (Fernet) ou no `.env`.
- `data/curriculo_mestre.yaml` e `data/dados_pessoais.yaml` ficam **fora do git**. O repositório traz apenas os
  arquivos `*.example.yaml`, com uma pessoa fictícia, que são também os usados pelos testes.

## LLMs: ia-gateway ou modo direto

Com `IA_GATEWAY_URL` e `IA_GATEWAY_TOKEN` no `.env`, as chamadas de LLM passam pelo
[ia-gateway](https://github.com/JonasHenriqueDev/ia-gateway), o serviço que faz o rodízio entre os
provedores para todos os apps (chaves, cooldown, limites e o painel ficam lá; `IA_GATEWAY_PAINEL` vira
um link na página Integrações). O validador das respostas continua aqui: se a saída não serve, o vagas
pede de novo sem aquele provedor. Cada tentativa continua gravada no histórico daqui. Sem as variáveis,
ou com `llm.modo: direto` no `config.yaml`, vale o rodízio direto (`app/llm/rodizio.py`).

## Estrutura

```
app/
├─ coletores/   uma classe por fonte de vagas
├─ match/       taxonomia, requisitos, filtros eliminatórios, score, segurança do texto da vaga
├─ llm/         cliente compatível com OpenAI + rodízio de provedores
├─ curriculo/   currículo mestre, personalização, validação anti-invenção, lacunas, render (Typst)
├─ painel/      FastAPI, templates Jinja, HTMX
└─ pipeline.py  coleta → processamento → notificação
migrations/     Alembic
deploy/         unit do systemd, bloco do Caddy e script de deploy
tests/          pytest
```

## Deploy

`deploy/deploy.sh` atualiza o código, instala dependências, aplica as migrações (Alembic) e reinicia o serviço. O
serviço roda como usuário dedicado, com limite de memória (`MemoryMax=250M`) e de CPU, atrás do Caddy com HTTPS.
