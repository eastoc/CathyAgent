"""从供应商配置构建模型客户端。"""

from __future__ import annotations

from typing import Any, Mapping

from .openai_responses import OpenAIResponsesClient

_OPENAI_RESPONSES_TYPES = frozenset({"openai_responses", "responses"})


def build_model_client(config: Mapping[str, Any]) -> OpenAIResponsesClient:
    """仅构建 Responses 客户端，兼容配置中的 type 和 client_type。"""
    client_type = (
        str(config.get("client_type") or config.get("type") or "openai_responses")
        .strip()
        .lower()
    )
    if client_type not in _OPENAI_RESPONSES_TYPES:
        raise ValueError(
            f"暂不支持的模型客户端类型 {client_type!r}，仅支持 openai_responses 或 responses"
        )

    api_key = str(config.get("api_key") or "")
    base_url = str(config.get("api_base") or config.get("base_url") or "")
    model = str(config.get("model") or "")
    if not base_url:
        raise ValueError("LLM api_base 未配置")
    if not model:
        raise ValueError("LLM model 未配置")

    max_output_tokens = config.get("max_output_tokens", 8192)
    return OpenAIResponsesClient(
        api_key=api_key,
        base_url=base_url,
        model=model,
        reasoning_effort=str(config.get("reasoning_effort") or "low"),
        max_output_tokens=(
            int(max_output_tokens) if max_output_tokens is not None else None
        ),
        timeout=float(config.get("timeout_sec") or 300),
        max_retries=int(config.get("max_retries") or 2),
        retry_backoff_initial_sec=float(config.get("retry_backoff_initial_sec") or 1),
        retry_backoff_max_sec=float(config.get("retry_backoff_max_sec") or 20),
        store=bool(config.get("store", True)),
        parallel_tool_calls=bool(config.get("parallel_tool_calls", True)),
        async_tools=bool(config.get("async_tools", False)),
        use_previous_response_id=bool(config.get("use_previous_response_id", True)),
    )
