# ADR-0004: Idempotency and stock integrity enforced by the database

Status: accepted

**Decision.** Unique `(connection_id, event_id)` for events; unique ledger `idempotency_key` derived from status and
order item (`reserve:/cancel:/return:{order_item_id}`); reservations via
`UPDATE inventory SET quantity = quantity - :q WHERE product_id = :p AND quantity >= :q`. The ledger is append-only
(trigger + revoked UPDATE/DELETE). On a failed reservation the order is flagged `oversold`; stock never goes negative.

**Consequences.** Replays and races are no-ops without application locks (E1, E4). `quantity == SUM(delta)` is checked
nightly and by `scripts/check_ledger.py`.
