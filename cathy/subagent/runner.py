"""仅保留本次调用的消息和 trace，模型步进由公共 ReActLoop 驱动。"""

from __future__ import annotations

from functools import partial
from typing import Any, AsyncIterator, Protocol

from ..contracts import AgentEvent, ModelClient, ModelResponse, ModelTool, RunContext, ToolInvocation
from ..contracts.content import text_model_content
from ..llm_errors import LLMCallError
from ..plugins.executor import ToolExecutor, current_session_id, run_in_tool_scope
from ..react import EventFactory, ReActLoop, ReActState
from ..run_context import current_run_context
from ..session.recorder import MemoryRecorder
from .base import SubagentResult


class _ToolsLike(Protocol):
    def model_tools(self) -> list[ModelTool]: ...
    def call(self, tool_name: str, params: dict[str, Any]) -> str: ...


class SubagentRunner:
    """PlannerExecutor 的步内 ReAct 执行器，不依赖 Session 或数据库。"""

    def __init__(
        self,
        *,
        llm: ModelClient,
        tools: _ToolsLike,
        system_prompt: str,
        max_steps: int = 8,
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.tool_executor = ToolExecutor(tools)
        self.system_prompt = system_prompt
        self.max_steps = max(1, int(max_steps))
        self.recorder = MemoryRecorder[ReActState]()

    def run(self, user_input: str) -> SubagentResult:
        """兼容同步 LangGraph 节点，异步调用方直接使用 arun。"""
        return run_in_tool_scope(self.arun(user_input))

    async def arun(self, user_input: str) -> SubagentResult:
        state = ReActState(
            messages=[
                {"role": "system", "content": text_model_content(self.system_prompt)},
                {"role": "user", "content": text_model_content(user_input)},
            ],
            model_tools=self.tools.model_tools() or None,
        )
        context = current_run_context() or RunContext()
        events = EventFactory(run_id=context.run_id, session_id=current_session_id())
        result = SubagentResult(final_answer="")
        loop = ReActLoop(llm=self.llm, stage="subagent_runner", max_steps=self.max_steps)
        try:
            async for event in loop.astream(
                state,
                events=events,
                execute_tools=partial(self._execute_tools, events=events),
            ):
                if event.type == "run_completed":
                    result.final_answer = event.payload["content"]
                    result.add("final", dict(event.payload))
                elif event.type in {"assistant_tool_calls", "tool_call", "tool_result"}:
                    result.add(event.type, dict(event.payload))
        except LLMCallError as exc:
            result.final_answer = (
                f"[subagent] LLM 调用失败: {exc.failure.error_type}: {exc.failure.message}"
            )
            result.finished = False
            result.status = "failed"
            result.failure = exc.failure
            result.add("llm_error", {"step": state.step, "failure": exc.failure.to_dict()})
            return result

        if not state.finished:
            result.final_answer = f"[subagent] 已达到最大步数 {self.max_steps}，提前结束。"
            result.finished = False
            result.status = "incomplete"
            result.add("max_steps", {"content": result.final_answer})
        return result

    async def _execute_tools(
        self, state: ReActState, response: ModelResponse, *, events: EventFactory,
    ) -> AsyncIterator[AgentEvent]:
        message = await self.recorder.record_assistant(state, response)
        yield events.create("assistant_tool_calls", {
            "step": state.step, "tool_calls": message.tool_calls,
        })
        for call in response.tool_calls:
            invocation = ToolInvocation(call_id=call.id, name=call.name, arguments=call.arguments)
            yield events.create("tool_call", {
                "step": state.step, "name": call.name, "args": dict(call.arguments),
            })
            result = await self.tool_executor.aexecute(
                invocation, async_execution=call.async_execution,
            )
            await self.recorder.record_tool_result(state, call, result)
            yield events.create("tool_result", {
                "step": state.step, "name": call.name, "result": result.text,
            })
