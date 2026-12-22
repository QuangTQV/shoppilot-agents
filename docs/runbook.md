# Runbook

Grafana: <http://localhost:13001> (folder **ShopPilot**). Prometheus alerts: `deploy/prometheus-rules.yml`.
Logs: Grafana → Explore → Loki, `{service="worker"} | json`. Logs never contain message bodies, tokens or PII;
correlate with `request_id` and `shop_id`.

Useful commands (compose stack):

```
make logs                     # api, worker, mock
make verify-audit             # walk the audit hash chain
make check-ledger             # inventory.quantity == SUM(ledger) for every product
docker compose -f deploy/docker-compose.yml exec api python scripts/simulate.py chaos
```

## sync-lag

**Alert** `SyncLagHigh` (p95 `sync_lag_seconds` > 5 min for 10 min).
**Open** Sync health dashboard: *Sync lag*, *Events processed*, *Queue depth*; Marketplace API dashboard: *429 rate*.

1. Queue depth growing and workers idle? → check `worker` container health and Redis; restart worker.
2. Queue depth growing and workers busy? → scale `worker` (`docker compose up -d --scale worker=3`).
3. Marketplace 429s high? → see [rate-limits](#rate-limits); lag will recover once the bucket refills.
4. Lag high but queue empty → webhooks are not arriving; reconciliation will repair within
   `SHOPPILOT_RECONCILE_INTERVAL_SECONDS`; check the platform's webhook registration and `webhook_events_total{result="invalid_signature"}`.

## dead-letter

**Alert** `DeadLetterGrowing`. **Open** dashboard *Sync health → Dead letter* or the web page *Sức khỏe đồng bộ*.

1. Read `last_error` of dead events (no payload content is stored in it).
2. If a dependency was down (token, platform 5xx), fix it, then press **Thử lại** (retry; audited).
3. If the payload shape is unknown (unmapped status), add the mapping + test, deploy, retry.
4. Never edit `marketplace_events` by hand to mark them processed; reconciliation will converge state anyway.

## token-reauth

Symptom: connection `token_status = reauth_required` on *Kết nối sàn*; events failing with `AuthExpired`.

1. The refresh token itself expired or was revoked. Only the shop owner can reconnect (OAuth).
2. After reconnect, run reconciliation for that shop (beat does it automatically within one interval).

## rate-limits

**Alert** `MarketplaceRateLimited`. **Open** Marketplace API: *Requests by status*, *429 rate*.

1. The client honours `Retry-After` and spaces calls with a token bucket per connection; storms usually come from a
   reconciliation with a reset cursor or a mass stock push.
2. Lower concurrency: reduce worker concurrency or increase stock-push debounce.
3. Do not disable retries — dropped calls are only repaired at the next reconciliation.

## oversold

**Alert** `OversellRefusals`. **Open** Inventory dashboard: *Oversold refusals*; orders page filter `oversold`.

1. An order could not reserve stock; it is flagged and stock did **not** go negative.
2. Decide with the shop owner: cancel the order on the platform, or receive stock (inventory adjust → draft → confirm).
3. Run `make check-ledger` — it must print `ledger OK`. Any mismatch is a bug: stop stock pushes and escalate.

## llm-outage

**Alert** `LlmErrorRate`. CS drafts fall back to the safe template and reports to the deterministic template, so the
business keeps running. Check provider status / `SHOPPILOT_OPENAI_BASE_URL`; the breaker closes automatically.

## api-errors

**Alert** `ApiErrorRate`. **Open** API dashboard. Find a failing `request_id` in Loki
(`{service="api"} | json | level="ERROR"`); responses carry the same id in `{"error": {"request_id"}}`.

## audit-chain-broken

`make verify-audit` reports the first broken row. Treat as a security incident: preserve the DB, do not "repair" rows
(updates are blocked by design), restore from backup into a separate instance and compare.

## key-rotation

Rotate `SHOPPILOT_ENCRYPTION_KEY` (tokens, buyer PII, message bodies, draft payloads) without downtime:

1. Generate a key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
2. Set `SHOPPILOT_ENCRYPTION_KEY=<new>` and `SHOPPILOT_ENCRYPTION_KEYS_PREVIOUS=<old>`; restart `api`, `worker`, `beat`.
   New writes use the new key; old rows still decrypt.
3. Re-encrypt everything: `docker compose -f deploy/docker-compose.yml exec api python scripts/rotate_encryption_key.py`
   (batched, idempotent; re-run if interrupted).
4. Remove the old key from `SHOPPILOT_ENCRYPTION_KEYS_PREVIOUS`, restart again, and destroy the old key.
   Backups taken before step 3 still need the old key — keep it with them, not with the app.

`SHOPPILOT_SECRET_KEY` (session keys, draft HMACs) has no dual-key mode: rotating it logs everyone out and makes
pending drafts unconfirmable (they expire in 15 minutes anyway). Rotate it in a quiet window.


## graceful-shutdown

Containers get `SIGTERM` on `docker compose stop`/redeploy:

- **api**: uvicorn stops accepting connections, waits up to 20 s (`--timeout-graceful-shutdown`) for in-flight requests, then the lifespan closes the DB pool. Exit code 143 is reported by `tini` and is expected.
- **worker**: Celery does a warm shutdown — finishes the running task (grace 60 s) and does not take new ones. Unacked tasks are redelivered (`acks_late`), and event processing is idempotent, so a killed worker never loses or duplicates an event.
- **web**: Next.js exits immediately (stateless).

Verified: stopping api/worker/web in the middle of `make simulate SCENARIO=normal_day` left 0 events in `received`/`failed` after restart.
