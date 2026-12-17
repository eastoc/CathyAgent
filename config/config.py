"""旧导入路径兼容层。新代码可从 cathy.config 导入。"""

from cathy.config import get_llm, get_llm_provider, load_config
from cathy.config.legacy import _LLM_META_KEYS
from cathy.config.source import CONFIG_DIR, DEFAULT_CONFIG_PATH

PROJECT_ROOT = CONFIG_DIR.parent
DEFAULT_ENV_PATH = CONFIG_DIR / ".env"
DEFAULT_LLM_CONFIG_DIR = CONFIG_DIR / "llm"

__all__ = [
    "get_llm",
    "get_llm_provider",
    "load_config",
    "CONFIG_DIR",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_ENV_PATH",
    "DEFAULT_LLM_CONFIG_DIR",
    "PROJECT_ROOT",
    "_LLM_META_KEYS",
]
