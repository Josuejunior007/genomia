# Documentação Geral — GenomAI

> Documento consolidado do projeto. Explica **o que o GenomAI é**, **como ele
> funciona**, **como alterar/trocar o banco de dados** e **como trocar a IA**.
> Serve como fonte única de conteúdo para a equipe que vai formatar a
> documentação final no padrão desejado.

---

## 1. Visão geral

O **GenomAI** é uma aplicação web (backend **FastAPI** + frontend **React**) que
ajuda na **governança, documentação e qualidade estrutural** de um banco de dados
PostgreSQL/Supabase.

Ele faz, em resumo:

- **Catálogo** pesquisável de tabelas, colunas, tipos, chaves, índices e
  relacionamentos (com amostra de registros paginada, em modo somente leitura);
- **Análise estrutural** com regras determinísticas (tabela sem chave primária,
  coluna de relacionamento sem índice, etc.);
- **Análise com IA** usando **apenas metadados seguros** (nunca linhas, valores
  ou segredos);
- **Revisão humana**: criar, editar, aprovar, rejeitar ou aprovar parcialmente
  sugestões, com histórico versionado;
- **Aplicação controlada** de mudanças aprovadas (`CREATE INDEX` e `COMMENT ON`),
  com preview do SQL, permissão por persona e auditoria;
- **Auditoria e privacidade**: hash SHA-256 do payload enviado à IA e trilha de
  auditoria das aplicações.

### Princípio central de segurança

> A IA recebe **apenas metadados estruturais seguros**. Registros, valores de
> colunas, defaults e segredos **nunca** entram no payload enviado ao provedor.
> A IA também **nunca executa** mudanças no banco — ela apenas propõe. Quem
> aprova e quem aplica são pessoas identificadas por **persona**.

---

## 2. Arquitetura

### 2.1 Componentes

```mermaid
flowchart LR
    UI["Frontend React\n(navegador)"] -->|"HTTP + X-GenomAI-Persona"| API["FastAPI\nGenomAI"]
    API -->|"DATABASE_URL\nrole read-only"| DB[("PostgreSQL/Supabase\nschema analisado")]
    API -->|"APP_DATABASE_URL\nrole de escrita interna"| STORE[("Armazenamento GenomAI\nschema genomai_app")]
    API -->|"WRITE_DATABASE_URL\nopcional, role de DDL"| DB
    API -->|"metadados seguros\n(sem linhas/defaults)"| AI["Groq / outro provedor"]
    AI -->|"propostas JSON"| API
    API -->|"sugestões + auditoria"| STORE
```

O navegador **não abre conexão com o banco**. Ele fala somente HTTP com a API
FastAPI. Credenciais ficam apenas no servidor (`.env`/secret manager), nunca no
bundle do frontend.

### 2.2 As três conexões de banco

O projeto usa **três conexões conceitualmente separadas**, que nunca compartilham
engine, sessão ou credenciais:

| Variável | Papel | Role | Pode escrever? |
|---|---|---|---|
| `DATABASE_URL` | Banco **analisado** (catálogo, metadados, amostras) | `genomia_reader` (somente leitura) | Nunca |
| `APP_DATABASE_URL` | Banco **interno** do GenomAI (sugestões, revisões, auditorias) | `genomia_app_writer` | Sim, no schema interno |
| `WRITE_DATABASE_URL` | **Aplicar** mudanças aprovadas no banco analisado | role de DDL dedicada | Sim, apenas DDL permitido |

Essa separação resolve o problema de a IA "analisar o próprio armazenamento":
as tabelas internas ficam em outro schema (`genomai_app`) e ainda são excluídas
explicitamente da análise por `ANALYSIS_EXCLUDED_TABLES`.

### 2.3 Fluxo de dados resumido

```text
SchemaService (reflection) ──► SchemaSnapshot ──► build_safe_schema_context
   (remove tabelas internas)                        (allowlist + redação)
                                                          │
                                                          ▼
                                              assert_safe_payload (valida)
                                                          │
                                                          ▼
                                              provedor de IA (Groq/outro)
                                                          │
                                                          ▼
                                              propostas JSON ──► sugestões "pending"
                                                          │
                                                          ▼
                                              revisão humana (analista)
                                                          │
                                                          ▼
                                              aplicação controlada (desenvolvedor)
```

