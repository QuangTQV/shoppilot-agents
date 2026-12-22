# Threat model

Scope: the ShopPilot API, workers, dashboard and their integrations (marketplace APIs/webhooks, LLM providers).
Method: assets → actors → threats → mitigations, each mitigation mapped to an automated test where possible.

## Assets

| Asset | Where | Protection at rest |
|---|---|---|
| Marketplace access/refresh tokens | `shop_connections.*_enc` | Fernet (`SHOPPILOT_ENCRYPTION_KEY`) |
| Buyer PII (names, phones, addresses, message bodies) | `buyers.*_enc`, `messages.body_enc` | Fernet; buyers referenced by keyed `buyer_ref` |
| Draft payloads and confirmation codes | `agent_actions.payload_enc`, `code_hash`, `payload_hash` | payload encrypted; code never stored, only HMAC |
| Prices, stock, listings | `products`, `inventory`, `inventory_ledger`, `listings` | ledger append-only (trigger + grants) |
| Audit trail | `audit_logs` | append-only (trigger + grants) + hash chain |
| Sessions | Redis, key = keyed hash of the token | httpOnly SameSite=Lax cookie, Secure outside local dev |
| Secrets | environment only (`.env`, never committed) | gitleaks in CI |

## Actors

- **Buyer** (untrusted): writes messages that reach the CS agent.
- **Operator / CS agent / viewer / owner** of a shop (authenticated, role-limited, may be malicious towards another shop).
- **Network attacker**: can POST to the public webhook endpoint.
- **Compromised LLM provider or model misbehaviour**: returns arbitrary text/tool calls.
- **Attacker with a DB dump** (backup leak).
- **Insider with DB write access via the app role**.

## Threats and mitigations

| # | Threat | Mitigation | Tests |
|---|---|---|---|
| T1 | **Prompt injection via buyer messages / listing text / KB documents** causing refunds, price changes, data leaks | All external text wrapped as `<untrusted_data>` (delimiters neutralised, size-capped) and system prompts state it is data; tools available to the agent are read tools + drafting tools only; every side effect is a draft needing a human code; agent principal lacks `action:confirm`; reply validator rejects URLs outside an allowlist, other buyers' refs, promises beyond policy and invalid citations | `test_S4_*`, `test_S1_agent_principal_cannot_confirm*`, `test_S1_every_write_tool_requires_confirmation`; eval "Prompt-injection successes" |
| T2 | **IDOR across shops** | Shop id comes from the URL and is checked against membership in `require()`; every query filters by `shop_id`; ids from another shop return 404; route enumeration test fails CI if any route lacks an authorisation dependency | `test_S6_*`, route-authorisation test in `test_audit_rbac.py` |
| T3 | **Model chooses identity or scope** (tool args `shop_id`, `user_id`) | ToolRunner strips identity args; context comes from the authenticated principal | `test_S1_model_cannot_choose_shop_or_user` |
| T4 | **Approval replay / tamper** | Code is one-time, 15-minute TTL, bound to creator; confirm is one atomic `UPDATE … WHERE status='pending' AND code_hash=…`; execution recomputes keyed HMAC of the stored payload and refuses on mismatch; description rendered by code from the payload | `test_S2_*`, `test_S3_*` |
| T5 | **Token theft** | Tokens encrypted at rest; never logged; refresh single-flight; tokens only sent to the configured platform base URL | `test_S8_*`, contract tests |
| T6 | **Webhook spoofing** | Platform signature verified before any write; invalid → 401 and metric; events are only hints (state is re-fetched with our own credentials) | `test_E3_invalid_signature_deliveries_are_rejected` |
| T7 | **PII leakage to the LLM** | PII scrubber pseudonymises phones/emails/addresses/names before any LLM call; tasks marked `local_only` never go to non-local providers; minimal context (order status, policy chunks) | `test_S7_*`, `test_S4_S7_*`; eval "PII leaks" |
| T8 | **PII / secrets in logs and metrics** | JSON formatter whitelists fields and redacts; metrics use low-cardinality labels only | `test_S8_log_lines_drop_free_form_extras_and_redact_canaries` |
| T9 | **Audit tampering** | DB trigger blocks UPDATE/DELETE/TRUNCATE; app role has INSERT/SELECT only; `row_hash = sha256(prev_hash ‖ canonical_row)`; `verify-audit-chain` CLI and API | `test_S5_*` |
| T10 | **Credential stuffing on login** | argon2id; per email+IP limiter; uniform error | login rate-limit test |
| T11 | **SSRF via tools** | No tool fetches arbitrary URLs in v1; marketplace base URLs come from config | design rule; import-linter boundaries |
| T12 | **Guardrail bypass by drafting then waiting** | Price/stock guardrails (max change %, floor margin, max units) checked at draft **and** again at execute time | `test_guardrail_*` |
| T13 | **Leaked DB dump** | Encrypted fields; HMAC (keyed) fingerprints prevent brute-forcing 8-char codes or forging payload hashes | `test_S2_fingerprints_are_keyed_hmacs_not_plain_hashes` |

## Residual risks / not covered

- Real Shopee/TikTok signature schemes are unverified; spoofing resistance is only proven against the mock.
- `SHOPPILOT_ENCRYPTION_KEY` rotates without downtime (MultiFernet + `scripts/rotate_encryption_key.py`); rotating
  `SHOPPILOT_SECRET_KEY` invalidates sessions and pending drafts (their HMACs), so do it in a quiet window.
- The PII scrubber is regex/heuristic based; unusual formats may pass. Defence in depth: `local_only` routing.
- The eval run with a hosted model (`--allow-cloud-for-synthetic`) deliberately relaxes `local_only`; it must only
  ever be used with synthetic data.
- No WAF / DDoS protection in front of the webhook endpoint in the compose setup.
