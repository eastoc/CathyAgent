"""Session-aware 的异步 ReAct Agent 主循环。

astream() 是普通请求的真实执行入口；astream_task() 负责后台工具完成后的
continuation。arun()/aresume_task() 收集事件，run()/run_request() 仅保留为
同步兼容层。主循环通过 TurnContext 衔接准备、生成、工具执行和回答处理
四个阶段，工具通过 ToolExecutor 做受控并发与后台调度。
"""

from __future__ import annotations

import asyncio
import weakref
from dataclasses import dataclass, field
from functools import partial
from typing import Any, AsyncIterator, Callable, Sequence

from .contracts import (
    AgentEvent,
    AgentRequest,
    AgentResult,
    AttachmentResolver,
    EventSink,
    ModelClient,
    ModelToolCall,
    ModelResponse,
    RunContext,
    RunRecord,
    ToolInvocation,
    ToolResult,
)
from .contracts.content import (
    ContentBlock,
    coerce_content_blocks,
    serialize_content_blocks,
    text_content,
    text_model_content,
)
from .context import ContextAssembler
from .hooks import (
    HookEvent,
    HookManager,
    PRE_TOOL_USE,
    STOP,
    USER_PROMPT_SUBMIT,
)
from .llm_errors import LLMCallError
from .model_clients.invoke import astream_model_response
from .plugins import (
    PluginRegistry,
    PreparedToolCall,
    TaskRegistry,
    ToolExecutor,
    ToolScheduler,
)
from .session.models import Message, Session
from .session.store import AsyncSessionStore, SessionStore
from .turn import Continuation, TurnContext
from .turn import EventFactory as _EventFactory


@dataclass
class AgentConfig:
    max_steps: int = 12


@dataclass
class AgentTrace:
    """一次运行的兼容 trace；后续可由 AgentEvent 持久化替代。"""

    steps: list[dict] = field(default_factory=list)

    def add(self, step_type: str, payload: dict) -> None:
        self.steps.append({"type": step_type, **payload})


def _model_tool_calls_to_dicts(tool_calls: tuple[ModelToolCall, ...]) -> list[dict]:
    return [
        {
            "id": tc.id,
            "name": tc.name,
            "arguments": dict(tc.arguments),
            "raw_arguments": tc.raw_arguments,
            "async_execution": tc.async_execution,
        }
        for tc in tool_calls
    ]


