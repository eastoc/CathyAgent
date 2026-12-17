"""CathyAgent 配置公共接口。"""

from .legacy import get_llm, get_llm_provider
from .loader import load_config, load_settings
from .schema import AppConfig

__all__ = ["AppConfig", "get_llm", "get_llm_provider", "load_config", "load_settings"]
