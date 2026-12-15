Agent 的异步请求和后台任务续跑共用一套执行阶段。主流程位于
[Agent._astream_locked](../cathy/agent.py)，每次调用创建独立的
[TurnContext](../cathy/turn.py)。

```mermaid
flowchart TD
    A[用户请求或后台任务续跑] --> B[准备上下文]
    B --> C{请求通过}
    C -->|通过| D[生成模型响应]
    C -->|被拦截| H[发布终止事件]
    D --> E{是否调用工具}
    E -->|调用工具| F[执行工具并写回结果]
    F -->|继续执行| D
    F -->|等待后台任务| H
    E -->|回答文本| G[处理回答与 Stop Hook]
    G -->|要求改写| D
    G -->|接受回答或等待任务| H
    D -->|模型失败或达到步数上限| H
```

| 阶段 | 方法 | 负责的工作 |
|---|---|---|
| 准备 | `_astream_prepare()` | 输入 Hook、用户消息持久化、上下文装配、恢复续跑状态 |
| 生成 | `_astream_generate()` | 流式模型事件、完整响应、模型错误、后台任务的响应 ID |
| 工具 | `_astream_execute_tools()` | 调用共享 ToolExecutor、后台任务排队、按调用顺序回填结果 |
| 回答 | `_astream_finalize()` | Stop Hook、改写提示、最终回答和 pending 状态 |
| 超限 | `_astream_max_steps()` | 发布步数超限和运行失败事件 |

`Session` 保存跨轮消息，`RunContext` 保存调用方关联信息，`TurnContext`
保存当前执行段的模型状态、增量消息、工具目录及待完成任务。它们的生命周期
不同，单轮可变状态保存在本轮的 `TurnContext` 中。

阶段逐个产出 `AgentEvent`，外层 `astream()` 和 `astream_task()` 继续负责
会话锁、事件持久化、兼容回调和异常传播。`TurnContext.finished` 表示当前
执行段已经产出终止事件。pending 段结束后，后台任务通过原有续跑入口继续执行。

主流程沿用现有的 [ToolExecutor](../cathy/plugins/executor.py)，不重复实现
工具权限、Hooks 或调度策略。所有消息通过
[MessageRecorder](../cathy/session/recorder.py) 处理写入规则，
[SessionStore](../cathy/session/store.py) 负责 SQLite 存储。

| 消息 | 持久化与 Session | 本轮模型上下文 | 模型续跑增量 |
|---|---|---|---|
| 用户输入 | 写入一次 | 由 ContextAssembler 按预算装配 | 不追加 |
| Assistant 工具请求 | 写入一次 | 追加 | 开始新的增量集合 |
| 工具结果，包括拒绝结果 | 写入一次 | 按调用顺序追加 | 追加到当前集合 |
| 最终回答或模型失败提示 | 写入一次 | 不追加 | 不追加 |
| 输入 Hook 临时上下文 | 不写入 | 追加 | 不追加 |
| Stop Hook 改写提示 | 不写入 | 追加 | 替换为本次改写提示 |
| 流式片段 | 不写入消息历史 | 不追加 | 不追加 |

Recorder 先完成持久化，再更新内存。工具请求开始时创建新的增量列表，
避免后续响应修改上一轮 ModelRequest 持有的列表。文本、图片与文件内容
保持为原有的 ContentBlock，元数据及工具调用 ID 也会保留。

后台续跑在会话锁内重新检查任务状态。Recorder 调用 Store 的
`record_tool_task_result()`，在同一个事务中保存工具结果和已写入标记。
新任务标记保存消息 ID，重复处理复用原消息。旧任务只有已写入标记时，
仍可按会话、工具名及 provider call ID 找回消息。消息写入后模型续跑失败，
再次续跑不会重复添加工具结果。

流式事件继续通过 EventSink 保存，Recorder 只管理会话消息和模型上下文。

[流程回归测试](../tests/test_agent_flow.py) 从公开事件流验证输入拦截、Stop
重试、步数限制、模型失败、流式输出和取消行为。现有 Agent 与工具执行测试
继续覆盖多模态、工具顺序和后台任务续跑。
[消息记录测试](../tests/test_message_recorder.py) 还覆盖增量隔离、写库失败、
事务回滚、旧任务兼容、异步连接并发和模型续跑失败后的重试。
