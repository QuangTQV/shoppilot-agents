# ADR-0011: Dashboard without a component library

Status: accepted

**Decision.** The Next.js dashboard uses plain React + CSS (no shadcn/ui) and a same-origin proxy route
(`app/api/[...path]`) that reads `API_INTERNAL_URL` at request time. Navigation hides sections the role cannot use, but
all authorisation is enforced by the API.

**Consequences.** Minimal dependencies (fewer supply-chain updates); less polished UI. Playwright E2E is not yet written.