---

## 3. Stack tecnológica

| Camada | Tecnologia |
|---|---|
| Backend | Python 3.11+, FastAPI, SQLAlchemy 2.x, Pydantic 2.x, psycopg 3 |
| Cliente de IA | OpenAI SDK apontando para a **Groq** (base_url `https://api.groq.com/openai/v1`) |
| Frontend | React 18 + TypeScript + Vite (+ lucide-react) |
| Banco analisado | PostgreSQL / Supabase |
| Banco interno | PostgreSQL (produção) ou SQLite (desenvolvimento) |
| Infra local | Docker Compose (PostgreSQL 16) |

---

## 4. Como funciona (fluxos detalhados)

### 4.1 Catálogo e leitura de dados

1. `SchemaService` faz *reflection* do schema configurado em `DB_SCHEMA` (padrão
   `public`) usando o SQLAlchemy Inspector.
2. Tabelas em `ANALYSIS_EXCLUDED_TABLES` são descartadas **antes** de qualquer
   exposição (catálogo, métricas, IA ou dados).
3. A amostra de registros é opcional e paginada (`LIMIT`/`OFFSET`), ordenada pela
   chave primária quando existe. É **somente leitura** — nunca emite `INSERT`,
   `UPDATE` ou `DELETE`.

### 4.2 Análise determinística (sem IA)

`AdvisorService` aplica regras sobre o `SchemaSnapshot`:

- tabela **sem chave primária**;
- coluna de **FK sem índice** (não aparece como primeira coluna de um índice);
- referência a **tabela não encontrada** no snapshot;
- heurística de nome (`id` que não é PK).

O resultado é apenas texto/JSON. Nada é executado.

### 4.3 Análise com IA

1. O snapshot é convertido por `build_safe_schema_context` (camada de privacidade).
2. A **allowlist** remove tudo que não seja metadado estrutural.
3. Identificadores são limpos (e-mail, UUID, token, dígitos longos) e colunas
   sensíveis são marcadas (`sensitive` + categoria).
4. `assert_safe_payload` **falha** se aparecer chave proibida (`rows`, `default`,
   `values`, `password`, `secret`, `token`, `api_key`...) ou texto suspeito.
5. Um registro em `ai_metadata_audits` guarda o **hash SHA-256** e contagens
   (nunca o conteúdo do payload).
6. O payload seguro é enviado ao provedor com `response_format=json_schema`.
7. As propostas retornam como sugestões `pending` — **nunca aplicadas**.

O endpoint exige `AI_ENABLED=true` e `GROQ_API_KEY` definida. Se o provedor falhar
(timeout, limite, erro), nenhuma sugestão parcial é salva.

### 4.4 Revisão e edição (human-in-the-loop)

- A persona `analista` cria, edita e revisa sugestões.
- **Editar** gera uma linha imutável em `suggestion_revisions`, incrementa a
  versão e **reabre** a sugestão (`pending`), garantindo nova decisão humana.
- **Aprovar / rejeitar / aprovar parcialmente** só altera o estado — **não toca**
  no banco analisado.
- Uma sugestão já aplicada não pode ser editada nem re-revisada.

### 4.5 Aplicação controlada de mudanças

1. A persona `desenvolvedor`/`administrador` pede
   `GET /suggestions/{id}/apply-preview`.
2. O servidor valida tabela/coluna contra o snapshot atual e monta o SQL — ele
   **nunca** executa o `suggested_sql` candidato produzido pela IA.
3. Bloqueios são checados: sugestão deve estar `approved`, `DB_WRITE_ENABLED=true`,
   `WRITE_DATABASE_URL` configurada, e a conexão de escrita não pode ser igual à
   de leitura.
4. Suporta `index` (`CREATE INDEX`) e `documentation` (`COMMENT ON`, PostgreSQL).
5. `apply_logs` registra persona, SQL, sucesso/falha e duração. A sugestão ganha
   `applied_at`/`applied_by`.

---

## 5. Personas e permissões

A persona é enviada no cabeçalho `X-GenomAI-Persona`. O backend é a **barreira de
segurança**; esconder botões no frontend é apenas conveniência de UX.

