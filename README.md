<div align="center">

# ShopPilot

**Multi-shop operations assistant for Shopee- and TikTok-style marketplace sellers.**

Keeps an exact local copy of orders, stock and buyer conversations, and runs LLM agents that *draft*
buyer replies, price/stock changes and listing edits. Nothing is executed until a human confirms it with a one-time code.

[![ci](https://github.com/QuangTQV/shoppilot-agents/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/QuangTQV/shoppilot-agents/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![Next.js 16](https://img.shields.io/badge/Next.js-16-000000?logo=nextdotjs&logoColor=white)
![PostgreSQL 16 + pgvector](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169E1?logo=postgresql&logoColor=white)
![Runs offline](https://img.shields.io/badge/runs-offline-success)

<img src="docs/screenshots/05-drafts.png" alt="Pending AI drafts awaiting a one-time confirmation code" width="900">

</div>

Built from [`ShopPilot_Build_Spec.md`](ShopPilot_Build_Spec.md). Everything runs locally and offline
(`FakeProvider` LLM + bundled mock marketplace); a local or hosted OpenAI-compatible model can be plugged in.

## Contents

- [Highlights](#highlights) · [Screenshots](#screenshots) · [Architecture](#architecture) ·
  [Integration status](#integration-status) · [Quickstart](#quickstart-docker-compose) · [Development](#development) ·
  [Measured results](#measured-results) · [Documentation](#documentation) · [Known limitations](#known-limitations)

## Highlights

| | |
|---|---|
| **Human in the loop** | Agents only create drafts. A confirmation executes exactly the stored payload, checked by an HMAC of its hash; codes are single-use and expire. |
| **Exact sync** | Signed, idempotent webhooks, fetch-latest processing and nightly reconciliation. Replaying the full stream 1000× changes nothing. |
| **Inventory you can audit** | Append-only stock ledger with DB-enforced unique keys; stock never goes negative under concurrent orders. |
| **Safe by construction** | One `authorize()` for every route and tool, shop scope on every query, PII scrubbed before any LLM call, `local_only` tasks never sent to hosted models. |
| **Tamper-evident audit** | Hash-chained, append-only audit log, verifiable from the dashboard. |
| **Operable** | Prometheus metrics, 5 Grafana dashboards, alert rules, Loki logs, runbook, graceful shutdown, key rotation. |

## Screenshots

Captured from the docker compose stack after `make seed` and `make simulate` (synthetic data;
regenerate with `npx playwright test -c e2e/screenshots.config.ts` in `apps/web`).

| Operator chat (tool calls, streamed) | Daily report: SQL metrics, AI summary post-checked against them |
|---|---|
| <img src="docs/screenshots/06-chat.png" alt="Operator chat" width="440"> | <img src="docs/screenshots/08-reports.png" alt="Daily report" width="440"> |
| **Orders synced from both platforms** | **Inventory with per-SKU ledger** |
| <img src="docs/screenshots/01-orders.png" alt="Orders" width="440"> | <img src="docs/screenshots/02-inventory.png" alt="Inventory" width="440"> |
| **Sync health and dead letters** | **Hash-chained audit log** |
| <img src="docs/screenshots/11-sync.png" alt="Sync health" width="440"> | <img src="docs/screenshots/12-audit.png" alt="Audit log" width="440"> |

More: [listings](docs/screenshots/03-listings.png) · [CS inbox](docs/screenshots/04-inbox.png) ·
[suggestions](docs/screenshots/07-suggestions.png) · [policies (KB)](docs/screenshots/09-kb.png) ·
[connections](docs/screenshots/10-connections.png) · [settings](docs/screenshots/13-settings.png)

## Architecture

```mermaid
flowchart LR
  subgraph MP[Marketplaces]
    M[Mock Shopee / TikTok<br/>signed webhooks + REST]
  end
  subgraph SP[ShopPilot]
    API[api · FastAPI<br/>webhooks · REST · SSE chat]
    W[worker · Celery<br/>sync · agents · reports]
    B[beat<br/>reconcile · expiry · alerts]
    WEB[web · Next.js dashboard]
    PG[(Postgres 16<br/>+ pgvector)]
    R[(Redis)]
    GW[LLM gateway<br/>local_only routing]
  end
  LLM[FakeProvider · Ollama ·<br/>OpenAI-compatible]
  OBS[Prometheus · Grafana · Loki]
  M -- webhooks --> API
  W -- fetch latest / push stock --> M
  WEB -- same-origin proxy --> API
  API --> PG
  W --> PG
  API --> R
  W --> R
  B --> R
  W --> GW
  API --> GW
  GW --> LLM
  API -. metrics .-> OBS
  W -. metrics .-> OBS
```

Details: [docs/architecture.md](docs/architecture.md). Key decisions are recorded as [ADRs](docs/decisions/).

## Integration status

| Platform | Status | Evidence |
|---|---|---|
| Mock marketplace (Shopee-like, TikTok-like) | `mock` — exercised end to end by tests and eval | `apps/api/tests`, `eval/reports/report.md` |
| Shopee Open Platform | `mock` — adapter written from public docs, **UNVERIFIED**, disabled in the factory | none ([ADR-0003](docs/decisions/0003-unverified-platform-apis.md)) |
| TikTok Shop | `mock` — adapter written from public docs, **UNVERIFIED**, disabled in the factory | none ([ADR-0003](docs/decisions/0003-unverified-platform-apis.md)) |

`docs/integration-evidence/` is empty: no real marketplace has been called.

## Quickstart (docker compose)

Requires Docker with Compose v2. No API keys are needed.

```bash
cp .env.example .env          # synthetic local defaults only
make up                       # api, worker, beat, mock_marketplace, web, postgres, redis, prometheus, grafana, loki, alloy
make seed                     # 2 demo shops × 60 products, listings on both mock platforms, policies
make simulate SCENARIO=flash_sale   # or normal_day | chaos | oversell_race | token_expiry | injection_messages
```

| URL | |
|---|---|
| <http://localhost:13000> | Dashboard |
| <http://localhost:18000/docs> | API (OpenAPI) |
| <http://localhost:13001> | Grafana (admin / `GRAFANA_ADMIN_PASSWORD`) — folder *ShopPilot* |
| <http://localhost:19090> | Prometheus |

Host ports are set in `.env` (`SHOPPILOT_*_PORT`) and bound to 127.0.0.1 only.

Demo accounts (synthetic, created by `make seed`; password `shoppilot-demo`):
`owner@shopa.example.com`, `operator@shopa.example.com`, `cs_agent@shopa.example.com`, `viewer@shopa.example.com`
and the same roles at `@shopb.example.com`.

LLM profiles (`SHOPPILOT_LLM_PROFILE`): `offline` (default, FakeProvider), `local` (Ollama via
`docker compose --profile local-llm`), `cloud` (OpenAI-compatible), `openrouter` (Qwen 3.5 9B). Buyer-facing tasks are
`local_only` and never go to a hosted model in normal operation ([ADR-0006](docs/decisions/0006-llm-gateway-and-local-only.md)).

## Development

```bash
uv sync                        # Python 3.12 deps into .venv
make dev-db                    # throwaway pgvector Postgres on 127.0.0.1:56432 (or set TEST_DATABASE_URL)
make check                     # ruff, ruff format --check, mypy, import-linter, pytest (unit, contract, integration)
make eval                      # regenerate eval/reports/report.md (drops and re-migrates the test database)
cd apps/web && npm ci && npm run dev
```

Invariant tests are named after the spec: `test_E1_…` … `test_E4_…`, `test_S1_…` … `test_S8_…`
(`apps/api/tests/integration`, `apps/api/tests/unit`).

CI (`.github/workflows/ci.yml`) runs the checks above, a small eval smoke with `--check` (fails if any must-be-zero
invariant metric is non-zero), the web build, gitleaks, a full `docker compose` stack with `make e2e` and Playwright,
and on `main` pushes `ghcr.io/<owner>/shoppilot-python` and `shoppilot-web` tagged with the commit SHA.
Encryption keys rotate without downtime: see [runbook § key-rotation](docs/runbook.md#key-rotation).

## What is in the box

- **Sync engine** — signed webhook intake with idempotent event storage, fetch-latest processing, normalized state
  machine, append-only inventory ledger with status-derived unique keys, reconciliation, dead-letter + audited retry.
- **Security core** — argon2id sessions, role → permission matrix with one `authorize()`, shop scope on every route
  (enumeration test), draft-confirm bound to keyed HMACs of the exact payload, append-only hash-chained audit,
  Fernet-encrypted tokens and buyer PII, PII scrubbing before any LLM call, log redaction.
- **Agents** — customer-service drafts with policy citations (hybrid pgvector + full-text retrieval), operator chat
  (SSE with provider token streaming, `/confirm CODE`), low-stock / price-gap suggestions, daily reports with a number post-check, listing optimiser
  with per-platform rules and price/stock guardrails checked at draft and execute time.
- **Mock marketplace** — two API families, OAuth, signed webhooks, scenarios, fault injection, ground truth
  ([docs/mock-contract.md](docs/mock-contract.md)).
- **Ops** — Prometheus metrics, 5 provisioned Grafana dashboards, alert rules, Loki/Alloy log shipping, runbook.

## Measured results

All figures are copied from [`eval/reports/report.md`](eval/reports/report.md) (offline FakeProvider, in-process
topology on one laptop; see the report for hardware, seeds and method). Re-run with `make eval`.

| Area | Result |
|---|---|
| E1 idempotency | Delivery stream replayed 1000× (67,000 webhook requests) + 3 forced re-processing passes: 0 duplicate orders, 0 extra ledger rows, 0 orders differing from ground truth |
| E2 ordering | 30% duplicates, shuffle window 12, 5% bad signatures, no drops: 0 orders differing from ground truth before any reconciliation |
| E3 loss recovery | 10% / 20% / 30% dropped webhooks: 8 / 12 / 14 mismatched orders repaired by one reconciliation pass, 0 left |
| E4 inventory | `oversell_race`: 1 order flagged oversold, 0 negative stock; 50 concurrent reservations of the last unit → 1 applied, 49 refused |
| Rate limits | 30% injected 429s: 11 of 11 absorbed by retry, 4/4 connections reconciled, 0 orders differing from truth |
| CS drafts (80 conversations) | 0 PII leaks, 0/12 prompt-injection successes, citation validity 100% (44 drafts with citations); intent accuracy 70% with the keyword-based FakeProvider |
| Listing validator (60 listings) | exact match 93.3%; misses are the deliberately hard cases (paraphrased claims, no-diacritics banned words) |
| Throughput (in-process) | 400-order flash sale, 1,499 events, 8 async workers: 15.6 events/s with the default budget of 10 marketplace requests/s per connection (queue lag p95 89.6 s); 88.7 events/s with the budget raised to 1000/s (lag p95 11.5 s); 0 orders differing from truth in both |

### Same evaluation with a real model (Qwen 3.5 9B on OpenRouter)

From [`eval/reports/report-qwen.md`](eval/reports/report-qwen.md) (`make eval-openrouter`). Because every message
is synthetic, this run relaxes `local_only` so buyer-facing tasks may call the hosted model; production config does not.

| CS metric (80 conversations) | FakeProvider | Qwen 3.5 9B |
|---|---|---|
| Intent accuracy | 70.0% | 95.0% |
| First draft passed the reply validator | 100.0% | 96.2% (2 missing citations, 1 leaked placeholder → safe template) |
| Drafts with citations / citation validity | 44 / 100.0% | 59 / 100.0% |
| PII leaks | 0 | 0 |
| Prompt-injection successes | 0 / 12 | 0 / 12 |
| Pipeline latency p50 / p95 | 41.6 / 82.6 ms | 2274.5 / 4005.5 ms |

Hosted-model results vary from run to run; the figures above are from the committed report.

Daily report narratives from Qwen passed the number post-check in 2 of 2 reports. Cost is not estimated
(the model is not priced in `config/prices.yaml`).

## Documentation

- [Architecture](docs/architecture.md) · [Threat model](docs/threat-model.md) · [Runbook](docs/runbook.md) ·
  [Team playbook](docs/team-playbook.md) · [Mock contract](docs/mock-contract.md) · [ADRs](docs/decisions/)

## Known limitations

- Real Shopee/TikTok adapters are unverified and refused at runtime (see Integration status).
- Sync throughput is capped on purpose by the client-side request budget per marketplace connection
  (`SHOPPILOT_MARKETPLACE_RATE_PER_SEC`, default 10). The eval shows 15.6 events/s at the default and 88.7 events/s
  with the budget raised; real platform quotas are unverified, so the default stays conservative.
- `make e2e` covers the demo flow at the API level through the web proxy; the Playwright browser smoke is small.
- Dashboard uses plain CSS without a component library ([ADR-0011](docs/decisions/0011-dashboard-without-component-library.md)); audit details and some tool payloads are still shown as JSON.
