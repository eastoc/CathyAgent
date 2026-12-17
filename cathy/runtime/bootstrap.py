"""集中装配模型、工具、会话存储和事件日志，不依赖 CLI。"""

from __future__ import annotations

from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from ..config import AppConfig, get_llm, get_llm_provider, load_config
from ..config.routes import model_routes, select_hooks, tavily_key
from ..config.schema import AgentSettings, MCP, PlannerSettings, Sandbox, SessionSettings, Timeouts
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
logger = get_logger(__name__)
EventCallback = Callable[[str, dict], None]


def _build_plugin_configs(cfg: dict, sandbox: Sandbox | None = None) -> dict[str, dict]:
    key = tavily_key(cfg)
    sandbox = sandbox or Sandbox.model_validate(cfg.get("SANDBOX") or {})
    workspace_root = str(_PROJECT_ROOT / sandbox.workspace_root)
    return {
        "web_search": {"api_key": key} if key else {},
        "file_ops": {"workspace_root": workspace_root},
        "current_datetime": {},
        "shell_exec": {
            "backend": sandbox.backend,
            "workspace_root": workspace_root,
            "default_timeout_sec": sandbox.default_timeout_sec,
            "max_timeout_sec": sandbox.max_timeout_sec,
            "max_output_bytes": sandbox.max_output_bytes,
            "allow_network": sandbox.network.allow,
            "allowed_domains": sandbox.network.allowed_domains,
        },
    }


def resolve_db_path(cfg: dict) -> Path:
    return _PROJECT_ROOT / SessionSettings.model_validate(cfg.get("SESSION") or {}).db_path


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
    settings = MCP.from_mapping(mcp_cfg)
    if not settings.enabled:
        return
    servers = settings.servers
    if not servers:
        logger.warning("[mcp] enabled=true 但未配置 mcp_servers，跳过")
        return
    if not HAS_FASTMCP:
        logger.warning("[mcp] 未安装 fastmcp，跳过；如需启用请 `pip install fastmcp`")
        return

    hub = McpHub(
        {"mcpServers": dict(servers)},
        connect_timeout=settings.connect_timeout_sec,
        default_call_timeout=settings.call_timeout_sec,
        roots=_resolve_mcp_client_roots(mcp_cfg, servers),
        server_names=list(servers.keys()),
    )
    with ExitStack() as rollback:
        rollback.callback(hub.shutdown)
        try:
            hub.start()
            manifest = build_mcp_manifest(
                hub, project_root=_PROJECT_ROOT, timeout_seconds=settings.call_timeout_sec,
            )
            registry.register_internal_plugin(
                manifest, McpToolPlugin(hub), skip_initialize=True,
            )
        except (McpError, PluginError) as exc:
            logger.warning("[mcp] 启动失败，跳过: %s", exc)
            return
        rollback.pop_all()  # 注册后由 Registry 关闭 Hub
    tool_names = sorted(t.outer_name for t in hub.list_tools())
    logger.info("[mcp] connected servers=%s tools=%s", list(servers.keys()), tool_names)


def _build_hooks(cfg: dict) -> HookManager:
    active_hooks_cfg, hooks_profile = select_hooks(cfg)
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

    try:
        result = Timeouts.model_validate(section)
    except ValueError as exc:
        raise ValueError(f"SUBAGENT.{exc}") from None
    return result.default_timeout_sec, result.effective_timeouts()


def _register_subagents(
    registry: PluginRegistry, llm: ModelClient, hooks: HookManager, *, cfg: dict,
    clients: dict[str, ModelClient] | None = None,
) -> None:
    # 不使用子 Agent 的运行模式无需安装 LangGraph。
    from subagents.planner_executor import PlannerExecutorSubagent
    from subagents.search_agent import SearchAgent

    default_timeout, timeouts = _subagent_timeouts(cfg)
    agents = cfg.get("SUBAGENT", {}).get("agents", {"search_agent": {}, "planner_executor": {}})
    clients = clients or {}

    # ---- SearchAgent：封装 web_search，父 agent 不直接暴露裸 web_search。 ----
    if "search_agent" in agents and registry.get_tool_descriptor("web_search") is not None:
        search_agent = SearchAgent(
            llm=clients.get("search", llm),
            tools=ToolView(registry, allowed={"web_search"}),
        )
        registry.register_internal_plugin(
            build_subagent_tool_manifest(
                search_agent, timeout_seconds=timeouts.get(search_agent.name, default_timeout),
            ),
            SubagentToolPlugin(search_agent, hooks=hooks),
        )
        logger.info("[subagents] exposed: search_agent")
    elif "search_agent" in agents:
        logger.warning("[subagents] web_search 未加载，跳过 search_agent")

    # ---- Subagent：planner_executor（LangGraph） ----
    # 子 agent 内部能用：除 planner_executor 自身和裸 web_search 以外的所有工具。
    if "planner_executor" not in agents:
        return
    options = PlannerSettings.model_validate(agents["planner_executor"])
    subagent_tool_view = ToolView(
        registry, allowed=options.allowed_tools,
        blocked={"planner_executor", "web_search"},
    )
    planner_executor = PlannerExecutorSubagent(
        llm=clients.get("planner", llm), executor_llm=clients.get("executor", llm),
        tools=subagent_tool_view, executor_step_max=options.max_steps_per_iteration,
        default_max_iterations=options.max_iterations,
    )
    registry.register_internal_plugin(
        build_subagent_tool_manifest(
            planner_executor, timeout_seconds=timeouts.get(planner_executor.name, default_timeout),
        ),
        SubagentToolPlugin(planner_executor, hooks=hooks),
    )
    logger.info("[subagents] exposed: planner_executor")