| Capacidade | `leitor` | `analista` | `desenvolvedor` | `administrador` |
|---|---:|---:|---:|---:|
| `read` — catálogo, análise, sugestões, histórico | ✅ | ✅ | ✅ | ✅ |
| `suggest` — criar/editar sugestões | — | ✅ | ✅ | ✅ |
| `review` — aprovar/rejeitar/parcial | — | ✅ | ✅ | ✅ |
| `apply` — aplicar no banco | — | — | ✅ | ✅ |
| `audit` — consultar `apply-logs` | — | — | ✅ | ✅ |

- Valores aceitos: `leitor`, `analista`, `desenvolvedor`, `administrador`.
- Aliases: `viewer`, `analyst`, `developer`, `admin`, `data_analyst`, `dev`.
- Sem cabeçalho, vale `DEFAULT_PERSONA` (padrão `leitor`).
- Persona inválida → HTTP 400; capacidade ausente → HTTP 403.

> **Em produção**, o cabeçalho é só uma demonstração de governança. O próximo
> passo é substituir `get_persona` por uma validação de **JWT/OIDC**, mapeando o
> claim de role para a persona e mantendo a mesma matriz de capacidades.

---

## 6. Configuração (variáveis de ambiente)

Tabela completa (fonte: `app/core/config.py` e `.env.example`):

| Variável | Padrão | Descrição |
|---|---|---|
| `APP_NAME` | `GenomAI API` | Nome da aplicação. |
| `APP_ENV` | `development` | Ambiente. |
| `DATABASE_URL` | obrigatória | Banco analisado, role **somente leitura**. |
| `DB_SCHEMA` | `public` | Schema analisado. |
| `DB_READ_ONLY` | `true` | Indicador da aplicação (a garantia real é a role no PostgreSQL). |
| `APP_DATABASE_URL` | `sqlite:///./genomai_app.db` | Banco interno (sugestões/auditoria). Em produção: PostgreSQL. |
| `APP_DB_SCHEMA` | `genomai_app` | Schema interno (ignorado em SQLite). |
| `APP_DB_AUTO_CREATE` | `true` | Cria schema/tabelas no startup. Em produção prefira `false` após rodar o SQL. |
| `APP_STORE_REQUIRE_REMOTE` | `false` | Se `true`, recusa SQLite como armazenamento interno. |
| `ANALYSIS_EXCLUDED_TABLES` | `["suggestions",...]` | Tabelas que nunca entram na análise/IA. |
| `WRITE_DATABASE_URL` | vazio | Conexão de escrita dedicada (só para aplicar mudanças). |
| `DB_WRITE_ENABLED` | `false` | Habilita o endpoint de aplicação. |
| `DEFAULT_PERSONA` | `leitor` | Persona quando o cabeçalho não é enviado. |
| `AI_ENABLED` | `false` | Habilita a análise com IA. |
| `GROQ_API_KEY` | vazio | Chave do provedor; **nunca versionar**. |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Modelo usado. |
| `PRIVACY_MASK_SENSITIVE_IDENTIFIERS` | `false` | Pseudonimiza nomes de colunas sensíveis. |
| `PRIVACY_REDACT_DIGIT_RUNS` | `true` | Redige sequências de 6+ dígitos em identificadores. |
| `CORS_ORIGINS` | `["http://localhost:3000","http://localhost:5173"]` | Origens permitidas. |

---

## 7. Como alterar / trocar o banco de dados

### 7.1 Entenda primeiro qual conexão mexer

- Quer mudar o banco que o GenomAI **analisa**? → `DATABASE_URL` + `DB_SCHEMA`.
- Quer mudar onde ficam **sugestões/auditorias**? → `APP_DATABASE_URL` + `APP_DB_SCHEMA`.
- Quer habilitar **aplicação de mudanças**? → `WRITE_DATABASE_URL` + `DB_WRITE_ENABLED`.

### 7.2 Provisionar a role de leitura (banco analisado)

1. Conecte ao banco alvo como owner/admin.
2. Execute `scripts/provision_read_only_role.sql` com `psql`. Para outro schema,
   edite `target_schema` no início do script e ajuste `DB_SCHEMA`.
3. No Supabase, se não puder criar roles via `psql`, crie a role de login em
   **Database > Roles** e rode o restante do script.
