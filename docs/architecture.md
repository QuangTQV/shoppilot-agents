# Architecture

ShopPilot is a multi-shop operations assistant for marketplace sellers. It keeps an accurate local copy of
orders, stock and buyer conversations from each connected marketplace, and runs LLM agents that **draft**
replies and changes that a human confirms before anything is executed.

Every integration in this repository runs against the bundled **mock marketplace**; the Shopee and TikTok Shop
adapters are written from public documentation and are unverified (ADR-0003, README "Integration status").

## Context

```
            ┌──────────────┐  webhooks (signed)   ┌──────────────────────────────────────────────┐
 Buyers ──► │ Marketplace  │ ───────────────────► │ ShopPilot                                    │ ◄── Operators / owners
            │ (mock today) │ ◄─────────────────── │  sync engine · agents · dashboard · audit    │     (browser)
            └──────────────┘  REST (orders,       └───────────────┬──────────────────────────────┘
                              listings, stock,                    │ chat / embeddings (optional)
                              messages)                           ▼
                                                    LLM provider (FakeProvider offline,
                                                    local OpenAI-compatible, or cloud)
```

## Containers (docker compose)

| Container | Role |
|---|---|
| `api` (FastAPI) | REST API, webhook intake, SSE operator chat, `/metrics`. Connects as the least-privilege DB login `shoppilot_api`. |
| `worker` (Celery) | `process_event`, CS agent runs, stock pushes, reports. Queues `default` and `agents`. Metrics on `:9101`. |
| `beat` | Schedules reconciliation, sweep of stuck events, draft expiry, alert detection, daily reports, nightly ledger check. |
| `migrate` | One-shot `alembic upgrade head` as the schema owner. |
| `mock_marketplace` | Two platform API families (Shopee-like, TikTok-like), OAuth, signed webhooks, scenarios, fault injection, ground truth. |
| `web` (Next.js) | Dashboard. Proxies `/api/*` to the API at request time so the session cookie stays same-origin and httpOnly. |
| `postgres` (pgvector) | Source of truth: tenants, orders, ledger, conversations, KB chunks + embeddings, agent actions, audit. |
| `redis` | Celery broker, sessions, rate-limit buckets, single-flight locks, OAuth state, LLM response cache. |
| `prometheus`, `grafana`, `loki`, `alloy` | Metrics, provisioned dashboards, alert rules, log shipping (JSON logs, already redacted). |
| `local-llm` (profile) | Optional Ollama for `SHOPPILOT_LLM_PROFILE=local`. |

## Code layout and boundaries

```
apps/api/app/
  core/          config, crypto (canonical JSON, keyed HMAC, Fernet), logging (redaction), resilience, redis
  db/            SQLAlchemy models, session;  alembic/ migrations (append-only triggers, app role grants)
  auth/ rbac/    sessions (argon2id), role → permission matrix, single authorize() that audits decisions
  audit/         append-only hash-chained audit (advisory lock serialises chain appends)
  marketplace/   Protocol + normalized models + HTTP client (retries, Retry-After, token bucket, breaker)
     adapters/   shopee.py, tiktok_shop.py — the only platform-specific code
  sync/          intake → events → processor (fetch latest) → apply (state machine, ledger) ; reconcile
  inventory/     ledger (UPDATE … WHERE quantity >= q), stock push
  llm/           gateway (routing, local_only, fallback, cache, cost) ; providers/ — the only vendor code
  agent/         runtime loop, budgets, PII scrubber, untrusted-data wrapper
  tools/         Tool base, registry/runner (authorise → validate → draft), drafts (confirm/execute), executors
  rag/           chunking, ingestion with versions/conflicts, hybrid retrieval (vector + tsvector, RRF k=60)
  modules/       customer_service, alerts, reports, listings
  api/           routers; every shop route depends on require(permission) and filters by the URL shop_id
```

Import rules are enforced in CI by import-linter (`pyproject.toml`): vendor LLM SDKs only under
`app.llm.providers`; nothing outside `app.marketplace` imports a platform adapter; `core` and `rbac` do not
depend on business modules.

## Data flow: webhook → state

```
POST /webhooks/{platform}/{connection_id}
  1. verify signature (adapter)                     → 401 + metric on failure
  2. derive event_id (platform id, else sha256 of the canonical body)
  3. INSERT … ON CONFLICT (connection_id, event_id) DO NOTHING
  4. enqueue process_event only if a row was inserted; return 200
process_event (Celery, acks_late, backoff + jitter, dead after N attempts)
  5. claim the event (status received → processing, skip if already claimed)
  6. fetch the LATEST entity from the platform (the webhook is only a hint)
  7. one transaction: upsert order (lock row), apply only if platform_update_time >= stored,
     check the transition is reachable in the state machine, write history,
     derive ledger rows with status-derived unique keys reserve:/cancel:/return:{order_item_id}
  8. after commit: schedule a debounced stock push; mark processed; observe sync lag
reconcile (beat, every few minutes)
  9. list_orders_updated_since(cursor - overlap) per connection → the same apply function;
     advance the cursor only after success; count repairs
```

## Failure modes

| Failure | Handling | Evidence |
|---|---|---|
| Duplicate webhook | Unique `(connection_id, event_id)`; duplicate returns 200 without enqueue | `test_E1_*`, eval E1 |
| Out-of-order / late webhook | Fetch-latest + `platform_update_time >=` guard + reachability check | `test_E2_*` (hypothesis) |
| Dropped webhook | Reconciliation with overlap window | `test_E2_E3_chaos_*`, eval E3 |
| Forged webhook | Signature check before any DB write | `test_E3_invalid_signature_*` |
| Two orders for the last unit | Conditional `UPDATE … WHERE quantity >= q`; loser flagged `oversold` | `test_E4_*`, eval E4 |
| Platform 429 / 5xx | Retry with backoff + jitter, honour Retry-After, client token bucket, circuit breaker | contract tests, eval rate-limit |
| Access token expired mid-flight | One refresh under a Redis single-flight lock, then retry once | contract + `token_expiry` test |
| Worker crash | `acks_late`; events stuck in `processing` are swept back | `sweep_events` task |
| Poison event | Dead-letter after N attempts, visible on Sync health with audited retry | `retry_dead_event` |
| LLM down / slow | Fallback chain, breaker, safe template reply, deterministic report template | gateway unit tests |
| Concurrent deadlock between orders | Items applied in product-id order; DBAPI errors classified retryable | flash_sale test |

## Trade-offs

- **Fetch-latest vs trusting the payload.** One extra API call per event in exchange for ordering and duplication
  being mostly harmless and for not depending on undocumented payload shapes. Under rate limits the debounce and
  the token bucket keep this within budget; reconciliation is the backstop.
- **Webhooks + reconciliation.** Webhooks give low latency; polling gives completeness. Neither alone is enough.
- **Idempotency in the database, not in code.** Unique keys on events and ledger rows make replays no-ops even if
  two workers race; the code does not need to "remember" anything.
- **Reachable jumps are accepted** (e.g. `unpaid → shipped` when an intermediate webhook was lost) because the
  platform is the source of truth; unreachable transitions are flagged, not applied (ADR-0005).
- **Drafts, not autonomy.** Agents cannot execute side effects; this costs one click per action and removes a whole
  class of prompt-injection outcomes (ADR-0007).
- **Single Postgres for vectors.** pgvector + tsvector keeps retrieval transactional and shop-scoped in SQL; a
  dedicated vector DB is unnecessary at this scale.
