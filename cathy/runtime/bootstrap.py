"""集中装配模型、工具、会话存储和事件日志，不依赖 CLI。"""

from __future__ import annotations

import math
import os
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from config.config import get_llm, get_llm_provider, load_config

from ..agent import Agent, AgentConfig
from ..artifacts import LocalArtifactStore
from ..context import ContextAssembler
from ..contracts import ModelClient
from ..hooks import HookManager
from ..logger import get_logger
from ..model_clients import build_model_client
from ..mcp import (
    HAS_FASTMCP,
    McpError,
    McpHub,
    McpToolPlugin,
    build_mcp_manifest,
    infer_mcp_client_roots_from_servers,
    normalize_root_uri,
)
from ..plugins import PluginError, PluginRegistry, ToolView, build_tool_catalog
from ..session.store import AsyncSessionStore, SessionStore
from ..skills import (
    SkillsPlugin,
    build_skill_catalog,
    build_skills_manifest,
    discover_skills,
)
from ..subagent import SubagentToolPlugin, build_subagent_tool_manifest
from ..telemetry import RunJournal
from .profiles import RuntimeProfile, resolve_profile
from .runtime import AgentRuntime


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
MVP_HOOK_EVENTS = {"UserPromptSubmit", "PreToolUse", "PostToolUse"}
logger = get_logger(__name__)
EventCallback = Callable[[str, dict], None]


def _build_plugin_configs(cfg: dict) -> dict[str, dict]:
    tavily_key = cfg.get("TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY", "")
    has_tavily = bool(tavily_key) and "${" not in str(tavily_key)
    sandbox_cfg = cfg.get("SANDBOX") or {}
    workspace_root = Path(sandbox_cfg.get("workspace_root") or "workspaces")
    if not workspace_root.is_absolute():
        workspace_root = _PROJECT_ROOT / workspace_root
    return {
        "web_search": {"api_key": tavily_key} if has_tavily else {},
        "file_ops": {
            "workspace_root": str(workspace_root),
        },
        "current_datetime": {},
        "shell_exec": {
            "backend": str(sandbox_cfg.get("backend") or "auto"),
            "workspace_root": str(workspace_root),
            "default_timeout_sec": float(sandbox_cfg.get("default_timeout_sec", 10)),
            "max_timeout_sec": float(sandbox_cfg.get("max_timeout_sec", 30)),
            "max_output_bytes": int(sandbox_cfg.get("max_output_bytes", 65536)),
            "allow_network": bool((sandbox_cfg.get("network") or {}).get("allow", False)),
            "allowed_domains": list((sandbox_cfg.get("network") or {}).get("allowed_domains") or []),
        },
    }


def resolve_db_path(cfg: dict) -> Path:
    session_cfg = cfg.get("SESSION") or {}
    raw = session_cfg.get("db_path") or "data/sessions.db"
    p = Path(raw)
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    return p


def _resolve_artifacts_path(cfg: dict) -> Path:
    session_cfg = cfg.get("SESSION") or {}
    raw = session_cfg.get("artifacts_path") or "data/artifacts"
    path = Path(raw)
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    return path


def _hook_log(entry: dict) -> None:
    """HookManager 加载 / 执行错误时的轻量日志（stderr 风格输出到控制台）。"""
    logger.warning("[hook][%s] %s", entry.get("phase", "?"), entry)


def _resolve_mcp_client_roots(
    mcp_cfg: dict[str, Any],
    servers: dict[str, Any],
) -> list[str] | None:
    """FastMCP Client 的 roots：配置项 `MCP.roots` 优先，否则从 filesystem stdio 推断。

    所有 root 都会被规范化为 `file://...` URI，避免 FastMCP/pydantic 的 url_parsing 报错。
    """
    if "roots" in mcp_cfg:
        raw = mcp_cfg["roots"]
        if raw is None:
            return None
        if isinstance(raw, list):
            normalized = [normalize_root_uri(str(x)) for x in raw]
            return [r for r in normalized if r]
        return None
    inferred = infer_mcp_client_roots_from_servers(servers)
    return inferred if inferred else None


