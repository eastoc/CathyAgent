"""Tavily 单次联网烟测，绕过 LLM、子 Agent 和工具调度器。

从 config/.env 或环境变量读取项目使用的 TAVILY_API_KEY，不输出密钥。
运行：uv run --locked python tools/tavily_smoke.py
自定义：uv run --locked python tools/tavily_smoke.py --query "xiaomi stock" --timeout 60
需要网络和有效密钥，每次运行调用一次 Tavily Search API。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.config import load_config  # noqa: E402
from tavily import TavilyClient  # noqa: E402


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--query",
        default="Xiaomi 1810 HKG latest stock price timestamp Google Finance Yahoo 1810.HK",
    )
    parser.add_argument("--max-results", type=int, choices=range(1, 11), default=4)
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="SDK 请求超时秒数，默认 60，与当前插件一致；范围 (0, 120]")
    args = parser.parse_args()
    if not args.query.strip():
        parser.error("query 不能为空")
    if not 0 < args.timeout <= 120:
        parser.error("timeout 必须大于 0 且不超过 120")

    cfg = load_config()
    api_key = str(cfg.get("TAVILY_API_KEY") or os.environ.get("TAVILY_API_KEY", "")).strip()
    if not api_key or "${" in api_key:
        emit("failed", error_type="MissingAPIKey", message="请配置 TAVILY_API_KEY")
        return 1

    started = time.perf_counter()
    try:
        with TavilyClient(api_key=api_key) as client:
            endpoint = urlsplit(client.base_url)
            emit("started", query=args.query, max_results=args.max_results,
                 timeout_seconds=args.timeout,
                 endpoint=f"{endpoint.scheme}://{endpoint.hostname}/search")

            def on_response(response, **_kwargs):
                emit("http_response", status_code=response.status_code,
                     http_seconds=round(response.elapsed.total_seconds(), 3))

            client.session.hooks["response"].append(on_response)
            response = client.search(query=args.query, max_results=args.max_results,
                                     timeout=args.timeout)
            results = response.get("results") if isinstance(response, dict) else None
            if not isinstance(results, list) or not results:
                raise ValueError("Tavily 没有返回非空 results 数组")
            for item in results:
                if not isinstance(item, dict) or not all(
                    isinstance(item.get(field), str) for field in ("title", "url", "content")
                ) or not item["url"].strip():
                    raise ValueError("Tavily 结果字段与 web_search 插件要求不一致")
            emit("succeeded", elapsed_seconds=round(time.perf_counter() - started, 3),
                 server_seconds=response.get("response_time"), result_count=len(results),
                 results=[{"title": item["title"], "url": item["url"]} for item in results])
            return 0
    except Exception as exc:
        emit("failed", elapsed_seconds=round(time.perf_counter() - started, 3),
             error_type=type(exc).__name__, message=str(exc).replace(api_key, "[REDACTED]")[:600])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
