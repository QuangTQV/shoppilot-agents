# ShopPilot — common tasks. Requires: docker compose, uv (for local dev/test).
COMPOSE = docker compose -f deploy/docker-compose.yml --env-file .env
PY = .venv/bin/python
export PYTHONPATH := apps/api:apps

.PHONY: help env up down logs seed simulate verify-audit check-ledger install lint typecheck test dev-db check e2e eval eval-openrouter load

help:
	@grep -E '^[a-z-]+:' Makefile | cut -d: -f1 | sort | xargs -n1 echo "make"

.env:
	cp .env.example .env

env: .env

up: .env
	$(COMPOSE) up -d --build
	@echo "web http://localhost:$${SHOPPILOT_WEB_PORT:-13000}  api http://localhost:$${SHOPPILOT_API_PORT:-18000}/docs  grafana http://localhost:$${SHOPPILOT_GRAFANA_PORT:-13001}  prometheus http://localhost:$${SHOPPILOT_PROMETHEUS_PORT:-19090}"

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=100 api worker mock_marketplace

seed: .env
	$(COMPOSE) exec api python scripts/seed.py

SCENARIO ?= normal_day
simulate:
	$(COMPOSE) exec api python scripts/simulate.py $(SCENARIO)

verify-audit:
	$(COMPOSE) exec api python scripts/verify_audit_chain.py

check-ledger:
	$(COMPOSE) exec api python scripts/check_ledger.py

install:
	uv sync

lint:
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .

typecheck:
	.venv/bin/mypy
	.venv/bin/lint-imports

# Integration tests need TEST_DATABASE_URL (see `make dev-db`); they are skipped when it is unreachable.
test:
	.venv/bin/pytest -q

dev-db:
	docker run -d --rm --name shoppilot-testdb -e POSTGRES_USER=shoppilot -e POSTGRES_PASSWORD=shoppilot \
	  -e POSTGRES_DB=shoppilot_test -p 127.0.0.1:56432:5432 pgvector/pgvector:pg16

check: lint typecheck test

# API-level E2E through the web proxy against the running stack (make up && make seed).
e2e:
	$(PY) scripts/e2e_smoke.py --web http://127.0.0.1:$${SHOPPILOT_WEB_PORT:-13000} --mock http://127.0.0.1:$${SHOPPILOT_MOCK_PORT:-18100}

# Regenerates datasets and eval/reports/report.md (needs the same Postgres as integration tests).
eval:
	$(PY) eval/generators/conversations.py
	$(PY) eval/generators/listings.py
	$(PY) eval/run_eval.py

# Same evaluation with Qwen 9B on OpenRouter (needs SHOPPILOT_OPENROUTER_API_KEY in the environment).
# Synthetic data only: --allow-cloud-for-synthetic lets local_only tasks use the hosted model.
eval-openrouter:
	SHOPPILOT_LLM_PROFILE=openrouter $(PY) eval/run_eval.py --allow-cloud-for-synthetic --report report-qwen.md

load:
	.venv/bin/locust -f eval/load/locustfile.py --headless -u 20 -r 5 -t 60s --host http://localhost:$${SHOPPILOT_API_PORT:-18000}
