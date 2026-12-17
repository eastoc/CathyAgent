"""配置组合、旧版迁移、离线命令和实际运行时装配。"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yaml

from cathy.cli import amain
from cathy.config import load_config, load_settings
from cathy.config.inspection import inspect_config
from cathy.config.routes import model_routes
from cathy.contracts import ToolInvocation
from cathy.model_clients import build_model_client
from cathy.runtime import open_runtime
from config.config import get_llm


class ConfigFiles:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"CATHY_PROFILE": "", "CATHY_MODEL": ""}))
        self.path = self.root / "config.yaml"
        self.base = {
            "version": 1,
            "profile": "work",
            "model": {"default": "a", "defaults": {"max_retries": 5}},
            "agent": "main",
            "session": {"db_path": str(self.root / "session.db"), "artifacts_path": str(self.root)},
        }
        self.write("config.yaml", self.base)
        self.write("agents/main.yaml", {"max_steps": 9, "extra_system": "do-not-show"})
        self.write(
            "agents/planner_executor.yaml",
            {
                "timeout_sec": 45,
                "max_iterations": 3,
                "max_steps_per_iteration": 2,
                "allowed_tools": [],
            },
        )
        self.write(
            "profiles/work.yaml",
            {
                "plugins": ["current_datetime"],
                "skills": False,
                "subagents": ["planner_executor"],
                "model": {"roles": {"planner": "b"}},
            },
        )
        for name in ("a", "b"):
            self.write(
                f"llm/{name}.yaml",
                {
                    "api_key": "${LOCAL_TEST_KEY}",
                    "model": name,
                    "api_base": "https://example.invalid/do-not-show",
                    "store": "false",
                    "max_retries": 0,
                },
            )
        (self.root / ".env").write_text("LOCAL_TEST_KEY=do-not-show\n", encoding="utf-8")

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(yaml.safe_dump(value), encoding="utf-8")


class ConfigTest(ConfigFiles, unittest.TestCase):
    def test_precedence_and_partial_overrides(self):
        self.write(
            "config.local.yaml",
            {
                "agent": {"max_steps": 17},
                "plugins": [],
                "subagents": {"planner_executor": {"max_iterations": 4}},
                "model": {"default": "b", "providers": {"a": {"timeout_sec": 50}}},
            },
        )
        self.assertEqual(load_settings(self.path).model.default, "b")
        with patch.dict(os.environ, {"CATHY_MODEL": "a", "LOCAL_TEST_KEY": "override"}):
            cfg = load_settings(self.path)
            self.assertEqual(cfg.model.default, "a")
            self.assertEqual(cfg.model.providers["a"].api_key, "override")
            self.assertEqual(load_settings(self.path, model="b").model.default, "b")
        self.assertEqual(cfg.model.providers["a"].timeout_sec, 50)
        self.assertEqual(cfg.agent.extra_system, "do-not-show")
        self.assertEqual(cfg.agent.max_steps, 17)
        self.assertEqual(cfg.plugins, [])
        self.assertEqual(cfg.subagents.planner_executor.max_iterations, 4)
        self.assertEqual(cfg.subagents.planner_executor.timeout_sec, 45)
        self.assertNotIn("do-not-show", repr(cfg))

    def test_profile_and_provider_precedence_matrix(self):
        self.write(
            "profiles/alt.yaml",
            {
                "agent": {"max_steps": 13},
                "model": {
                    "default": "b",
                    "defaults": {"max_retries": 8},
                    "providers": {"a": {"store": True}},
                },
            },
        )
        self.write(
            "config.local.yaml",
            {
                "profile": "alt",
                "model": {
                    "providers": {
                        "a": {"store": False, "max_retries": 1, "max_output_tokens": None},
                    }
                },
            },
        )
        local = load_settings(self.path)
        self.assertEqual((local.agent.max_steps, local.model.default), (13, "b"))
        self.assertEqual(local.model.providers["b"].max_retries, 0)
        self.assertEqual(local.model.providers["a"].max_retries, 1)
        self.assertFalse(local.model.providers["a"].store)
        self.assertIsNone(local.model.providers["a"].max_output_tokens)
        with patch.dict(os.environ, {"CATHY_PROFILE": "work", "CATHY_MODEL": "a"}):
            env = load_settings(self.path)
            self.assertEqual((env.agent.max_steps, env.model.default), (9, "a"))
            cli = load_settings(self.path, profile="alt", model="b")
            self.assertEqual((cli.agent.max_steps, cli.model.default), (13, "b"))

    def test_duplicate_yaml_keys_rejected_without_values_and_anchors_work(self):
        path = self.root / "config.local.yaml"
        path.write_text("agent:\n  max_steps: 5\n  max_steps: do-not-show\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "重复.*config.local.yaml.*3") as raised:
            load_settings(self.path)
        self.assertNotIn("do-not-show", str(raised.exception))
        path.write_text("agent:\n  <<: &base {max_steps: 5}\n  max_steps: 7\n", encoding="utf-8")
        self.assertEqual(load_settings(self.path).agent.max_steps, 7)

    def test_provider_aliases_are_resolved_before_overrides(self):
        self.write(
            "llm/a.yaml",
            {
                "client_type": "RESPONSES",
                "base_url": "https://test.invalid",
                "model": "a",
            },
        )
        self.write(
            "config.local.yaml",
            {
                "model": {
                    "providers": {
                        "a": {"api_base": "https://local.invalid"},
                        "b": {"base_url": "https://local.invalid"},
                    }
                }
            },
        )
        cfg = load_settings(self.path)
        self.assertEqual(cfg.model.providers["a"].type, "responses")
        for provider in cfg.model.providers.values():
            self.assertEqual(provider.api_base, "https://local.invalid")

    def test_references_expand_once_before_selection_and_merge(self):
        self.write("config.yaml", dict(self.base, profile="${SCENE}", agent="${AGENT_FILE}"))
        self.write("config.local.yaml", {"subagents": ["${WORKER}"]})
        with patch.dict(
            os.environ,
            {
                "SCENE": "work",
                "AGENT_FILE": "main",
                "WORKER": "planner_executor",
                "LOCAL_TEST_KEY": "literal-${SCENE}",
            },
        ):
            settings = load_settings(self.path)
        self.assertEqual(settings.agent.max_steps, 9)
        self.assertEqual(settings.subagents.planner_executor.timeout_sec, 45)
        self.assertEqual(settings.model.providers["a"].api_key, "literal-${SCENE}")

    def test_replaced_and_forbidden_references_are_not_loaded(self):
        self.write("config.yaml", dict(self.base, subagents=["absent"], mcp={"servers": ["missing"]}))
        self.write("config.local.yaml", {"mcp": {"servers": []}})
        self.assertEqual(load_settings(self.path).subagents.planner_executor.timeout_sec, 45)
        self.write("profiles/robot_harness.yaml", {})
        self.write("config.local.yaml", {"profile": "robot_harness", "mcp": {"enabled": True}})
        self.assertFalse(load_settings(self.path).mcp.enabled)

    def test_role_lookup_matches_runtime_after_agent_override(self):
        self.write("config.local.yaml", {"subagents": {"planner_executor": {"model": "a"}}})
        cfg = load_config(self.path)
        for role in ("planner", "executor"):
            self.assertEqual(model_routes(cfg)[role], "a")
            self.assertEqual(get_llm(cfg, role=role)["name"], "a")
            self.assertEqual(get_llm(cfg, name="a", role=role)["name"], "a")

    def test_legacy_list_and_environment_overrides(self):
        self.write(
            "config.yaml",
            {
                "LLM": {"provider": "old"},
                "LLM_API": [
                    {"name": "old", "model": "old-model"},
                    {"name": "other", "model": "other-model"},
                ],
            },
        )
        self.assertEqual(get_llm(load_config(self.path))["model"], "old-model")
        with patch.dict(os.environ, {"CATHY_MODEL": "other", "CATHY_PROFILE": "robot_harness"}):
            cfg = load_config(self.path)
            self.assertEqual(get_llm(cfg)["model"], "other-model")
            self.assertEqual(cfg["RUNTIME_PROFILE"], "robot_harness")
            cfg = load_config(self.path, model="old", profile="general")
            self.assertEqual(get_llm(cfg)["model"], "old-model")
            self.assertEqual(cfg["RUNTIME_PROFILE"], "general")

    def test_show_filters_hooks_and_disabled_servers(self):
        self.write(
            "config.local.yaml",
            {
                "hooks": {
                    name: [{"hooks": [{"type": "command", "command": "hidden"}]}]
                    for name in ("Stop", "PreToolUse")
                },
                "mcp": {"enabled": False, "servers": {"offline": {"command": "hidden"}}},
            },
        )
        cfg = load_config(self.path)
        report = inspect_config(cfg)
        self.assertEqual(report["hooks"], ["PreToolUse"])
        self.assertFalse(report["permission_gate_configured"])
        self.assertEqual(report["mcp"]["servers"], [])
        cfg["HOOKS_PROFILE"] = "full"
        self.assertEqual(inspect_config(cfg)["hooks"], ["PreToolUse", "Stop"])

    def test_selected_lists_replace_instead_of_appending(self):
        self.write("config.local.yaml", {"subagents": [], "mcp": {"servers": []}})
        self.assertEqual(load_config(self.path)["SUBAGENT"]["agents"], {})

    def test_zero_false_and_legacy_role_resolution(self):
        cfg = load_config(self.path)
        self.assertEqual(get_llm(cfg, role="planner")["name"], "b")
        self.assertEqual(get_llm(cfg, role="policy")["name"], "a")
        self.assertEqual(get_llm(cfg, role="executor")["name"], "a")
        with patch("cathy.model_clients.factory.OpenAIResponsesClient") as client:
            build_model_client(get_llm(cfg))
            self.assertEqual(client.call_args.kwargs["max_retries"], 0)
            self.assertIs(client.call_args.kwargs["store"], False)
            build_model_client({"api_base": "test", "model": "x", "store": "false", "max_retries": 0})
            self.assertFalse(client.call_args.kwargs["store"])
            self.assertEqual(client.call_args.kwargs["max_retries"], 0)
        self.write("config.yaml", {"LLM": {"provider": "b", "roles": ["policy"]}})
        self.assertEqual(get_llm(load_config(self.path), role="policy")["name"], "b")

    def test_legacy_file_reference_and_list(self):
        self.write("config.yaml", {"LLM": {"provider": "test", "test": "llm/b.yaml"}})
        self.assertEqual(get_llm(load_config(self.path))["model"], "b")
        self.write("config.yaml", {"LLM_API": [{"name": "old", "model": "old-model"}]})
        self.assertEqual(get_llm(load_config(self.path))["model"], "old-model")

    def test_invalid_config_does_not_echo_values(self):
        for overlay, field in [
            ({"agent": {"max_step": "do-not-show"}}, "max_step"),
            ({"agent": {"max_steps": True}}, "max_steps"),
            ({"permission": {"trust_policy": {"bultin": "deny"}}}, "trust_policy"),
            ({"profile": False}, "profiles"),
            ({"model": {"roles": {"search": "unknown"}}}, "search"),
            ({"model": {"providers": {"a": {"store": "do-not-show"}}}}, "store"),
            ({"sandbox": {"max_timeout_sec": 1}}, "max_timeout_sec"),
            ({"subagents": {"planner_executor": {"timeout_sec": 0}}}, "timeout_sec"),
            ({"hooks": {"PreToolUse": [{"hooks": [{"type": "python"}]}]}}, "target"),
            ({"mcp": {"enabled": True, "servers": {"broken": {}}}}, "broken"),
        ]:
            self.write("config.local.yaml", overlay)
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, field) as raised:
                    load_settings(self.path)
                self.assertNotIn("do-not-show", str(raised.exception))

    def test_invalid_file_and_name(self):
        for profile in ("missing", "../work"):
            with self.assertRaises(ValueError):
                load_settings(self.path, profile=profile)
        self.write("config.yaml", {"version": 2})
        with self.assertRaisesRegex(ValueError, "版本"):
            load_config(self.path)
        self.path.write_text("key: [do-not-show", encoding="utf-8")
        with self.assertRaises(ValueError) as raised:
            load_config(self.path)
        self.assertNotIn("do-not-show", str(raised.exception))

    def test_profile_switch_and_robot_constraints(self):
        self.write(
            "profiles/robot_harness.yaml",
            {
                "plugins": ["shell_exec"],
                "mcp": {"enabled": True},
                "model": {"roles": {"policy": "b"}},
            },
        )
        with patch.dict(os.environ, {"CATHY_PROFILE": "robot_harness"}):
            cfg = load_config(self.path)
            self.assertEqual(model_routes(cfg), {"main": "b"})
            self.assertFalse(cfg["MCP"]["enabled"])
            self.assertFalse(cfg["LOAD_PROJECT_RULES"])
            self.assertEqual(cfg["PLUGINS"], [])
            self.assertEqual(load_settings(self.path, profile="work").profile, "work")


class RuntimeConfigTest(ConfigFiles, unittest.IsolatedAsyncioTestCase):
    async def test_cli_does_not_connect_or_expose_secrets(self):
        self.write(
            "config.local.yaml",
            {
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "do-not-show"}]}]},
                "mcp": {
                    "enabled": True,
                    "servers": {
                        "test": {
                            "command": "do-not-show",
                            "args": ["do-not-show"],
                            "env": {"TOKEN": "do-not-show"},
                        }
                    },
                },
            },
        )
        for action in ("validate", "show"):
            out = io.StringIO()
            with patch("cathy.cli.open_runtime") as runtime, redirect_stdout(out):
                await amain(["config", action, "--config", str(self.path), "--model", "b"])
            runtime.assert_not_called()
            self.assertNotIn("do-not-show", out.getvalue())
            self.assertFalse((self.root / "session.db").exists())
            if action == "show":
                self.assertEqual(yaml.safe_load(out.getvalue())["model"]["routes"]["main"], "b")
            else:
                self.assertIn("校验通过", out.getvalue())

    async def test_runtime_models_tools_and_cleanup(self):
        main, planner = Mock(aclose=AsyncMock()), Mock(aclose=AsyncMock())
        with patch("cathy.runtime.bootstrap.build_model_client", side_effect=[main, planner]) as build:
            async with open_runtime(load_settings(self.path)) as runtime:
                self.assertEqual([c.args[0]["name"] for c in build.call_args_list], ["a", "b"])
                self.assertEqual(runtime.agent.config.max_steps, 9)
                view = runtime.agent.tools
                self.assertEqual(
                    {t.name for t in view.list_tools()}, {"planner_executor", "get_current_datetime"}
                )
                self.assertEqual(view.get_execution_policy("planner_executor").timeout_seconds, 45)
                pe = view._registry._loaded["planner_executor"].instance.subagent
                self.assertIs(pe._llm, planner)
                self.assertIs(pe._executor_llm, main)
                self.assertEqual(pe._executor_step_max, 2)
                self.assertEqual(pe._default_max_iterations, 3)
                self.assertEqual(pe._tools.list_tools(), [])
        for client in (main, planner):
            client.close.assert_called_once()
            client.aclose.assert_awaited_once()

    async def test_permission_and_legacy_timeout_override_reach_executor(self):
        self.write(
            "config.local.yaml",
            {
                "permission": {"trust_policy": {"builtin": "deny"}},
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "python", "target": "cathy.hooks.builtin:permission_gate"}]}
                    ]
                },
            },
        )
        cfg = load_config(self.path)
        cfg["SUBAGENT"]["timeouts"]["planner_executor"] = 18
        report = inspect_config(cfg)
        self.assertTrue(report["permission_gate_configured"])
        self.assertEqual(report["subagents"]["agents"]["planner_executor"]["timeout_sec"], 18)
        with patch("cathy.runtime.bootstrap.build_model_client", return_value=Mock(aclose=AsyncMock())):
            async with open_runtime(cfg) as runtime:
                policy = runtime.agent.tool_scheduler.get_policy("planner_executor")
                self.assertEqual(policy.timeout_seconds, 18)
                prepared = await runtime.agent.tool_executor.prepare(
                    ToolInvocation(call_id="check", name="get_current_datetime", arguments={})
                )
                self.assertIsNotNone(prepared.rejection)
                self.assertIn("deny", prepared.block_reason)

    async def test_config_controls_sdk_retries(self):
        with (
            patch("cathy.model_clients.openai_responses.OpenAI") as sync_sdk,
            patch("cathy.model_clients.openai_responses.AsyncOpenAI") as async_sdk,
        ):
            client = build_model_client(get_llm(load_config(self.path)))
            async_sdk.return_value.responses.create = AsyncMock()
            await client._acreate_with_retry({}, stage="test")
            for sdk in (sync_sdk, async_sdk):
                self.assertEqual(sdk.call_args.kwargs["max_retries"], 0)

    async def test_mcp_timeout_reaches_hub_and_scheduler(self):
        self.write(
            "config.local.yaml",
            {
                "mcp": {
                    "enabled": True,
                    "connect_timeout_sec": 6,
                    "call_timeout_sec": 77.5,
                    "servers": {"fake": {"command": "ignored"}},
                }
            },
        )
        cfg = load_config(self.path)
        with (
            patch("cathy.runtime.bootstrap.HAS_FASTMCP", True),
            patch("cathy.runtime.bootstrap.McpHub") as hub,
            patch("cathy.runtime.bootstrap.build_model_client", return_value=Mock(aclose=AsyncMock())),
        ):
            hub.return_value.list_tools.return_value = [
                Mock(outer_name="mcp__fake__ping", description="test", input_schema={"type": "object"})
            ]
            async with open_runtime(cfg) as runtime:
                policy = runtime.agent.tools.get_execution_policy("mcp__fake__ping")
                self.assertEqual(hub.call_args.kwargs["connect_timeout"], 6)
                self.assertEqual(hub.call_args.kwargs["default_call_timeout"], 77.5)
                self.assertEqual(policy.timeout_seconds, 77.5)
                self.assertEqual(inspect_config(cfg)["mcp"]["call_timeout_sec"], 77.5)

    async def test_disabled_sandbox_and_unavailable_search_do_not_load(self):
        self.write(
            "config.local.yaml",
            {
                "plugins": ["shell_exec"],
                "sandbox": {"enabled": False, "workspace_root": str(self.root)},
                "subagents": {"planner_executor": None, "search_agent": {"model": "b"}},
                "session": {"token_budget": 100},
            },
        )
        cfg = load_config(self.path)
        cfg["LLM"]["b"]["api_key"] = "${MISSING}"
        with patch("cathy.runtime.bootstrap.build_model_client", return_value=Mock(aclose=AsyncMock())):
            async with open_runtime(cfg) as runtime:
                self.assertEqual(runtime.agent.tools.list_tools(), [])
                report = inspect_config(cfg)
                self.assertEqual(report["model"]["routes"], {"main": "a"})
                self.assertEqual(report["plugins"], [])
                self.assertEqual(
                    report["session"]["token_budget"], runtime.agent.assembler.token_budget
                )

    async def test_shell_budget_and_legacy_paths(self):
        cfg = load_config(self.path)
        cfg["PLUGINS"] = ["shell_exec"]
        cfg["SESSION"]["db_path"] = self.root / "other.db"
        cfg["SANDBOX"].update(backend="LOCAL_RESTRICTED", workspace_root=self.root, max_timeout_sec=75)
        with patch("cathy.runtime.bootstrap.build_model_client", return_value=Mock(aclose=AsyncMock())):
            async with open_runtime(cfg) as runtime:
                policy = runtime.agent.tools.get_execution_policy("shell_exec")
                self.assertEqual(policy.timeout_seconds, 75)

    async def test_partial_client_creation_rolls_back(self):
        main = Mock(aclose=AsyncMock())
        with patch(
            "cathy.runtime.bootstrap.build_model_client", side_effect=[main, ValueError("fail")]
        ):
            with self.assertRaisesRegex(ValueError, "fail"):
                async with open_runtime(load_config(self.path)):
                    self.fail("不应完成启动")
        main.close.assert_called_once()
        main.aclose.assert_awaited_once()
