"""后台工具任务注册表与可恢复生命周期管理。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..contracts import ModelTurnState, ToolInvocation, ToolResult, ToolTaskRecord
from ..contracts.content import serialize_content_blocks
from ..logger import get_logger
from ..session.store import AsyncSessionStore, SessionStore
from .scheduler import ToolScheduler

logger = get_logger(__name__)


_TERMINAL_STATUSES = {
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "orphaned",
}


class TaskRegistry:
    """维护进程内 asyncio.Task，并把可恢复状态写入 SessionStore。"""

    def __init__(
        self,
        *,
        scheduler: ToolScheduler,
        store: SessionStore | AsyncSessionStore,
        on_transition: Callable[[ToolTaskRecord], None] | None = None,
    ) -> None:
        self._scheduler = scheduler
        self._store = store
        self._on_transition = on_transition or (lambda _record: None)
        self._running: dict[str, asyncio.Task[ToolTaskRecord]] = {}
        self._task_locks: dict[str, asyncio.Lock] = {}

    async def submit(
        self,
        invocation: ToolInvocation,
        *,
        run_id: str,
        session_id: str,
        provider: str | None = None,
        provider_call_id: str | None = None,
        provider_response_id: str | None = None,
        latest_response_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        task_id: str | None = None,
        execute: Callable[[ToolInvocation], Awaitable[ToolResult]] | None = None,
    ) -> ToolTaskRecord:
        """持久化 queued 状态并立即启动后台协程。"""

        asyncio.get_running_loop()
        policy = self._scheduler.get_policy(invocation.name)
        if policy.mode != "background":
            raise ValueError(f"工具 {invocation.name} 未声明 execution_mode=background")
        if policy.side_effect == "irreversible":
            raise ValueError("不可逆工具不能提交为 background")

        record = ToolTaskRecord.queued(
            task_id=task_id,
            run_id=run_id,
            session_id=session_id,
            invocation=invocation,
            provider=provider,
            provider_call_id=provider_call_id,
            provider_response_id=provider_response_id,
            latest_response_id=latest_response_id,
            metadata=metadata,
        )
        await self._store_call("acreate_tool_task", "create_tool_task", record)
        self._notify(record)

        task = asyncio.create_task(
            self._run(record.task_id, execute=execute),
            name=f"cathy-tool:{record.task_id}",
        )
        self._running[record.task_id] = task
        task.add_done_callback(
            lambda _task, task_id=record.task_id: self._running.pop(task_id, None)
        )
        return record

    async def wait(self, task_id: str) -> ToolTaskRecord:
        task = self._running.get(task_id)
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
        record = await self._arequire(task_id)
        if record.status not in _TERMINAL_STATUSES and task is None:
            raise RuntimeError(f"任务 {task_id} 没有运行句柄且状态为 {record.status}")
        return record

    async def cancel(self, task_id: str) -> ToolTaskRecord:
        record = await self._arequire(task_id)
        if record.status in _TERMINAL_STATUSES:
            return record
        policy = self._scheduler.get_policy(record.invocation.name)
        if not policy.cancellable:
            raise RuntimeError(f"工具任务不可取消: {task_id}")

        task = self._running.get(task_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        record = await self._arequire(task_id)
        if task is None and record.status not in _TERMINAL_STATUSES:
            record = await self._atransition(
                record,
                status="cancelled",
                result=ToolResult.cancelled(
                    call_id=record.invocation.call_id,
                    tool_name=record.invocation.name,
                ),
                error_message="任务已取消",
                finished_at=time.time(),
            )
        return record

    async def cancel_run(self, run_id: str) -> list[ToolTaskRecord]:
        records = await self.alist(run_id=run_id)
        return await asyncio.gather(*(self.cancel(record.task_id) for record in records))

    def get(self, task_id: str) -> ToolTaskRecord | None:
        load = getattr(self._store, "load_tool_task", None)
        if not callable(load):
            raise RuntimeError("异步 Store 请使用 await TaskRegistry.aget()")
        return load(task_id)

    async def aget(self, task_id: str) -> ToolTaskRecord | None:
        return await self._store_call("aload_tool_task", "load_tool_task", task_id)

    def list(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        statuses: tuple[str, ...] | None = None,
        limit: int = 100,
    ) -> list[ToolTaskRecord]:
        list_tasks = getattr(self._store, "list_tool_tasks", None)
        if not callable(list_tasks):
            raise RuntimeError("异步 Store 请使用 await TaskRegistry.alist()")
        return list_tasks(
            run_id=run_id,
            session_id=session_id,
            statuses=statuses,
            limit=limit,
        )

    async def alist(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        statuses: tuple[str, ...] | None = None,
        limit: int = 100,
    ) -> list[ToolTaskRecord]:
        return await self._store_call(
            "alist_tool_tasks",
            "list_tool_tasks",
            run_id=run_id,
            session_id=session_id,
            statuses=statuses,
            limit=limit,
        )

    def update_latest_response_id(
        self,
        task_id: str,
        latest_response_id: str,
    ) -> ToolTaskRecord:
        record = self._require(task_id)
        updated = record.with_updates(latest_response_id=latest_response_id)
        self._store.update_tool_task(updated)
        self._notify(updated)
        return updated

    async def aupdate_latest_response_id(
        self,
        task_id: str,
        latest_response_id: str,
    ) -> ToolTaskRecord:
        async with self._task_lock(task_id):
            record = await self._arequire(task_id)
            updated = record.with_updates(latest_response_id=latest_response_id)
            await self._store_call("aupdate_tool_task", "update_tool_task", updated)
            self._notify(updated)
            return updated

    def update_metadata(self, task_id: str, **values: Any) -> ToolTaskRecord:
        """合并任务元数据，用于记录 continuation 是否已经回填。"""

        record = self._require(task_id)
        updated = record.with_updates(metadata={**dict(record.metadata), **values})
        self._store.update_tool_task(updated)
        self._notify(updated)
        return updated

    async def aupdate_metadata(
        self,
        task_id: str,
        **values: Any,
    ) -> ToolTaskRecord:
        async with self._task_lock(task_id):
            record = await self._arequire(task_id)
            updated = record.with_updates(metadata={**dict(record.metadata), **values})
            await self._store_call("aupdate_tool_task", "update_tool_task", updated)
            self._notify(updated)
            return updated

    def build_model_continuation(
        self,
        task_id: str,
    ) -> tuple[ModelTurnState, dict[str, Any]]:
        """把已完成任务转换为模型 continuation 状态和 tool 消息。"""

        record = self._require(task_id)
        if record.status not in {"succeeded", "failed", "timed_out", "cancelled"}:
            raise RuntimeError(f"任务 {task_id} 尚未结束: {record.status}")
        if record.result is None:
            raise RuntimeError(f"任务 {task_id} 没有可返回的 ToolResult")
        if not record.latest_response_id:
            raise RuntimeError(f"任务 {task_id} 缺少 latest_response_id")
        call_id = record.provider_call_id or record.invocation.call_id
        return (
            ModelTurnState(record.latest_response_id),
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": record.invocation.name,
                "content": serialize_content_blocks(record.result.content),
            },
        )

    async def abuild_model_continuation(
        self,
        task_id: str,
    ) -> tuple[ModelTurnState, dict[str, Any]]:
        record = await self._arequire(task_id)
        return self._build_model_continuation_from_record(record)

    def mark_interrupted_tasks_orphaned(self) -> list[ToolTaskRecord]:
        """启动恢复时调用；不自动重放可能带副作用的工具。"""

        interrupted = self._store.list_tool_tasks(statuses=("queued", "running"))
        out: list[ToolTaskRecord] = []
        for record in interrupted:
            if record.task_id in self._running:
                continue
            updated = self._transition(
                record,
                status="orphaned",
                error_message="进程重启或任务句柄丢失，需要显式恢复",
                finished_at=time.time(),
            )
            out.append(updated)
        return out

    async def amark_interrupted_tasks_orphaned(self) -> list[ToolTaskRecord]:
        interrupted = await self.alist(statuses=("queued", "running"))
        out: list[ToolTaskRecord] = []
        for record in interrupted:
            if record.task_id in self._running:
                continue
            updated = await self._atransition(
                record,
                status="orphaned",
                error_message="进程重启或任务句柄丢失，需要显式恢复",
                finished_at=time.time(),
            )
            out.append(updated)
        return out

    async def shutdown(self, *, cancel: bool = True) -> None:
        running = list(self._running.items())
        tasks = [task for _task_id, task in running]
        if cancel:
            for task_id, task in running:
                record = await self.aget(task_id)
                if record is None:
                    continue
                policy = self._scheduler.get_policy(record.invocation.name)
                if policy.cancellable:
                    task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(
        self,
        task_id: str,
        *,
        execute: Callable[[ToolInvocation], Awaitable[ToolResult]] | None = None,
    ) -> ToolTaskRecord:
        record = await self._arequire(task_id)
        record = await self._atransition(
            record,
            status="running",
            started_at=time.time(),
        )
        try:
            run_tool = execute or self._scheduler.execute_background
            result = await run_tool(record.invocation)
        except asyncio.CancelledError:
            cancelled = ToolResult.cancelled(
                call_id=record.invocation.call_id,
                tool_name=record.invocation.name,
            )
            await self._atransition(
                record,
                status="cancelled",
                result=cancelled,
                error_message=cancelled.error_message,
                finished_at=time.time(),
            )
            raise
        except Exception as exc:
            result = ToolResult.failed(
                call_id=record.invocation.call_id,
                tool_name=record.invocation.name,
                message=f"{type(exc).__name__}: {exc}",
                error_code="background_task_error",
            )

        final_status = result.status
        if final_status not in {"succeeded", "failed", "cancelled", "timed_out"}:
            final_status = "failed"
        return await self._atransition(
            record,
            status=final_status,
            result=result,
            error_message=result.error_message,
            finished_at=time.time(),
        )

    def _transition(self, record: ToolTaskRecord, **values: Any) -> ToolTaskRecord:
        # 后台任务执行期间，continuation 可能推进 latest_response_id 或补充
        # metadata。状态迁移必须基于存储中的最新快照，避免完成回写覆盖
        # 这些字段。
        latest = self._store.load_tool_task(record.task_id) or record
        updated = latest.with_updates(**values)
        self._store.update_tool_task(updated)
        self._notify(updated)
        return updated

    async def _atransition(
        self,
        record: ToolTaskRecord,
        **values: Any,
    ) -> ToolTaskRecord:
        async with self._task_lock(record.task_id):
            latest = await self.aget(record.task_id) or record
            updated = latest.with_updates(**values)
            await self._store_call("aupdate_tool_task", "update_tool_task", updated)
            self._notify(updated)
            return updated

    def _require(self, task_id: str) -> ToolTaskRecord:
        record = self._store.load_tool_task(task_id)
        if record is None:
            raise KeyError(f"工具任务不存在: {task_id}")
        return record

    async def _arequire(self, task_id: str) -> ToolTaskRecord:
        record = await self.aget(task_id)
        if record is None:
            raise KeyError(f"工具任务不存在: {task_id}")
        return record

    @staticmethod
    def _build_model_continuation_from_record(
        record: ToolTaskRecord,
    ) -> tuple[ModelTurnState, dict[str, Any]]:
        if record.status not in {"succeeded", "failed", "timed_out", "cancelled"}:
            raise RuntimeError(f"任务 {record.task_id} 尚未结束: {record.status}")
        if record.result is None:
            raise RuntimeError(f"任务 {record.task_id} 没有可返回的 ToolResult")
        if not record.latest_response_id:
            raise RuntimeError(f"任务 {record.task_id} 缺少 latest_response_id")
        call_id = record.provider_call_id or record.invocation.call_id
        return (
            ModelTurnState(record.latest_response_id),
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": record.invocation.name,
                "content": serialize_content_blocks(record.result.content),
            },
        )

    async def _store_call(
        self,
        async_name: str,
        sync_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        async_method = getattr(self._store, async_name, None)
        if callable(async_method):
            return await async_method(*args, **kwargs)
        return getattr(self._store, sync_name)(*args, **kwargs)

    def _task_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    def _notify(self, record: ToolTaskRecord) -> None:
        try:
            self._on_transition(record)
        except Exception as exc:
            logger.warning(
                "[tool-task][transition-callback] task=%s status=%s error=%s",
                record.task_id,
                record.status,
                exc,
            )
