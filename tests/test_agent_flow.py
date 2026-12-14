"""通过公开事件流验证阶段衔接、终止条件及单轮状态隔离。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from cathy.agent import Agent, AgentConfig
from cathy.context import ContextAssembler
from cathy.contracts import AgentRequest, ModelEvent, ModelResponse, ModelTurnState
from cathy.hooks import HookDecision, HookManager
from cathy.llm_errors import AgentFailure, LLMCallError
from cathy.plugins import PluginRegistry
from cathy.session.store import SessionStore


def block_input(_event):
    return HookDecision(block=True, block_reason="输入被拒绝", rewrite_user_input="已改写")


def reject_first_answer(event):
    if event.payload["step"] == 0:
        return HookDecision(block=True, block_reason="请补充依据")
    return HookDecision.noop()


def reject_every_answer(_event):
    return HookDecision(block=True, block_reason="请继续完善")


def hooks_for(event, function):
    return HookManager({event: [{"hooks": [{
        "type": "python", "target": f"{__name__}:{function}",
    }]}]})


class StreamingModel:
    model = "flow-test"

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def astream(self, request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        yield ModelEvent(type="text_delta", text=response.text)
        yield ModelEvent(type="response_completed", response=response)


class PausedModel:
    model = "paused-test"

    def __init__(self):
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def astream(self, request):
        try:
            yield ModelEvent(type="reasoning_delta", text="分析中")
            yield ModelEvent(type="text_delta", text="部分内容")
            self.waiting.set()
            await self.release.wait()
            yield ModelEvent(
                type="response_completed", response=ModelResponse(text="完整回答"),
            )
        finally:
            self.closed = True


class AgentFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = SessionStore(Path(self.temporary.name) / "session.db")
        self.addCleanup(self.store.close)

    def agent(self, model, **kwargs):
        agent = Agent(
            llm=model,
            tools=PluginRegistry(plugins_dirs=[]),
            assembler=ContextAssembler(),
            store=self.store,
            **kwargs,
        )
        self.addAsyncCleanup(agent.task_registry.shutdown)
        return agent

    async def collect(self, agent, session, request, events=None):
        events = events if events is not None else []
        async for event in agent.astream(session, request):
            events.append(event)
        return events

    def assert_event_order(self, events, session, terminal):
        self.assertEqual([e.sequence for e in events], list(range(1, len(events) + 1)))
        self.assertEqual({e.session_id for e in events}, {session.id})
        self.assertEqual(len({e.run_id for e in events}), 1)
        endings = [e.type for e in events if e.type in {
            "run_completed", "run_failed", "run_pending", "run_cancelled",
        }]
        self.assertEqual(endings, [terminal])
        self.assertEqual(events[-1].type, terminal)

    async def test_blocked_request_stops_before_model_and_persists_once(self):
        model = StreamingModel([])
        agent = self.agent(model, hooks=hooks_for("UserPromptSubmit", "block_input"))
        session = self.store.create()
        events = await self.collect(
            agent, session, AgentRequest.from_text("原输入", metadata={"source": "test"}),
        )

        self.assertEqual([e.type for e in events], [
            "run_started", "request_submitted", "hook_blocked", "run_completed",
        ])
        self.assertEqual(model.requests, [])
        loaded = self.store.load(session.id)
        self.assertEqual([m.text for m in loaded.messages], ["已改写", "输入被拒绝"])
        self.assertEqual(loaded.messages[0].metadata, {"source": "test"})
        self.assert_event_order(events, session, "run_completed")

    async def test_stop_retry_preserves_delta_and_next_turn_starts_fresh(self):
        model = StreamingModel([
            ModelResponse(text="初稿", next_turn_state=ModelTurnState("first-response")),
            ModelResponse(text="补充后的回答"),
            ModelResponse(text="下一轮初稿"),
            ModelResponse(text="下一轮回答"),
        ])
        agent = self.agent(model, hooks=hooks_for("Stop", "reject_first_answer"))
        session = self.store.create()
        first = await self.collect(agent, session, "第一轮")
        second = await self.collect(agent, session, "第二轮")

        retry = model.requests[1]
        self.assertEqual(retry.turn_state.value, "first-response")
        self.assertEqual(len(retry.delta_messages), 1)
        self.assertEqual(retry.delta_messages[0]["role"], "system")
        self.assertIn("请补充依据", retry.delta_messages[0]["content"][0]["text"])
        self.assertIsNone(model.requests[2].turn_state)
        self.assertIsNone(model.requests[2].delta_messages)
        self.assertNotEqual(first[0].run_id, second[0].run_id)
        self.assertEqual([m.text for m in session.messages], [
            "第一轮", "补充后的回答", "第二轮", "下一轮回答",
        ])
        self.assert_event_order(first, session, "run_completed")
        self.assert_event_order(second, session, "run_completed")

    async def test_stop_rejections_cannot_exceed_main_loop_budget(self):
        model = StreamingModel([ModelResponse(text="回答")] * 2)
        agent = self.agent(
            model, config=AgentConfig(max_steps=2),
            hooks=hooks_for("Stop", "reject_every_answer"),
        )
        session = self.store.create()
        events = await self.collect(agent, session, "输入")

        self.assertEqual(len(model.requests), 2)
        self.assertEqual(sum(e.type == "hook_blocked" for e in events), 2)
        self.assertEqual(events[-2].type, "max_steps")
        self.assertEqual(events[-1].payload["reason"], "max_steps_exceeded")
        self.assert_event_order(events, session, "run_failed")

    async def test_model_failure_finishes_once_and_persists_diagnostic(self):
        failure = AgentFailure(
            stage="main_react", error_type="TimeoutError", reason="timeout",
            retryable=True, message="模拟超时",
        )
        model = StreamingModel([LLMCallError(failure)])
        agent = self.agent(model)
        session = self.store.create()
        events = await self.collect(agent, session, "输入")

        self.assertEqual([e.type for e in events][-3:], [
            "model_started", "llm_error", "run_failed",
        ])
        self.assertEqual(events[-2].payload["failure"], failure.to_dict())
        self.assertEqual(self.store.load(session.id).messages[-1].text,
                         events[-1].payload["content"])
        self.assert_event_order(events, session, "run_failed")

    async def test_stream_emits_deltas_before_response_is_complete(self):
        model = PausedModel()
        agent = self.agent(model)
        session = self.store.create()
        events = []
        task = asyncio.create_task(self.collect(agent, session, "输入", events))
        self.addAsyncCleanup(self.cancel_task, task)
        await asyncio.wait_for(model.waiting.wait(), timeout=2)

        self.assertEqual([e.type for e in events][-2:], [
            "model_reasoning_delta", "model_text_delta",
        ])
        self.assertFalse(task.done())
        self.assertEqual([m.role for m in session.messages], ["user"])
        model.release.set()
        await asyncio.wait_for(task, timeout=2)
        self.assertEqual(session.messages[-1].text, "完整回答")
        self.assertTrue(model.closed)
        self.assert_event_order(events, session, "run_completed")

    async def test_cancellation_closes_model_stream_and_stops_later_phases(self):
        model = PausedModel()
        agent = self.agent(model)
        session = self.store.create()
        events = []
        task = asyncio.create_task(self.collect(agent, session, "输入", events))
        self.addAsyncCleanup(self.cancel_task, task)
        await asyncio.wait_for(model.waiting.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertTrue(model.closed)
        self.assertEqual([m.role for m in session.messages], ["user"])
        self.assert_event_order(events, session, "run_cancelled")

    async def cancel_task(self, task):
        if not task.done():
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    unittest.main()
