"""验证真实委派路径中的工具策略继承、白名单和调度约束。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from cathy.agent import Agent
from cathy.context import ContextAssembler
from cathy.contracts import (
    AttachmentRef, ImageBlock, ModelResponse, ModelToolCall, ModelTurnState,
    RunContext, TextBlock, ToolInvocation, ToolResult,
)
from cathy.hooks import HookDecision, HookEvent, HookManager, POST_TOOL_USE, PRE_TOOL_USE
from cathy.plugins import PluginRegistry, ToolExecutor, ToolView
from cathy.run_context import bind_run_context, current_run_context
from cathy.session.store import SessionStore
from cathy.subagent import Subagent, SubagentResult, SubagentToolPlugin, build_subagent_tool_manifest
from cathy.subagent.runner import SubagentRunner
from tests.test_agent_with_hooks import (
    _ScriptedLLM, _SpyPlugin, _ToolCall, _build_response, _spy_manifest,
)


_events: list[HookEvent] = []


def record_pre(event: HookEvent) -> HookDecision:
    _events.append(event)
    return HookDecision.noop()


def block_tool(event: HookEvent) -> HookDecision:
    _events.append(event)
    return HookDecision(block=True, block_reason="测试禁止执行")


def rewrite_params(event: HookEvent) -> HookDecision:
    _events.append(event)
    return HookDecision(rewrite_params={"msg": "rewritten"})


def invalid_params(event: HookEvent) -> HookDecision:
    return HookDecision(rewrite_params={"msg": 42})


def record_post(event: HookEvent) -> HookDecision:
    _events.append(event)
    return HookDecision(inject_context="已审计")


def _hooks(
    pre: str = "record_pre", *, matcher: str = "echo", post_matcher: str | None = None,
) -> HookManager:
    return HookManager({
        PRE_TOOL_USE: [{"matcher": matcher, "hooks": [{
            "type": "python", "target": f"tests.test_tool_executor:{pre}",
        }]}],
        POST_TOOL_USE: [{"matcher": post_matcher or matcher, "hooks": [{
            "type": "python", "target": "tests.test_tool_executor:record_post",
        }]}],
    })


def _registry(plugin: _SpyPlugin | None = None, *, trust: str = "builtin") -> PluginRegistry:
    registry = PluginRegistry([])
    manifest = replace(_spy_manifest(), metadata={"trust_level": trust})
    registry.register_internal_plugin(manifest, plugin or _SpyPlugin())
    return registry


class _Worker(Subagent):
    name = "worker"
    description = "test worker"
    input_schema = {"type": "object"}

    def __init__(self, tools, llm=None) -> None:
        self.tools = tools
        self.llm = llm

    def run(self, params) -> SubagentResult:
        if self.llm is not None:
            return SubagentRunner(
                llm=self.llm, tools=self.tools, system_prompt="test", max_steps=2,
            ).run("echo")
        result = ToolExecutor(self.tools).execute(
            ToolInvocation("inner", "echo", {"msg": params.get("msg", "ping")})
        )
        return SubagentResult(final_answer=result.text)


class _DelayedPlugin(_SpyPlugin):
    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.max_active = 0
        self.cancelled = False
        self.delay = 0.03

    async def aexecute(self, tool_name, params):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            return self.execute(tool_name, params)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.active -= 1


def _register_worker(registry: PluginRegistry, worker: Subagent, **spec_updates) -> None:
    manifest = build_subagent_tool_manifest(worker)
    if spec_updates:
        manifest = replace(
            manifest, tools=[replace(manifest.tools[0], **spec_updates)],
        )
    registry.register_internal_plugin(manifest, SubagentToolPlugin(worker))


class AgentToolExecutionTest(unittest.TestCase):
    def setUp(self) -> None:
        _events.clear()

    def _agent(self, registry, model, hooks, permission_cfg=None):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        store = self.enterContext(SessionStore(Path(temporary) / "sessions.db"))
        agent = Agent(
            llm=model, tools=registry, hooks=hooks, permission_cfg=permission_cfg,
            assembler=ContextAssembler(token_budget=4096), store=store,
        )
        return agent, store.create()

    def _run_path(self, *, nested, hooks, permission_cfg=None, blocked=(), trust="builtin"):
        spy = _SpyPlugin()
        registry = _registry(spy, trust=trust)
        inner_model = _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("echo", '{"msg":"ping"}')]),
            _build_response("done"),
        ])
        if nested:
            worker = _Worker(ToolView(registry, blocked=blocked), inner_model)
            _register_worker(registry, worker)
            model = _ScriptedLLM([
                _build_response(tool_calls=[_ToolCall("worker", '{}')]),
                _build_response("done"),
            ])
        else:
            model = inner_model
        agent, session = self._agent(registry, model, hooks, permission_cfg)
        answer, _trace = agent.run(session, "test")
        self.assertEqual(answer, "done")
        tool_message = next(
            m for m in reversed(inner_model.saw_messages[-1]) if m["role"] == "tool"
        )
        return spy, tool_message["content"][0]["text"], session.id

    def test_main_and_nested_block_before_side_effects(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested):
                _events.clear()
                spy, feedback, session_id = self._run_path(
                    nested=nested, hooks=_hooks("block_tool"),
                )
                self.assertEqual(spy.calls, [])
                self.assertIn("[BLOCKED]", feedback)
                self.assertEqual([event.type for event in _events], [PRE_TOOL_USE])
                self.assertEqual(_events[0].session_id, session_id)

    def test_main_and_nested_rewrite_and_audit_once(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested):
                _events.clear()
                spy, feedback, session_id = self._run_path(
                    nested=nested, hooks=_hooks("rewrite_params"),
                )
                self.assertEqual(spy.calls, [{"tool": "echo", "params": {"msg": "rewritten"}}])
                self.assertIn("echo:rewritten", feedback)
                self.assertIn("[hook:PostToolUse] 已审计", feedback)
                self.assertEqual([event.type for event in _events], [PRE_TOOL_USE, POST_TOOL_USE])
                self.assertTrue(all(event.session_id == session_id for event in _events))
                self.assertEqual(_events[-1].payload["params"], {"msg": "rewritten"})

    def test_nested_uses_parent_permission_configuration(self) -> None:
        hooks = HookManager({PRE_TOOL_USE: [{"hooks": [{
            "type": "python", "target": "cathy.hooks.builtin:permission_gate",
        }]}]})
        spy, feedback, _ = self._run_path(
            nested=True, hooks=hooks, trust="untrusted",
            permission_cfg={"trust_policy": {"builtin": "allow", "untrusted": "deny"}},
        )
        self.assertEqual(spy.calls, [])
        self.assertIn("[BLOCKED]", feedback)

    def test_nested_rewritten_params_are_schema_validated(self) -> None:
        spy, feedback, _ = self._run_path(nested=True, hooks=_hooks("invalid_params"))
        self.assertEqual(spy.calls, [])
        self.assertIn("参数不合法", feedback)
        self.assertEqual(_events[-1].payload["error_code"], "invalid_arguments")

    def test_nested_view_cannot_call_hidden_tool(self) -> None:
        spy, feedback, _ = self._run_path(
            nested=True, hooks=_hooks(), blocked={"echo"},
        )
        self.assertEqual(spy.calls, [])
        self.assertIn("白名单", feedback)
        self.assertEqual(_events[-1].payload["error_code"], "tool_not_visible")

    def test_real_planner_inherits_tool_hooks(self) -> None:
        from subagents.planner_executor import PlannerExecutorSubagent

        spy = _SpyPlugin()
        registry = _registry(spy)
        planner_model = _ScriptedLLM([
            _build_response("1. echo"),
            _build_response(tool_calls=[_ToolCall("echo", '{"msg":"ping"}')]),
            _build_response("blocked"),
            _build_response('{"action":"finish","response":"done"}'),
        ])
        planner = PlannerExecutorSubagent(
            llm=planner_model, tools=ToolView(registry, allowed={"echo"}),
        )
        _register_worker(registry, planner)
        parent_model = _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("planner_executor", '{"goal":"echo"}')]),
            _build_response("done"),
        ])
        agent, session = self._agent(registry, parent_model, _hooks("block_tool"))
        agent.run(session, "test")
        self.assertEqual(spy.calls, [])
        self.assertEqual([event.type for event in _events], [PRE_TOOL_USE])
        self.assertEqual(_events[0].session_id, session.id)

    def test_nested_workers_link_to_parent_run_across_threads(self) -> None:
        registry = _registry()
        _register_worker(registry, _Worker(ToolView(registry)))
        outer = _Worker(ToolView(registry), _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("worker", "{}")]),
            _build_response("outer done"),
        ]))
        outer.name = "outer"
        _register_worker(registry, outer)
        model = _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("outer", "{}")]),
            _build_response("done"),
        ])
        agent, session = self._agent(registry, model, _hooks(matcher="*"))
        context = RunContext(run_id="root", metadata={"private": "internal-only"})

        async def collect():
            events = []
            async for event in agent.astream(session, "test", context=context):
                self.assertIsNone(current_run_context())
                events.append(event)
            return events

        events = asyncio.run(collect())
        self.assertEqual(events[-1].type, "run_completed")
        post = {e.matcher_target: e.meta for e in _events if e.type == POST_TOOL_USE}
        self.assertEqual(post["outer"]["run_id"], "root")
        self.assertEqual(post["worker"]["run_id"], post["outer"]["subagent_run_id"])
        self.assertEqual(post["worker"]["parent_run_id"], "root")
        self.assertEqual(post["echo"]["run_id"], post["worker"]["subagent_run_id"])
        self.assertEqual(post["echo"]["parent_run_id"], post["worker"]["run_id"])
        self.assertEqual(post["echo"]["root_run_id"], "root")
        self.assertEqual(len({meta["run_id"] for meta in post.values()}), 3)
        completed = next(e.payload for e in events if e.type == "tool_completed")
        self.assertEqual(completed["metadata"]["subagent_run_id"], post["worker"]["run_id"])
        self.assertNotIn("internal-only", str(post))
        self.assertNotIn("internal-only", completed["result"])

    def test_search_inherits_hooks_for_raw_search_tool(self) -> None:
        from subagents.search_agent import SearchAgent

        spy = _SpyPlugin()
        registry = PluginRegistry([])
        manifest = _spy_manifest()
        search_spec = replace(
            manifest.tools[0], name="web_search",
            input_schema={"type": "object"}, max_concurrency=3,
        )
        registry.register_internal_plugin(replace(manifest, tools=[search_spec]), spy)
        search = SearchAgent(
            llm=_ScriptedLLM([_build_response('{"queries":["a","b"]}')]),
            tools=ToolView(registry, allowed={"web_search"}),
        )
        _register_worker(registry, search)
        parent_model = _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("search_agent", '{"question":"test"}')]),
            _build_response("done"),
        ])
        agent, session = self._agent(
            ToolView(registry, blocked={"web_search"}), parent_model,
            _hooks("block_tool", matcher="web_search"),
        )
        _, trace = agent.run(session, "test")
        self.assertEqual(spy.calls, [])
        self.assertEqual(len(_events), 2)
        self.assertTrue(all(event.session_id == session.id for event in _events))
        search_result = next(e for e in trace.steps if e["type"] == "tool_result")
        self.assertEqual(search_result["error_code"], "subagent_failed")
        self.assertEqual(search_result["metadata"]["subagent_status"], "failed")
        self.assertEqual(
            {event.meta["run_id"] for event in _events},
            {search_result["metadata"]["subagent_run_id"]},
        )

    def test_nested_multimodal_tool_result_keeps_images(self) -> None:
        ref = AttachmentRef("image", "image/png", "a" * 64, 4)

        class ImagePlugin(_SpyPlugin):
            def execute(self, name, params):
                return ToolResult.succeeded(
                    call_id="", tool_name=name,
                    content=(TextBlock("observation"), ImageBlock(ref)),
                    artifacts=("image",),
                )

        registry = _registry(ImagePlugin())
        child_model = _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("echo", '{"msg":"ping"}')]),
            _build_response("done"),
        ])
        _register_worker(registry, _Worker(ToolView(registry), child_model))
        parent_model = _ScriptedLLM([
            _build_response(tool_calls=[_ToolCall("worker", '{}')]),
            _build_response("done"),
        ])
        agent, session = self._agent(registry, parent_model, _hooks())
        agent.run(session, "test")
        content = child_model.saw_messages[-1][-1]["content"]
        self.assertIn("已审计", content[0]["text"])
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["attachment"]["artifact_id"], ref.artifact_id)


class ToolExecutorSchedulingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _events.clear()

    async def test_shared_plugin_keeps_concurrent_run_contexts_separate(self) -> None:
        class Reader(_Worker):
            def run(self, params):
                context = current_run_context()
                context.metadata["nested"]["name"] = self.name
                return SubagentResult(final_answer=context.parent_run_id)

        plugin = SubagentToolPlugin(Reader(None))

        async def invoke(name):
            parent = RunContext(run_id=name, metadata={"nested": {}})
            with bind_run_context(parent):
                result = await plugin.aexecute("worker", {})
                self.assertIs(current_run_context(), parent)
                self.assertEqual(parent.metadata["nested"], {})
                self.assertEqual(json.loads(result.text)["final_answer"], name)
                return result.metadata["subagent_run_id"]

        first, second = await asyncio.gather(invoke("a"), invoke("b"))
        self.assertNotEqual(first, second)
        self.assertIsNone(current_run_context())

    async def test_nested_and_parent_calls_share_concurrency_limit(self) -> None:
        spy = _DelayedPlugin()
        registry = _registry(spy)
        _register_worker(registry, _Worker(ToolView(registry, allowed={"echo"})))
        executor = ToolExecutor(registry, hooks=_hooks())
        results = await asyncio.wait_for(executor.schedule_many([
            ToolInvocation("direct", "echo", {"msg": "direct"}),
            ToolInvocation("nested", "worker", {"msg": "nested"}),
        ], session_id="session"), timeout=2)
        self.assertTrue(all(result.status == "succeeded" for result in results))
        self.assertEqual(len(spy.calls), 2)
        self.assertEqual(spy.max_active, 1)
        self.assertEqual(spy.active, 0)

    async def test_concurrent_sessions_keep_their_own_hook_context(self) -> None:
        registry = _registry()
        _register_worker(registry, _Worker(ToolView(registry)))
        executor = ToolExecutor(registry, hooks=_hooks())
        await asyncio.gather(*(
            executor.aexecute(
                ToolInvocation(session, "worker", {"msg": session}), session_id=session,
            )
            for session in ("session-a", "session-b")
        ))
        self.assertEqual(len(_events), 4)
        for event in _events:
            self.assertEqual(event.session_id, event.payload["params"]["msg"])

    async def test_parent_timeout_cancels_nested_execution(self) -> None:
        spy = _DelayedPlugin()
        spy.delay = 1
        registry = _registry(spy)
        _register_worker(registry, _Worker(ToolView(registry)), timeout_seconds=0.05)
        executor = ToolExecutor(registry)
        result = await asyncio.wait_for(
            executor.aexecute(ToolInvocation("parent", "worker", {})), timeout=2,
        )
        await asyncio.sleep(0)
        self.assertEqual(result.status, "timed_out")
        self.assertTrue(spy.cancelled)
        self.assertEqual(spy.calls, [])

    async def test_async_child_inherits_parent_hooks(self) -> None:
        spy = _SpyPlugin()
        registry = _registry(spy)
        parent = ToolExecutor(registry, hooks=_hooks("block_tool"))
        child = ToolExecutor(ToolView(registry))
        with parent.bind_session("parent-session"):
            result = await child.aexecute(ToolInvocation("inner", "echo", {"msg": "ping"}))
        self.assertEqual(result.error_code, "blocked")
        self.assertEqual(spy.calls, [])
        self.assertEqual(_events[0].session_id, "parent-session")
        _events.clear()
        with parent.bind_session("same-executor"):
            await parent.aexecute(ToolInvocation("same", "echo", {"msg": "ping"}))
        self.assertEqual(_events[0].session_id, "same-executor")
        # 作用域退出后独立执行，不残留前一次父任务的策略。
        result = await child.aexecute(ToolInvocation("standalone", "echo", {"msg": "ping"}))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(len(spy.calls), 1)

    async def test_plugin_failure_is_typed_and_audited(self) -> None:
        class FailingPlugin(_SpyPlugin):
            def execute(self, name, params):
                raise RuntimeError("plugin failed")

        executor = ToolExecutor(_registry(FailingPlugin()), hooks=_hooks())
        result = await executor.aexecute(ToolInvocation("failure", "echo", {"msg": "ping"}))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "unhandled_exception")
        self.assertIn("plugin failed", result.text)
        self.assertEqual(_events[-1].payload["status"], "failed")

    async def test_child_does_not_inline_background_tool(self) -> None:
        spy = _SpyPlugin()
        registry = PluginRegistry([])
        manifest = _spy_manifest()
        registry.register_internal_plugin(replace(
            manifest, tools=[replace(manifest.tools[0], execution_mode="background")],
        ), spy)
        executor = ToolExecutor(registry, hooks=_hooks())
        result = await executor.aexecute(ToolInvocation("background", "echo", {"msg": "ping"}))
        self.assertEqual(result.error_code, "background_not_available")
        self.assertEqual(spy.calls, [])
        self.assertEqual(_events[-1].payload["status"], "failed")

    async def test_background_worker_keeps_context_until_completion(self) -> None:
        spy = _SpyPlugin()
        registry = _registry(spy)
        _register_worker(
            registry, _Worker(ToolView(registry, allowed={"echo"})),
            execution_mode="background",
        )
        model = _ScriptedLLM([
            ModelResponse(
                tool_calls=(ModelToolCall("outer", "worker", {}),),
                next_turn_state=ModelTurnState("response"),
            ),
            _build_response("done"),
        ])
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        store = self.enterContext(SessionStore(Path(temporary) / "sessions.db"))
        session = store.create()
        agent = Agent(
            llm=model, tools=registry, hooks=_hooks("block_tool", post_matcher="*"),
            assembler=ContextAssembler(token_budget=4096), store=store,
        )
        pending = await agent.arun(session, "test")
        self.assertEqual(pending.status, "pending")
        result = await agent.aresume_task(session, pending.pending_task_ids[0])
        self.assertEqual(result.content, "done")
        self.assertEqual(spy.calls, [])
        self.assertEqual(
            [(event.type, event.matcher_target) for event in _events],
            [(PRE_TOOL_USE, "echo"), (POST_TOOL_USE, "worker")],
        )
        self.assertTrue(all(event.session_id == session.id for event in _events))
        record = await agent.task_registry.aget(pending.pending_task_ids[0])
        self.assertEqual(_events[0].meta["parent_run_id"], pending.run_id)
        self.assertEqual(_events[0].meta["run_id"], record.result.metadata["subagent_run_id"])
        self.assertEqual(_events[1].meta["run_id"], pending.run_id)
        self.assertIn("[BLOCKED]", record.result.text)
        self.assertIn("已审计", record.result.text)


if __name__ == "__main__":
    unittest.main()