class Agent:
    def __init__(
        self,
        *,
        llm: ModelClient,
        tools: PluginRegistry,
        assembler: ContextAssembler,
        store: SessionStore | AsyncSessionStore,
        config: AgentConfig | None = None,
        on_event: Callable[[str, dict], None] | None = None,
        hooks: HookManager | None = None,
        permission_cfg: dict[str, Any] | None = None,
        attachment_resolver: AttachmentResolver | None = None,
        tool_scheduler: ToolScheduler | None = None,
        task_registry: TaskRegistry | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.assembler = assembler
        self.store = store
        self.config = config or AgentConfig()
        self._on_event = on_event or (lambda _t, _p: None)
        self.hooks = hooks
        self.permission_cfg = permission_cfg or {}
        self.attachment_resolver = attachment_resolver
        self.tool_scheduler = tool_scheduler or ToolScheduler(tools)
        self.tool_executor = ToolExecutor(
            tools,
            hooks=hooks,
            permission_cfg=self.permission_cfg,
            scheduler=self.tool_scheduler,
        )
        self.task_registry = task_registry or TaskRegistry(
            scheduler=self.tool_scheduler,
            store=store,
        )
        self.event_sink = event_sink
        # asyncio 原语绑定事件循环。按 loop 保存锁，支持同步兼容层每次创建新 loop。
        self._session_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    # ---------------- 同步兼容入口 ---------------- #

    def run(self, session: Session, user_input: str) -> tuple[str, AgentTrace]:
        return self.run_request(session, AgentRequest.from_text(user_input))

    def run_request(
        self,
        session: Session,
        request: AgentRequest,
    ) -> tuple[str, AgentTrace]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            result = asyncio.run(self._arun_sync_compatible(session, request))
            return result.content, result.trace
        raise RuntimeError("当前线程已有事件循环，请使用 await agent.arun(...)")

    async def _arun_sync_compatible(
        self,
        session: Session,
        request: AgentRequest,
    ) -> AgentResult:
        """同步入口无法保留事件循环，因此阻塞收敛所有 pending task。"""

        result = await self.arun(session, request)
        while result.status == "pending":
            if not result.pending_task_ids:
                raise RuntimeError("run_pending 缺少 task_ids")
            result = await self.aresume_task(session, result.pending_task_ids[0])
        return result

    # ---------------- 异步公开入口 ---------------- #

    async def arun(
        self,
        session: Session,
        request: AgentRequest | str,
        *,
        context: RunContext | None = None,
    ) -> AgentResult:
        """收集 astream() 事件并返回最终结果。"""
        trace = AgentTrace()
        terminal: AgentEvent | None = None
        trace_type_map = {
            "hook_blocked": "hook_blocked",
            "tool_started": "tool_call",
            "tool_completed": "tool_result",
            "llm_error": "llm_error",
            "run_completed": "final",
            "max_steps": "max_steps",
            "tool_task_queued": "tool_task_queued",
            "run_pending": "pending",
        }

        async for event in self.astream(session, request, context=context):
            trace_type = trace_type_map.get(event.type)
            if trace_type is not None:
                trace.add(trace_type, dict(event.payload))
            if event.type in {
                "run_completed",
                "run_pending",
                "run_failed",
                "run_cancelled",
            }:
                terminal = event

        if terminal is None:
            raise RuntimeError("Agent 事件流结束但没有终止事件")
        status = (
            terminal.type[len("run_") :]
            if terminal.type.startswith("run_")
            else terminal.type
        )
        return AgentResult(
            content=str(terminal.payload.get("content") or ""),
            run_id=terminal.run_id,
            status=status,
            pending_task_ids=tuple(terminal.payload.get("task_ids") or ()),
            trace=trace,
        )

    async def aresume_task(
        self,
        session: Session,
        task_id: str,
        *,
        context: RunContext | None = None,
    ) -> AgentResult:
        """等待后台工具结束，并使用原始 call_id/response_id 续跑模型。"""

        trace = AgentTrace()
        terminal: AgentEvent | None = None
        async for event in self.astream_task(
            session,
            task_id,
            context=context,
        ):
            if event.type.startswith("tool_") or event.type.startswith("continuation_"):
                trace.add(event.type, dict(event.payload))
            if event.type in {
                "run_completed",
                "run_pending",
                "run_failed",
                "run_cancelled",
            }:
                terminal = event
        if terminal is None:
            raise RuntimeError("continuation 事件流结束但没有终止事件")
        return AgentResult(
            content=str(terminal.payload.get("content") or ""),
            run_id=terminal.run_id,
            status=(
                terminal.type[len("run_") :]
                if terminal.type.startswith("run_")
                else terminal.type
            ),
            pending_task_ids=tuple(terminal.payload.get("task_ids") or ()),
            trace=trace,
        )

    async def astream_task(
        self,
        session: Session,
        task_id: str,
        *,
        context: RunContext | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """流式等待一个 pending task，并把结果送回对应的模型轮次。"""

        initial = await self.task_registry.aget(task_id)
        if initial is None:
            raise KeyError(f"工具任务不存在: {task_id}")
        if initial.session_id != session.id:
            raise ValueError("工具任务不属于当前 session")
        if initial.metadata.get("continuation_delivered"):
            raise RuntimeError(f"工具任务结果已经续传: {task_id}")

        supplied_context = context or RunContext()
        run_context = RunContext(
            run_id=supplied_context.run_id,
            root_run_id=(
                supplied_context.root_run_id
                or str(initial.metadata.get("root_run_id") or initial.run_id)
            ),
            parent_run_id=supplied_context.parent_run_id or initial.run_id,
            episode_id=supplied_context.episode_id,
            env_idx=supplied_context.env_idx,
            metadata=supplied_context.metadata,
        )
        factory = _EventFactory(run_id=run_context.run_id, session_id=session.id)
        await self._astart_recording(run_context, session.id)

        event = factory.create(
            "run_started",
            {
                "episode_id": run_context.episode_id,
                "env_idx": run_context.env_idx,
                "metadata": dict(run_context.metadata),
                "continuation": True,
                "parent_run_id": run_context.parent_run_id,
            },
        )
        await self._arecord_event(event)
        yield event
        event = factory.create(
            f"tool_task_{initial.status}",
            {
                "task_id": task_id,
                "call_id": initial.provider_call_id,
                "name": initial.invocation.name,
                "status": initial.status,
            },
        )
        await self._arecord_event(event)
        yield event
        record = await self.task_registry.wait(task_id)
        event = factory.create(
            f"tool_task_{record.status}",
            {
                "task_id": task_id,
                "call_id": record.provider_call_id,
                "name": record.invocation.name,
                "status": record.status,
            },
        )
        await self._arecord_event(event)
        yield event
        turn_state, tool_message = await self.task_registry.abuild_model_continuation(
            task_id
        )
        # Responses API 可以仅凭 previous_response_id 续跑；DeepSeek/Qwen 等
        # Chat Completions 是无状态接口，必须同时在本地历史中保留 tool result。
        # 标记持久化状态，避免 continuation 重试时重复插入同一条工具消息。
        if not record.metadata.get("continuation_message_persisted"):
            assert record.result is not None
            tool_message = await self._apersist_tool_result(
                session,
                call_id=record.provider_call_id or record.invocation.call_id,
                name=record.invocation.name,
                result=record.result.content,
            )
            record = await self.task_registry.aupdate_metadata(
                task_id,
                continuation_message_persisted=True,
            )
        pending_group_id = str(
            record.metadata.get("pending_group_id") or record.run_id
        )
        siblings = await self.task_registry.alist(session_id=record.session_id)
        remaining_task_ids = [
            sibling.task_id
            for sibling in siblings
            if sibling.task_id != task_id
            and sibling.status != "orphaned"
            and not sibling.metadata.get("continuation_delivered")
            and str(
                sibling.metadata.get("pending_group_id") or sibling.run_id
            )
            == pending_group_id
        ]

        terminal_type: str | None = None
        lock = self._get_session_lock(session.id)
        async with lock:
            try:
                async for event in self._astream_locked(
                    session,
                    None,
                    run_context,
                    factory,
                    continuation=(turn_state, [tool_message], remaining_task_ids),
                ):
                    if event.type.startswith("run_"):
                        terminal_type = event.type
                    await self._arecord_event(event)
                    self._notify_legacy(event)
                    yield event
            except asyncio.CancelledError:
                event = factory.create(
                    "run_cancelled",
                    {"content": "", "reason": "cancelled"},
                )
                await self._arecord_event(event)
                self._notify_legacy(event)
                yield event
                raise
            except Exception as exc:
                event = factory.create(
                    "run_failed",
                    {
                        "content": "",
                        "reason": "continuation_error",
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
                await self._arecord_event(event)
                self._notify_legacy(event)
                yield event
                raise

        if terminal_type in {"run_completed", "run_pending"}:
            await self.task_registry.aupdate_metadata(
                task_id,
                continuation_delivered=True,
                continuation_run_id=run_context.run_id,
            )

    async def astream(
        self,
        session: Session,
        request: AgentRequest | str,
        *,
        context: RunContext | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """执行一次 Agent 请求并实时产出统一事件。"""
        normalized = (
            AgentRequest.from_text(request) if isinstance(request, str) else request
        )
        run_context = context or RunContext()
        factory = _EventFactory(run_id=run_context.run_id, session_id=session.id)
        await self._astart_recording(run_context, session.id)
        lock = self._get_session_lock(session.id)

        async with lock:
            try:
                async for event in self._astream_locked(
                    session,
                    normalized,
                    run_context,
                    factory,
                ):
                    await self._arecord_event(event)
                    self._notify_legacy(event)
                    yield event
            except asyncio.CancelledError:
                event = factory.create(
                    "run_cancelled",
                    {"content": "", "reason": "cancelled"},
                )
                await self._arecord_event(event)
                self._notify_legacy(event)
                yield event
                raise
            except Exception as exc:
                event = factory.create(
                    "run_failed",
                    {
                        "content": "",
                        "reason": "internal_error",
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
                await self._arecord_event(event)
                self._notify_legacy(event)
                yield event
                raise

    # ---------------- 主状态机 ---------------- #

    async def _astream_locked(
        self,
        session: Session,
        request: AgentRequest | None,
        context: RunContext,
        factory: _EventFactory,
        *,
        continuation: Continuation | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """按准备、生成、工具执行或回答处理的顺序驱动一次运行。"""
        turn = TurnContext(session, request, context, factory)
        async for event in self._astream_prepare(turn, continuation=continuation):
            yield event
        if turn.finished:
            return

        for step in range(self.config.max_steps):
            turn.step = step
            async for event in self._astream_generate(turn):
                yield event
            if turn.finished:
                return

            response = turn.response
            assert response is not None
            phase = (
                self._astream_execute_tools(turn, response)
                if response.tool_calls
                else self._astream_finalize(turn, response)
            )
            async for event in phase:
                yield event
            if turn.finished:
                return

        async for event in self._astream_max_steps(turn):
            yield event

    async def _astream_prepare(
        self,
        turn: TurnContext,
        *,
        continuation: Continuation | None,
    ) -> AsyncIterator[AgentEvent]:
        """处理输入 Hook、持久化用户消息，并装配普通请求或续跑的上下文。"""

        if continuation is None:
            if turn.request is None:
                raise ValueError("普通运行缺少 AgentRequest")
            yield turn.events.create(
                "run_started",
                {
                    "episode_id": turn.run_context.episode_id,
                    "env_idx": turn.run_context.env_idx,
                    "metadata": dict(turn.run_context.metadata),
                },
            )

            decision = await self._adispatch(
                USER_PROMPT_SUBMIT,
                session_id=turn.session.id,
                payload={
                    "user_input": turn.request.text,
                    "content": serialize_content_blocks(turn.request.content),
                    "attachment_ids": list(turn.request.attachment_ids),
                    "metadata": dict(turn.request.metadata),
                },
            )
            if decision is not None:
                if decision.rewrite_user_input is not None:
                    turn.request = turn.request.with_text(str(decision.rewrite_user_input))

            yield turn.events.create(
                "request_submitted",
                {
                    "content": serialize_content_blocks(turn.request.content),
                    "attachment_ids": list(turn.request.attachment_ids),
                    "metadata": dict(turn.request.metadata),
                },
            )

            user_msg = Message(
                role="user",
                content=turn.request.content,
                metadata=dict(turn.request.metadata),
            )
            await self._apersist_message(turn.session, user_msg)

            if decision is not None and decision.block:
                reason = decision.block_reason or "[hook:UserPromptSubmit] 已阻断"
                blocked_msg = Message(role="assistant", content=text_content(reason))
                await self._apersist_message(turn.session, blocked_msg)
                yield turn.events.create(
                    "hook_blocked",
                    {"event": USER_PROMPT_SUBMIT, "reason": reason},
                )
                turn.finished = True
                yield turn.events.create("run_completed", {"content": reason})
                return

            turn.messages = await self.assembler.aassemble(turn.session)
            if decision is not None and decision.inject_context:
                turn.messages.append(
                    {
                        "role": "system",
                        "content": text_model_content(
                            f"[hook:UserPromptSubmit] {decision.inject_context}"
                        ),
                    }
                )
        else:
            turn.model_state, turn.delta_messages, turn.pending_task_ids = continuation
            turn.messages = await self.assembler.aassemble(turn.session)
            yield turn.events.create(
                "continuation_started",
                {
                    "previous_response_id": str(turn.model_state.value),
                    "pending_task_ids": list(turn.pending_task_ids),
                },
            )

        turn.model_tools = self.tools.model_tools() or None
        turn.pending_group_id = turn.events.run_id
        if turn.pending_task_ids:
            first_pending = await self.task_registry.aget(turn.pending_task_ids[0])
            if first_pending is not None:
                turn.pending_group_id = str(
                    first_pending.metadata.get("pending_group_id")
                    or first_pending.run_id
                )

    async def _astream_generate(self, turn: TurnContext) -> AsyncIterator[AgentEvent]:
        """转发模型流事件，保存完整响应，并更新后台任务的续跑位置。"""

        yield turn.events.create("model_started", {"step": turn.step})
        try:
            response = None
            async for model_event in astream_model_response(
                self.llm,
                turn.messages,
                tools=turn.model_tools,
                stage="main_react",
                turn_state=turn.model_state,
                delta_messages=turn.delta_messages,
                attachment_resolver=self.attachment_resolver,
            ):
                if model_event.type == "text_delta":
                    yield turn.events.create(
                        "model_text_delta",
                        {"step": turn.step, "text": model_event.text},
                    )
                elif model_event.type == "reasoning_delta":
                    yield turn.events.create(
                        "model_reasoning_delta",
                        {"step": turn.step, "text": model_event.text},
                    )
                elif model_event.type == "tool_call_started":
                    yield turn.events.create(
                        "model_tool_call_started",
                        {"step": turn.step, **dict(model_event.metadata)},
                    )
                elif model_event.type == "tool_call_delta":
                    yield turn.events.create(
                        "model_tool_call_delta",
                        {
                            "step": turn.step,
                            "delta": model_event.text,
                            **dict(model_event.metadata),
                        },
                    )
                elif model_event.type == "tool_call_completed":
                    tool_call = model_event.metadata.get("tool_call")
                    payload = {
                        "step": turn.step,
                        "item_id": model_event.metadata.get("item_id"),
                        "output_index": model_event.metadata.get("output_index"),
                    }
                    if isinstance(tool_call, ModelToolCall):
                        payload.update(
                            {
                                "call_id": tool_call.id,
                                "name": tool_call.name,
                                "arguments": dict(tool_call.arguments),
                                "async_execution": tool_call.async_execution,
                            }
                        )
                    yield turn.events.create("model_tool_call_completed", payload)
                elif model_event.type in {
                    "response_completed",
                    "response_incomplete",
                }:
                    response = model_event.response
            if response is None:
                raise RuntimeError("模型事件流结束但没有完整 response")
        except LLMCallError as exc:
            content = _llm_error_message(exc)
            await self._apersist_message(
                turn.session,
                Message(role="assistant", content=text_content(content)),
            )
            yield turn.events.create(
                "llm_error",
                {
                    "step": turn.step,
                    "failure": exc.failure.to_dict(),
                },
            )
            turn.finished = True
            yield turn.events.create(
                "run_failed",
                {
                    "content": content,
                    "reason": "llm_error",
                },
            )
            return

        yield turn.events.create(
            "model_completed",
            {
                "step": turn.step,
                "tool_call_count": len(response.tool_calls),
            },
        )

        if response.next_turn_state is not None:
            latest_response_id = str(response.next_turn_state.value)
            for task_id in turn.pending_task_ids:
                await self.task_registry.aupdate_latest_response_id(
                    task_id,
                    latest_response_id,
                )

        turn.response = response

    async def _astream_execute_tools(
        self,
        turn: TurnContext,
        response: ModelResponse,
    ) -> AsyncIterator[AgentEvent]:
        """经共享执行器调度工具、排队后台任务，并按模型调用顺序写回结果。"""

        assistant_msg = Message(
            role="assistant",
            content=text_content(response.text or ""),
            tool_calls=_model_tool_calls_to_dicts(response.tool_calls),
            reasoning=response.reasoning,
        )
        await self._apersist_message(turn.session, assistant_msg)
        turn.messages.append(assistant_msg.to_model_dict())

        tool_result_messages: list[dict[str, Any]] = []
        prepared: list[int] = []
        background_prepared: list[int] = []
        background_indices: set[int] = set()
        outcomes: dict[int, ToolResult] = {}
        prepared_calls: dict[int, PreparedToolCall] = {}

        # Hook 和权限判断保持确定性的模型输出顺序；通过的工具随后统一提交给
        # ToolScheduler，由 max_concurrency/concurrency_key 决定实际并发度。
        for index, tc in enumerate(response.tool_calls):
            name = tc.name
            call = await self.tool_executor.prepare(
                ToolInvocation(call_id=tc.id, name=name, arguments=tc.arguments),
                session_id=turn.session.id,
                async_execution=tc.async_execution,
            )
            prepared_calls[index] = call
            args = dict(call.invocation.arguments)
            if call.rejection is not None:
                outcomes[index] = call.rejection
                if call.block_reason is not None:
                    yield turn.events.create(
                        "hook_blocked",
                        {
                            "event": PRE_TOOL_USE,
                            "tool": name,
                            "reason": call.block_reason,
                            "step": turn.step,
                        },
                    )
                continue

            yield turn.events.create(
                "tool_started",
                {
                    "step": turn.step,
                    "call_id": tc.id,
                    "name": name,
                    "args": args,
                },
            )
            if call.policy.mode == "background":
                background_prepared.append(index)
                background_indices.add(index)
            else:
                prepared.append(index)

        scheduled_results = await self.tool_executor.schedule_many(
            [prepared_calls[index].invocation for index in prepared],
            session_id=turn.session.id,
        )
        for index, tool_result in zip(prepared, scheduled_results):
            outcomes[index] = tool_result

        provider_response_id = (
            str(response.next_turn_state.value)
            if response.next_turn_state is not None
            else None
        )
        for index in background_prepared:
            tc = response.tool_calls[index]
            name = tc.name
            if provider_response_id is None:
                outcomes[index] = ToolResult.failed(
                    call_id=tc.id,
                    tool_name=name,
                    message="异步工具调用缺少 provider response_id",
                    error_code="missing_response_id",
                )
                background_indices.discard(index)
                continue
            queued = await self.task_registry.submit(
                prepared_calls[index].invocation,
                run_id=turn.events.run_id,
                session_id=turn.session.id,
                provider=type(self.llm).__name__,
                provider_call_id=tc.id,
                provider_response_id=provider_response_id,
                latest_response_id=provider_response_id,
                metadata={
                    "step": turn.step,
                    "output_index": index,
                    "pending_group_id": turn.pending_group_id,
                    "root_run_id": turn.run_context.root_run_id or turn.run_context.run_id,
                },
                execute=partial(
                    self.tool_executor.aexecute_background,
                    session_id=turn.session.id,
                ),
            )
            turn.pending_task_ids.append(queued.task_id)
            yield turn.events.create(
                "tool_task_queued",
                {
                    "step": turn.step,
                    "task_id": queued.task_id,
                    "call_id": tc.id,
                    "name": name,
                    "status": queued.status,
                },
            )

        # 结果按模型原始 tool-call 顺序回灌，避免并发完成顺序改变上下文语义。
        for index, tc in enumerate(response.tool_calls):
            name = tc.name
            if index in background_indices:
                continue
            call = prepared_calls[index]
            if call.rejection is not None:
                tool_message = await self._apersist_tool_result(
                    turn.session,
                    call_id=tc.id,
                    name=name,
                    result=call.rejection.content,
                )
                turn.messages.append(tool_message)
                tool_result_messages.append(tool_message)
                continue

            tool_result = await self.tool_executor.finish(
                call.invocation, outcomes[index], session_id=turn.session.id,
            )
            result = tool_result.text
            result_content: tuple[ContentBlock, ...] = tuple(tool_result.content)
            latency_ms = int(tool_result.metadata.get("latency_ms", 0))

            yield turn.events.create(
                "tool_completed",
                {
                    "step": turn.step,
                    "call_id": tc.id,
                    "name": name,
                    "result": result,
                    "latency_ms": latency_ms,
                    "status": tool_result.status,
                    "error_code": tool_result.error_code,
                    "artifacts": list(tool_result.artifacts),
                    "content": serialize_content_blocks(result_content),
                    "metadata": dict(tool_result.metadata),
                },
            )
            tool_message = await self._apersist_tool_result(
                turn.session,
                call_id=tc.id,
                name=name,
                result=result_content,
            )
            turn.messages.append(tool_message)
            tool_result_messages.append(tool_message)

        turn.model_state = response.next_turn_state
        turn.delta_messages = tool_result_messages
        if not tool_result_messages and turn.pending_task_ids:
            content = (response.text or "").strip()
            turn.finished = True
            yield turn.events.create(
                "run_pending",
                {
                    "content": content,
                    "step": turn.step,
                    "task_ids": list(turn.pending_task_ids),
                },
            )
            return

    async def _astream_finalize(
        self,
        turn: TurnContext,
        response: ModelResponse,
    ) -> AsyncIterator[AgentEvent]:
        """处理待完成任务和 Stop Hook，接受回答或为下一次生成追加提示。"""

        content = (response.text or "").strip()
        if turn.pending_task_ids:
            await self._apersist_message(
                turn.session,
                Message(role="assistant", content=text_content(content)),
            )
            turn.finished = True
            yield turn.events.create(
                "run_pending",
                {
                    "content": content,
                    "step": turn.step,
                    "task_ids": list(turn.pending_task_ids),
                },
            )
            return
        stop_decision = await self._adispatch(
            STOP,
            session_id=turn.session.id,
            payload={"final_answer": content, "step": turn.step},
        )
        if stop_decision is not None:
            if stop_decision.rewrite_final_answer is not None:
                content = str(stop_decision.rewrite_final_answer)
            if stop_decision.block:
                reason = (
                    stop_decision.block_reason
                    or "[hook:Stop] 请改写你的回答"
                )
                nudge_message = {
                    "role": "system",
                    "content": text_model_content(
                        f"[hook:Stop] 你刚才的回答被拦截：{reason}。"
                        "请基于现有上下文重新作答。"
                    ),
                }
                turn.messages.append(nudge_message)
                turn.model_state = response.next_turn_state
                turn.delta_messages = [nudge_message]
                yield turn.events.create(
                    "hook_blocked",
                    {
                        "event": STOP,
                        "reason": reason,
                        "step": turn.step,
                    },
                )
                return

        await self._apersist_message(
            turn.session,
            Message(role="assistant", content=text_content(content)),
        )
        turn.finished = True
        yield turn.events.create(
            "run_completed",
            {"content": content, "step": turn.step},
        )
        return

    async def _astream_max_steps(self, turn: TurnContext) -> AsyncIterator[AgentEvent]:
        """达到步数上限时发布失败事件。"""

        turn.finished = True
        content = f"[已达到最大步数 {self.config.max_steps}，提前结束]"
        yield turn.events.create("max_steps", {"content": content})
        yield turn.events.create(
            "run_failed",
            {
                "content": content,
                "reason": "max_steps_exceeded",
            },
        )

    # ---------------- 辅助方法 ---------------- #

    def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = self._session_locks.get(loop)
        if locks is None:
            locks = {}
            self._session_locks[loop] = locks
        lock = locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[session_id] = lock
        return lock

    async def _astart_recording(
        self,
        context: RunContext,
        session_id: str,
    ) -> None:
        if self.event_sink is None:
            return
        await self.event_sink.astart_run(
            RunRecord(
                run_id=context.run_id,
                root_run_id=context.root_run_id or context.run_id,
                parent_run_id=context.parent_run_id,
                session_id=session_id,
                episode_id=context.episode_id,
                model_metadata={
                    "client": type(self.llm).__name__,
                    "model": getattr(self.llm, "model", None),
                },
                context={
                    "env_idx": context.env_idx,
                    "metadata": dict(context.metadata),
                },
            )
        )

    async def _arecord_event(self, event: AgentEvent) -> None:
        if self.event_sink is not None:
            await self.event_sink.aappend_event(event)

    async def _adispatch(self, event_type: str, **kwargs: Any):
        if self.hooks is None or not self.hooks.has_hooks_for(event_type):
            return None
        return await self.hooks.adispatch(HookEvent(type=event_type, **kwargs))

    async def _apersist_message(self, session: Session, message: Message) -> None:
        append = getattr(self.store, "aappend_message", None)
        if callable(append):
            await append(session.id, message)
        else:
            # 同步 Store 仅作为旧调用方和测试兼容路径。
            self.store.append_message(session.id, message)
        session.append(message)

    async def _apersist_tool_result(
        self,
        session: Session,
        *,
        call_id: str,
        name: str,
        result: str | Sequence[ContentBlock],
    ) -> dict[str, Any]:
        tool_msg = Message(
            role="tool",
            content=coerce_content_blocks(result),
            tool_call_id=call_id,
            name=name,
        )
        await self._apersist_message(session, tool_msg)
        return tool_msg.to_model_dict()

    def _notify_legacy(self, event: AgentEvent) -> None:
        payload = dict(event.payload)
        if event.type == "tool_started":
            self._on_event(
                "tool_call",
                {
                    "name": payload.get("name"),
                    "args": payload.get("args"),
                },
            )
        elif event.type == "tool_completed":
            self._on_event(
                "tool_result",
                {
                    "name": payload.get("name"),
                    "result": payload.get("result"),
                },
            )
        elif event.type == "run_completed":
            self._on_event("final", {"content": payload.get("content", "")})
        elif event.type == "llm_error":
            self._on_event("llm_error", payload)
        elif event.type == "hook_blocked":
            self._on_event("hook", {**payload, "blocked": True})


def _llm_error_message(exc: LLMCallError) -> str:
    failure = exc.failure
    retry_text = "可重试错误已耗尽重试次数" if failure.retryable else "不可重试错误"
    return (
        f"[LLMError:{failure.reason}] {retry_text}: "
        f"{failure.error_type}: {failure.message}"
    )
