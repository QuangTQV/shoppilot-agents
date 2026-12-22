# ADR-0005: Accept reachable jumps; equal timestamps re-apply idempotently

Status: accepted

**Context.** Lost webhooks mean we may see `unpaid` and next `shipped`. Two updates may carry the same platform
timestamp (second resolution).

**Decision.** A new status is applied if it is reachable from the stored status in the normalized state machine
(intermediate history rows are written); unreachable transitions (e.g. `completed → to_ship`) are rejected and the
order flagged. With `platform_update_time == stored`, a reachable new status is applied (so two updates
within the same second are not lost) and an unreachable one is treated as stale (it is the older of the two, not an
illegal transition). Strictly older updates are ignored. Re-applying the same status re-derives ledger entries, which
is a no-op thanks to unique keys and heals a reservation that previously lacked stock.

**Consequences.** Converges to platform truth under drops and duplicates; property tests cover arbitrary orderings.