def _configure_tools(
    registry: PluginRegistry, profile: RuntimeProfile,
    cfg: dict, llm: ModelClient, hooks: HookManager, clients: dict[str, ModelClient],
) -> tuple[ToolView, str]:
    skills = []
    if profile.enable_skills:
        skills = discover_skills([_PROJECT_ROOT / "skills"])
        registry.register_internal_plugin(build_skills_manifest(), SkillsPlugin(skills=skills))
    if profile.enable_mcp:
        _maybe_register_mcp(cfg, registry)
    if profile.enable_subagents:
        _register_subagents(registry, llm, hooks, cfg=cfg, clients=clients)

    exposed = ToolView(registry, allowed=profile.allowed_tools, blocked={"web_search"})
    return exposed, build_skill_catalog(skills)


def _build_model(cfg: dict, name: str | None = None) -> ModelClient:
    llm_conf = get_llm(cfg, name=name)
    provider = llm_conf.get("name") or get_llm_provider(cfg)

    if "${" in str(llm_conf.get("api_key", "")):
        raise ValueError(
            f"LLM 供应商 {provider!r} 的 API Key 未注入。"
            f"请在 config/.env 中配置对应环境变量（见 config/llm/{provider}.yaml）后重试。"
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
    agent_cfg = AgentSettings.model_validate(cfg.get("AGENT") or {})
    session_cfg = SessionSettings.model_validate(cfg.get("SESSION") or {})
    dirs = [_PROJECT_ROOT / "plugins" / name for name in ("builtin", "community")]

    sandbox = Sandbox.model_validate(cfg.get("SANDBOX") or {})
    registry = PluginRegistry(
        plugins_dirs=dirs if profile.enable_plugins else [],
        plugin_configs=_build_plugin_configs(cfg, sandbox),
        tool_timeouts={"shell_exec": sandbox.max_timeout_sec},
    )
    rollback.callback(registry.shutdown)
    loaded = registry.discover_and_load(allowed=cfg.get("PLUGINS"), blocked=sandbox.blocked_plugins)
    logger.info("[runtime] profile=%s plugins=%s", profile.name, loaded)

    # 同一供应商仅构建一次。资源在后续装配失败时也必须释放。
    by_name: dict[str | None, ModelClient] = {}
    clients = {}
    search_available = registry.get_tool_descriptor("web_search") is not None
    for role, name in model_routes(cfg, search_available=search_available).items():
        if name not in by_name:
            client = _build_model(cfg, name)
            by_name[name] = client
            close = getattr(client, "close", None)
            if callable(close):
                rollback.callback(close)
            aclose = getattr(client, "aclose", None)
            if isinstance(rollback, AsyncExitStack) and callable(aclose):
                rollback.push_async_callback(aclose)
        clients[role] = by_name[name]
    llm = clients["main"]
    hooks = _build_hooks(cfg)
    tools, skill_catalog = _configure_tools(registry, profile, cfg, llm, hooks, clients)
    assembler = ContextAssembler(
        project_root=Path.cwd() if profile.load_project_rules else None,
        system_override=profile.system_prompt,
        tool_catalog=build_tool_catalog(tools.list_tools()),
        skill_catalog=skill_catalog,
        extra=agent_cfg.extra_system.strip(),
        token_budget=session_cfg.token_budget,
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
        config=AgentConfig(max_steps=agent_cfg.max_steps),
        on_event=on_event,
        hooks=hooks,
        permission_cfg=dict(cfg.get("PERMISSION") or {}),
        attachment_resolver=LocalArtifactStore(_PROJECT_ROOT / session_cfg.artifacts_path),
        event_sink=RunJournal(store),
    )
    agent.additional_models = tuple(c for c in by_name.values() if c is not llm)
    return agent, store, hooks


def _runtime_dict(cfg: AppConfig | dict | None) -> dict:
    if cfg is None:
        return load_config()
    return cfg.as_legacy() if isinstance(cfg, AppConfig) else cfg


def build_runtime(
    cfg: AppConfig | dict | None = None,
    *,
    store: SessionStore | AsyncSessionStore | None = None,
    on_event: EventCallback | None = None,
) -> tuple[Agent, SessionStore | AsyncSessionStore, HookManager]:
    """兼容旧的三元组接口，调用方拥有返回的资源。"""
    cfg = _runtime_dict(cfg)
    with ExitStack() as rollback:
        result = _assemble(cfg, store, on_event, rollback)
        rollback.pop_all()
        return result


async def build_async_runtime(
    cfg: AppConfig | dict | None = None, *, on_event: EventCallback | None = None,
) -> tuple[Agent, AsyncSessionStore, HookManager]:
    """异步三元组兼容入口。新调用方使用 open_runtime。"""
    cfg = _runtime_dict(cfg)
    async with AsyncExitStack() as rollback:
        store = await AsyncSessionStore.open(resolve_db_path(cfg))
        rollback.push_async_callback(store.aclose)
        agent, _, hooks = _assemble(cfg, store, on_event, rollback)
        rollback.pop_all()
        return agent, store, hooks


@asynccontextmanager
async def open_runtime(
    cfg: AppConfig | dict | None = None, *, on_event: EventCallback | None = None,
) -> AsyncIterator[AgentRuntime]:
    """创建独立运行环境，并在正常退出、异常或取消时释放资源。"""
    runtime = AgentRuntime(*await build_async_runtime(cfg, on_event=on_event))
    try:
        yield runtime
    finally:
        await runtime.aclose()
