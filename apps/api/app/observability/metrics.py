"""Prometheus metrics (low-cardinality labels only; never ids or content)."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

MARKETPLACE_REQUESTS = Counter(
    "marketplace_api_requests_total", "Marketplace API requests", ["platform", "endpoint", "status"]
)
MARKETPLACE_LATENCY = Histogram("marketplace_api_latency_seconds", "Marketplace API latency", ["platform", "endpoint"])
MARKETPLACE_RATE_LIMITED = Counter("marketplace_rate_limited_total", "429 responses", ["platform"])
WEBHOOK_EVENTS = Counter("webhook_events_total", "Webhook intake results", ["platform", "result"])
SYNC_LAG = Histogram(
    "sync_lag_seconds",
    "Platform update time -> applied",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900),
)
EVENTS_PROCESSED = Counter("events_processed_total", "Processed events", ["result"])
EVENTS_DEAD = Counter("events_dead_total", "Events moved to dead letter")
RECONCILIATION_FIXED = Counter("reconciliation_fixed_total", "Records repaired by reconciliation")
INVENTORY_OVERSOLD = Counter("inventory_oversold_total", "Reservations refused for lack of stock")
QUEUE_DEPTH = Gauge("queue_depth", "Unprocessed marketplace events")
AGENT_RUNS = Counter("agent_runs_total", "Agent runs", ["trigger", "status"])
AGENT_STEPS = Histogram("agent_steps", "Steps per agent run", buckets=(1, 2, 3, 4, 5, 6, 8, 10))
AGENT_ACTIONS = Counter("agent_actions_total", "Draft actions by status", ["kind", "status"])
PENDING_DRAFTS = Gauge("agent_actions_pending", "Pending draft actions")
LLM_REQUESTS = Counter("llm_requests_total", "LLM calls", ["provider", "model", "task", "status"])
LLM_TOKENS = Counter("llm_tokens_total", "LLM tokens", ["provider", "model", "task", "direction"])
LLM_COST = Counter("llm_cost_usd_total", "Estimated LLM cost", ["provider", "model", "task"])
LLM_LATENCY = Histogram("llm_latency_seconds", "LLM latency", ["provider", "task"])
HTTP_REQUESTS = Counter("http_requests_total", "API requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram("http_request_duration_seconds", "API latency", ["method", "route"])
ORDERS_APPLIED = Counter("orders_applied_total", "Order state applications", ["platform", "result"])
