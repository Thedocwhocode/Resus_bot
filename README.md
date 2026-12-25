# ResusBot 🏥

Bot Telegram para pesquisa de artigos científicos médicos com foco em ressuscitação e emergências.

O motor de busca é o **[Med-Search Gateway](https://github.com/Thedocwhocode/med-search-gateway)**: procura em literatura, diretrizes, documentos do Ministério da Saúde e blogs de emergência, lê o que achou e devolve trechos com nível de evidência. O bot interpreta a pergunta, apresenta as fontes e cuida de cache, créditos e métricas.

## Stack

| Camada | Tecnologia |
|---|---|
| Runtime | Python 3.12 |
| Web | FastAPI + uvicorn |
| Bot | python-telegram-bot v21 |
| LLM | AGNO 2 + Groq (`gpt-oss-120b`, interpreta a pergunta) + DeepSeek (`deepseek-flash`, aulas) |
| DB | SQLite + SQLAlchemy 2.0 async + Alembic |
| Cache | Redis 7 (sliding window + TTL) |
| Dashboard | FastAPI + Jinja2 + HTMX + Chart.js |
| Auth | HTTPBasic + bcrypt |
| Busca | Med-Search Gateway (self-hosted); Crossref + OpenAlex + Unpaywall para DOI exato |
| Deploy | Docker + Dokploy + Traefik v3 |
| CI/CD | GitHub Actions |

## Funcionalidades

- 🔍 **Pesquisa via Telegram** — `/search <query>` ou texto livre
- 🏅 **Nível de evidência** — cada fonte diz se é oficial, diretriz, literatura ou FOAMed, com alerta de retratação
- 📄 **Metadados científicos** — título, autores, DOI, journal, ano, citações e o trecho que responde
- 📥 **Links PDF gratuitos** — acesso aberto legal
- 📚 **Aulas com fonte** — `/study`, `/deep` e `/case`; sem fonte recuperada, não há aula. No `/case`, a busca recebe só o tema que o LLM identifica (sem tema, o pedido é recusado); o texto do caso vai para os LLMs (Groq e DeepSeek), então não inclua dados que identifiquem o paciente
- ⚡ **Cache inteligente** — resposta em <200ms para queries repetidas (Redis + SQLite fallback)
- 📊 **Dashboard de métricas** — taxa de uso, top usuários, top 10 assuntos, artigos mais pesquisados
- 🗄️ **Dataset para ML** — artigos catalogados por categoria (ressuscitação, sepse, cardiologia, etc.)
- 🔒 **Segurança** — rate limiting, sanitização anti-prompt-injection, HTTPS via Traefik

## Setup local

### Pré-requisitos
- Python 3.12+
- Docker e Docker Compose v2
- [uv](https://docs.astral.sh/uv/) (gerenciador de pacotes)

### 1. Clone e configure

```bash
git clone https://github.com/thedocwhocode/resus_bot.git
cd resus_bot
cp .env.example .env
```

Edite `.env` com seus tokens:
- `TELEGRAM_BOT_TOKEN` — obtenha no [@BotFather](https://t.me/BotFather)
- `GROQ_API_KEY` — [console.groq.com](https://console.groq.com)
- `DEEPSEEK_API_KEY` — só para `/study`, `/deep` e `/case`
- `MED_SEARCH_API_KEY` — invente uma com `openssl rand -hex 32`
- `OPENALEX_EMAIL` e `UNPAYWALL_EMAIL` — qualquer email válido

### 2. Instale dependências

```bash
uv sync --extra dev
```

### 3. Suba Redis + Med-Search

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d redis med-search
```

Com o bot fora do Docker, use no `.env`: `MED_SEARCH_BASE_URL=http://localhost:8001` e
`REDIS_URL=redis://localhost:6379/0`.

### 4. Inicie o bot (modo polling)

```bash
TELEGRAM_MODE=polling uv run uvicorn resusbot.main:app --reload
```

### 5. Teste

```bash
# Health check
curl http://localhost:8000/health

# Dashboard (senha definida no .env ou gerada abaixo)
curl -u admin:SENHA http://localhost:8000/dashboard
```

## Gerar hash de senha para o Dashboard

```bash
python -c "from passlib.hash import bcrypt; print(bcrypt.hash('sua_senha'))"
```

Cole o resultado em `DASHBOARD_PASSWORD_HASH` no `.env`.

## Testes

```bash
uv run pytest -q
```

## Deploy em produção (Dokploy + Traefik)

1. Configure domínio e aponte DNS para o servidor.
2. Certifique-se que a network `traefik_public` existe no Docker.
3. Defina `TELEGRAM_MODE=webhook` e `TELEGRAM_WEBHOOK_URL=https://seudominio.com/telegram/webhook` no `.env`.
4. Configure o Traefik com `certresolver=letsencrypt`.
5. Suba os serviços:
```bash
docker compose up -d
```
6. Registre o webhook no Telegram:
```bash
curl "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/setWebhook" \
  -d "url=https://seudominio.com/telegram/webhook/${TELEGRAM_WEBHOOK_SECRET}" \
  -d "secret_token=${TELEGRAM_WEBHOOK_SECRET}"
```

## Backup do banco de dados

```bash
# Executa manualmente
docker compose exec bot bash /app/scripts/backup_sqlite.sh

# Ou via cron (adicione ao crontab do host):
# 0 2 * * * docker compose -f /caminho/docker-compose.yml exec -T bot bash /app/scripts/backup_sqlite.sh
```

## Motor de busca (Med-Search Gateway)

```
pergunta → LLM acrescenta consultas em inglês médico → Med-Search → resposta montada por código
```

O LLM só **acrescenta** formulações: a pergunta original vai sempre junto e, se o LLM falhar, vai sozinha. Título, DOI,
link e trecho saem direto dos campos do gateway, sem passar por LLM. Consulta que é um DOI vai direto a Crossref,
OpenAlex e Unpaywall, porque o gateway busca por assunto, não por identificador.

| Situação | O que fazer |
|---|---|
| Gateway junto com o bot | `COMPOSE_PROFILES=med-search` (padrão). Reserve 4 GB de memória |
| Gateway em outro lugar | `COMPOSE_PROFILES=` vazio e `MED_SEARCH_BASE_URL` apontando para ele |
| Imagem privada no GHCR | `docker login ghcr.io` antes de subir |
| Índice local (StatPearls, bulas, Ministério da Saúde) | `docker compose exec med-search python scripts/indexar.py`, uma vez, com 5 GB livres. **Confira a licença antes de cobrar:** o StatPearls é CC BY-NC-ND (uso não comercial) e parte dos protocolos hospitalares também restringe uso com fins lucrativos; `--sem-statpearls` tira só o primeiro |

`GET /health` traz `med_search: true/false`. Resposta com fonte fora do ar vale 30 minutos no cache; queda do gateway não é
guardada nem cobrada.

## Estrutura do projeto

```
src/resusbot/
├── main.py              # FastAPI + lifespan
├── config.py            # Configurações (pydantic-settings)
├── telegram/            # Bot, handlers, middleware, formatters
├── llm.py               # Modelos (Groq, DeepSeek) e chamada estruturada
├── workflows/           # Pesquisa: interpretar → buscar → apresentar
├── study/               # Aulas: /study, /deep, /case
├── tools/               # Med-Search (busca) e DOI (Crossref, OpenAlex, Unpaywall)
├── db/                  # Models, session, repository (SQLAlchemy)
├── cache/               # Redis + fallback SQLite
├── services/            # research_service, dedup, category_classifier
├── dashboard/           # Rotas, auth, templates HTMX
├── security/            # Rate limit, sanitize
└── scripts/             # Seed de categorias
```

## SaaS — Sistema de créditos (opcional)

Versão hospedada (não auto-hospedada) com cobrança por crédito.

### Regra de cobrança "no sucesso"

Um crédito é consumido **apenas** se a busca retornar pelo menos 1 artigo COM link de PDF / open access confirmado. Erros, respostas vazias ou resultados apenas com metadata **não consomem crédito**.

Cache hits COM PDF **também consomem** (margem extra — custo Groq zero, lucro puro).

### Planos

| Plano | Créditos | Preço | R$/crédito | Validade |
|---|---|---|---|---|
| Gratuito | 10/mês | grátis | — | 30 dias (reseta) |
| Plantão | 50 | R$ 14,90 | R$ 0,30 | 60 dias |
| Residente | 150 | R$ 34,90 | R$ 0,23 | 60 dias |
| Especialista | 400 | R$ 79,90 | R$ 0,20 | 60 dias |
| Pesquisador | 1.200 | R$ 199,00 | R$ 0,17 | 60 dias |

Pagamento via **Mercado Pago** (PIX, cartão, boleto).

### Comandos Telegram (billing)

- `/saldo` — créditos disponíveis, plano atual, quota grátis
- `/planos` — lista planos com botões inline para assinar
- `/historico` — últimas 10 transações de crédito
- `/cancelar` — desativa renovação automática (mantém créditos até fim do período)

### Dashboard admin

Acesse `/dashboard/billing` para:
- MRR (Monthly Recurring Revenue)
- ARPU (receita média por usuário)
- Conversão free → pago
- Churn rate
- Custo Groq do período
- Lista de assinantes com filtros

### Setup do Mercado Pago

1. Crie aplicação em [https://www.mercadopago.com.br/developers](https://www.mercadopago.com.br/developers)
2. Copie o `Access Token` (sandbox: `TEST-...`, prod: `APP_USR-...`)
3. Configure `MP_ACCESS_TOKEN`, `MP_WEBHOOK_SECRET`, `MP_NOTIFICATION_URL` no `.env`
4. Registre a URL de webhook no painel MP: `https://seudominio.com/payments/webhook/mercadopago`
5. Em dev, use `ngrok http 8000` e registre a URL temporária

### Testar localmente

```bash
# Sandbox MP — cartão de teste: 5031 7557 3453 0604, CVV 123, val 11/30
APP_ENV=development uv run uvicorn resusbot.main:app --reload

# No Telegram:
/planos                     # ver opções
# clicar "Plantão"
# pagar com cartão teste → webhook chega → créditos liberados
/saldo                      # confirmar 50 créditos
/historico                  # ver transação de purchase
```

## Categorias de artigos (ML-ready)

| ID | Slug | Categoria |
|---|---|---|
| 1 | resuscitation | Ressuscitação |
| 2 | sepsis | Sepse / Choque Séptico |
| 3 | cardiology | Cardiologia |
| 4 | trauma | Trauma |
| 5 | neuro | Neurologia / Neurointensivismo |
| 6 | pediatrics | Pediatria / Neonatologia |
| 7 | airway | Via Aérea / Ventilação |
| 8 | toxicology | Toxicologia |
| 9 | other | Outros |

## Licença

MIT
