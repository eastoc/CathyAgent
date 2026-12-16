"""web_search 插件实现：调用 Tavily API。"""

from __future__ import annotations

from typing import Any

from cathy.contracts import JsonBlock, ToolResult
from cathy.plugins import PluginError, ToolPlugin


class WebSearchPlugin(ToolPlugin):
    def __init__(self) -> None:
        self._client: Any = None

    def initialize(self, config: dict[str, Any]) -> None:
        api_key = (config.get("api_key") or "").strip()
        if not api_key:
            raise PluginError("web_search 缺少 api_key（在 config.yaml 中配置 TAVILY_API_KEY）")

        from tavily import TavilyClient

        self._client = TavilyClient(api_key=api_key)

    def execute(self, tool_name: str, params: dict[str, Any]) -> ToolResult:
        if tool_name != "web_search":
            raise PluginError(f"未知工具: {tool_name}")

        query = (params.get("query") or "").strip()
        if not query:
            raise PluginError("query 不能为空")
        max_results = max(1, min(int(params.get("max_results", 5)), 10))

        try:
            resp = self._client.search(query=query, max_results=max_results)
        except Exception as exc:
            raise PluginError(f"Tavily 调用失败: {exc}") from exc

        if not isinstance(resp, dict) or not isinstance(resp.get("results"), list):
            raise PluginError("Tavily 返回的 results 格式异常")

        results = []
        for item in resp["results"]:
            url = item.get("url") if isinstance(item, dict) else None
            if not isinstance(url, str) or not url.strip():
                raise PluginError("Tavily 搜索结果缺少有效链接")
            results.append({
                "title": str(item.get("title") or "").strip(),
                "url": url.strip(),
                "summary": str(item.get("content") or "").strip()[:500],
            })
        return ToolResult.succeeded(
            call_id="",  # Registry 写入实际调用 ID
            tool_name=tool_name,
            content=(JsonBlock(value={"results": results}, schema_id="web_search.v1"),),
        )
