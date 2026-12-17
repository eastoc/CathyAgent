"""仅供旧的无版本 YAML 和字典 API 使用。"""

from pathlib import Path
from typing import Any

from .routes import role_model
from .schema import ModelDefaults
from .source import read_yaml

_LLM_DEFAULT_KEYS = (*ModelDefaults.model_fields, "roles")
_LLM_META_KEYS = frozenset({"provider", "config_dir", *_LLM_DEFAULT_KEYS})


def _resolve_llm_config_dir(cfg_dir: Path, llm_section: dict) -> Path:
    config_dir = llm_section.get("config_dir", "llm")
    llm_dir = Path(str(config_dir))
    if not llm_dir.is_absolute():
        llm_dir = cfg_dir / llm_dir
    return llm_dir


def _llm_shared_defaults(llm_section: dict) -> dict[str, Any]:
    return {key: llm_section[key] for key in _LLM_DEFAULT_KEYS if key in llm_section}


def _apply_llm_defaults(entry: dict, defaults: dict[str, Any]) -> dict:
    if not defaults:
        return dict(entry)
    return {**defaults, **entry}


def merge_legacy(raw: dict, cfg_dir: Path) -> dict:
    """把 config/llm/*.yaml 合并进 LLM 段；通用参数从 config.yaml 注入各供应商。"""
    llm_section = raw.get("LLM")
    if not isinstance(llm_section, dict):
        return raw

    defaults = _llm_shared_defaults(llm_section)
    merged: dict[str, Any] = {key: value for key, value in llm_section.items() if key in _LLM_META_KEYS}

    llm_dir = _resolve_llm_config_dir(cfg_dir, llm_section)
    # 旧列表配置可能与新版 llm/ 目录共存，不能被自动扫描的同名文件劫持。
    use_list = (
        raw.get("LLM_API")
        and not (llm_section.keys() - _LLM_META_KEYS)
        and "config_dir" not in llm_section
    )
    if llm_dir.is_dir() and not use_list:
        for provider_path in sorted(llm_dir.glob("*.yaml")):
            merged[provider_path.stem] = _apply_llm_defaults(
                read_yaml(provider_path),
                defaults,
            )

    for key, value in llm_section.items():
        if key in _LLM_META_KEYS:
            continue
        if isinstance(value, str):
            ref_path = Path(value)
            if not ref_path.is_absolute():
                ref_path = cfg_dir / ref_path
            merged[key] = _apply_llm_defaults(read_yaml(ref_path), defaults)
        elif isinstance(value, dict):
            base = _apply_llm_defaults(dict(merged.get(key) or {}), defaults)
            base.update(value)
            merged[key] = base

    raw["LLM"] = merged
    return raw


def _llm_provider_entries(cfg: dict) -> dict[str, dict]:
    # 返回所有 LLM provider条目的字典（过滤掉元信息键，只保留dict类型）。
    llm_section = cfg.get("LLM")
    if not isinstance(llm_section, dict):
        return {}
    return {
        str(name): dict(entry)
        for name, entry in llm_section.items()
        if name not in _LLM_META_KEYS and isinstance(entry, dict)
    }


def get_llm_provider(cfg: dict) -> str:
    """返回当前选中的 LLM 供应商名（LLM.provider）。"""
    llm_section = cfg.get("LLM")
    if isinstance(llm_section, dict):
        provider = llm_section.get("provider")
        if provider:
            return str(provider)
    legacy = cfg.get("LLM_PROVIDER")
    if legacy:
        return str(legacy)
    entries = cfg.get("LLM_API") or []
    if isinstance(entries, list) and entries:
        first = entries[0]
        if isinstance(first, dict) and first.get("name"):
            return str(first["name"])
    raise ValueError("未配置 LLM 供应商：请设置 model.default 或旧版 LLM.provider")


def get_llm(
    cfg: dict,
    *,
    name: str | None = None,
    role: str | None = None,
    provider: str | None = None,
) -> dict:
    """按 provider / name / role 返回一条 LLM 配置。

    兼容旧 schema ``LLM_API: [{ name, ... }, ...]``。
    """
    providers = _llm_provider_entries(cfg)
    if providers:
        if "MODEL_ROLES" in cfg and role in {"planner", "executor", "search", "policy"}:
            assigned = role_model(cfg, role)
            selected = provider or name or assigned
            if selected != assigned and not (role == "policy" and role not in cfg["MODEL_ROLES"]):
                raise ValueError(f"LLM 供应商 {selected!r} 未分配 role={role!r}")
            name, role = selected, None
        if role and not name and not provider:
            # 共享 roles 会产生多个候选，优先使用明确选择的默认供应商。
            preferred = cfg.get("LLM", {}).get("provider") or cfg.get("LLM_PROVIDER")
            ordered = sorted(providers, key=lambda key: key != preferred)
            for provider_name in ordered:
                entry = providers[provider_name]
                if role in (entry.get("roles") or []):
                    resolved = dict(entry)
                    resolved.setdefault("name", provider_name)
                    return resolved
            available = ", ".join(sorted(providers))
            raise ValueError(f"未找到承担 role={role!r} 的 LLM 配置；已定义供应商: {available}")

        selected = provider or name or get_llm_provider(cfg)
        entry = providers.get(selected)
        if entry is None:
            available = ", ".join(sorted(providers))
            raise ValueError(
                f"未知 LLM 供应商 {selected!r}；可选: {available}（当前 provider={get_llm_provider(cfg)!r}）"
            )
        if role and role not in (entry.get("roles") or []):
            raise ValueError(
                f"LLM 供应商 {selected!r} 未声明 role={role!r}；" f"roles={entry.get('roles') or []}"
            )
        resolved = dict(entry)
        resolved.setdefault("name", selected)
        return resolved

    entries = cfg.get("LLM_API") or []
    selected = provider or name
    if role and not selected:
        preferred = (cfg.get("LLM") or {}).get("provider") or cfg.get("LLM_PROVIDER")
        entries = sorted(entries, key=lambda item: item.get("name") != preferred)
    if not selected:
        if not role:
            try:
                selected = get_llm_provider(cfg)
            except ValueError:
                selected = None
    for entry in entries:
        if selected and entry.get("name") != selected:
            continue
        if role and role not in (entry.get("roles") or []):
            continue
        return entry
    raise ValueError(f"未找到匹配的 LLM 配置 (name={name}, role={role}, provider={provider})")
