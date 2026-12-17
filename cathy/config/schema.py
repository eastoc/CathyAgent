"""已解析的运行配置。文件引用、旧字段转换和环境变量由加载层处理。"""

from __future__ import annotations

from pathlib import PurePath
from typing import Annotated, Any, Literal, Mapping

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator


def _number(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("布尔值不能用作数值")
    return value


PathString = Annotated[
    str, BeforeValidator(lambda v: str(v) if isinstance(v, PurePath) else v), Field(min_length=1)
]
Seconds = Annotated[float, BeforeValidator(_number), Field(gt=0)]
Count = Annotated[int, BeforeValidator(_number), Field(gt=0)]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")]


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class ModelDefaults(Settings):
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    max_output_tokens: Count | None = 8192
    timeout_sec: Seconds = 300
    max_retries: Annotated[int, BeforeValidator(_number), Field(ge=0)] = 2
    retry_backoff_initial_sec: Annotated[float, BeforeValidator(_number)] = Field(default=1, ge=0)
    retry_backoff_max_sec: Annotated[float, BeforeValidator(_number)] = Field(default=20, ge=0)
    store: bool = True
    parallel_tool_calls: bool = True
    async_tools: bool = False
    use_previous_response_id: bool = True


class Provider(ModelDefaults):
    type: Literal["openai_responses", "responses"] = "openai_responses"
    api_base: str = Field(min_length=1, repr=False)
    api_key: str = Field(default="", repr=False)
    model: str = Field(min_length=1)

    @staticmethod
    def normalize_aliases(config: Mapping[str, Any]) -> dict:
        """每层单独处理旧字段名，保证高优先级的别名也能覆盖低优先级的标准字段。"""
        fields = dict(config)
        if "client_type" in fields:
            fields["type"] = fields.pop("client_type") or fields.get("type") or "openai_responses"
        if "base_url" in fields:
            url = fields.pop("base_url")
            fields["api_base"] = fields.get("api_base") or url
        for key in ("type", "reasoning_effort"):
            if isinstance(fields.get(key), str):
                fields[key] = fields[key].lower().strip()
        return fields

    @classmethod
    def from_mapping(cls, config: Mapping[str, Any]) -> Provider:
        """无版本字典允许扩展元数据。"""
        fields = cls.normalize_aliases(config)
        if fields.get("type") and fields["type"] not in {"openai_responses", "responses"}:
            raise ValueError("暂不支持的模型客户端类型，仅支持 openai_responses 或 responses")
        fields["type"] = fields.get("type") or "openai_responses"
        fields["reasoning_effort"] = fields.get("reasoning_effort") or "low"
        return cls.model_validate({k: v for k, v in fields.items() if k in cls.model_fields})


class Models(Settings):
    default: Name
    roles: dict[Literal["policy", "search", "planner", "executor"], Name] = {}
    defaults: ModelDefaults = ModelDefaults()
    providers: dict[Name, Provider]

    @model_validator(mode="after")
    def check_names(self) -> Models:
        for key, name in [("default", self.default), *self.roles.items()]:
            if name not in self.providers:
                raise ValueError(f"model.{key} 引用未知模型 {name!r}")
        return self


class AgentSettings(Settings):
    max_steps: Count = 12
    extra_system: str = Field(default="", repr=False)


class SessionSettings(Settings):
    db_path: PathString = "data/sessions.db"
    artifacts_path: PathString = "data/artifacts"
    token_budget: Count = 8000

    @field_validator("token_budget")
    @classmethod
    def effective_budget(cls, value: int) -> int:
        # 与 ContextAssembler 的历史最小预算保持一致。
        return max(256, value)


class SubagentSettings(Settings):
    timeout_sec: Seconds | None = None
    model: Name | None = None


class PlannerSettings(SubagentSettings):
    max_iterations: Count = Field(default=8, le=16)
    max_steps_per_iteration: Count = 4
    allowed_tools: list[str] | None = None


class Subagents(Settings):
    search_agent: SubagentSettings | None = None
    planner_executor: PlannerSettings | None = None


class Timeouts(Settings):
    default_timeout_sec: Seconds = 30
    timeouts: dict[str, Seconds] = {}
    # 未指定 agents 的旧字典默认启用两个子 Agent，显式空映射表示全部关闭。
    agents: Subagents = Subagents(search_agent=SubagentSettings(), planner_executor=PlannerSettings())

    def effective_timeouts(self) -> dict[str, float]:
        # 旧脚本可在 load_config 后修改 timeouts。
        nested = {n: a.timeout_sec for n, a in self.agents if a and a.timeout_sec is not None}
        return {**nested, **self.timeouts}


class Network(Settings):
    allow: bool = False
    allowed_domains: list[str] = []


class Sandbox(Settings):
    enabled: bool = True
    backend: Literal["auto", "bubblewrap", "bwrap", "seatbelt", "local_restricted"] = "auto"
    workspace_root: PathString = "workspaces"
    default_timeout_sec: Seconds = 10
    max_timeout_sec: Seconds = 30
    max_output_bytes: Count = 65536
    network: Network = Network()

    @field_validator("backend", mode="before")
    @classmethod
    def normalize_backend(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @property
    def blocked_plugins(self) -> frozenset[str]:
        return frozenset() if self.enabled else frozenset({"shell_exec"})

    @model_validator(mode="after")
    def check_timeout(self) -> Sandbox:
        if self.default_timeout_sec > self.max_timeout_sec:
            raise ValueError("default_timeout_sec 不能大于 max_timeout_sec")
        return self


class Permissions(Settings):
    trust_policy: dict[
        Literal["builtin", "verified", "untrusted"], Literal["allow", "audit", "ask", "deny"]
    ] = {}
    non_interactive_fallback: Literal["allow", "deny"] = "deny"
    mcp_rules: dict[Literal["allow", "ask", "deny"], list[str]] = {}


class MCP(Settings):
    enabled: bool = False
    connect_timeout_sec: Seconds = 60
    call_timeout_sec: Seconds = 120
    roots: list[str] | None = None
    servers: dict[Name, dict[str, Any]] = Field(default_factory=dict, repr=False)

    @classmethod
    def from_mapping(cls, config: dict) -> MCP:
        fields = {k: v for k, v in config.items() if k in cls.model_fields}
        if "mcp_servers" in config:
            fields["servers"] = config["mcp_servers"] or {}
        return cls.model_validate(fields)

    @model_validator(mode="after")
    def check_servers(self) -> MCP:
        if self.enabled:
            for name, spec in self.servers.items():
                if bool(spec.get("url")) == bool(spec.get("command")):
                    raise ValueError(f"servers.{name} 必须设置 url 或 command 其中之一")
        return self


class Hook(Settings):
    type: Literal["python", "command"]
    name: str | None = None
    target: str | None = None
    command: str | None = Field(default=None, repr=False)
    timeout: Seconds = 5

    @model_validator(mode="after")
    def check_action(self) -> Hook:
        if self.type == "python" and (not self.target or ":" not in self.target):
            raise ValueError("Python Hook 需要 target=module:function")
        if self.type == "command" and not self.command:
            raise ValueError("Command Hook 需要 command")
        return self


class HookGroup(Settings):
    matcher: str = "*"
    hooks: list[Hook]


class Logging(Settings):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"


class AppConfig(Settings):
    version: Literal[1] = 1
    profile: Name = "general"
    mode: Literal["general", "robot_harness"] = "general"
    model: Models
    agent: AgentSettings = AgentSettings()
    session: SessionSettings = SessionSettings()
    plugins: list[Name] | None = None
    skills: bool = True
    load_project_rules: bool = True
    subagents: Subagents = Subagents()
    default_timeout_sec: Seconds = 30
    hooks_profile: Literal["mvp", "full"] = "mvp"
    hooks: dict[str, list[HookGroup]] = Field(default_factory=dict, repr=False)
    sandbox: Sandbox = Sandbox()
    permission: Permissions = Permissions()
    mcp: MCP = MCP()
    logging: Logging = Logging()
    tavily_api_key: str = Field(default="", repr=False)

    @model_validator(mode="after")
    def check_agents(self) -> AppConfig:
        from ..hooks.events import ALL_EVENTS

        if set(self.hooks) - set(ALL_EVENTS):
            raise ValueError("未知 Hook 事件，请检查 hooks 文件")
        for name, agent in self.subagents:
            if agent and agent.model and agent.model not in self.model.providers:
                raise ValueError(f"subagents.{name}.model 引用未知模型 {agent.model!r}")
        return self

    def as_legacy(self) -> dict:
        """兼容原字典 API。模型角色显式指定，未指定的 policy 跟随默认模型。"""
        roles = self.model.roles
        llm = dict(self.model.defaults.model_dump(), provider=self.model.default)
        for key, provider in self.model.providers.items():
            # 旧版默认每个供应商都可显式承担 policy，未指定名称时选默认模型。
            assigned = [r for r, p in roles.items() if p == key]
            if "policy" not in roles:
                assigned.append("policy")
            llm[key] = dict(provider.model_dump(), roles=assigned)
        llm["roles"] = llm[self.model.default]["roles"]
        mcp = self.mcp.model_dump()
        if "roots" not in self.mcp.model_fields_set:
            mcp.pop("roots")
        mcp["mcp_servers"] = mcp.pop("servers")
        return {
            "LLM": llm,
            "MODEL_ROLES": dict(roles),
            "PROFILE_NAME": self.profile,
            "RUNTIME_PROFILE": self.mode,
            "AGENT": self.agent.model_dump(),
            "SESSION": self.session.model_dump(),
            "PLUGINS": list(self.plugins) if self.plugins is not None else None,
            "SKILLS": self.skills,
            "LOAD_PROJECT_RULES": self.load_project_rules,
            "SUBAGENT": {
                "default_timeout_sec": self.default_timeout_sec,
                "timeouts": {
                    n: a.timeout_sec for n, a in self.subagents if a and a.timeout_sec is not None
                },
                "agents": self.subagents.model_dump(exclude_none=True),
            },
            "MCP": mcp,
            "HOOKS_PROFILE": self.hooks_profile,
            "HOOKS": self.model_dump(include={"hooks"}, exclude_none=True)["hooks"],
            "SANDBOX": self.sandbox.model_dump(),
            "PERMISSION": self.permission.model_dump(),
            "TAVILY_API_KEY": self.tavily_api_key,
            "LOGGING": self.logging.model_dump(),
        }
