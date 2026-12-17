"""通过公开入口验证装配、会话绑定、续跑和资源回收。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from cathy.contracts import ModelResponse, ModelToolCall, ModelTurnState, RunContext
from cathy.hooks import HookDecision
from cathy.runtime import build_runtime, open_runtime
from cathy.session import AsyncSessionStore, SessionStore
from tests.test_agent_model_client import _ConcurrentPlugin, _ScriptedModelClient, _background_registry


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = {
            "RUNTIME_PROFILE": "robot_harness",
            "SESSION": {"db_path": str(Path(tmp) / "test.db"), "artifacts_path": tmp},
        }
        self.model = _ScriptedModelClient([ModelResponse(text="完成")])
        self.model.close = Mock()
        self.model.aclose = AsyncMock()
        self.enterContext(patch("cathy.runtime.bootstrap._build_model", return_value=self.model))

    async def test_session_start_once_and_idempotent_cleanup(self):
        async with open_runtime(self.cfg) as runtime:
            with (
                patch.object(runtime.agent.tools, "attach_session") as attach,
                patch.object(runtime.hooks, "has_hooks_for", return_value=True),
                patch.object(runtime.hooks, "adispatch", return_value=HookDecision(inject_context="会话规则")) as hook,
            ):
                a, b = await asyncio.gather(runtime.open_session("one"), runtime.open_session())
                self.assertIs(a, b)
                attach.assert_called_once_with("one")
                hook.assert_awaited_once()
                self.assertEqual(runtime.agent.assembler.system_prompt.count("会话规则"), 1)
                with self.assertRaisesRegex(RuntimeError, "其他会话"):
                    await runtime.open_session("two")
            events = [e async for e in runtime.astream(a, "任务")]
            self.assertEqual(events[-1].payload["content"], "完成")
            await runtime.aclose()
        self.model.close.assert_called_once()
        self.model.aclose.assert_awaited_once()
        with self.assertRaises(RuntimeError):
            await runtime.store.alist_sessions()

    async def test_partial_startup_rolls_back_owned_resources(self):
        store = AsyncMock(spec=AsyncSessionStore)
        with (
            patch("cathy.runtime.bootstrap.AsyncSessionStore.open", return_value=store),
            patch("cathy.runtime.bootstrap.PluginRegistry.shutdown") as shutdown,
            patch("cathy.runtime.bootstrap._build_hooks", side_effect=ValueError("start")),
            self.assertRaisesRegex(ValueError, "start"),
        ):
            async with open_runtime(self.cfg):
                self.fail("启动失败不应进入上下文")
        self.model.close.assert_called_once()
        self.model.aclose.assert_awaited_once()
        shutdown.assert_called_once()
        store.aclose.assert_awaited_once()

    async def test_borrowed_store_remains_open_on_failure(self):
        with SessionStore(self.cfg["SESSION"]["db_path"]) as store:
            with (
                patch("cathy.runtime.bootstrap.Agent", side_effect=ValueError("start")),
                self.assertRaisesRegex(ValueError, "start"),
            ):
                build_runtime(self.cfg, store=store)
            self.assertEqual(store.list_sessions(), [])

    async def test_cleanup_continues_if_plugin_shutdown_fails(self):
        with self.assertRaisesRegex(RuntimeError, "shutdown"):
            async with open_runtime(self.cfg) as runtime:
                runtime.agent.tools.shutdown = Mock(side_effect=RuntimeError("shutdown"))
        self.model.close.assert_called_once()
        self.model.aclose.assert_awaited_once()
        with self.assertRaises(RuntimeError):
            await runtime.store.alist_sessions()

    async def open_background_runtime(self):
        self.cfg["RUNTIME_PROFILE"] = "general"
        self.model.responses.insert(0, ModelResponse(
            tool_calls=(ModelToolCall("call", "analyze", {"value": "sample"}),),
            next_turn_state=ModelTurnState("resp"),
        ))
        registry = _background_registry(_ConcurrentPlugin())
        self.enterContext(patch("cathy.runtime.bootstrap.PluginRegistry", return_value=registry))
        register_mcp = self.enterContext(patch("cathy.runtime.bootstrap._maybe_register_mcp"))
        runtime = await self.enterAsyncContext(open_runtime(self.cfg))
        register_mcp.assert_called_once()
        return runtime

    async def test_subagent_timeout_config_reaches_runtime(self):
        self.cfg["SUBAGENT"] = {
            "default_timeout_sec": 90, "timeouts": {"planner_executor": 240},
        }
        runtime = await self.open_background_runtime()
        policy = runtime.agent.tools.get_execution_policy("planner_executor")
        self.assertEqual(policy.timeout_seconds, 240)

    async def test_general_profile_and_pending_continuation(self):
        runtime = await self.open_background_runtime()
        session = await runtime.open_session()
        names = {tool.name for tool in runtime.agent.tools.list_tools()}
        self.assertTrue({"planner_executor", "read_skill"} <= names)
        self.assertNotIn("web_search", names)
        context = RunContext(episode_id="e1", env_idx=3, metadata={"source": "test"})
        events = [event async for event in runtime.astream(session, "任务", context=context)]
        starts = [e for e in events if e.type == "run_started"]
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[1].payload["episode_id"], "e1")
        self.assertEqual(starts[1].payload["env_idx"], 3)
        self.assertEqual(starts[1].payload["metadata"], context.metadata)
        self.assertIn("run_pending", [e.type for e in events])
        self.assertEqual(events[-1].type, "run_completed")
        self.assertEqual(events[-1].payload["content"], "完成")
        self.assertNotEqual(events[-1].run_id, events[0].run_id)

    async def test_arun_collects_trace_across_pending_segments(self):
        runtime = await self.open_background_runtime()
        session = await runtime.open_session()
        result = await runtime.arun(session, "任务")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.content, "完成")
        steps = [s["type"] for s in result.trace.steps]
        self.assertIn("pending", steps)
        self.assertEqual(steps[-1], "final")
