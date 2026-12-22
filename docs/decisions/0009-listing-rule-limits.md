# ADR-0009: Listing rule limits are internal defaults

Status: accepted

**Context.** Real title/description limits and banned-word lists per platform are not verified.

**Decision.** `app/modules/listings/validator.py` uses conservative internal defaults (Shopee-like title 20–120 chars,
TikTok-like 25–255, description ≥ 50 chars, `brand` required) and a small banned-word / forbidden-claim list.
They are configuration-like constants, not claims about platform policy.

**Consequences.** The eval's listing labels use the same length limits (objective), so length precision/recall
measures implementation, not policy correctness. Recall on paraphrased claims is limited (see eval report).
