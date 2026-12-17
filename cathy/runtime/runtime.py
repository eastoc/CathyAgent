"""管理一次应用运行所拥有的会话、事件流和资源。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import AsyncIterator

from ..agent import Agent
from ..contracts import AgentEvent, AgentRequest, AgentResult, RunContext
from ..hooks import HookEvent, HookManager, SESSION_START
from ..session import AsyncSessionStore, Session


async def aclose_runtime(agent: Agent, store: AsyncSessionStore) -> None:
    """逆序退出。即使某个关闭方法失败，仍继续释放其他资源。"""
    async with AsyncExitStack() as stack:
        stack.push_async_callback(store.aclose)
        # 当前模型适配器分别持有同步和异步客户端，两者都需要关闭。
        for client in (agent.llm, *agent.additional_models):
            close = getattr(client, "close", None)
            if callable(close):
                stack.push_async_callback(asyncio.to_thread, close)
            aclose = getattr(client, "aclose", None)
            if callable(aclose):
                stack.push_async_callback(aclose)
        stack.push_async_callback(asyncio.to_thread, agent.tools.shutdown)
        if agent.event_sink is not None:
            stack.push_async_callback(agent.event_sink.aflush)
        stack.push_async_callback(agent.task_registry.shutdown, cancel=True)


@dataclass
class AgentRuntime:
    """插件和系统提示词按会话绑定，一个实例服务一个会话。"""

    agent: Agent
    store: AsyncSessionStore
    hooks: HookManager
    _session: Session | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _closed: bool = field(default=False, init=False)

    async def open_session(self, session_id: str | None = None) -> Session:
        async with self._lock:
            if self._closed:
                raise RuntimeError("Runtime 已关闭")
            if self._session is not None:
                if session_id is not None and session_id != self._session.id:
                    raise RuntimeError("Runtime 已绑定其他会话，请为新会话创建独立 Runtime")
                return self._session

            session = await self.store.aget_or_create(session_id)
            self.agent.tools.attach_session(session.id)
            if self.hooks.has_hooks_for(SESSION_START):
                decision = await self.hooks.adispatch(HookEvent(
                    type=SESSION_START,
                    session_id=session.id,
                    payload={"new": not session.messages, "msg_count": len(session.messages)},
                ))
                if decision.inject_context:
                    self.agent.assembler.append_system_layer(
                        f"[hook:SessionStart]\n{decision.inject_context}"
                    )
            self._session = session
            return session

    async def arun(
        self,
        session: Session,
        request: AgentRequest | str,
        *,
        context: RunContext | None = None,
    ) -> AgentResult:
        """等待后台续跑完成，收集这一轮的所有执行段。"""
        return await self.agent.collect_result(self.astream(session, request, context=context))

    async def astream(
        self,
        session: Session,
        request: AgentRequest | str,
        *,
        context: RunContext | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """连续转发各执行段的事件，后台任务按模型调用顺序续跑。"""
        if self._closed or session is not self._session:
            raise RuntimeError("请使用当前 Runtime 打开的会话")
        context = context or RunContext()
        stream = self.agent.astream(session, request, context=context)
        while True:
            pending = ()
            async for event in stream:
                if event.type == "run_pending":
                    pending = tuple(event.payload.get("task_ids") or ())
                    if not pending:
                        raise RuntimeError("run_pending 缺少 task_ids")
                yield event
            if not pending:
                return
            context = context.child()
            stream = self.agent.astream_task(session, pending[0], context=context)

    async def aclose(self) -> None:
        async with self._lock:
            if not self._closed:
                self._closed = True
                await aclose_runtime(self.agent, self.store)
