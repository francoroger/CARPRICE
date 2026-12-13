# Arquitetura — CarPrice

Documento técnico de como o sistema funciona. Atualizado a cada alteração relevante
(ver [CHANGELOG.md](../CHANGELOG.md)).

## Visão geral

CarPrice acha o **melhor custo-benefício** em carros usados comparando **anúncios
idênticos** (mesma versão + ano), ajustando por quilometragem, com a **Tabela FIPE
oficial** como referência secundária. Tem duas experiências:

- **Busca** (ao vivo, tipo portal): entra em todos os portais na hora, traz os
  anúncios e ordena por preço. É consulta/navegação.
- **Ranking / Monitores**: análise de custo-benefício (score) e alertas automáticos.

```
┌────────────┐   /api    ┌─────────────────────────────┐   scraping   ┌──────────┐
│  Frontend  │ ────────▶ │  Backend FastAPI            │ ───────────▶ │ Portais  │
│ React+Vite │ ◀──────── │  (coleta, score, FIPE, API) │ ◀─────────── │ BR + FIPE│
│  (Netlify) │           │        (Render)             │              └──────────┘
└────────────┘           └─────────────┬───────────────┘
                                        │ SQLAlchemy
                                  ┌─────▼─────┐
                                  │ SQLite/PG │
                                  └───────────┘
```

## Backend (`/backend`, Python 3.12 / FastAPI)

### Coleta — motor de acesso em camadas (`app/collectors/`)
Cada portal é um **conector plugável** (`PortalConnector`) que só sabe montar a URL de
busca e **parsear** os anúncios. Quem busca é um **Fetcher** injetado, que encapsula o
nível de acesso:

| Nível | Como | Portais |
|---|---|---|
| 1 — HTTP | `httpx` + headers de navegador | CarroSP, Napista, Comprecar, iCarros, Localiza, Mobiauto |
| 2 — Sessão | httpx + cookies/token | (futuro: APIs de SPA) |
| 3 — Browser | Playwright + stealth | (futuro: iCarros filtrado, Webmotors) |
| 5 — Unblocker | API paga (anti-bot) | (futuro: Webmotors/OLX — PerimeterX) |

Os conectores **paginam** quando o portal permite: CarroSP `?page=N`, Napista
`?pn=N`. SSR via HTML (BeautifulSoup) ou via `__NEXT_DATA__` (Localiza, Mobiauto —
JSON estruturado já no HTML do servidor).

**Normalização** (`normalize.py`): `RawListing` → `vehicle_listings`, calculando
`grupo_chave` (versão + ano = "carros idênticos") e `hash_dedup`.

### Naming de marca/modelo (importante)
Cada fonte nomeia diferente. Normalizações:
- **Marca**: FIPE usa prefixo (`VW - VolksWagen`, `GM - Chevrolet`). `marca_canonica()`
  tira o prefixo → `Volkswagen`. Portais usam slug minúsculo (`volkswagen`,
  `mercedes-benz`); filtro compara sem espaço/acento.
- **Modelo**: portais usam o nome completo no slug (`grand-siena`, `t-cross`). A FIPE
  embute trim+versão. `familia_do_label` extrai o nome do modelo e `modelos_familias`
  faz **colapso por prefixo** (se existe "T-CROSS", então "T-CROSS COMFORTLINE" é
  *versão* dele, não modelo). Resultado: dropdown de Modelo só com modelos.

### Engine de Preço de Mercado (`app/services/scoring.py`) — v0.10
Responde "este carro está caro ou barato pro que ele é?". Calibrado em análise de
3.887 anúncios reais (dispersão ±11,5% dentro de modelo+ano; efeito km ≈ -0,4%/10k).
1. **Referência hierárquica** (1ª com ≥ `min_grupo` comparáveis):
   `VERSAO` (mediana da mesma versão+ano) → `MODELO` (mesmo modelo+ano) → `FIPE`.
2. **Ajuste por km**: referência corrigida pela km do carro vs a mediana do grupo
   (`alpha_km` por 10.000 km, teto `cap_km`). Sem faixas que fragmentam grupos.
3. `desconto = (preço_justo - preço) / preço_justo`; `score = desconto` (sem bônus
   escondido). `origem_score` carrega a transparência: "VERSAO:8" = 8 comparáveis.
4. Frontend traduz em rótulos (`src/score.js`): 🔥 Excelente negócio (≥10% abaixo),
   ▼ Bom preço (≥5%), Preço justo (±5%), ▲ Acima do mercado, ▲ Caro (>12% acima).
Cobertura medida: ~97% dos anúncios avaliados (antes ~50% ficava "sem referência").
Parâmetros em `settings` (editáveis no painel).

### FIPE oficial (`app/services/fipe.py`)
Consome a API interna oficial `veiculos.fipe.org.br/api/veiculos`
(tabela de referência → marcas → modelos → ano → valor), com cache. Matching exige a
palavra-nome do modelo e escolhe a geração que tem o ano do carro. Rate-limit tratado.

**Catálogo estático** (`data/fipe_modelos.json`): marcas + modelos + **anos-modelo de
cada versão** embutidos no repo (a FIPE bloqueia IP de datacenter como o Render).
Gerado por `gen_fipe_catalog.py`/`gen_fipe_fill.py` (marcas/modelos) e `gen_fipe_anos.py`
(anos por versão, via `ConsultarAnoModelo`), rodados de um IP residencial. `versoes()`
devolve `{codigo, nome, anos}` → o front cruza **ano ↔ versão** sem chamadas extras:
escolher o ano filtra as versões e escolher a versão restringe os anos.

