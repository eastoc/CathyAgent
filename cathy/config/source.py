"""只读取配置数据。独立构建变量表，避免不同配置目录之间串用密钥。"""

import os
import re
from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "config.yaml"
_ENV = re.compile(r"\$\{([^}]+)\}")


def environment(directory: Path) -> dict[str, str]:
    env = dict(os.environ)
    path = directory / ".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return env


def expand(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda m: env.get(m[1], m[0]), value)
    if isinstance(value, dict):
        return {k: expand(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, env) for v in value]
    return value


class _ConfigLoader(yaml.SafeLoader):
    """同一映射中禁止显式重复键。先检查再展开 YAML 的 << 合并键。"""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode):
                identity = (key.tag, key.value)
                if identity in seen:
                    raise yaml.constructor.ConstructorError(None, None, "重复配置键", key.start_mark)
                seen.add(identity)
        return super().construct_mapping(node, deep=deep)


def read_yaml(path: Path) -> dict:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_ConfigLoader)
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"无法读取配置 {path} ({type(exc).__name__})") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" 第 {mark.line + 1} 行" if mark else ""
        error = "重复配置键" if getattr(exc, "problem", None) == "重复配置键" else "格式错误"
        raise ValueError(f"YAML {error} {path}{location}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"配置必须是 YAML 映射 {path}")
    return data


def named_file(directory: Path, name: str) -> Path:
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
        raise ValueError(f"{directory.name} 配置引用必须是名称")
    return directory / f"{name}.yaml"