4. Execute o `ALTER DEFAULT PRIVILEGES` como cada role que cria tabelas.
5. Garanta que a role não seja membro de outras roles (o script usa `NOINHERIT`).
6. Configure e valide:

```bash
python -m scripts.check_read_only
```

O backend executa a mesma validação no startup (`validate_read_only`) e **não
sobe** se a role puder escrever.

### 7.3 Configurar o armazenamento interno (sugestões/auditoria)

**Desenvolvimento (SQLite):** padrão `sqlite:///./genomai_app.db`, criado
automaticamente no startup.

**Produção (PostgreSQL):**

```bash
psql "$ADMIN_DATABASE_URL" -f scripts/app_store_postgres.sql
psql "$ADMIN_DATABASE_URL" -f scripts/provision_app_store_role.sql
```

```dotenv
APP_DATABASE_URL=postgresql+psycopg://genomia_app_writer:<senha>@<host>:5432/<db>?sslmode=require
APP_DB_SCHEMA=genomai_app
APP_DB_AUTO_CREATE=false
APP_STORE_REQUIRE_REMOTE=true
```

O startup valida o isolamento e falha se:
- `APP_DB_SCHEMA == DB_SCHEMA`;
- o banco interno e o analisado usarem a **mesma role**;
- `APP_STORE_REQUIRE_REMOTE=true` com SQLite.

### 7.4 Conexão de escrita (aplicar mudanças)

```dotenv
WRITE_DATABASE_URL=postgresql+psycopg://<role_ddl>:<senha>@<host>:5432/<db>?sslmode=require
DB_WRITE_ENABLED=true
```

Use uma role de DDL **dedicada**, diferente da role de leitura. O serviço só
executa `CREATE INDEX` e `COMMENT ON` gerados pelo servidor.

O PostgreSQL exige que a role seja **dona da tabela** para executar
`CREATE INDEX` (privilégios de DML não bastam: o erro é
`must be owner of table`). Verifique antes de habilitar:

```sql
-- execute conectado como a role de WRITE_DATABASE_URL
SELECT current_user AS role,
       has_schema_privilege(current_user, 'public', 'CREATE') AS pode_criar,
       pg_get_userbyid(c.relowner) AS dono_da_tabela
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname = 'app_atendimento_registro';
-- dono_da_tabela precisa ser igual a role.
```

Uma role dedicada só consegue aplicar DDL se receber a ownership das tabelas
(`ALTER TABLE ... OWNER TO <role_ddl>`). No Supabase, a alternativa mais simples
para testar é usar a connection string da role `postgres` (owner do projeto) em
`WRITE_DATABASE_URL`, mantida apenas no `.env`/secret manager.

**Índices compostos:** `column_name` aceita uma lista separada por vírgulas
(`cd_canal, cd_status`). Se o campo estiver vazio e existir um `CREATE INDEX`
no SQL candidato, o servidor extrai as colunas dele, valida cada uma contra o
snapshot e avisa na prévia — o SQL executado continua sendo gerado pelo
servidor, nunca o texto bruto da IA.

### 7.5 Migrar sugestões legadas

```bash
# Prévia
python -m scripts.migrate_app_store --sqlite ./genomai_app.db --dry-run

# SQLite local -> PostgreSQL interno
python -m scripts.migrate_app_store --sqlite ./genomai_app.db

# public.suggestions do Supabase -> armazenamento interno
python -m scripts.migrate_app_store --postgres-url "$DATABASE_URL" --dry-run
```

### 7.6 Trocar o SGBD (MySQL/MariaDB, SQL Server, Oracle)

O nome histórico do repositório é `mariadb_ai_manager`, mas a versão atual
**exige PostgreSQL** no banco analisado. Para portar, o que muda:

| Camada | O que ajustar |
|---|---|
| `app/db/permissions.py` | Validador read-only específico do SGBD (hoje usa catálogo `pg_*`). |
| `app/services/advisor_service.py` | Quoting do dialeto em vez de `"` fixo. |
| `app/services/change_apply_service.py` | DDL de comentário (`ALTER TABLE ... COMMENT`, `sp_addextendedproperty`, etc.); `CREATE INDEX` já é portável. |
| `app/services/schema_service.py` | Conferir FK/índices se o inspector divergir. |
| Armazenamento interno | Pode continuar em PostgreSQL; não precisa migrar para o mesmo SGBD do analisado. |

