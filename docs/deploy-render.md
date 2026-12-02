# Deploy na Render (apresentação)

Guia para publicar o GenomAI na **Render** usando o plano gratuito, sem cartão de
crédito. São dois serviços criados de uma vez pelo [render.yaml](../render.yaml):

| Serviço | Tipo | URL esperada |
|---|---|---|
| `genomai-demo-api` | Web Service (Python/uvicorn) | `https://genomai-demo-api.onrender.com` |
| `genomai-demo-web` | Static Site (build do Vite) | `https://genomai-demo-web.onrender.com` |

O banco continua no Supabase — a Render hospeda apenas a API e o frontend.

> **Antes de tudo:** o [render.yaml](../render.yaml) precisa estar commitado na
> branch `master` do repositório no GitHub. A Render lê esse arquivo de lá.

---

## 1. Criar o Blueprint

1. Entre em <https://dashboard.render.com> e conecte sua conta do GitHub.
2. **New → Blueprint**.
3. Selecione o repositório `genomia`.
4. A Render mostra os dois serviços já configurados e **pede os 4 segredos**
   marcados com `sync: false`. Cole exatamente os valores do seu `.env`:
   - `DATABASE_URL`
   - `APP_DATABASE_URL`
   - `WRITE_DATABASE_URL`
   - `GROQ_API_KEY`
5. Clique em **Apply** / **Create**.

O build leva de 3 a 5 minutos (o primeiro é o mais lento).

> Os segredos ficam só no cofre da Render. Não vão para o Git e não aparecem
> nos logs.

---

## 2. Conferir as URLs

Se os nomes `genomai-demo-api` / `genomai-demo-web` estiverem livres, as URLs
serão exatamente as da tabela acima. **Se a Render acrescentar um sufixo**
(porque o nome já existia), o subdomínio muda e é preciso ajustar 2 pontos:

| Onde | Variável | O que colocar |
|---|---|---|
| API (`genomai-demo-api`) | `CORS_ORIGINS` | `["https://<url-real-do-static>"]` |
| Static (`genomai-demo-web`) | `VITE_API_URL` | `https://<url-real-da-api>` |

Depois de alterar, faça **Manual Deploy → Clear build cache & deploy** nos dois.
No static site isso é obrigatório, porque o Vite embute a URL no bundle.

### Teste rápido

```bash
# A API deve responder com status ok
curl https://genomai-demo-api.onrender.com/health

# O frontend deve abrir e listar as tabelas reais do Supabase
# https://genomai-demo-web.onrender.com
```

Também vale abrir `/docs` pela API e trocar a persona no seletor do frontend.

---

## 3. No dia da apresentação

O plano Free **dorme depois de 15 minutos sem tráfego** e leva **~1 minuto** para
acordar. Para não pegar esse atraso na frente da banca:

1. **2 minutos antes**, abra `https://genomai-demo-api.onrender.com/health` em
   outra aba e espere responder `{"status":"ok",...}`.
2. Deixe a aba do frontend aberta.
3. Se aparecer "Application failed to respond" após uma pausa longa, recarregue
   e espere ~1 minuto: é o spin-up, não é erro.

Opcional: crie um monitor gratuito em <https://cron-job.org> batendo no
`/health` a cada 10 minutos durante a semana da apresentação.

---

## 4. Depois da apresentação

1. No dashboard da Render: **Settings → Suspend** (ou **Delete**) nos dois
   serviços.
2. Revogue a chave da Groq em <https://console.groq.com/keys>.
3. Opcional: troque as senhas das roles do Supabase, já que elas circularam em
   texto plano no `.env` local.

---

## Troubleshooting

| Sintoma | Causa provável | Solução |
|---|---|---|
| "Application failed to respond" | serviço dormindo ou ainda subindo | espere ~1 min e recarregue |
| Frontend carrega, mas tudo dá erro de rede | `VITE_API_URL` não existia no build | defina a variável e faça *Clear build cache & deploy* |
| Erro de CORS no console | `CORS_ORIGINS` diferente da URL real do site | ajuste a variável e redeploy a API |
| Build Python falha em `psycopg` | versão de Python sem wheel | confira `PYTHON_VERSION` (`3.14.10`) |
| Startup falha com "Permissões do PostgreSQL não são somente leitura" | `DATABASE_URL` com role errada | use a role `genomia_reader_app` |
| 503 `database_unavailable` | Supabase pausado ou URL inválida | teste a conexão localmente com `python -m scripts.check_read_only` |

Logs completos: no serviço, aba **Logs**.

---

## Limites do plano Free (para não ter surpresa)

- 512 MB de RAM e 0,1 CPU por instância.
- Dorme após 15 min sem requisições; volta em ~1 min.
- 750 horas de instância por mês (não estoura em uma apresentação).
- Disco efêmero: nada é salvo em arquivo local. Como o banco é o Supabase
  remoto, isso não afeta o projeto.