def _maybe_register_mcp(cfg: dict[str, Any], registry: PluginRegistry) -> None:
    """按 cfg.MCP 启动 McpHub 并注册 mcp 插件；任意失败都不应阻断主流程。"""
    mcp_cfg = cfg.get("MCP") or {}
    if not bool(mcp_cfg.get("enabled", False)):
        return
    servers = mcp_cfg.get("mcp_servers") or {}
    if not servers:
        logger.warning("[mcp] enabled=true 但未配置 mcp_servers，跳过")
        return
    if not HAS_FASTMCP:
        logger.warning("[mcp] 未安装 fastmcp，跳过；如需启用请 `pip install fastmcp`")
        return

    hub = McpHub(
        {"mcpServers": dict(servers)},
        connect_timeout=float(mcp_cfg.get("connect_timeout_sec", 60)),
        default_call_timeout=float(mcp_cfg.get("call_timeout_sec", 120)),
        roots=_resolve_mcp_client_roots(mcp_cfg, servers),
        server_names=list(servers.keys()),
    )
    with ExitStack() as rollback:
        rollback.callback(hub.shutdown)
        try:
            hub.start()
            manifest = build_mcp_manifest(hub, project_root=_PROJECT_ROOT)
            registry.register_internal_plugin(
                manifest, McpToolPlugin(hub), skip_initialize=True,
            )
        except (McpError, PluginError) as exc:
            logger.warning("[mcp] 启动失败，跳过: %s", exc)
            return
        rollback.pop_all()  # 注册后由 Registry 关闭 Hub
    tool_names = sorted(t.outer_name for t in hub.list_tools())
    logger.info("[mcp] connected servers=%s tools=%s", list(servers.keys()), tool_names)


