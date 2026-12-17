"""保留旧的 LLMClient 导入路径，统一使用 Responses API。"""

from .model_clients import OpenAIResponsesClient

LLMClient = OpenAIResponsesClient

__all__ = ["LLMClient", "OpenAIResponsesClient"]
