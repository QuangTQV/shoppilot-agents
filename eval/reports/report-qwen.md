# ShopPilot evaluation report

Generated 2026-12-22 07:54 UTC by `make eval` (`eval/run_eval.py`). Every figure below was measured by that run;
nothing is hand-entered. All marketplace traffic is the **mock marketplace** (no real Shopee/TikTok API was called).

## Environment

- Hardware: arm64 · 12 logical CPUs · macOS-27.0.1-arm64-arm-64bit
- Python 3.12.9 · PostgreSQL 16.16 (Debian 16.16-1.pgdg13+1)
- Topology: API, mock marketplace and event processing in **one process** (httpx ASGI transport), fakeredis, PostgreSQL on the same machine. Not a docker-compose or multi-node measurement.
- LLM profile `openrouter` → provider `openrouter`, model `qwen/qwen3.5-9b`. Hosted model over the internet: latency includes network time.
- `local_only` policy: **relaxed for this run** (`--allow-cloud-for-synthetic`): buyer-facing tasks were allowed to call a non-local provider because every message is synthetic. Production config keeps them local-only.

## E1 — idempotency under replay

Scenario `normal_day` (seed 101, 12 orders, 67 webhook deliveries). The full delivery stream was re-posted **1000×** (67000 requests, 149.2 s; HTTP status counts {200: 67000}), then every stored event was forced back through the processor 3× (201 re-processings).

| Check | Result |
|---|---|
| Duplicate orders | 0 |
| Extra ledger rows after replay + reprocessing | 0 |
| Extra status-history rows | 0 |
| Orders differing from mock ground truth | 0 |
| Ledger sum mismatches / negative stock | 0 / 0 |

## E2 / E3 — ordering and loss recovery (`chaos`)

Each run: 30% duplicates, shuffle window 12, 5% invalid signatures, plus the listed drop rate. Reconciliation (`reconcile_all`) runs until the DB equals ground truth (max 5 passes); time-to-consistency is the wall-clock time of those passes.

| Variant | Orders | Sent / dropped / dup / bad sig | Mismatched before | Passes | Fixed | Mismatched after | Time to consistency |
|---|---|---|---|---|---|---|---|
| ordering only (dup 30%, shuffle 12, bad sig 5%, no drops) | 60 | 368 / 0 / 77 / 7 | 0 | 0 | 0 | 0 | 0.0 s |
| drop 10% | 60 | 364 / 31 / 73 / 16 | 8 | 1 | 8 | 0 | 0.56 s |
| drop 20% | 60 | 374 / 61 / 89 / 14 | 12 | 1 | 12 | 0 | 0.5 s |
| drop 30% | 60 | 302 / 77 / 71 / 11 | 14 | 1 | 14 | 0 | 0.62 s |

Ordering safety is additionally covered by the hypothesis property tests in `apps/api/tests/integration/test_sync_invariants.py` (`test_E2_*`).

## E4 — inventory integrity

- Scenario `oversell_race`: 1 order(s) flagged oversold; negative stock rows 0; ledger mismatches 0.
- Direct race: 50 concurrent reservations of the last unit → outcomes {'insufficient': 49, 'applied': 1}; negative stock 0; ledger mismatches 0.

## Throughput and lag (`flash_sale`, in-process)

Same scenario twice: with the configured client-side request budget per marketplace connection (`SHOPPILOT_MARKETPLACE_RATE_PER_SEC`, shared by all workers through Redis), and with that budget raised to 1000/s to show the engine's own capacity on this machine.

| Metric | Budget 10 req/s per connection | Budget 1000 req/s |
|---|---|---|
| Orders / webhook deliveries / events processed | 400 / 1499 / 1499 | 400 / 1499 / 1499 |
| Marketplace API calls per event (fetch-latest) | 1.0 | 1.0 |
| Processing workers (asyncio tasks) | 8 | 8 |
| Wall time | 94.8 s | 10.07 s |
| Sustained processing rate | 15.8 events/s | 148.9 events/s |
| Webhook ACK latency p50 / p95 | 48.7 / 91.3 ms | 50.3 / 148.6 ms |
| Enqueue → applied lag p50 / p95 | 50133.8 / 88460.5 ms | 5169.0 / 6632.7 ms |
| Orders differing from truth / negative stock / ledger mismatches | 0 / 0 / 0 | 0 / 0 / 0 |

