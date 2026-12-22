# Team playbook

## Branching and commits

- GitHub Flow: short-lived branches from `main` (`feat/…`, `fix/…`, `chore/…`, `docs/…`), PR into `main`, squash merge.
- Conventional Commits: `feat(sync): …`, `fix(agent): …`. One reviewable unit per commit; CI green before review.
- Never commit `.env`, keys, tokens or real shop/buyer data. Fixtures are synthetic (`app/seed.py`, `eval/generators`).

## PR template

```
## What / why
## How it was tested (commands, new tests, eval sections affected)
## Invariants touched (E1–E4, S1–S8) and the tests that prove them
## Migrations (expand/contract step, backfill, rollback)
## Risk / rollout
```

## Review checklist

Security invariants
- [ ] New route depends on `require(permission)` and filters by the URL `shop_id` (route enumeration test passes).
- [ ] New tool: correct `side_effect` class; write/external tools go through draft-confirm; no identity args trusted.
- [ ] Any external text reaching an LLM is wrapped as untrusted and minimised; no new PII in prompts or logs.
- [ ] No vendor SDK outside `app/llm/providers/`; no platform code outside `app/marketplace/adapters/`.

Idempotency and data
- [ ] Handlers are safe to run twice (unique keys, `ON CONFLICT`, status-guarded updates).
- [ ] Stock changes only through `apply_ledger`.
- [ ] Audit entry for every state change and authorisation decision.

Migrations (expand/contract)
- [ ] Expand first (nullable column / new table), deploy code that writes both, backfill, then contract in a later PR.
- [ ] No edits to `audit_logs` / `inventory_ledger` rows; triggers and grants preserved.
- [ ] `alembic upgrade head --sql` renders.

Marketplace facts
- [ ] Anything about a real platform API that is not proven by recorded evidence is marked `UNVERIFIED` + ADR.

## Splitting the work across 3–4 engineers

| Engineer | Area | Interfaces they own |
|---|---|---|
| A — platform/sync | marketplace client, adapters, mock marketplace, sync engine, reconciliation, ledger | `MarketplaceAdapter` protocol, normalized models, E1–E4 tests |
| B — security/core | auth, RBAC, audit, crypto, draft-confirm, tool runner, API routing | `authorize()`, `ToolRunner`, S1–S3, S5, S6 tests |
| C — AI | LLM gateway, providers, agent runtime, RAG, CS/alerts/reports/listings modules, eval | `LLMGateway`, tool definitions, S4, S7, eval report |
| D — product/infra (optional) | dashboard, observability, compose, CI, docs | API contracts, dashboards, runbook |

Work starts from the shared contracts (models, protocols, permission enum) agreed in week 1; each area ships behind
its tests and the mock marketplace so nobody waits for real platform access.

## Definition of done (per PR)

- Tests for the behaviour (and the invariant tests still pass): `make check`.
- Docs/ADR updated when a decision is non-obvious; runbook updated when a new alert is added.
- Metrics/logs added without content or PII.
- `make eval` re-run when CS, listings, reports, or sync behaviour changed; report committed.
