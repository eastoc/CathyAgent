"""统一使用配置模型校验 Responses 参数，兼容旧客户端字段名。"""

from __future__ import annotations

from typing import Any, Mapping

from ..config.schema import Provider
from .openai_responses import OpenAIResponsesClient


def build_model_client(config: Mapping[str, Any] | Provider) -> OpenAIResponsesClient:
    provider = config if isinstance(config, Provider) else Provider.from_mapping(config)
    params = provider.model_dump(exclude={"type", "api_base", "timeout_sec"})
    return OpenAIResponsesClient(base_url=provider.api_base, timeout=provider.timeout_sec, **params)
