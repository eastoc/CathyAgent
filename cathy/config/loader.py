"""读取版本化配置，或按原有规则返回无版本配置。"""

from pathlib import Path

from .legacy import merge_legacy
from .resolver import resolve
from .schema import AppConfig
from .source import DEFAULT_CONFIG_PATH, environment, expand, read_yaml


def _load(path, profile, model) -> AppConfig | dict:
    path = Path(path or DEFAULT_CONFIG_PATH)
    root = path.parent
    raw = read_yaml(path)
    env = environment(root)
    profile = profile or env.get("CATHY_PROFILE")
    model = model or env.get("CATHY_MODEL")
    if "version" not in raw:
        if raw.keys() & AppConfig.model_fields.keys():
            raise ValueError("新版配置必须声明 version: 1")
        cfg = expand(merge_legacy(raw, root), env)
        if profile:
            cfg["RUNTIME_PROFILE"] = profile
        if model:
            cfg.setdefault("LLM", {})["provider"] = model
        return cfg
    if isinstance(raw["version"], bool) or not isinstance(raw["version"], int) or raw["version"] != 1:
        raise ValueError("不支持的配置版本，仅支持 version: 1 或无版本旧配置")
    data = resolve(expand(raw, env), root, env, profile, model)
    return AppConfig.model_validate(data)


def load_settings(
    path: Path | str | None = None, *, profile: str | None = None, model: str | None = None
) -> AppConfig:
    """读取 v1 的完整类型化配置。无版本或局部配置使用 load_config。"""
    config = _load(path, profile, model)
    if not isinstance(config, AppConfig):
        raise ValueError("load_settings 需要 version: 1，旧配置请用 load_config")
    return config


def load_config(
    path: Path | str | None = None, *, profile: str | None = None, model: str | None = None
) -> dict:
    """旧接口继续返回字典，供运行时、仿真和第三方脚本使用。"""
    config = _load(path, profile, model)
    return config.as_legacy() if isinstance(config, AppConfig) else config
