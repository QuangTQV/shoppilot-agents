# ADR-0001: Modular monolith with Celery workers

Status: accepted

**Context.** One small team, strong consistency needs (orders, ledger, drafts, audit in one transaction), and a
need to run everything with `docker compose up`.

**Decision.** One Python codebase (`apps/api/app`) deployed as API, worker and beat processes sharing PostgreSQL
and Redis. Module boundaries are enforced with import-linter instead of network boundaries.

**Consequences.** Simple transactions and local development; scaling is per process type. Splitting a module into a
service later is possible because boundaries (protocols, tool runner, gateway) are already explicit.
