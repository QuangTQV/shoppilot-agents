# ADR-0002: Webhooks are hints; fetch the latest state

Status: accepted

**Context.** Webhooks arrive duplicated, late, out of order or not at all; payload shapes of real platforms are not
verified.

**Decision.** Store each webhook idempotently, then fetch the current entity through the adapter and apply it with a
`platform_update_time >=` guard. Reconciliation polls `updated_since(cursor - overlap)` through the same function.

**Consequences.** One extra API call per event (bounded by debounce + token bucket); ordering and duplicates become
harmless (E1, E2), drops are repaired (E3). Verified by property tests and the `chaos` eval.