Mantenha a regra: **armazenamento interno sempre isolado do banco analisado** e
role read-only sempre **fail-closed**.

---

## 8. Como trocar a IA do projeto

### 8.1 Configuração atual

A IA padrão é a **Groq**, consumida pelo OpenAI SDK com `base_url` Groq. Os
parâmetros ficam em variáveis de ambiente:

```dotenv
AI_ENABLED=true
GROQ_API_KEY=...
GROQ_MODEL=openai/gpt-oss-20b
```

### 8.2 Contrato da integração

Toda a integração de IA se resume a uma classe com o método `analyze`:

```python
class MyProviderService:
    def analyze(
        self,
        safe_context: SafeSchemaContext | dict,   # payload seguro já pronto
        deterministic: AnalysisReport | dict,      # achados determinísticos
    ) -> GroqAnalysis:                             # { summary, suggestions[] }
        ...
```

O contrato está em `app/services/groq_advisor_service.py`
(`GroqAdvisorService`).

### 8.3 Passo a passo para trocar o provedor

1. **Crie** um novo serviço (ex.: `app/services/openai_advisor_service.py`)
   com o mesmo método `analyze(safe_context, deterministic)`.
2. **Reuse** a camada de privacidade (obrigatório):
   - `build_safe_schema_context` (a rota já faz);
   - `assert_safe_payload` **antes** de qualquer chamada de rede;
   - `sanitize_deterministic_report` para o relatório determinístico.
3. **Devolva** o mesmo formato: `summary` + lista de sugestões com `table`,
   `kind`, `column_name`, `description`, `confidence`, `evidence`,
   `risks_and_uncertainty`, `suggested_sql`.
4. **Registre** um `AiMetadataAudit` com hash/contagens (a rota já faz isso em
   `app/api/v1/endpoints/advisor.py`).
5. **Injete** o novo serviço no endpoint `ai-analyze`, no lugar de
   `GroqAdvisorService`.
6. **Adicione** variáveis de ambiente próprias (chave/modelo) em
   `app/core/config.py` e no `.env.example`, e trate erros do provedor
   (timeout, 429/503/504) como já é feito.

Para provedores que não suportam `json_schema` estrito, valide a saída com
Pydantic e descarte itens inválidos.

### 8.4 O que **não** fazer

- Não envie o `SchemaSnapshot` cru para o provedor.
- Não confie em `table`/`column_name` devolvidos pelo modelo (valide de novo).
- Não execute o `suggested_sql` da IA — ele é apenas informativo.
- Não deixe de chamar `assert_safe_payload` antes da rede.

---

## 9. Segurança e privacidade da IA

**Epico atendido:** garantir que dados pessoais/sensíveis não sejam enviados à IA.

### 9.1 O que a IA recebe (allowlist)

- `schema_name`, nome de tabelas, PK, FKs e índices;
- por coluna: `name`, `type`, `nullable`, `is_primary_key`, `sensitive`,
  `sensitivity_category`.

### 9.2 O que a IA **nunca** recebe

- linhas/registros, valores de coluna, `DEFAULT` (defaults);
- senhas, tokens, chaves ou hashes;
- tabelas internas do GenomAI;
- o nome do banco de dados.

### 9.3 Camadas de proteção (por código, não só por prompt)

1. **Allowlist** em `app/privacy/metadata.py` — campo novo só entra se adicionado
   explicitamente.
2. **Classificação de sensibilidade** por nome de coluna (cpf, email, senha,
   saúde, financeiro, biometria etc.).
3. **Redação de identificadores** — e-mail → `<email>`, UUID → `<uuid>`, token →
   `<token>`, JWT → `<jwt>`, 6+ dígitos → `<numeros>`, telefone → `<telefone>`.
4. **Pseudonimização opcional** (`PRIVACY_MASK_SENSITIVE_IDENTIFIERS=true`) — vira
   `coluna_sensivel_01` etc.
5. **Validação pré-rede** (`assert_safe_payload`) — falha em chave proibida ou
   string > 4000 chars.
6. **Auditoria sem duplicar dados** — grava só o hash SHA-256 + contagens em
   `ai_metadata_audits`.

### 9.4 Como verificar

