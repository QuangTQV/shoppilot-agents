"""Trigger a mock-marketplace scenario: python scripts/simulate.py SCENARIO [--seed 42]

Scenarios: normal_day | flash_sale | chaos | oversell_race | token_expiry | injection_messages
"""

from __future__ import annotations

import argparse
import json
import os

import httpx

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--orders", type=int, default=None)
    a = ap.parse_args()
    base = os.environ.get("SHOPPILOT_MOCK_MARKETPLACE_URL", "http://localhost:8100")
    body = {"scenario": a.scenario, "seed": a.seed}
    if a.orders is not None:
        body["orders"] = a.orders
    r = httpx.post(f"{base}/_control/simulate", json=body, timeout=600)
    r.raise_for_status()
    print(json.dumps(r.json(), indent=2, ensure_ascii=False))
