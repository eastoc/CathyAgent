"""把任意 Subagent 实例包装成对父 agent 透明的 ToolPlugin。

Phase 3.5 起：execute() 返回前会触发 SubagentStop hook，可改写 final_answer。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ..contracts import RunContext, TextBlock, ToolResult
from ..hooks import HookDecision, HookEvent, HookManager, SUBAGENT_STOP
from ..plugins.base import PluginError, ToolPlugin
from ..plugins.executor import current_session_id
from ..plugins.manifest import Execution, PluginManifest, ToolSpec
from ..run_context import bind_run_context, current_run_context
from .base import Subagent, SubagentResult


def build_subagent_tool_manifest(
    subagent: Subagent, *, timeout_seconds: float | None = None,
) -> PluginManifest:
    return PluginManifest(
        name=subagent.name,
        version="0.1.0",
        description=subagent.description,
        tools=[
            ToolSpec(
                name=subagent.name,
                description=subagent.description,
                input_schema=subagent.input_schema,
                timeout_seconds=timeout_seconds,
            )
        ],
        permissions={"network": False, "filesystem": False},
        execution=Execution(
            runtime="python",
            entrypoint="<internal>:SubagentToolPlugin",
        ),
        metadata={"trust_level": "builtin", "kind": "subagent"},
        source_dir=Path(__file__).parent,
    )


class SubagentToolPlugin(ToolPlugin):
    """ToolPlugin 适配器：把 Subagent.run() 暴露成模型工具。

    可选注入 HookManager，子 agent 跑完会触发 SubagentStop。
    """

    def __init__(self, subagent: Subagent, *, hooks: HookManager | None = None) -> None:
        self._subagent = subagent
        self._hooks = hooks
        self._session_id = ""  # 由父 agent 通过 attach_session 注入；缺省为空

    def initialize(self, config: dict[str, Any]) -> None:
        return None

    def attach_session(self, session_id: str) -> None:
        """父 agent 在会话开始后调用一次，让子 agent 的 hook 事件能回填 session_id。"""
        self._session_id = session_id or ""

    def _context_for(self, tool_name: str) -> RunContext:
        if tool_name != self._subagent.name:
            raise PluginError(f"{self._subagent.name} 插件不支持的工具: {tool_name}")
        parent = current_run_context()
        if parent is None:
            return RunContext(metadata={"agent_name": tool_name})
        return parent.child(agent_name=tool_name)

    def _stop_event(
        self, context: RunContext, params: dict[str, Any], final: str,
    ) -> HookEvent:
        return HookEvent(
            type=SUBAGENT_STOP,
            session_id=current_session_id() or self._session_id,
            matcher_target=self._subagent.name,
            payload={
                "subagent": self._subagent.name,
                "params": params,
                "final_answer": final,
            },
            meta=context.lineage(),
        )

    def _render(
        self, result: SubagentResult, final: str, decision: HookDecision | None,
    ) -> str:
        if decision is not None:
            if decision.rewrite_final_answer is not None:
                final = str(decision.rewrite_final_answer)
            if decision.inject_context:
                final = f"{final}\n\n[hook:SubagentStop] {decision.inject_context}"
        payload = result.to_dict(subagent=self._subagent.name)
        payload["final_answer"] = final
        return json.dumps(payload, ensure_ascii=False)

    def execute(self, tool_name: str, params: dict[str, Any]) -> str:
        context = self._context_for(tool_name)
        with bind_run_context(context):
            result = self._subagent.run(params)
            final = result.final_answer or f"[subagent:{tool_name}] 子任务无输出"
            decision = None
            if self._hooks is not None and self._hooks.has_hooks_for(SUBAGENT_STOP):
                decision = self._hooks.dispatch(self._stop_event(context, params, final))
            return self._render(result, final, decision)

    async def aexecute(self, tool_name: str, params: dict[str, Any]) -> ToolResult:
        """子任务在线程内继承运行上下文，关联 ID 单独写入事件元数据。"""
        context = self._context_for(tool_name)
        with bind_run_context(context):
            result = await asyncio.to_thread(self._subagent.run, params)
            final = result.final_answer or f"[subagent:{tool_name}] 子任务无输出"
            decision = None
            if self._hooks is not None and self._hooks.has_hooks_for(SUBAGENT_STOP):
                decision = await self._hooks.adispatch(self._stop_event(context, params, final))
            failed = result.status == "failed"
            return ToolResult(
                call_id="", tool_name=tool_name,
                status="failed" if failed else "succeeded",
                content=(TextBlock(self._render(result, final, decision)),),
                metadata={"subagent_run_id": context.run_id, "subagent_status": result.status},
                error_code="subagent_failed" if failed else None,
                error_message=f"{tool_name} 执行失败" if failed else None,
            )

    @property
    def subagent(self) -> Subagent:
        return self._subagent
