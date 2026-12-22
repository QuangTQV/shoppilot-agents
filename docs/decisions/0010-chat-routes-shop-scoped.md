# ADR-0010: Operator chat is shop-scoped and streams after completion

Status: accepted

**Decision.** `/shops/{shop_id}/chat` and `/shops/{shop_id}/chat/stream` (SSE) run the agent with the caller's
permissions in that shop. `/confirm CODE` in chat is handled by code, never by the model. The SSE endpoint currently
streams the finished reply in chunks (status → tokens → done) rather than token-by-token from the provider.

**Consequences.** Simple, testable; true provider streaming can be added in the gateway without changing the API.