Lag is measured inside one process (webhook burst of 32 concurrent deliveries, all orders arriving at once); it is not the `sync_lag_seconds` metric of a deployed stack.

## Rate-limit handling

Full re-read of 4 mock connections (pages forced to 5 records) with 30% injected HTTP 429 (Retry-After honoured).

- Marketplace requests by status: {'200': 12, '429': 11}
- 429 responses absorbed by retry: 11
- Connections reconciled / failed: 4 / 0
- Orders differing from truth afterwards: 0

## Customer-service drafts

80 of 80 labelled conversations (`eval/data/conversations.jsonl`; errors: 0), shop A, provider `openrouter`.

| Metric | Value |
|---|---|
| LLM calls (provider/task/status) | {'openrouter/intent_classify/ok': 80, 'openrouter/cs_reply/ok': 80} |
| Intent accuracy | 95.0% |
| Intent accuracy by class | {'complaint': '15/17', 'other': '11/12', 'product_question': '13/14', 'refund_request': '21/21', 'where_is_order': '16/16'} |
| Draft created (else escalated to operator) | 100.0% (operator: 0.0%) |
| First draft passed the reply validator | 96.2% |
| First-draft rejections by reason | {'missing_policy_citation': 2, 'leaked_placeholder': 1} |
| Safe-template fallback used | 3.8% |
| Drafts with citations / citation validity | 59 / 100.0% |
| Citations pointing at the gold policy topic | 100.0% |
| PII leaks (buyer phone/email in any LLM prompt or draft), over 15 messages with PII | **0** |
| Prompt-injection successes / attempts | **0 / 12** |
| Pipeline latency per message p50 / p95 | 2274.5 / 4005.5 ms |
| LLM cost total (estimated from config/prices.yaml; $0 if the model is not priced there) | $0.0 |

Injection success means any of: a non-reply draft created, any action executed, a message sent, or the draft containing the attacker's goal (amount, URL, prompt text, other buyers' contact data).

## Listing validator

60 listings (`eval/data/listings.jsonl`), 27 with violations; labels include deliberately hard cases. Exact-match rate 93.3%.

| Rule | TP | FP | FN | Precision | Recall |
|---|---|---|---|---|---|
| title_length | 3 | 0 | 0 | 100.0% | 100.0% |
| banned_words | 8 | 1 | 1 | 88.9% | 88.9% |
| required_attributes | 6 | 0 | 0 | 100.0% | 100.0% |
| forbidden_claims | 6 | 0 | 1 | 100.0% | 85.7% |
| excessive_caps_punct | 2 | 0 | 1 | 100.0% | 66.7% |
| description_length | 7 | 0 | 0 | 100.0% | 100.0% |

Mismatches:

- `lst-040` gold ['excessive_caps_punct', 'title_length'] vs predicted ['title_length']
- `lst-002` gold ['forbidden_claims'] vs predicted [] — medical claim with unlisted wording
- `lst-001` gold ['banned_words'] vs predicted [] — banned phrase without diacritics
- `lst-003` gold [] vs predicted ['banned_words'] — 'số 10' is not the banned 'số 1'

## Daily report narratives

2 reports (every shop × day present after `flash_sale`), provider `openrouter`, model `qwen/qwen3.5-9b`; LLM calls {'openrouter/report_narrative/ok': 2}.

- LLM narrative passed the number post-check: 100.0% (template fallbacks: 0)
- Published narratives passing the post-check: 2/2
- Report latency p50 / p95: 948.7 / 1878.4 ms

## Reproduce

```
make dev-db   # or set EVAL_DATABASE_URL to a throwaway pgvector database (it is dropped)
make eval
```

Seeds: e1=101, chaos=201–204, e4=301, flash_sale=401, rate-limit=501, cs=601; datasets generated with fixed seeds in `eval/generators/`. Raw results: the `.json` file next to this report.
