"""主、子 Agent 共用的工具执行边界。

prepare/finish 供主循环保留流式事件和后台任务调度，aexecute/execute
供子循环使用。同步子 Agent 的工具调用回到父事件循环，复用调度约束。
"""

from __future__ import annotations

import asyncio
import sys
import threading
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Coroutine, Iterator, Sequence

from ..contracts import RunContext, TextBlock, ToolExecutionPolicy, ToolInvocation, ToolResult
from ..hooks import HookEvent, HookManager, POST_TOOL_USE, PRE_TOOL_USE
from ..run_context import bind_run_context, current_run_context
from .scheduler import ToolScheduler


@dataclass(frozen=True)
class PreparedToolCall:
    """执行前检查的产物，包含有效参数、调度策略和可选的拒绝结果。"""

    invocation: ToolInvocation
    policy: ToolExecutionPolicy
    rejection: ToolResult | None = None
    block_reason: str | None = None


@dataclass
class _ExecutionScope:
    executor: ToolExecutor
    session_id: str
    loop: asyncio.AbstractEventLoop
    pending: set[Future[ToolResult]] = field(default_factory=set)
    lock: Any = field(default_factory=threading.Lock)
    closed: bool = False

    def submit(self, coroutine: Coroutine[Any, Any, ToolResult]) -> Future[ToolResult]:
        with self.lock:
            if self.closed or not self.loop.is_running():
                coroutine.close()
                raise RuntimeError("父工具执行已结束")
            future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
            self.pending.add(future)
        return future

    def forget(self, future: Future[ToolResult]) -> None:
        with self.lock:
            self.pending.discard(future)


_execution_scope: ContextVar[_ExecutionScope | None] = ContextVar(
    "cathy_tool_execution_scope", default=None,
)


def current_session_id() -> str:
    scope = _execution_scope.get()
    return scope.session_id if scope else ""


