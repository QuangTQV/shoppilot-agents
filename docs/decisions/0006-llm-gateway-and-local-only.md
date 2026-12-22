# ADR-0006: Provider-agnostic LLM gateway with `local_only` tasks

Status: accepted

**Decision.** All LLM use goes through `app/llm/gateway.py`: task → profile → provider/model routing from
`config/llm.yaml`, fallback chain, circuit breaker, optional cache, structured output with one repair attempt, cost
estimation from `config/prices.yaml`. Tasks that carry buyer context (`cs_reply`, `intent_classify`, `rag_answer`,
`operator_chat`) are `local_only`: non-local providers are skipped. `FakeProvider` makes the whole system run offline.
Vendor SDKs may only be imported under `app/llm/providers/` (import-linter).

Provider-specific request fields live in config (`extra_body`), e.g. OpenRouter Qwen 3.5 needs
`reasoning: {enabled: false}` or it spends the whole token budget on hidden reasoning and returns empty content.

**Consequences.** Swapping models is configuration. Running buyer-facing tasks on a hosted model requires an explicit
decision; the eval flag `--allow-cloud-for-synthetic` does it only for synthetic datasets.
