"""主 Agent 在公共循环状态上增加会话、请求和后台任务信息。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .contracts import AgentRequest, ModelTurnState, RunContext
from .react.state import EventFactory, ReActState
from .session.models import Session


Continuation = tuple[ModelTurnState, list[dict[str, Any]], list[str]]


@dataclass
class TurnContext(ReActState):
    session: Session
    request: AgentRequest | None
    run_context: RunContext
    events: EventFactory
    pending_task_ids: list[str] = field(default_factory=list)
    pending_group_id: str = ""