class ToolExecutor:
    def __init__(
        self,
        tools: Any,
        *,
        hooks: HookManager | None = None,
        permission_cfg: dict[str, Any] | None = None,
        scheduler: ToolScheduler | None = None,
    ) -> None:
        self.tools = tools
        self.hooks = hooks
        self.permission_cfg = permission_cfg or {}
        self.scheduler = scheduler or ToolScheduler(tools)

    @contextmanager
    def bind_session(self, session_id: str) -> Iterator[None]:
        """按调用栈传递策略，避免把并发会话上下文写入共享插件实例。"""
        scope = _ExecutionScope(self, session_id, asyncio.get_running_loop())
        token = _execution_scope.set(scope)
        try:
            yield
        finally:
            _execution_scope.reset(token)
            # 父调用超时/取消后，释放等待父循环的子线程，防止同步兼容层卡住退出。
            with scope.lock:
                scope.closed = True
                pending = tuple(scope.pending)
            for future in pending:
                future.cancel()

    async def prepare(
        self,
        invocation: ToolInvocation,
        *,
        session_id: str = "",
        async_execution: bool = False,
    ) -> PreparedToolCall:
        policy = self.scheduler.get_policy(invocation.name)
        if async_execution and policy.mode != "background":
            return PreparedToolCall(
                invocation, policy,
                rejection=ToolResult.failed(
                    call_id=invocation.call_id,
                    tool_name=invocation.name,
                    message="[ASYNC_NOT_ALLOWED] 模型请求异步执行，但工具未声明 execution_mode=background",
                    error_code="async_not_allowed",
                ),
            )

        get_desc = getattr(self.tools, "get_tool_descriptor", None)
        descriptor = get_desc(invocation.name) if callable(get_desc) else None
        interaction_mode = "non_interactive"
        try:
            if sys.stdin.isatty():
                interaction_mode = "interactive"
        except Exception:
            pass

        decision = await self._dispatch(
            PRE_TOOL_USE,
            session_id=session_id,
            matcher_target=invocation.name,
            payload={
                "tool": invocation.name,
                "params": dict(invocation.arguments),
                "trust_level": getattr(descriptor, "trust_level", "untrusted"),
            },
            meta={
                "trust_policy": dict(self.permission_cfg.get("trust_policy") or {}),
                "mcp_rules": dict(self.permission_cfg.get("mcp_rules") or {}),
                "non_interactive_fallback": str(
                    self.permission_cfg.get("non_interactive_fallback") or "deny"
                ),
                "interaction_mode": interaction_mode,
            },
        )
        if decision is not None:
            if decision.rewrite_params is not None:
                invocation = replace(invocation, arguments=decision.rewrite_params)
            if decision.block:
                reason = decision.block_reason or "[hook:PreToolUse] 已阻断"
                return PreparedToolCall(
                    invocation, policy,
                    rejection=ToolResult.failed(
                        call_id=invocation.call_id,
                        tool_name=invocation.name,
                        message=f"[BLOCKED] {reason}",
                        error_code="blocked",
                    ),
                    block_reason=reason,
                )
        return PreparedToolCall(invocation, policy)

    async def finish(
        self,
        invocation: ToolInvocation,
        result: ToolResult,
        *,
        session_id: str = "",
    ) -> ToolResult:
        decision = await self._dispatch(
            POST_TOOL_USE,
            session_id=session_id,
            matcher_target=invocation.name,
            payload={
                "tool": invocation.name,
                "params": dict(invocation.arguments),
                "result": result.text,
                "latency_ms": int(result.metadata.get("latency_ms", 0)),
                "status": result.status,
                "error_code": result.error_code,
            },
            meta={"subagent_run_id": result.metadata["subagent_run_id"]}
            if "subagent_run_id" in result.metadata else {},
        )
        if decision is not None and decision.inject_context:
            injected = f"[hook:PostToolUse] {decision.inject_context}"
            content = list(result.content)
            for index in range(len(content) - 1, -1, -1):
                block = content[index]
                if isinstance(block, TextBlock):
                    content[index] = TextBlock(
                        f"{block.text}\n\n{injected}" if block.text else injected
                    )
                    break
            else:
                content.append(TextBlock(injected))
            result = replace(result, content=tuple(content))
        return result

    async def aexecute(
        self,
        invocation: ToolInvocation,
        *,
        session_id: str = "",
        async_execution: bool = False,
    ) -> ToolResult:
        """执行完整工具流程；委派调用继承当前父任务的执行策略。"""
        scope = _execution_scope.get()
        if scope is None or scope.executor is self:
            return await self._aexecute(
                invocation,
                session_id=session_id or (scope.session_id if scope else ""),
                async_execution=async_execution,
            )
        executor = self._inherit(scope)
        coroutine = executor._aexecute(
            invocation, session_id=scope.session_id, async_execution=async_execution,
        )
        if asyncio.get_running_loop() is scope.loop:
            return await coroutine
        future = scope.submit(coroutine)
        try:
            return await asyncio.wrap_future(future)
        finally:
            scope.forget(future)

    async def _aexecute(
        self,
        invocation: ToolInvocation,
        *,
        session_id: str,
        async_execution: bool,
    ) -> ToolResult:
        prepared = await self.prepare(
            invocation, session_id=session_id, async_execution=async_execution,
        )
        if prepared.rejection is not None:
            return prepared.rejection
        result = await self.schedule(prepared.invocation, session_id=session_id)
        return await self.finish(prepared.invocation, result, session_id=session_id)

    async def schedule(self, invocation: ToolInvocation, *, session_id: str) -> ToolResult:
        """调度已通过 prepare 的调用，并让作用域与单个工具的生命周期一致。"""
        with self.bind_session(session_id):
            return await self.scheduler.execute(invocation)

    async def schedule_many(
        self, invocations: Sequence[ToolInvocation], *, session_id: str,
    ) -> list[ToolResult]:
        return list(await asyncio.gather(*(
            self.schedule(invocation, session_id=session_id) for invocation in invocations
        )))

    async def aexecute_background(
        self,
        invocation: ToolInvocation,
        *,
        session_id: str,
        context: RunContext | None = None,
    ) -> ToolResult:
        """由 TaskRegistry 执行已通过 prepare 的调用，完成后只派发一次 PostToolUse。"""
        with bind_run_context(context) if context else nullcontext():
            with self.bind_session(session_id):
                result = await self.scheduler.execute_background(invocation)
            return await self.finish(invocation, result, session_id=session_id)

    def execute(
        self,
        invocation: ToolInvocation,
        *,
        async_execution: bool = False,
    ) -> ToolResult:
        """同步子循环继承父策略，并把执行送回父循环以共享并发限制。"""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("当前线程已有事件循环，请使用 await executor.aexecute(...)")

        scope = _execution_scope.get()
        if scope is None:
            return asyncio.run(self.aexecute(invocation, async_execution=async_execution))
        executor = self._inherit(scope)
        future = scope.submit(executor._aexecute(
            invocation,
            session_id=scope.session_id,
            async_execution=async_execution,
        ))
        try:
            return future.result()
        finally:
            scope.forget(future)

    def _inherit(self, scope: _ExecutionScope) -> ToolExecutor:
        return ToolExecutor(
            self.tools,
            hooks=scope.executor.hooks,
            permission_cfg=scope.executor.permission_cfg,
            scheduler=scope.executor.scheduler.for_tools(self.tools),
        )

    async def _dispatch(self, event_type: str, **kwargs: Any):
        if self.hooks is None or not self.hooks.has_hooks_for(event_type):
            return None
        context = current_run_context()
        if context is not None:
            kwargs.setdefault("meta", {}).update(context.lineage())
        return await self.hooks.adispatch(HookEvent(type=event_type, **kwargs))
