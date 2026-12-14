"""一次请求或后台任务续跑的临时状态，不在 Agent 实例间共享。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    AgentEvent,
    AgentRequest,
    ModelResponse,
    ModelTool,
    ModelTurnState,
    RunContext,
)
from .session.models import Session


Continuation = tuple[ModelTurnState, list[dict[str, Any]], list[str]]


class EventFactory:
    """为同一次运行生成递增序号的事件。"""

    def __init__(self, *, run_id: str, session_id: str) -> None:
        self.run_id = run_id
        self.session_id = session_id
        self.sequence = 0

    def create(self, event_type: str, payload: dict[str, Any] | None = None) -> AgentEvent:
        self.sequence += 1
        return AgentEvent(
            type=event_type,
            run_id=self.run_id,
            session_id=self.session_id,
            sequence=self.sequence,
            timestamp=time.time(),
            payload=payload or {},
        )


@dataclass
class TurnContext:
    """由准备、模型生成、工具执行和回答处理四个阶段共同维护。

    Session 保存跨轮历史，RunContext 保存调用方关联信息，这里只保存当前
    执行段的状态。finished 表示该段已经产生终止事件，后台任务仍可继续运行。
    """

    session: Session
    request: AgentRequest | None
    run_context: RunContext
    events: EventFactory
    step: int = 0
    finished: bool = False
    messages: list[dict[str, Any]] = field(default_factory=list)
    model_tools: list[ModelTool] | None = None
    response: ModelResponse | None = None
    model_state: ModelTurnState | None = None
    delta_messages: list[dict[str, Any]] | None = None
    pending_task_ids: list[str] = field(default_factory=list)
    pending_group_id: str = ""
