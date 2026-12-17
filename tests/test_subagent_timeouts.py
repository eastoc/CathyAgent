"""验证配置经过子 Agent 注册后成为调度器实际使用的超时策略。"""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from config.config import load_config
from cathy.contracts import ToolInvocation
from cathy.plugins import PluginRegistry
from cathy.plugins.manifest import parse_manifest
from cathy.plugins.scheduler import ToolScheduler
from cathy.runtime.bootstrap import _register_subagents, _subagent_timeouts
from cathy.subagent import SubagentResult
from plugins.builtin.web_search.main import WebSearchPlugin


class SubagentTimeoutTest(unittest.TestCase):
    def registry(self, cfg):
        registry = PluginRegistry([])
        manifest = parse_manifest(Path(__file__).resolve().parents[1] / "plugins/builtin/web_search/plugin.yaml")
        registry.register_internal_plugin(manifest, WebSearchPlugin(), skip_initialize=True)
        _register_subagents(registry, Mock(), None, cfg=cfg)
        self.addCleanup(registry.shutdown)
        return registry

    def test_missing_configuration_preserves_legacy_timeout(self):
        registry = self.registry({})
        for name in ("search_agent", "planner_executor"):
            self.assertEqual(registry.get_execution_policy(name).timeout_seconds, 30)

    def test_override_takes_precedence_and_other_agents_use_default(self):
        registry = self.registry({"SUBAGENT": {
            "default_timeout_sec": "80.5", "timeouts": {"search_agent": 150},
        }})
        self.assertEqual(registry.get_execution_policy("search_agent").timeout_seconds, 150)
        self.assertEqual(registry.get_execution_policy("planner_executor").timeout_seconds, 80.5)

    def test_project_configuration_is_loaded_and_applied(self):
        registry = self.registry(load_config())
        self.assertEqual(registry.get_execution_policy("search_agent").timeout_seconds, 120)
        self.assertEqual(registry.get_execution_policy("planner_executor").timeout_seconds, 300)

    def test_invalid_configuration_reports_field(self):
        for value in (0, -1, True, None, "bad", float("nan"), float("inf"), []):
            for field in ("default_timeout_sec", "timeouts"):
                section = {field: value if field != "timeouts" else {"search_agent": value}}
                with self.subTest(value=value, field=field):
                    with self.assertRaisesRegex(ValueError, "SUBAGENT\\."):
                        _subagent_timeouts({"SUBAGENT": section})
        for cfg in ({"SUBAGENT": []}, {"SUBAGENT": {"timeouts": []}}):
            with self.subTest(cfg=cfg), self.assertRaisesRegex(ValueError, "必须是映射"):
                _subagent_timeouts(cfg)

    def test_loaded_yaml_budget_is_enforced_by_scheduler(self):
        # 小预算用于验证调度器实际执行超时，不需要等待真实的 30/120 秒。
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("SUBAGENT:\n  timeouts:\n    search_agent: 0.01\n", encoding="utf-8")
            registry = self.registry(load_config(config))
        plugin = registry._loaded["search_agent"].instance
        def slow_run(_params):
            time.sleep(0.05)
            return SubagentResult(final_answer="late")
        plugin.subagent.run = slow_run
        result = asyncio.run(ToolScheduler(registry).execute(
            ToolInvocation(call_id="timeout", name="search_agent", arguments={"question": "test"}),
        ))
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(result.metadata["timeout_seconds"], 0.01)


if __name__ == "__main__":
    unittest.main()
