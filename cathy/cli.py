"""命令行参数解析、输入与流式输出。"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from config.config import load_config

from .logger import configure_logging, get_logger
from .runtime import AgentRuntime, build_async_runtime, build_runtime, open_runtime
from .runtime.bootstrap import _build_plugin_configs, resolve_db_path
from .runtime.runtime import aclose_runtime as _aclose_runtime
from .session import AsyncSessionStore, Session
from .telemetry import RawRunExporter

# 保留旧版 CLI 模块的构建入口，便于已有脚本逐步迁移。
__all__ = ["amain", "main", "build_runtime", "build_async_runtime"]

logger = get_logger(__name__)

BANNER = """\
==================================================
 CathyAgent · Phase 3.5 · Subagent + Skills + Hooks
 输入问题开始，输入 quit / exit / q 退出
=================================================="""


def _on_event(event: str, payload: dict) -> None:
    if event == "tool_call":
        args_preview = payload.get("args")
        logger.info("[tool_call] %s args=%s", payload["name"], args_preview)
    elif event == "tool_result":
        result = payload.get("result", "")
        if isinstance(result, str) and len(result) > 600:
            result = result[:600] + " …(已省略)"
        logger.info("[tool_result] %s →\n%s", payload["name"], result)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="cathy", description="CathyAgent CLI")
    p.add_argument("--session", default=None, help="指定会话 ID 续聊；不传则新建")
    p.add_argument("--list-sessions", action="store_true", help="列出最近的会话并退出")
    p.add_argument(
        "--export-runs",
        metavar="PATH",
        help="把 RunJournal 无损导出为 cathy.raw-run.v1 JSONL",
    )
    return p.parse_args(argv)


def _print_session_rows(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("(暂无会话)")
        return
    print(f"{'ID':10} {'更新时间':25} {'消息数':>5}  创建时间")
    for row in rows:
        print(
            f"{row['id']:10} {row['updated_at']:25} "
            f"{row['msg_count']:>5}  {row['created_at']}"
        )


async def _ainput(prompt: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, input, prompt)


async def _print_agent_stream(runtime: AgentRuntime, session: Session, user_input: str) -> None:
    printed = False
    async for event in runtime.astream(session, user_input):
        if event.type == "model_text_delta":
            text = event.payload.get("text")
        elif event.type in {"run_completed", "run_failed", "run_cancelled"} and not printed:
            text = event.payload.get("content")
        else:
            continue
        if text:
            if not printed:
                print("\n🤖 Cathy >")
            print(text, end="", flush=True)
            printed = True
    if printed:
        print()


async def amain(argv: list[str] | None = None) -> None:
    configure_logging()
    args = _parse_args(argv)
    if args.export_runs or args.list_sessions:
        async with AsyncSessionStore(resolve_db_path(load_config())) as store:
            if args.export_runs:
                count = await RawRunExporter(store).aexport_jsonl(args.export_runs)
                print(f"已导出 {count} 条 root run 到 {args.export_runs}")
            else:
                _print_session_rows(await store.alist_sessions())
        return

    async with open_runtime(on_event=_on_event) as runtime:
        agent = runtime.agent
        session = await runtime.open_session(args.session)
        print(BANNER)
        descriptors = agent.tools.list_tools()
        print(
            f"模型: {agent.llm.model}  |  "
            f"会话: {session.id}（{len(session.messages)} 条历史）  |  "
            f"工具: {[d.name for d in descriptors]}"
        )
        print("提示: `python main.py --session", session.id, "` 可在新进程中续聊\n")

        while True:
            try:
                user_input = (await _ainput("\n你 > ")).strip()
            except (EOFError, KeyboardInterrupt):
                print("\n再见！")
                return
            if user_input.lower() in {"quit", "exit", "q"}:
                print("再见！")
                return
            if not user_input:
                continue

            try:
                await _print_agent_stream(runtime, session, user_input)
            except asyncio.CancelledError:
                print("\n[当前任务已取消]")
                raise
            except Exception as exc:
                logger.exception("[cli] Agent 执行失败")
                print(f"\n[执行失败] {type(exc).__name__}: {exc}")


def main() -> None:
    try:
        asyncio.run(amain())
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except KeyboardInterrupt:
        print("\n再见！")


if __name__ == "__main__":
    main()
