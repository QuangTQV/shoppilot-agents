# Mock marketplace contract

`apps/mock_marketplace` is a deterministic stand-in for two marketplace API families. It exists so that every
behaviour of ShopPilot can be exercised offline, and it doubles as **ground truth** for the evaluation.

It imitates the *shape* of the Shopee Open Platform v2 and TikTok Shop APIs as described publicly; it is **not**
evidence that ShopPilot works against the real platforms (ADR-0003).

## Platform routes

| Family | Request signing (mock) | Endpoints |
|---|---|---|
| Shopee-like (`/shopee/api/v2/...`) | HMAC-SHA256(partner_key, `partner_id + path + timestamp + access_token + shop_id`) | auth token get/refresh, order list (update-time window, cursor), order detail, product list, update price, update stock, conversation list/messages, send message |
| TikTok-like (`/tiktok/...`) | HMAC-SHA256(app_secret, `secret + path + sorted params + body + secret`) | token get/refresh, orders search (cursor), order detail, products, prices/stock update, conversations, send message |

Webhooks are signed per family (Shopee-like: HMAC(partner_key, `url | body`); TikTok-like: HMAC(app_secret, `app_key + body`)) and
POSTed to the URL registered with `/_control/webhook`.

## Control API (`/_control/*`, test only — not exposed in production deployments)

| Endpoint | Purpose |
|---|---|
| `POST /_control/reset?seed=` | Reset all state and RNG |
| `POST /_control/catalog` | Create listings for a shop |
| `POST /_control/webhook` | Register the webhook URL for a shop |
| `POST /_control/faults` | `p_429`, `p_5xx`, `p_timeout`, `p_expire_token`, `partial_page_size`, `retry_after`, rate limits |
| `POST /_control/access_ttl`, `/_control/expire_tokens` | Token expiry scenarios |
| `POST /_control/simulate` | Run a scenario: `normal_day`, `flash_sale`, `chaos`, `token_expiry`, `injection_messages`, `oversell_race`; optional `seed`, `orders`, `shops`, `race_sku`, `chaos` overrides |
| `POST /_control/message` | Deliver one buyer message (template by `intent`, or exact `text`) |
| `GET /_control/ground_truth` | Canonical final status of every order |
| `GET /_control/stats` | Refresh-token call count, shop count |

## Chaos knobs (webhook delivery)

`p_duplicate`, `shuffle_window`, `p_drop`, `p_invalid_signature`, `delay_ms_max`, `burst` (concurrency),
`max_retries_on_5xx`. Delivery statistics are returned by `simulate` (`sent`, `dropped`, `duplicates`,
`invalid_signature`, `retried`, `statuses`).

## Determinism

All randomness comes from a seeded `random.Random`; timestamps come from a simulated clock. The same seed and
the same sequence of control calls produce the same orders, messages and deliveries.

## Contract tests

`apps/api/tests/contract/test_adapters_contract.py` runs both adapters against this server for every method,
including 429 with Retry-After, 5xx, expired token mid-flight (single-flight refresh), bad signature and partial pages.
