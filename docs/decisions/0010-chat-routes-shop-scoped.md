# ADR-0010: Operator chat is shop-scoped and streams provider tokens

Status: accepted (revised: streaming is now token-level)

**Decision.** `/shops/{shop_id}/chat` and `/shops/{shop_id}/chat/stream` (SSE) run the agent with the caller's
permissions in that shop. `/confirm CODE` in chat is handled by code, never by the model.

The SSE endpoint streams while the agent runs:

| Event | Meaning |
|---|---|
| `status` | request accepted |
| `token` | text delta from the provider (`LLMGateway.chat(..., on_delta=...)`; OpenAI-compatible providers use `stream: true`) |
| `discard` | the text streamed in this step preceded tool calls; clients clear it |
| `tool` | the agent is running a (read or drafting) tool |
| `done` | final reply, status, drafts (with the one-time code for the requester only) |
| `error` | error envelope without internals |

Providers without streaming deliver their final text as one delta. Once a delta has been sent, the gateway does
not switch to a fallback provider mid-answer; it fails the step instead.

**Consequences.** Real time-to-first-token for operators (1.3 s measured once with Qwen 3.5 9B on OpenRouter); the
`done` event carries the authoritative reply, so clients that ignore tokens still work.
