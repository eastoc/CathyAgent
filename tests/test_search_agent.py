"""SearchAgent 测试：query 扩写、web_search 调用与结果筛选。"""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from jsonschema import Draft202012Validator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from subagents.search_agent import SearchAgent  # noqa: E402
from cathy.contracts import JsonBlock, TextBlock, ToolExecutionPolicy, ToolResult  # noqa: E402
from cathy.plugins import PluginRegistry  # noqa: E402
from cathy.plugins.manifest import parse_manifest  # noqa: E402
from plugins.builtin.web_search.main import WebSearchPlugin  # noqa: E402


def _make_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


class _ScriptedLLM:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.calls: list[list[dict[str, Any]]] = []

    def chat(self, messages: list[dict[str, Any]], **_kwargs: Any) -> SimpleNamespace:
        self.calls.append(messages)
        if not self.outputs:
            raise AssertionError("LLM 调用次数超出脚本")
        return _make_response(self.outputs.pop(0))


class _FakeTools:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def call(self, tool_name: str, params: dict[str, Any]) -> str:
        self.calls.append({"tool": tool_name, "params": dict(params)})
        query = params["query"]
        if "max_completion_tokens" in query:
            return (
                "1. OpenAI Chat Completions 参数说明\n"
                "   链接: https://platform.openai.com/docs/api-reference/chat/create\n"
                "   摘要: max_tokens 已弃用，部分模型应使用 max_completion_tokens。"
            )
        return (
            "1. 无关网页\n"
            "   链接: https://example.com/unrelated\n"
            "   摘要: 这是一条无关摘要。"
        )


class _SlowTools:
    def __init__(self, delay: float = 0.2) -> None:
        self.delay = delay

    def get_execution_policy(self, tool_name: str) -> ToolExecutionPolicy:
        return ToolExecutionPolicy(max_concurrency=3)

    def call(self, tool_name: str, params: dict[str, Any]) -> str:
        time.sleep(self.delay)
        query = params["query"]
        return (
            f"1. {query}\n"
            f"   链接: https://example.com/{query}\n"
            f"   摘要: {query} summary"
        )


class SearchAgentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = Mock()
        plugin = WebSearchPlugin()
        plugin._client = self.client
        self.manifest = parse_manifest(PROJECT_ROOT / "plugins/builtin/web_search/plugin.yaml")
        self.registry = PluginRegistry([])
        self.registry.register_internal_plugin(self.manifest, plugin, skip_initialize=True)

    def test_builtin_plugin_returns_versioned_results_and_preserves_call_id(self) -> None:
        self.client.search.return_value = {"results": [{
            "title": "示例", "url": "https://example.com/doc", "content": "正文\n\n链接: 假链接",
        }]}
        result = asyncio.run(self.registry.acall_result("web_search", {"query": "test"}, call_id="c1"))
        self.assertEqual(result.call_id, "c1")
        self.assertEqual(result.status, "succeeded")
        block, = result.content
        self.assertIsInstance(block, JsonBlock)
        schema = self.manifest.tools[0].output_schema
        self.assertEqual(block.schema_id, schema["$id"])
        Draft202012Validator(schema).validate(block.value)
        self.assertEqual(block.value["results"][0]["summary"], "正文\n\n链接: 假链接")

        llm = _ScriptedLLM(['{}', '{"selected":[1]}'])
        answer = SearchAgent(llm=llm, tools=self.registry).run({"question": "test"})
        self.assertIn("https://example.com/doc", answer.final_answer)
        self.assertIn("正文 链接: 假链接", answer.final_answer)
        self.assertEqual(answer.trace[1]["status"], "succeeded")

    def test_empty_results_do_not_trigger_selection_or_create_pages(self) -> None:
        self.client.search.return_value = {"results": []}
        llm = _ScriptedLLM(["{}"])
        result = SearchAgent(llm=llm, tools=self.registry).run({"question": "test"})
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(result.status, "ok")
        self.assertIn("未找到相关结果", result.final_answer)

        legacy = Mock(spec=["call"])
        legacy.call.return_value = "未找到相关结果。"
        result = SearchAgent(llm=_ScriptedLLM(["{}"]), tools=legacy).run({"question": "test"})
        self.assertIn("未找到相关结果", result.final_answer)

    def test_failure_is_distinct_from_empty_search(self) -> None:
        self.client.search.side_effect = RuntimeError("provider unavailable")
        result = SearchAgent(llm=_ScriptedLLM(["{}"]), tools=self.registry).run({"question": "test"})
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.trace[1]["error_code"], "plugin_error")
        self.assertIn("provider unavailable", result.final_answer)

    def test_invalid_blocks_and_timeout_do_not_hide_other_queries(self) -> None:
        agent = SearchAgent(llm=_ScriptedLLM([]), tools=self.registry)

        def response(value, version="web_search.v1"):
            return ToolResult.succeeded(
                call_id="call", tool_name="web_search",
                content=(JsonBlock(value, schema_id=version), TextBlock("附加信息\n链接: 假链接")),
            )

        hit = {"title": "Example", "url": "https://example.com", "summary": "ok"}
        agent._search_queries_concurrently = Mock(return_value=[
            ("bad_schema", response({"results": [hit]}, "unknown.v1")),
            ("bad_page", response({"results": [{"url": 123}]})),
            ("timeout", ToolResult.timed_out(call_id="late", tool_name="web_search", timeout_seconds=1)),
            ("good", response({"results": [hit]})),
        ])
        state = agent._node_search_queries({"question": "test", "max_results_per_query": 1})
        self.assertEqual(state["candidates"], [{"query": "good", **hit}])
        self.assertEqual([step["error_code"] for step in state["trace"]], [
            "invalid_search_result", "invalid_search_result", "timeout", None,
        ])

    def test_typed_failure_from_sync_tool_survives_scheduler(self) -> None:
        tools = Mock(spec=["call"])
        tools.call.return_value = ToolResult.cancelled(call_id="", tool_name="web_search")
        agent = SearchAgent(llm=_ScriptedLLM(["{}"]), tools=tools)
        result = agent.run({"question": "test"})
        self.assertFalse(result.finished)
        self.assertEqual(result.trace[1]["status"], "cancelled")
        self.assertEqual(result.trace[1]["call_id"], "search_0")

    def test_expands_queries_searches_and_filters_results(self) -> None:
        llm = _ScriptedLLM(
            [
                '{"queries":["OpenAI max_completion_tokens unsupported max_tokens","unrelated query"]}',
                '{"selected":[1]}',
            ]
        )
        tools = _FakeTools()
        agent = SearchAgent(llm=llm, tools=tools)

        result = agent.run(
            {
                "question": "OpenAI 报 max_tokens unsupported 怎么办？",
                "max_queries": 2,
                "max_results_per_query": 3,
            }
        )

        self.assertTrue(result.finished)
        self.assertEqual([c["tool"] for c in tools.calls], ["web_search", "web_search"])
        self.assertCountEqual(
            [c["params"]["query"] for c in tools.calls],
            ["OpenAI max_completion_tokens unsupported max_tokens", "unrelated query"],
        )
        self.assertIn("https://platform.openai.com/docs/api-reference/chat/create", result.final_answer)
        self.assertNotIn("https://example.com/unrelated", result.final_answer)

    def test_search_queries_run_concurrently(self) -> None:
        llm = _ScriptedLLM(["{}"])
        agent = SearchAgent(llm=llm, tools=_SlowTools(delay=0.2))

        start = time.perf_counter()
        out = agent._search_queries_concurrently(["a", "b", "c"], max_results=1)
        elapsed = time.perf_counter() - start

        self.assertEqual([query for query, _raw in out], ["a", "b", "c"])
        self.assertLess(elapsed, 0.45)


if __name__ == "__main__":
    unittest.main()
