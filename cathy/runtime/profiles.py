"""运行模式决定装配哪些能力，模型和编排层无需判断业务场景。"""

from dataclasses import dataclass

from ..context import ROBOT_HARNESS_SYSTEM_PROMPT


@dataclass(frozen=True)
class RuntimeProfile:
    name: str
    enable_plugins: bool = True
    enable_skills: bool = True
    enable_mcp: bool = True
    enable_subagents: bool = True
    load_project_rules: bool = True
    allowed_tools: frozenset[str] | None = None
    system_prompt: str | None = None


_PROFILES = {
    "general": RuntimeProfile("general"),
    "robot_harness": RuntimeProfile(
        "robot_harness",
        enable_plugins=False,
        enable_skills=False,
        enable_mcp=False,
        enable_subagents=False,
        load_project_rules=False,
        allowed_tools=frozenset(),
        system_prompt=ROBOT_HARNESS_SYSTEM_PROMPT,
    ),
}


def resolve_profile(cfg: dict) -> RuntimeProfile:
    name = str(cfg.get("RUNTIME_PROFILE") or "general").strip().lower()
    if name not in _PROFILES:
        raise ValueError(f"未知 RUNTIME_PROFILE={name!r}，可选值为 {', '.join(_PROFILES)}")
    if name == "robot_harness":
        return _PROFILES[name]
    return RuntimeProfile(
        name=cfg.get("PROFILE_NAME", name),
        enable_plugins=cfg.get("PLUGINS") != [],
        enable_skills=cfg.get("SKILLS", True),
        enable_subagents=bool(cfg.get("SUBAGENT", {}).get("agents", True)),
        load_project_rules=cfg.get("LOAD_PROJECT_RULES", True),
    )
