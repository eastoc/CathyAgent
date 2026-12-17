"""离线检查。只输出已知的运行参数，不展开密钥、提示词、命令或服务连接详情。"""

from .legacy import get_llm
from .routes import model_routes, select_hooks
from .schema import (
    MCP,
    AgentSettings,
    Logging,
    Permissions,
    Provider,
    Sandbox,
    SessionSettings,
    Timeouts,
)


def inspect_config(cfg: dict) -> dict:
    from ..runtime.profiles import resolve_profile

    profile = resolve_profile(cfg)
    routes = {}
    models = {}
    for role, name in model_routes(cfg).items():
        entry = get_llm(cfg, name=name)
        provider = Provider.from_mapping(entry)
        key = entry["name"]
        routes[role] = key
        models[key] = provider.model_dump(exclude={"api_key", "api_base"})
        models[key]["api_key"] = (
            "已设置" if provider.api_key and "${" not in provider.api_key else "未设置"
        )

    agents = _subagent_report(cfg, routes) if profile.enable_subagents else {}
    mcp = MCP.from_mapping(cfg.get("MCP") or {}) if profile.enable_mcp else MCP()
    hooks, hooks_profile = select_hooks(cfg)
    sandbox = Sandbox.model_validate(cfg.get("SANDBOX") or {})
    plugins = cfg.get("PLUGINS") if profile.enable_plugins else []
    if plugins is not None:
        plugins = [name for name in plugins if name not in sandbox.blocked_plugins]
    gate = any(
        hook.get("type") == "python" and hook.get("target") == "cathy.hooks.builtin:permission_gate"
        for group in hooks.get("PreToolUse", [])
        for hook in group.get("hooks", [])
    )
    return {
        "profile": profile.name,
        "model": {"routes": routes, "providers": models},
        "session": SessionSettings.model_validate(cfg.get("SESSION", {})).model_dump(),
        "agent": AgentSettings.model_validate(cfg.get("AGENT", {})).model_dump(
            exclude={"extra_system"}
        ),
        "plugins": plugins,
        "blocked_plugins": sorted(sandbox.blocked_plugins),
        "skills": profile.enable_skills,
        "load_project_rules": profile.load_project_rules,
        "subagents": agents,
        "hooks_profile": hooks_profile,
        "hooks": sorted(name for name, groups in hooks.items() if groups),
        "mcp": {
            "enabled": mcp.enabled,
            "servers": sorted(mcp.servers) if mcp.enabled else [],
            "connect_timeout_sec": mcp.connect_timeout_sec,
            "call_timeout_sec": mcp.call_timeout_sec,
        },
        "sandbox": sandbox.model_dump(),
        "permission_gate_configured": gate,
        "permission": Permissions.model_validate(cfg.get("PERMISSION", {})).model_dump(),
        "logging": Logging.model_validate(cfg.get("LOGGING", {})).model_dump(),
    }


def _subagent_report(cfg: dict, routes: dict) -> dict:
    settings = Timeouts.model_validate(cfg.get("SUBAGENT", {}))
    options = settings.agents.model_dump(exclude_none=True)
    if "search" not in routes:
        options.pop("search_agent", None)
    if not options:
        return {}
    overrides = settings.effective_timeouts()
    for key, spec in options.items():
        spec["timeout_sec"] = overrides.get(key, settings.default_timeout_sec)
    return {
        "default_timeout_sec": settings.default_timeout_sec,
        "timeouts": {k: spec["timeout_sec"] for k, spec in options.items()},
        "agents": options,
    }