### Fluxo da busca ao vivo (`app/services/scrape.buscar_ao_vivo`)
`normalizar_criterios` (marca FIPE→canônica, vazios fora) → cache-first (<30min) →
coleta paralela (ThreadPoolExecutor) → upsert no mercado → filtra pelos critérios →
score focado (FIPE fresca p/ grupos pequenos) → ordena (preço/desconto) → devolve.

### Varredura dos monitores (`run_active_monitors`)
**Mesmo pipeline da busca ao vivo**, por monitor: cada monitor ativo roda
`buscar_ao_vivo(criterios_json)` (paralelo + filtros server-side + cache-first +
score focado) e registra os matches novos acima do threshold (anti-spam por
MonitorMatch/Notification). Um monitor que falha é logado e pulado.

- **Agendador** (`services/scheduler.py`): tick a cada 15 min roda só os monitores
  **vencidos** (`ultima_exec_em + frequencia_min`, mín. 15 min) e **com dono** —
  monitores anônimos não existem mais. Job diário 04h: `limpeza()` tira do
  mercado anúncios não vistos há 60 dias e apaga logs com mais de 30 dias.
- **"Varrer agora"** (`POST /api/scrape/run`, exige login): roda já os monitores
  do usuário, ignorando a frequência.
- **E-mail-resumo** (`notifications.enviar_resumo`): UM e-mail HTML por monitor e
  varredura com todos os carros novos (foto, preço, % abaixo do mercado, link).

### Segurança
- Auth JWT (`deps.usuario_atual`); admin = e-mail em `ADMIN_EMAILS`
  (`deps.usuario_admin`) — protege `PUT /api/settings/score` e
  `PATCH /api/settings/portals/*`. `GET /api/auth/me` devolve `admin`.
- Rate limit em memória por IP (`app/ratelimit.py`): login 10/10 min,
  cadastro 5/h, busca 30/10 min (429 com tempo de espera).
- Monitores: CRUD só do próprio usuário; o DELETE limpa `notifications` e
  desvincula `scrape_logs` antes (FKs sem cascade no Postgres).
- `GET /api/health` executa `SELECT 1` — o keep-warm mantém o banco ativo (o
  Aiven free desliga serviços ociosos) e o JSON informa `banco: ok|indisponivel`.

### Resiliência (v0.15)
- **Banco fora ≠ site fora.** `POST /api/search` captura erro de banco e cai em
  `scrape.buscar_sem_banco`: coleta nos portais padrão (`seed.PORTAIS`), filtra,
  scoreia em memória (`_calcular`, sem FIPE) e devolve `portais[]` com
  `{"portal":"banco","status":"indisponivel"}` — o frontend mostra um aviso.
- Middleware `erros_em_json` (registrado antes do CORS, logo por dentro dele):
  erro de banco → 503 JSON; outro erro → 500 JSON — sempre com CORS.
- Acordado 24/7: auto-ping interno a cada 10 min em `RENDER_EXTERNAL_URL/api/health`
  (+ keep-warm do GitHub Actions como reforço). O health faz `SELECT 1`.
- Frontend (`api.js`): 3 tentativas em erro de rede (GET/busca), `err.status` p/
  distinguir 401 de 503; `auth.revalidar` só desloga em 401.

### API (`app/api/`)
`monitors` (CRUD), `listings` (rankeado), `settings` (score+portais), `ops`
(logs+varredura), `fipe` (cascata marca→modelo→versão), `localidades` (IBGE),
`search` (busca ao vivo).

### Modelo de dados (`app/models.py`)
`vehicle_listings` é o **mercado global** compartilhado; `monitor_matches` é o que se
notifica; `listing_scores`, `fipe_cache`, `scrape_logs`, `settings`, `portals`,
`monitors`, `notifications`.

## Frontend (`/frontend`, React + Vite + Tailwind)
Abas: **Busca** (cards com foto, filtros estilo portal, ordenação), **Ranking**
(tabela por score), **Monitores** (CRUD), **Configurações** (parâmetros + portais +
logs). Usa `/api` relativo (proxy do Vite em dev; redirect do Netlify em produção).
Responsivo (mobile-first).

## Deploy
Frontend → **Netlify** (estático + proxy `/api`). Backend → **Render** (FastAPI,
`render.yaml`). Detalhes e caveats no [README](../README.md#-deploy-netlify--render).

## Testes
`backend/tests/`: engine de score, parsing dos conectores (fixtures reais), matcher
FIPE. Rodar: `cd backend && python -m pytest`.

## Limitações conhecidas
- CarroSP: Cloudflare desafia IPs de data center (403 no Render/GitHub Actions);
  a Busca exibe os portais com `status` falha/erro em `portais[]` (inclusive no
  cache, via `_falhas_recentes`).
- iCarros/Comprecar/Mobiauto/Webmotors paginados/filtrados exigem tier navegador ou
  unblocker pago (anti-bot / IDs internos / render JS).
- Scraping de IP datacenter pode ser bloqueado por portais.
- Sem raio de distância ainda (cidade é ponto de coleta, filtro é por UF).
- Modelos sem label-base na FIPE (ex.: Corolla puro) mantêm clutter residual de trims.
