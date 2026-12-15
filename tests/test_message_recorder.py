"""验证消息分流、失败一致性，以及后台消息的事务和重复续跑。"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from cathy.agent import Agent
from cathy.context import ContextAssembler
from cathy.contracts import (
    AgentRequest, AttachmentRef, ImageBlock, ModelResponse, ModelToolCall,
    ModelTurnState, RunContext, TextBlock, ToolInvocation, ToolResult, ToolTaskRecord,
)
from cathy.contracts.content import text_content
from cathy.llm_errors import AgentFailure, LLMCallError
from cathy.session import AsyncSessionStore, Message, MessageRecorder, SessionStore
from cathy.turn import EventFactory, TurnContext
from tests.test_agent_flow import StreamingModel
from tests.test_agent_model_client import _ConcurrentPlugin, _background_registry


def make_task(session_id, *, task_id="task-1", **updates):
    task = ToolTaskRecord(
        task_id=task_id, run_id="original-run", session_id=session_id,
        invocation=ToolInvocation("local-call", "analyze", {}), status="succeeded",
        provider_call_id="provider-call", latest_response_id="provider-response",
        result=ToolResult.succeeded(
            call_id="local-call", tool_name="analyze", content=text_content("后台结果"),
        ),
    )
    return task.with_updates(**updates) if updates else task


class MessageRecorderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.db_path = Path(self.temporary.name) / "sessions.db"
        self.store = SessionStore(self.db_path)
        self.addCleanup(self.store.close)
        self.session = self.store.create()
        self.recorder = MessageRecorder(self.store)

    def turn(self, session=None):
        session = session or self.session
        context = RunContext()
        return TurnContext(
            session, None, context,
            EventFactory(run_id=context.run_id, session_id=session.id),
        )

    async def test_user_and_final_are_persisted_without_duplicate_model_context(self):
        turn = self.turn()
        request = AgentRequest.from_text("用户输入", metadata={"source": "test"})
        await self.recorder.record_user(turn, request)
        self.assertEqual(turn.messages, [])
        self.assertIsNone(turn.delta_messages)
        turn.messages = await ContextAssembler().aassemble(self.session)
        self.assertEqual(sum(m["role"] == "user" for m in turn.messages), 1)
        before = list(turn.messages)
        await self.recorder.record_final(turn, "最终回答")
        self.assertEqual(turn.messages, before)
        loaded = self.store.load(self.session.id)
        self.assertEqual([m.text for m in loaded.messages], ["用户输入", "最终回答"])
        self.assertEqual(loaded.messages, self.session.messages)
        self.assertEqual(loaded.messages[0].metadata, request.metadata)

    async def test_tool_rounds_preserve_order_multimodal_content_and_delta_isolation(self):
        turn = self.turn()
        calls = tuple(ModelToolCall(f"call-{i}", "echo", {"value": i}) for i in range(3))
        first = ModelResponse(text="调用工具", tool_calls=calls[:2], reasoning="分析")
        await self.recorder.record_assistant(turn, first)
        ref = AttachmentRef(
            artifact_id="image-1", mime_type="image/png", sha256="a" * 64, size_bytes=10,
        )
        content = (TextBlock("观测"), ImageBlock(ref))
        await self.recorder.record_tool_result(turn, calls[0], ToolResult.succeeded(
            call_id=calls[0].id, tool_name="echo", content=content,
        ))
        await self.recorder.record_tool_result(turn, calls[1], ToolResult.failed(
            call_id=calls[1].id, tool_name="echo", message="被阻断", error_code="blocked",
        ))
        old_delta = turn.delta_messages
        self.assertEqual([m["tool_call_id"] for m in old_delta], ["call-0", "call-1"])
        await self.recorder.record_assistant(turn, ModelResponse(tool_calls=calls[2:]))
        await self.recorder.record_tool_result(turn, calls[2], ToolResult.succeeded(
            call_id=calls[2].id, tool_name="echo", content=text_content("新结果"),
        ))
        self.assertEqual([m["tool_call_id"] for m in old_delta], ["call-0", "call-1"])
        self.assertEqual([m["tool_call_id"] for m in turn.delta_messages], ["call-2"])
        loaded = self.store.load(self.session.id)
        self.assertEqual([m.role for m in loaded.messages], [
            "assistant", "tool", "tool", "assistant", "tool",
        ])
        self.assertEqual(loaded.messages[0].reasoning, "分析")
        self.assertEqual(loaded.messages[1].content, content)
        self.assertEqual(loaded.messages, self.session.messages)
        self.assertEqual([m.to_model_dict() for m in loaded.messages], turn.messages)

    async def test_temporary_context_and_stop_nudge_never_enter_history(self):
        turn = self.turn()
        self.recorder.inject_context(turn, "输入 Hook 上下文")
        self.assertIsNone(turn.delta_messages)
        self.recorder.inject_context(turn, "Stop Hook 改写提示", as_delta=True)
        self.assertEqual(turn.delta_messages, [turn.messages[-1]])
        self.assertEqual(len(turn.messages), 2)
        self.assertEqual(self.session.messages, [])
        self.assertEqual(self.store.load(self.session.id).messages, [])

    async def test_persistence_failure_does_not_mutate_any_memory_view(self):
        failing = MessageRecorder(AsyncMock(spec=AsyncSessionStore))
        failing.store.aappend_message.side_effect = OSError("模拟写库失败")
        turn = self.turn()
        turn.delta_messages = [{"role": "system", "content": []}]
        previous_delta = list(turn.delta_messages)
        with self.assertRaisesRegex(OSError, "写库失败"):
            await failing.record_assistant(turn, ModelResponse(tool_calls=(
                ModelToolCall("call", "echo", {}),
            )))
        self.assertEqual(turn.messages, [])
        self.assertEqual(turn.delta_messages, previous_delta)
        self.assertEqual(self.session.messages, [])

    async def test_continuation_reuses_message_after_commit_and_session_reload(self):
        task = make_task(self.session.id)
        self.store.create_tool_task(task)
        # 模拟数据库已提交、调用方在内存更新前退出。
        self.store.record_tool_task_result(self.session.id, task.task_id)
        first = await self.recorder.record_continuation(self.session, task)
        self.assertEqual(first["tool_call_id"], "provider-call")
        await self.recorder.record_continuation(self.session, task)
        reloaded = self.store.load(self.session.id)
        self.assertEqual(len(reloaded.messages), 1)
        self.assertEqual(len(self.session.messages), 1)
        await self.recorder.record_continuation(reloaded, task)
        self.assertEqual(len(reloaded.messages), 1)
        updated = self.store.load_tool_task(task.task_id)
        self.assertTrue(updated.metadata["continuation_message_persisted"])
        self.assertIsInstance(updated.metadata["continuation_message_id"], int)

    async def test_legacy_persisted_marker_reuses_existing_message(self):
        task = make_task(self.session.id, metadata={"continuation_message_persisted": True})
        self.store.create_tool_task(task)
        self.store.append_message(self.session.id, Message(
            role="tool", content=task.result.content,
            tool_call_id=task.provider_call_id, name=task.invocation.name,
        ))
        await self.recorder.record_continuation(self.session, task)
        await self.recorder.record_continuation(self.session, task)
        self.assertEqual(len(self.session.messages), 1)
        self.assertEqual(len(self.store.load(self.session.id).messages), 1)

    async def test_task_marker_failure_rolls_back_message_and_session_update(self):
        task = make_task(self.session.id)
        self.store.create_tool_task(task)
        self.store._conn.execute(
            "CREATE TEMP TRIGGER fail_marker BEFORE UPDATE OF metadata_json ON tool_tasks "
            "BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interruption"):
            await self.recorder.record_continuation(self.session, task)
        self.assertEqual(self.session.messages, [])
        self.assertEqual(self.store.load(self.session.id).messages, [])
        self.assertFalse(self.store.load_tool_task(task.task_id).metadata.get(
            "continuation_message_persisted",
        ))
        self.store._conn.execute("DROP TRIGGER fail_marker")
        await self.recorder.record_continuation(self.session, task)
        self.assertEqual(len(self.store.load(self.session.id).messages), 1)

    async def test_continuation_rejects_other_session_without_writing(self):
        task = make_task(self.session.id)
        self.store.create_tool_task(task)
        other = self.store.create()
        with self.assertRaisesRegex(ValueError, "session"):
            await self.recorder.record_continuation(other, task)
        self.assertEqual(self.store.load(self.session.id).messages, [])
        self.assertEqual(other.messages, [])

    async def test_two_async_connections_record_one_continuation_message(self):
        task = make_task(self.session.id)
        self.store.create_tool_task(task)
        first = await AsyncSessionStore.open(self.db_path)
        self.addAsyncCleanup(first.aclose)
        second = await AsyncSessionStore.open(self.db_path)
        self.addAsyncCleanup(second.aclose)
        await asyncio.gather(
            MessageRecorder(first).record_continuation(self.session, task),
            MessageRecorder(second).record_continuation(self.session, task),
        )
        self.assertEqual(len(self.session.messages), 1)
        self.assertEqual(len(self.store.load(self.session.id).messages), 1)

    async def test_failed_model_continuation_can_retry_without_duplicate_tool_result(self):
        error = LLMCallError(AgentFailure(
            stage="main_react", error_type="TimeoutError", reason="timeout",
            retryable=True, message="模拟超时",
        ))
        model = StreamingModel([
            ModelResponse(tool_calls=(ModelToolCall(
                "background-call", "analyze", {"value": "sample"},
            ),), next_turn_state=ModelTurnState("background-response")),
            error,
            ModelResponse(text="恢复完成"),
        ])
        agent = Agent(
            llm=model, tools=_background_registry(_ConcurrentPlugin()),
            assembler=ContextAssembler(), store=self.store,
        )
        self.addAsyncCleanup(agent.task_registry.shutdown)
        pending = await agent.arun(self.session, "后台分析")
        task_id = pending.pending_task_ids[0]
        failed = await agent.aresume_task(self.session, task_id)
        self.assertEqual(failed.status, "failed")
        completed = await agent.aresume_task(self.session, task_id)
        self.assertEqual(completed.content, "恢复完成")
        self.assertEqual(sum(m.role == "tool" for m in self.session.messages), 1)
        self.assertEqual(sum(m.role == "tool" for m in self.store.load(self.session.id).messages), 1)
        self.assertEqual(model.requests[-1].delta_messages[0]["tool_call_id"], "background-call")
        self.assertTrue(self.store.load_tool_task(task_id).metadata["continuation_delivered"])


if __name__ == "__main__":
    unittest.main()
