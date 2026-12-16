"""主 Agent 与内存子任务共用的模型流和 ReAct 步进逻辑。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, TypeVar

from ..contracts import (
    AgentEvent, AttachmentResolver, ModelClient, ModelEvent, ModelResponse, ModelToolCall,
)
from ..model_clients import astream_model_response
from .state import EventFactory, ReActState


_State = TypeVar("_State", bound=ReActState)
_Phase = Callable[[_State, ModelResponse], AsyncIterator[AgentEvent]]


@dataclass(frozen=True)
class ReActLoop:
    llm: ModelClient
    stage: str
    max_steps: int
    attachment_resolver: AttachmentResolver | None = None

    async def astream(
        self,
        state: _State,
        *,
        events: EventFactory,
        execute_tools: _Phase[_State],
        finalize: _Phase[_State] | None = None,
        on_response: Callable[[_State, ModelResponse], Awaitable[None]] | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """每轮只消费一次模型流。驱动层负责工具策略和不同的结束语义。"""
        for step in range(self.max_steps):
            state.step = step
            yield events.create("model_started", {"step": step})
            response = None
            async for event in astream_model_response(
                self.llm,
                state.messages,
                tools=state.model_tools,
                stage=self.stage,
                turn_state=state.model_state,
                delta_messages=state.delta_messages,
                attachment_resolver=self.attachment_resolver,
            ):
                if event.type in {"response_completed", "response_incomplete"}:
                    response = event.response
                else:
                    progress = _model_progress(event, step, events)
                    if progress is not None:
                        yield progress

            if response is None:
                raise RuntimeError("模型事件流结束但没有完整 response")
            yield events.create("model_completed", {
                "step": step, "tool_call_count": len(response.tool_calls),
            })
            state.model_state = response.next_turn_state
            if on_response is not None:
                await on_response(state, response)

            phase = execute_tools if response.tool_calls else finalize
            if phase is None:
                state.finished = True
                yield events.create("run_completed", {
                    "step": step, "content": (response.text or "").strip(),
                })
                return
            async for output in phase(state, response):
                yield output
            if state.finished:
                return


def _model_progress(event: ModelEvent, step: int, events: EventFactory) -> AgentEvent | None:
    """将供应商无关的模型进度转换为有序的 Agent 事件。"""
    if event.type in {"text_delta", "reasoning_delta"}:
        return events.create(f"model_{event.type}", {"step": step, "text": event.text})
    if event.type == "tool_call_started":
        return events.create("model_tool_call_started", {"step": step, **event.metadata})
    if event.type == "tool_call_delta":
        return events.create("model_tool_call_delta", {
            "step": step, "delta": event.text, **event.metadata,
        })
    if event.type == "tool_call_completed":
        call = event.metadata.get("tool_call")
        payload = {
            "step": step,
            "item_id": event.metadata.get("item_id"),
            "output_index": event.metadata.get("output_index"),
        }
        if isinstance(call, ModelToolCall):
            payload.update({
                "call_id": call.id, "name": call.name,
                "arguments": dict(call.arguments), "async_execution": call.async_execution,
            })
        return events.create("model_tool_call_completed", payload)
    return None