```bash
# Payload exato que seria enviado (não chama a IA)
curl http://127.0.0.1:8000/api/v1/privacy/ai-payload | jq

# Política
curl http://127.0.0.1:8000/api/v1/privacy/policy | jq

# Testes
python -m pytest tests/test_privacy_metadata.py -q
```

No fluxo de análise, a resposta sempre traz `records_sent = 0` e
`defaults_sent = 0`.

---

## 10. Como rodar o projeto

### 10.1 Backend

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env            # edite DATABASE_URL e APP_DATABASE_URL
uvicorn app.main:app --reload
```

Swagger em `http://127.0.0.1:8000/docs`.

### 10.2 Frontend

```bash
cd frontend
npm install
npm run dev
```

Abra `http://localhost:5173`. A URL da API pode ser alterada em `frontend/.env`
com `VITE_API_URL`.

### 10.3 Docker Compose (banco local)

```bash
docker compose up -d
```

Sobe PostgreSQL 16 e cria, na primeira inicialização: schema de exemplo, role
`genomia_reader`, schema interno `genomai_app` e role `genomia_app_writer`.

### 10.4 Testes

```bash
python -m pytest -q
cd frontend && npm run build
```

---

## 11. Endpoints principais

| Método | Rota | Persona mínima | Para que serve |
|---|---|---|---|
| GET | `/health` | pública | Verifica conexão com o banco analisado. |
| GET | `/api/v1/schema` | pública | Estrutura do banco (sem tabelas internas). |
| GET | `/api/v1/catalog/tables` | pública | Lista/pesquisa tabelas. |
| GET | `/api/v1/catalog/tables/{name}` | pública | Detalha uma tabela. |
| GET | `/api/v1/catalog/tables/{name}/rows` | pública | Pagina registros (modo leitura). |
| GET | `/api/v1/catalog/tables/{name}/relationships` | pública | Relacionamentos (FKs). |
| GET | `/api/v1/advisor/analyze` | pública | Regras determinísticas. |
| POST | `/api/v1/advisor/ai-analyze` | `analista` | Analisa com IA e salva propostas. |
| GET | `/api/v1/dashboard/metrics` | `leitor` | Indicadores. |
| GET | `/api/v1/suggestions` | `leitor` | Lista sugestões. |
| POST | `/api/v1/suggestions` | `analista` | Cria sugestão. |
| PATCH | `/api/v1/suggestions/{id}` | `analista` | Edita e versiona. |
| POST | `/api/v1/suggestions/{id}/review` | `analista` | Aprova/rejeita/parcial. |
| GET | `/api/v1/suggestions/{id}/revisions` | `leitor` | Histórico. |
| GET | `/api/v1/suggestions/{id}/apply-preview` | `desenvolvedor` | SQL e bloqueios. |
| POST | `/api/v1/suggestions/{id}/apply` | `desenvolvedor` | Aplica mudança aprovada. |
| GET | `/api/v1/apply-logs` | `desenvolvedor` | Auditoria de aplicações. |
| GET | `/api/v1/personas` | `leitor` | Matriz de personas. |
| GET | `/api/v1/system/storage` | `leitor` | Diagnóstico de isolamento. |
| GET | `/api/v1/privacy/policy` | `leitor` | Política de privacidade da IA. |
| GET | `/api/v1/privacy/ai-payload` | `leitor` | Prévia do payload + SHA-256. |
| GET | `/api/v1/privacy/audits` | `leitor` | Histórico de envios (sem conteúdo). |

Referência completa: `docs/api-reference.md` e `docs/openapi.json`.

---

## 12. Estrutura de código (mapa)

```text
app/
  main.py                        criação da app, startup, health
  api/v1/endpoints/              rotas finas (HTTP, validação, persona)
  core/config.py                 configuração tipada (Settings)
  core/personas.py               matriz de capacidades e dependencies
  db/session.py                  engine do banco analisado (read-only)
  db/app_session.py              engine interno + migrações leves
  db/write_session.py            engine de escrita opcional
  db/permissions.py              validação fail-closed da role PostgreSQL
  models/                        sugestões, revisões, auditoria
  privacy/metadata.py            allowlist/redação/auditoria do payload de IA
  schemas/schema.py              contratos Pydantic / OpenAPI
  services/                      regras, reflection, leitura de linhas, aplicação
frontend/src/                    React (App.tsx, TableDrawer.tsx, api.ts)
scripts/                         SQL de provisionamento, migração, validação
docs/                            documentação
tests/                           unitários e de integração
```

