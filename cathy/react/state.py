"""每次 ReAct 执行独立的模型上下文与事件序号。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..contracts import AgentEvent, ModelTool, ModelTurnState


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


@dataclass(kw_only=True)
class ReActState:
    """主、子循环共享的短期状态，不持有会话或存储。"""

    step: int = 0
    finished: bool = False
    messages: list[dict[str, Any]] = field(default_factory=list)
    model_tools: list[ModelTool] | None = None
    model_state: ModelTurnState | None = None
    delta_messages: list[dict[str, Any]] | None = None
