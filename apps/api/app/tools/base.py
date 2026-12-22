"""Tool base class and context (spec 4.4). The model can never supply shop_id or user."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketplace.base import MarketplaceAdapter
from app.marketplace.factory import ConnectionInfo, build_adapter
from app.rbac.authorize import Principal


@dataclass
class ToolContext:
    principal: Principal
    shop_id: uuid.UUID
    db: AsyncSession
    request_id: str | None = None
    adapter_factory: Callable[[ConnectionInfo], MarketplaceAdapter] = build_adapter
    agent_run_id: uuid.UUID | None = None
    # The human on whose behalf a draft is created (agent runs triggered by messages use the shop's
    # designated reviewer); drafts are always confirmable only by this user.
    draft_owner_id: uuid.UUID | None = None
    extras: dict[str, Any] = field(default_factory=dict)


class ToolResult(BaseModel):
    ok: bool = True
    data: Any = None
    message: str = ""
    pending_action_id: str | None = None
    confirmation_code: str | None = None  # returned to the human UI only; never shown to the LLM


class Tool(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    InputModel: ClassVar[type[BaseModel]]
    risk: ClassVar[Literal["read", "write", "external"]]
    permission: ClassVar[str]
    requires_confirmation: ClassVar[bool] = False
    # For drafting tools: the draft-confirm ``kind`` produced.
    action_kind: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if getattr(cls, "risk", "read") in ("write", "external") and not cls.requires_confirmation:
            raise TypeError(f"{cls.__name__}: write/external tools must require confirmation")

    @classmethod
    def schema(cls) -> dict[str, Any]:
        return {"name": cls.name, "description": cls.description, "parameters": cls.InputModel.model_json_schema()}

    @abstractmethod
    async def run(self, ctx: ToolContext, args: BaseModel) -> ToolResult: ...

    async def build_payload(self, ctx: ToolContext, args: BaseModel) -> dict[str, Any]:
        """For confirmation-requiring tools: produce the canonical payload to store (validated, guarded)."""
        raise NotImplementedError