### Papel dos principais serviços

| Arquivo | Responsabilidade |
|---|---|
| `services/schema_service.py` | Reflection de metadados + exclusão de tabelas internas. |
| `services/table_data_service.py` | Leitura read-only de linhas e relacionamentos. |
| `services/advisor_service.py` | Regras determinísticas de qualidade. |
| `services/groq_advisor_service.py` | Cliente Groq (recebe só payload seguro). |
| `services/change_apply_service.py` | Preview, aplicação e auditoria de mudanças. |

### Tabelas do banco interno (`genomai_app`)

| Tabela | Propósito |
|---|---|
| `suggestions` | Estado atual da proposta. |
| `suggestion_revisions` | Histórico imutável de edições. |
| `apply_logs` | Trilha de auditoria das aplicações. |
| `ai_metadata_audits` | Hash/contagens do payload enviado à IA (sem conteúdo). |

---

## 13. Scripts de apoio

| Script | Uso |
|---|---|
| `scripts/provision_read_only_role.sql` | Cria a role de leitura no banco analisado. |
| `scripts/provision_app_store_role.sql` | Cria a role de escrita do armazenamento interno. |
| `scripts/app_store_postgres.sql` | DDL do schema interno `genomai_app`. |
| `scripts/supabase_setup_app_store.sql` | Setup do armazenamento no Supabase. |
| `scripts/local_reader_role.sql` / `local_app_writer_role.sql` | Roles usadas pelo Docker Compose. |
| `scripts/init.sql` | Schema de exemplo (compatível PostgreSQL/MariaDB). |
| `scripts/migrate_app_store.py` | Migra sugestões legadas (SQLite/Supabase). |
| `scripts/check_read_only.py` | Valida a role read-only configurada. |
| `scripts/export_openapi.py` | Exporta o OpenAPI (`docs/openapi.json`). |

---

## 14. Limites atuais e próximos passos

- A persona é declarada por cabeçalho (demonstração). **Próximo passo de
  produção:** trocar por OIDC/JWT e manter a matriz de capacidades.
- A aplicação automática cobre `CREATE INDEX` e `COMMENT ON` (PostgreSQL); outros
  tipos de mudança seguem o fluxo de revisão + aplicação manual.
- O frontend não tem autenticação própria — ele só envia a persona; o backend
  sempre valida.
- O SQLite é adequado para desenvolvimento, não para produção (use
  `APP_STORE_REQUIRE_REMOTE=true`).
- A análise com IA depende da disponibilidade e dos limites do provedor.

---

## 15. Troubleshooting rápido

| Sintoma | Causa provável | Solução |
|---|---|---|
| Startup falha com "Permissões do PostgreSQL não são somente leitura" | `DATABASE_URL` com role admin ou com escrita | Use `genomia_reader` (`scripts/provision_read_only_role.sql`). |
| "Não foi possível criar o schema interno" | Role sem `CREATE SCHEMA` | Rode `app_store_postgres.sql` como admin e `APP_DB_AUTO_CREATE=false`. |
| "mesma role" no startup | `APP_DATABASE_URL` e `DATABASE_URL` usam a mesma role | Crie `genomia_app_writer`. |
| Botão **Aplicar no BD** desabilitado | persona ou `DB_WRITE_ENABLED` | Use desenvolvedor/admin e configure `WRITE_DATABASE_URL`. |
| IA desativada | `AI_ENABLED=false` ou sem chave | Configure no `.env`/secret manager. |
| Tabela interna aparecendo no catálogo | `ANALYSIS_EXCLUDED_TABLES` incompleto | Inclua o nome e reinicie. |
| Frontend não conecta | `VITE_API_URL`/CORS | Ajuste `frontend/.env` e `CORS_ORIGINS`. |

---

## Resumo em uma frase

> O GenomAI lê **metadados**, propõe mudanças e registra decisões; **quem aprova
> e quem aplica são pessoas identificadas por persona**, e a IA nunca recebe
> dados de linhas nem executa SQL.
