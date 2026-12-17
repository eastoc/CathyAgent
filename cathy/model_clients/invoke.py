"""统一模型调用入口。"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Sequence

from ..contracts import (
    AttachmentResolver,
    ModelEvent,
    ModelRequest,
    ModelResponse,
    ModelTool,
    ModelTurnState,
)


def generate_model_response(
    llm: Any,
    messages: Sequence[dict[str, Any]],
    *,
    tools: Sequence[ModelTool] | None = None,
    tool_choice: str | None = "auto",
    stage: str,
    turn_state: ModelTurnState | None = None,
    delta_messages: Sequence[dict[str, Any]] | None = None,
    attachment_resolver: AttachmentResolver | None = None,
) -> ModelResponse:
    """通过 ModelClient 生成一轮响应。"""
    generate = getattr(llm, "generate", None)
    if not callable(generate):
        raise TypeError("模型客户端必须实现 generate(ModelRequest)")
    return generate(
        ModelRequest(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            stage=stage,
            turn_state=turn_state,
            delta_messages=delta_messages,
            attachment_resolver=attachment_resolver,
        )
    )


async def agenerate_model_response(
    llm: Any,
    messages: Sequence[dict[str, Any]],
    *,
    tools: Sequence[ModelTool] | None = None,
    tool_choice: str | None = "auto",
    stage: str,
    turn_state: ModelTurnState | None = None,
    delta_messages: Sequence[dict[str, Any]] | None = None,
    attachment_resolver: AttachmentResolver | None = None,
) -> ModelResponse:
    """优先调用原生 agenerate，同步客户端在线程池中兼容。

    兼容路径不能强制终止已经开始的同步网络请求，只用于迁移；provider
    adapter 应逐步实现原生异步接口。
    """

    request = ModelRequest(
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
        stage=stage,
        turn_state=turn_state,
        delta_messages=delta_messages,
        attachment_resolver=attachment_resolver,
    )
    agenerate = getattr(llm, "agenerate", None)
    if callable(agenerate):
        return await agenerate(request)

    # 同步模型也需要继承子任务的 RunContext。
    return await asyncio.to_thread(
        generate_model_response,
        llm,
        messages,
        tools=tools,
        tool_choice=tool_choice,
        stage=stage,
        turn_state=turn_state,
        delta_messages=delta_messages,
        attachment_resolver=attachment_resolver,
    )


async def astream_model_response(
    llm: Any,
    messages: Sequence[dict[str, Any]],
    *,
    tools: Sequence[ModelTool] | None = None,
    tool_choice: str | None = "auto",
    stage: str,
    turn_state: ModelTurnState | None = None,
    delta_messages: Sequence[dict[str, Any]] | None = None,
    attachment_resolver: AttachmentResolver | None = None,
) -> AsyncIterator[ModelEvent]:
    """优先转发原生模型流，否则把一次完整生成合成为标准事件流。"""
    request = ModelRequest(
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
        stage=stage,
        turn_state=turn_state,
        delta_messages=delta_messages,
        attachment_resolver=attachment_resolver,
    )
    astream = getattr(llm, "astream", None)
    if callable(astream):
        async for event in astream(request):
            yield event
        return

    yield ModelEvent(type="response_started")
    response = await agenerate_model_response(
        llm,
        messages,
        tools=tools,
        tool_choice=tool_choice,
        stage=stage,
        turn_state=turn_state,
        delta_messages=delta_messages,
        attachment_resolver=attachment_resolver,
    )
    if response.text:
        yield ModelEvent(type="text_delta", text=response.text)
    yield ModelEvent(type="response_completed", response=response)
