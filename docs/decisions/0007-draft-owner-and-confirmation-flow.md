# ADR-0007: Who owns agent drafts, and how codes reach them

Status: accepted

**Context.** Draft-confirm binds a draft to `created_by`. Drafts triggered by a person (operator chat, dashboard
buttons) belong to that person. Drafts triggered by the system (a new buyer message) have no human requester.

**Decision.** System-triggered CS drafts are owned by the shop's reviewer: `shops.settings.cs_reviewer_user_id`, else
the first owner. The confirmation code is not shown at creation for system drafts; the owner requests one with
`POST /shops/{id}/actions/{action_id}/issue-code` (rotates the stored HMAC, one-time, 15-minute TTL) and confirms
with it. The agent principal never has `action:confirm`.

**Consequences.** Exactly one accountable human per side effect; codes never appear in model context or logs.
