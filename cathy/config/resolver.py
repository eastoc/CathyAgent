"""版本 1 配置的引用解析与覆盖规则，独立于 CLI 和运行时。"""

from pathlib import Path

from .legacy import _LLM_META_KEYS
from .schema import Provider
from .source import expand, named_file, read_yaml


def merge(base: dict, overlay: dict) -> dict:
    """映射递归合并，列表和标量整体替换。"""
    result = base.copy()
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            value = merge(result[key], value)
        result[key] = value
    return result


def mapping(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field} 必须是映射")
    return value


def _component(
    layers: tuple[dict, ...] | list[dict],
    key: str,
    directory: Path,
    env: dict,
    *,
    multiple: bool = False,
) -> dict:
    """只打开最后一个引用，再叠加它上面的局部字段。列表同样整体替换。"""
    values = [layer[key] for layer in layers if key in layer]
    start = 0
    for i, value in enumerate(values):
        if isinstance(value, list if multiple else str):
            start = i
    result = {}
    for value in values[start:]:
        if multiple and isinstance(value, list):
            result = {n: expand(read_yaml(named_file(directory, n)), env) for n in value}
        elif not multiple and isinstance(value, str):
            result = expand(read_yaml(named_file(directory, value)), env)
        else:
            result = merge(result, mapping(value, key))
    return result


def resolve(raw: dict, root: Path, env: dict, profile: str | None, model: str | None) -> dict:
    local_path = root / "config.local.yaml"
    local = expand(read_yaml(local_path), env) if local_path.exists() else {}
    selected = profile or local.get("profile", raw.get("profile"))
    if "version" in local:
        raise ValueError("本地覆盖文件不能修改 version")
    layer = {}
    if selected is not None:
        layer = expand(read_yaml(named_file(root / "profiles", selected)), env)
        if "profile" in layer or "version" in layer:
            raise ValueError("场景文件不能设置 profile 或 version")

    layers = (raw, layer, local)
    cfg = merge(merge(raw, layer), local)
    cfg["profile"] = selected or "general"
    for key, folder in (
        ("agent", "agents"),
        ("hooks", "hooks"),
        ("sandbox", "policies"),
        ("permission", "policies"),
    ):
        if key in cfg:
            cfg[key] = _component(layers, key, root / folder, env)
    if selected == "robot_harness" or cfg.get("mode") == "robot_harness":
        # 受限模式不读取已禁用的子 Agent 和 MCP 文件。
        cfg.update(
            mode="robot_harness",
            plugins=[],
            skills=False,
            load_project_rules=False,
            subagents={},
            mcp={"enabled": False},
        )
    else:
        cfg["subagents"] = _component(layers, "subagents", root / "agents", env, multiple=True)
        if "mcp" in cfg:
            mcp_layers = [mapping(s.get("mcp", {}), "mcp") for s in layers]
            cfg["mcp"]["servers"] = _component(mcp_layers, "servers", root / "mcp", env, multiple=True)

    cfg["model"] = _resolve_models(layers, root, env, model)
    return cfg


def _resolve_models(layers: tuple[dict, ...], root: Path, env: dict, model: str | None) -> dict:
    """共享默认值 < 供应商文件 < 各层 providers。默认模型选择与参数合并相互独立。"""
    providers = {
        path.stem: Provider.normalize_aliases(expand(read_yaml(path), env))
        for path in sorted((root / "llm").glob("*.yaml"))
    }
    models = {}
    for layer in layers:
        section = mapping(layer.get("model", {}), "model").copy()
        overrides = mapping(section.pop("providers", {}), "model.providers")
        for name, fields in overrides.items():
            spec = Provider.normalize_aliases(mapping(fields, f"model.providers.{name}"))
            providers[name] = merge(providers.get(name, {}), spec)
        models = merge(models, section)
    if model:
        models["default"] = model
    defaults = mapping(models.get("defaults", {}), "model.defaults")
    for name, spec in providers.items():
        if name in _LLM_META_KEYS:
            raise ValueError(f"模型名称 {name!r} 与旧版保留字段冲突")
        providers[name] = merge(defaults, spec)
    return {**models, "providers": providers}
