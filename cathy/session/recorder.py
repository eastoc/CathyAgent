"""集中维护持久化历史、本轮模型上下文和续跑增量。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Generic, TypeVar

from ..contracts import AgentRequest, ModelResponse, ModelToolCall, ToolResult, ToolTaskRecord
from ..contracts.content import text_content, text_model_content
from ..react.state import ReActState
from .models import Message, Session
from .store import AsyncSessionStore, SessionStore

if TYPE_CHECKING:
    from ..turn import TurnContext


_State = TypeVar("_State", bound=ReActState)


class MemoryRecorder(Generic[_State]):
    """共享消息编码及增量更新，子任务只写内存。"""

    async def _persist(self, turn: _State, message: Message) -> None:
        """会话记录器在内存更新前完成持久化。"""

    async def record_assistant(self, turn: _State, response: ModelResponse) -> Message:
        message = Message(
            role="assistant",
            content=text_content(response.text or ""),
            reasoning=response.reasoning,
            tool_calls=[{
                "id": call.id,
                "name": call.name,
                "arguments": dict(call.arguments),
                "raw_arguments": call.raw_arguments,
                "async_execution": call.async_execution,
            } for call in response.tool_calls],
        )
        await self._persist(turn, message)
        turn.messages.append(message.to_model_dict())
        # 每个模型响应拥有独立增量集合，保留上一轮请求持有的列表。
        turn.delta_messages = []
        return message

    async def record_tool_result(
        self, turn: _State, call: ModelToolCall, result: ToolResult,
    ) -> None:
        message = Message(
            role="tool", content=result.content, tool_call_id=call.id, name=call.name,
        )
        await self._persist(turn, message)
        model_message = message.to_model_dict()
        turn.messages.append(model_message)
        if turn.delta_messages is None:
            turn.delta_messages = []
        turn.delta_messages.append(model_message)


class MessageRecorder(MemoryRecorder["TurnContext"]):
    """写库成功后更新内存，临时指令只进入当前模型上下文。"""

    def __init__(self, store: SessionStore | AsyncSessionStore) -> None:
        self.store = store

    async def record_user(self, turn: TurnContext, request: AgentRequest) -> None:
        # 用户消息随后由 ContextAssembler 按预算装配，避免再次追加。
        await self._persist(turn, Message(
            role="user", content=request.content, metadata=dict(request.metadata),
        ))

    async def record_final(self, turn: TurnContext, content: str) -> None:
        await self._persist(turn, Message(
            role="assistant", content=text_content(content),
        ))

    def inject_context(
        self, turn: TurnContext, content: str, *, as_delta: bool = False,
    ) -> None:
        message = {"role": "system", "content": text_model_content(content)}
        turn.messages.append(message)
        if as_delta:
            turn.delta_messages = [message]

    async def record_continuation(
        self, session: Session, task: ToolTaskRecord,
    ) -> dict[str, Any]:
        """在 Store 的单个事务中记录后台结果及标记，重复续跑复用原消息。"""
        record = getattr(self.store, "arecord_tool_task_result", None)
        if callable(record):
            message = await record(session.id, task.task_id)
        else:
            message = self.store.record_tool_task_result(session.id, task.task_id)
        if message not in session.messages:
            session.append(message)
        return message.to_model_dict()

    async def _persist(self, turn: TurnContext, message: Message) -> None:
        session = turn.session
        append = getattr(self.store, "aappend_message", None)
        if callable(append):
            await append(session.id, message)
        else:
            self.store.append_message(session.id, message)
        session.append(message)
