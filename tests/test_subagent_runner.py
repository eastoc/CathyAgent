"""SubagentRunner 主循环测试（不联网，伪造 LLM）。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cathy.agent import Agent
from cathy.context import ContextAssembler
from cathy.contracts import ModelRequest, ModelResponse, ModelToolCall, ModelTurnState, RunContext
from cathy.llm_errors import AgentFailure, LLMCallError
from cathy.plugins.executor import ToolExecutor
from cathy.plugins.base import ToolPlugin  # noqa: E402
from cathy.plugins.manifest import Execution, PluginManifest, ToolSpec  # noqa: E402
from cathy.plugins.registry import PluginRegistry, ToolView  # noqa: E402
from cathy.run_context import bind_run_context, current_run_context
from cathy.session import SessionStore
from cathy.subagent.runner import SubagentRunner  # noqa: E402
from tests.test_agent_flow import PausedModel, StreamingModel


class _StaticEchoPlugin(ToolPlugin):
    def initialize(self, config: dict[str, Any]) -> None:
        return None

    def execute(self, tool_name: str, params: dict[str, Any]) -> str:
        return f"echo:{params.get('msg', '')}"


def _make_manifest() -> PluginManifest:
    return PluginManifest(
        name="echo_p",
        version="0.0.1",
        description="echo",
        tools=[
            ToolSpec(
                name="echo",
                description="echo a message",
                input_schema={
                    "type": "object",
                    "properties": {"msg": {"type": "string"}},
                    "required": ["msg"],
                    "additionalProperties": False,
                },
            )
        ],
        permissions={},
        execution=Execution(runtime="python", entrypoint="<internal>:Echo"),
        metadata={"trust_level": "builtin"},
        source_dir=Path("."),
    )


def _build_view() -> ToolView:
    reg = PluginRegistry(plugins_dirs=[])
    reg.register_internal_plugin(_make_manifest(), _StaticEchoPlugin())
    return ToolView(reg)


def _make_tool_call(call_id: str, name: str, arguments: str) -> ModelToolCall:
    return ModelToolCall(
        id=call_id,
        name=name,
        arguments=json.loads(arguments),
        raw_arguments=arguments,
    )


def _make_response(
    *, content: str = "", tool_calls: list[ModelToolCall] | None = None
) -> ModelResponse:
    return ModelResponse(text=content, tool_calls=tuple(tool_calls or ()))


class _ScriptedLLM:
    """按统一模型协议调用顺序返回预设 response。"""

    model = "fake"

    def __init__(self, scripted: list[ModelResponse]) -> None:
        self._scripted = list(scripted)
        self.calls: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        if not self._scripted:
            raise AssertionError("LLM 调用次数超出脚本预设")
        return self._scripted.pop(0)


class SubagentRunnerTest(unittest.TestCase):
    def test_immediate_final_answer(self) -> None:
        llm = _ScriptedLLM([_make_response(content="42")])
        runner = SubagentRunner(
            llm=llm, tools=_build_view(), system_prompt="你是子 agent", max_steps=4
        )
        result = runner.run("hi")
        self.assertEqual(result.final_answer, "42")
        self.assertTrue(result.finished)
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(result.trace[-1]["type"], "final")

    def test_one_tool_call_then_final(self) -> None:
        llm = _ScriptedLLM(
            [
                _make_response(
                    tool_calls=[
                        _make_tool_call("c1", "echo", '{"msg": "ping"}')
                    ]
                ),
                _make_response(content="结论：echo:ping"),
            ]
        )
        runner = SubagentRunner(
            llm=llm, tools=_build_view(), system_prompt="sys", max_steps=4
        )
        result = runner.run("请调用 echo")
        self.assertTrue(result.finished)
        self.assertEqual(result.final_answer, "结论：echo:ping")

        types = [s["type"] for s in result.trace]
        self.assertIn("assistant_tool_calls", types)
        self.assertIn("tool_call", types)
        self.assertIn("tool_result", types)
        self.assertEqual(types[-1], "final")

        # 第二轮调用应当看到 tool 消息已被 append
        second_messages = llm.calls[1].messages
        roles = [m["role"] for m in second_messages]
        self.assertEqual(roles[:2], ["system", "user"])
        self.assertEqual(roles[-2], "assistant")
        self.assertEqual(roles[-1], "tool")
        self.assertEqual(second_messages[-1]["content"][0]["text"], "echo:ping")

    def test_max_steps_exit_when_loop_never_returns(self) -> None:
        infinite_call = _make_response(
            tool_calls=[_make_tool_call("c1", "echo", '{"msg": "x"}')]
        )
        llm = _ScriptedLLM([infinite_call, infinite_call])
        runner = SubagentRunner(
            llm=llm, tools=_build_view(), system_prompt="sys", max_steps=2
        )
        result = runner.run("loop")
        self.assertFalse(result.finished)
        self.assertIn("最大步数", result.final_answer)
        self.assertEqual(len(llm.calls), 2)

    def test_blocked_tool_returns_error_text(self) -> None:
        reg = PluginRegistry(plugins_dirs=[])
        reg.register_internal_plugin(_make_manifest(), _StaticEchoPlugin())
        view = ToolView(reg, blocked=["echo"])

        llm = _ScriptedLLM(
            [
                _make_response(
                    tool_calls=[_make_tool_call("c1", "echo", '{"msg": "x"}')]
                ),
                _make_response(content="完成"),
            ]
        )
        runner = SubagentRunner(
            llm=llm, tools=view, system_prompt="sys", max_steps=4
        )
        result = runner.run("尝试调用 echo")
        tool_results = [s for s in result.trace if s["type"] == "tool_result"]
        self.assertEqual(len(tool_results), 1)
        self.assertIn("不在", tool_results[0]["result"])


class AsyncSubagentRunnerTest(unittest.IsolatedAsyncioTestCase):
    def runner(self, model):
        return SubagentRunner(llm=model, tools=_build_view(), system_prompt="子任务")

    async def test_main_and_child_share_model_continuation(self):
        responses = [
            ModelResponse(
                text="调用工具", reasoning="需要数据",
                tool_calls=(_make_tool_call("c1", "echo", '{"msg":"ping"}'),),
                next_turn_state=ModelTurnState("resp"),
            ),
            ModelResponse(text="完成"),
        ]
        main, child = StreamingModel(responses), StreamingModel(responses)
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        store = self.enterContext(SessionStore(Path(tmp) / "test.db"))
        agent = Agent(llm=main, tools=_build_view(), assembler=ContextAssembler(), store=store)
        self.addAsyncCleanup(agent.task_registry.shutdown)
        session = store.create()
        await agent.arun(session, "任务")
        history = list(session.messages)
        result = await self.runner(child).arun("任务")
        self.assertEqual(result.final_answer, "完成")
        self.assertEqual(session.messages, history)
        a, b = main.requests[1], child.requests[1]
        self.assertEqual((a.stage, b.stage), ("main_react", "subagent_runner"))
        self.assertEqual(a.messages[-2:], b.messages[-2:])
        self.assertEqual(a.delta_messages, b.delta_messages)
        self.assertEqual(len(b.delta_messages), 1)
        self.assertEqual(a.turn_state, b.turn_state)
        self.assertEqual(b.turn_state.value, "resp")

    async def test_cancellation_closes_child_model_stream(self):
        model = PausedModel()
        task = asyncio.create_task(self.runner(model).arun("任务"))
        await asyncio.wait_for(model.waiting.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(model.closed)

    async def test_structured_model_failure_preserved(self):
        failure = AgentFailure(
            stage="subagent_runner", error_type="TimeoutError", reason="timeout",
            retryable=True, message="模拟超时",
        )
        result = await self.runner(StreamingModel([LLMCallError(failure)])).arun("任务")
        self.assertEqual(result.status, "failed")
        self.assertIs(result.failure, failure)
        self.assertEqual(result.trace[-1]["failure"], failure.to_dict())

    async def test_sync_model_inherits_child_context(self):
        class ContextModel(_ScriptedLLM):
            def generate(self, request):
                self.context = current_run_context()
                return super().generate(request)

        model = ContextModel([ModelResponse(text="完成")])
        child = RunContext().child()
        with bind_run_context(child):
            await self.runner(model).arun("任务")
        self.assertIs(model.context, child)

    async def test_sync_worker_uses_parent_event_loop(self):
        class LoopAwareModel(StreamingModel):
            async def astream(self, request):
                self.loop = asyncio.get_running_loop()
                async for event in super().astream(request):
                    yield event

        model = LoopAwareModel([ModelResponse(text="完成")])
        with ToolExecutor(_build_view()).bind_session("parent"):
            result = await asyncio.to_thread(self.runner(model).run, "任务")
        self.assertTrue(result.finished)
        self.assertIs(model.loop, asyncio.get_running_loop())


if __name__ == "__main__":
    unittest.main()