def _select_hooks_config(cfg: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """按 HOOKS_PROFILE 选择生效 hooks。

    - mvp（默认）：只启用 UserPromptSubmit / PreToolUse / PostToolUse
    - full：启用 HOOKS 中全部事件
    """
    hooks_cfg = dict(cfg.get("HOOKS") or {})
    profile = str(cfg.get("HOOKS_PROFILE") or "mvp").strip().lower()
    if profile == "full":
        return hooks_cfg, "full"
    if profile not in {"", "mvp"}:
        logger.warning("[hooks] 未知 HOOKS_PROFILE=%r，回退为 mvp", profile)
    slim = {k: v for k, v in hooks_cfg.items() if k in MVP_HOOK_EVENTS}
    return slim, "mvp"


def _build_hooks(cfg: dict) -> HookManager:
    active_hooks_cfg, hooks_profile = _select_hooks_config(cfg)
    hooks = HookManager.from_config(
        active_hooks_cfg,
        project_root=_PROJECT_ROOT,
        on_log=_hook_log,
    )
    summary = hooks.summary()
    if summary:
        logger.info("[hooks] profile=%s active: %s", hooks_profile, summary)
    return hooks


def _subagent_timeouts(cfg: dict) -> tuple[float, dict[str, float]]:
    section = cfg.get("SUBAGENT", {})
    if not isinstance(section, dict):
        raise ValueError("SUBAGENT 必须是映射")
    overrides = section.get("timeouts", {})
    if not isinstance(overrides, dict):
        raise ValueError("SUBAGENT.timeouts 必须是映射")

    def seconds(value: Any, field: str) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{field} 必须是有限正数（秒）") from None
        if isinstance(value, bool) or not math.isfinite(parsed) or parsed <= 0:
            raise ValueError(f"{field} 必须是有限正数（秒）")
        return parsed

    default = seconds(section.get("default_timeout_sec", 30), "SUBAGENT.default_timeout_sec")
    return default, {
        name: seconds(value, f"SUBAGENT.timeouts.{name}")
        for name, value in overrides.items()
    }


def _register_subagents(
    registry: PluginRegistry, llm: ModelClient, hooks: HookManager, *, cfg: dict,
) -> None:
    # 不使用子 Agent 的运行模式无需安装 LangGraph。
    from subagents.planner_executor import PlannerExecutorSubagent
    from subagents.search_agent import SearchAgent

    default_timeout, timeouts = _subagent_timeouts(cfg)

    # ---- SearchAgent：封装 web_search，父 agent 不直接暴露裸 web_search。 ----
    if registry.get_tool_descriptor("web_search") is not None:
        search_agent = SearchAgent(
            llm=llm,
            tools=ToolView(registry, allowed={"web_search"}),
        )
        registry.register_internal_plugin(
            build_subagent_tool_manifest(
                search_agent, timeout_seconds=timeouts.get(search_agent.name, default_timeout),
            ),
            SubagentToolPlugin(search_agent, hooks=hooks),
        )
        logger.info("[subagents] exposed: search_agent")
    else:
        logger.warning("[subagents] web_search 未加载，跳过 search_agent")

    # ---- Subagent：planner_executor（LangGraph） ----
    # 子 agent 内部能用：除 planner_executor 自身和裸 web_search 以外的所有工具。
    subagent_tool_view = ToolView(
        registry,
        blocked={"planner_executor", "web_search"},
    )
    planner_executor = PlannerExecutorSubagent(llm=llm, tools=subagent_tool_view)
    registry.register_internal_plugin(
        build_subagent_tool_manifest(
            planner_executor, timeout_seconds=timeouts.get(planner_executor.name, default_timeout),
        ),
        SubagentToolPlugin(planner_executor, hooks=hooks),
    )
    logger.info("[subagents] exposed: planner_executor")


def _configure_tools(
    registry: PluginRegistry, profile: RuntimeProfile,
    cfg: dict, llm: ModelClient, hooks: HookManager,
) -> tuple[ToolView, str]:
    skills = []
    if profile.enable_skills:
        skills = discover_skills([_PROJECT_ROOT / "skills"])
        registry.register_internal_plugin(build_skills_manifest(), SkillsPlugin(skills=skills))
    if profile.enable_mcp:
        _maybe_register_mcp(cfg, registry)
    if profile.enable_subagents:
        _register_subagents(registry, llm, hooks, cfg=cfg)

    exposed = ToolView(registry, allowed=profile.allowed_tools, blocked={"web_search"})
    return exposed, build_skill_catalog(skills)


def _build_model(cfg: dict) -> ModelClient:
    llm_conf = get_llm(cfg)
    provider = llm_conf.get("name") or get_llm_provider(cfg)

    if "${" in str(llm_conf.get("api_key", "")):
        raise ValueError(
            f"LLM 供应商 {provider!r} 的 API Key 未注入。"
            f"请在 config/.env 中配置对应环境变量（见 config.yaml → LLM.{provider}.api_key）后重试。"
        )

    return build_model_client(llm_conf)


def _assemble(
    cfg: dict,
    store: SessionStore | AsyncSessionStore | None,
    on_event: EventCallback | None,
    rollback: ExitStack | AsyncExitStack,
) -> tuple[Agent, SessionStore | AsyncSessionStore, HookManager]:
    """获得资源后立即注册清理动作，成功装配后由入口移交所有权。"""
    profile = resolve_profile(cfg)
    agent_cfg = cfg.get("AGENT") or {}
    session_cfg = cfg.get("SESSION") or {}
    dirs = [_PROJECT_ROOT / "plugins" / name for name in ("builtin", "community")]

    llm = _build_model(cfg)
    close = getattr(llm, "close", None)
    if callable(close):
        rollback.callback(close)
    aclose = getattr(llm, "aclose", None)
    if isinstance(rollback, AsyncExitStack) and callable(aclose):
        rollback.push_async_callback(aclose)
    registry = PluginRegistry(
        plugins_dirs=dirs if profile.enable_plugins else [],
        plugin_configs=_build_plugin_configs(cfg),
    )
    rollback.callback(registry.shutdown)
    loaded = registry.discover_and_load()
    logger.info("[runtime] profile=%s plugins=%s", profile.name, loaded)
    hooks = _build_hooks(cfg)
    tools, skill_catalog = _configure_tools(registry, profile, cfg, llm, hooks)
    assembler = ContextAssembler(
        project_root=Path.cwd() if profile.load_project_rules else None,
        system_override=profile.system_prompt,
        tool_catalog=build_tool_catalog(tools.list_tools()),
        skill_catalog=skill_catalog,
        extra=str(agent_cfg.get("extra_system") or "").strip(),
        token_budget=int(session_cfg.get("token_budget", 8000)),
        hooks=hooks,
    )
    if store is None:
        store = SessionStore(resolve_db_path(cfg))
        rollback.callback(store.close)
    agent = Agent(
        llm=llm,
        tools=tools,
        assembler=assembler,
        store=store,
        config=AgentConfig(max_steps=int(agent_cfg.get("max_steps", 12))),
        on_event=on_event,
        hooks=hooks,
        permission_cfg=dict(cfg.get("PERMISSION") or {}),
        attachment_resolver=LocalArtifactStore(_resolve_artifacts_path(cfg)),
        event_sink=RunJournal(store),
    )
    return agent, store, hooks


def build_runtime(
    cfg: dict | None = None,
    *,
    store: SessionStore | AsyncSessionStore | None = None,
    on_event: EventCallback | None = None,
) -> tuple[Agent, SessionStore | AsyncSessionStore, HookManager]:
    """兼容旧的三元组接口，调用方拥有返回的资源。"""
    cfg = cfg if cfg is not None else load_config()
    with ExitStack() as rollback:
        result = _assemble(cfg, store, on_event, rollback)
        rollback.pop_all()
        return result


async def build_async_runtime(
    cfg: dict | None = None, *, on_event: EventCallback | None = None,
) -> tuple[Agent, AsyncSessionStore, HookManager]:
    """异步三元组兼容入口。新调用方使用 open_runtime。"""
    cfg = cfg if cfg is not None else load_config()
    async with AsyncExitStack() as rollback:
        store = await AsyncSessionStore.open(resolve_db_path(cfg))
        rollback.push_async_callback(store.aclose)
        agent, _, hooks = _assemble(cfg, store, on_event, rollback)
        rollback.pop_all()
        return agent, store, hooks


@asynccontextmanager
async def open_runtime(
    cfg: dict | None = None, *, on_event: EventCallback | None = None,
) -> AsyncIterator[AgentRuntime]:
    """创建独立运行环境，并在正常退出、异常或取消时释放资源。"""
    runtime = AgentRuntime(*await build_async_runtime(cfg, on_event=on_event))
    try:
        yield runtime
    finally:
        await runtime.aclose()
