# ADR-0003: Real marketplace API details are UNVERIFIED

Status: accepted

**Context.** No sandbox credentials or recorded traffic for Shopee Open Platform or TikTok Shop were available while
building v1. The spec forbids inventing API details or claiming integrations without evidence.

**Decision.** `app/marketplace/adapters/shopee.py` and `tiktok_shop.py` implement paths, field names, status codes and
signature base strings as understood from public documentation and mark them `UNVERIFIED`. `factory.build_adapter`
refuses real platforms (raises `Permanent`) until evidence exists; only `mock_shopee` / `mock_tiktok` connections
are usable. The README integration table says `mock` for every platform.

**Promotion path.** Record sandbox request/response logs (secrets removed) under `docs/integration-evidence/<platform>/`,
fix the adapter until the contract tests pass against the recordings, then mark the platform `sandbox-tested`.
