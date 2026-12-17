"""检查命令和运行时共享的选择规则。"""

import os

from ..logger import get_logger

_ROLE_AGENTS = {"planner": "planner_executor", "executor": "planner_executor", "search": "search_agent"}
_MVP_HOOK_EVENTS = {"UserPromptSubmit", "PreToolUse", "PostToolUse"}


def role_model(cfg: dict, role: str) -> str | None:
    default = (cfg.get("LLM") or {}).get("provider") or cfg.get("LLM_PROVIDER")
    if role in _ROLE_AGENTS:
        agents = cfg.get("SUBAGENT", {}).get("agents", {})
        agent = agents.get(_ROLE_AGENTS[role]) or {}
        if agent.get("model"):
            return agent["model"]
    return cfg.get("MODEL_ROLES", {}).get(role, default)


def tavily_key(cfg: dict) -> str:
    key = str(cfg.get("TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY", "")).strip()
    return "" if "${" in key else key


def model_routes(cfg: dict, *, search_available: bool | None = None) -> dict[str, str | None]:
    if str(cfg.get("RUNTIME_PROFILE") or "").strip().lower() == "robot_harness":
        return {"main": role_model(cfg, "policy")}
    routes = {"main": role_model(cfg, "main")}
    agents = cfg.get("SUBAGENT", {}).get("agents", {"search_agent": {}, "planner_executor": {}})
    if search_available is None:
        plugins = cfg.get("PLUGINS")
        search_available = (plugins is None or "web_search" in plugins) and bool(tavily_key(cfg))
    for role, key in _ROLE_AGENTS.items():
        if key in agents and (role != "search" or search_available):
            routes[role] = role_model(cfg, role)
    return routes


def select_hooks(cfg: dict) -> tuple[dict, str]:
    hooks = dict(cfg.get("HOOKS") or {})
    profile = str(cfg.get("HOOKS_PROFILE") or "mvp").strip().lower()
    if profile == "full":
        return hooks, "full"
    if profile not in {"", "mvp"}:
        get_logger(__name__).warning("[hooks] 未知 HOOKS_PROFILE=%r，回退为 mvp", profile)
    return {k: v for k, v in hooks.items() if k in _MVP_HOOK_EVENTS}, "mvp"
