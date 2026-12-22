"""Tool registry and ToolRunner: validate -> authorise (audited) -> draft or run -> wrap as untrusted."""

from __future__ import annotations

import json
import time
from typing import Any

from pydantic import ValidationError

from app.agent.untrusted import wrap_untrusted
from app.audit.service import audit
from app.core.logging import get_logger
from app.modules.alerts.guardrails import GuardrailViolation
from app.rbac.authorize import authorize, resolve_permissions
from app.rbac.permissions import Permission
from app.tools.base import Tool, ToolContext, ToolResult
from app.tools.builtin import ALL_TOOLS, ToolRefused
from app.tools.drafts import create_draft

log = get_logger(__name__)
MAX_OUTPUT_CHARS = 6000


class ToolRegistry:
    def __init__(self, tools: list[type[Tool]] | None = None) -> None:
        self._tools: dict[str, Tool] = {t.name: t() for t in (tools or ALL_TOOLS)}

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def allowed_for(self, permissions: frozenset[Permission]) -> list[Tool]:
        """Only tools the principal may use are exposed to the model."""
        return [t for t in self._tools.values() if Permission(t.permission) in permissions]


class ToolRunner:
    def __init__(self, registry: ToolRegistry | None = None) -> None:
        self.registry = registry or ToolRegistry()

    async def exposed_tools(self, ctx: ToolContext) -> list[Tool]:
        _, perms = await resolve_permissions(ctx.db, ctx.principal, ctx.shop_id)
        return self.registry.allowed_for(perms)

    async def execute(self, ctx: ToolContext, name: str, raw_args: dict[str, Any]) -> ToolResult:
        started = time.perf_counter()
        tool = self.registry.get(name)
        if tool is None:
            await self._audit(ctx, name, "deny", {"reason": "unknown_tool"})
            return ToolResult(ok=False, message=f"công cụ không tồn tại: {name[:40]}")
        # The model can never choose the shop or the user: strip any such keys outright.
        args_in = {k: v for k, v in (raw_args or {}).items() if k not in ("shop_id", "user_id", "created_by")}
        try:
            args = tool.InputModel.model_validate(args_in)
        except ValidationError as exc:
            fields = ",".join(".".join(str(p) for p in e["loc"]) for e in exc.errors())
            await self._audit(ctx, name, "invalid", {"fields": fields})
            return ToolResult(ok=False, message=f"tham số không hợp lệ: {fields}")

        decision = await authorize(ctx.db, ctx.principal, ctx.shop_id, tool.permission, ("tool", name))
        if not decision.allow:
            return ToolResult(ok=False, message="không có quyền dùng công cụ này")

        if tool.requires_confirmation:
            try:
                payload = await tool.build_payload(ctx, args)
            except (ToolRefused, GuardrailViolation) as exc:
                reasons = getattr(exc, "reasons", [str(exc)])
                await self._audit(ctx, name, "refused", {"reasons": reasons})
                return ToolResult(
                    ok=False, message="bản nháp bị từ chối: " + "; ".join(reasons), data={"refused": reasons}
                )
            owner = ctx.draft_owner_id
            if owner is None:
                if ctx.principal.kind != "user":
                    return ToolResult(ok=False, message="không có người duyệt cho bản nháp")
                import uuid

                owner = uuid.UUID(ctx.principal.id)
            assert tool.action_kind is not None
            draft = await create_draft(
                ctx.db,
                shop_id=ctx.shop_id,
                created_by=owner,
                kind=tool.action_kind,
                payload=payload,
                actor=ctx.principal,
                agent_run_id=ctx.agent_run_id,
                meta={"tool": name},
            )
            return ToolResult(
                ok=True,
                message="Đã tạo bản nháp, chờ xác nhận: " + draft.description,
                pending_action_id=str(draft.action_id),
                confirmation_code=draft.code,
                data={"description": draft.description, "payload_hash_prefix": draft.payload_hash_prefix},
            )

        result = await tool.run(ctx, args)
        await self._audit(
            ctx, name, "ok" if result.ok else "error", {"latency_ms": int((time.perf_counter() - started) * 1000)}
        )
        return result

    async def _audit(self, ctx: ToolContext, name: str, decision: str, details: dict[str, Any]) -> None:
        await audit(
            actor_type=ctx.principal.actor_type,
            actor_id=ctx.principal.id,
            shop_id=ctx.shop_id,
            action=f"tool:{name}",
            resource_type="tool",
            resource_id=name,
            decision=decision,
            details=details,
        )


def result_for_model(name: str, result: ToolResult) -> str:
    """What the LLM sees: size-limited, wrapped as untrusted data, never the confirmation code."""
    visible = {
        "ok": result.ok,
        "message": result.message,
        "data": result.data,
        "pending_action_id": result.pending_action_id,
    }
    body = json.dumps(visible, ensure_ascii=False, default=str)
    if len(body) > MAX_OUTPUT_CHARS:
        body = body[:MAX_OUTPUT_CHARS] + "…[truncated]"
    return wrap_untrusted(body, source=f"tool:{name}")
