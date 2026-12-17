# CathyAgent

[English README](../README.md)

CathyAgent 是面向工具调用 AI 系统的本地 Agent Harness 内核。除通用 ReAct 工作流外，当前已经支持具身 manipulation Runtime：Agent 可以通过结构化工具观察并控制 MuJoCo 中的 Unitree Z1 机械臂。

## MuJoCo Manipulation 效果

### Unitree Z1 三色方块抓取放置

![Unitree Z1 在 MuJoCo 中执行三色方块抓取与放置](../simulation/mujoco/docs/images/z1-three-cube-viewer.png)

### 自然语言驱动机械臂

![CathyAgent 接收自然语言指令并完成红色方块抓取](../simulation/mujoco/docs/images/cathyagent-mujoco-cli.jpg)

Manipulation Runtime 由 CathyAgent 主导：Harness 维护多轮上下文，并通过工具完成环境发现、RGB 观察、末端移动、夹爪控制和仿真时间推进。完整架构与配置见 [MuJoCo Runtime 文档](../simulation/mujoco/README.md)。

## 快速开始

### 1. 安装依赖

```bash
# 先安装 uv：https://docs.astral.sh/uv/getting-started/installation/
uv sync --locked
```

请在项目根目录执行命令。uv 根据 `.python-version` 选择 Python 3.11，自动创建
独立的 `.venv`，无需 Conda 或手动激活。`pyproject.toml` 声明依赖，`uv.lock`
锁定版本；这两个文件和 `.python-version` 应提交到版本库，`.venv` 已被忽略。

也可以仅使用标准库 venv 和 pip，建议使用 Python 3.11：

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Linux 执行 Shell 工具还需要安装 `bubblewrap`（Ubuntu/Debian：`sudo apt install bubblewrap`）。
默认按平台自动选择沙箱：Linux 使用 Bubblewrap，macOS 使用 Seatbelt。
配置与隔离边界见 [Shell 执行沙箱](sandbox.md)。

### 2. 配置密钥

在 `config/.env` 中填写所选服务的密钥。

```env
OPENAI_API_KEY=sk-...
TAVILY_API_KEY=tvly-...
```

CathyAgent 仅使用 Responses API。在 [config/config.yaml](../config/config.yaml) 中设置 `model.default`，可选 `astra_relay`（默认，第三方中转）、`astra` 或 `openai`。在[供应商配置](../config/llm/)中指定服务地址和模型，`type` 可填 `openai_responses` 或省略。用 `max_output_tokens` 设置输出上限。

使用 `python -m cathy config validate` 离线校验，或运行 `python -m cathy config show` 查看脱敏摘要。场景切换、模型分配和旧版迁移请参阅[配置指南](CONFIGURATION.md)。

系统提示词在 `cathy/context.py` 中组装。项目级规则可写入项目根目录的 `AGENTS.md` 或 `CATHY.md`，会自动注入。

### 3. 运行

```bash
uv run --locked python -m cathy
# 或
uv run --locked python main.py
```

手动激活 venv 后也可直接执行 `python -m cathy`。启动参数可直接追加，
例如 `uv run --locked python -m cathy --session <id>`。

新增、删除依赖后，重新导出供 pip 使用的兼容文件：

```bash
uv add package-name
uv remove package-name
uv export --locked --no-dev --no-hashes --output-file requirements.txt
```

将更新后的 `pyproject.toml`、`uv.lock` 和 `requirements.txt` 一起提交。
需要主动升级已锁定版本时执行 `uv lock --upgrade`。

进入 REPL 后即可对话，例如：

```
你 > 搜索一下今天关于 Anthropic 的新闻并用中文总结成 3 条
你 > 把 ROADMAP.md 第 1 节读出来
你 > 现在几点
```

退出：`quit` / `exit` / `q` / Ctrl+C。

### 4. 运行 MuJoCo Manipulation Agent

安装可选仿真依赖：

```bash
uv sync --locked --extra simulation
```

macOS 需要使用 `mjpython`，让被动 Viewer 在 UI 线程中运行：

```bash
uv run --locked --extra simulation mjpython -m simulation.mujoco --agent
```

输入自然语言任务：

```text
你 > 把红色小方块放到盒子中
```

CI 或无桌面环境使用：

```bash
uv run --locked --extra simulation python -m simulation.mujoco --agent --no-viewer
```

## 当前能力（Phase 5.1 · MCP + 权限治理）

| 模块 | 状态 |
|------|------|
| Single-loop ReAct 主循环 | ✅ |
| OpenAI Responses API 客户端，支持流式输出和工具调用 | ✅ |
| 多级 system prompt 装配（含工具目录 + skill 目录） | ✅ |
| 声明式插件系统（`plugin.yaml` + `PluginRegistry`） | ✅ |
| 内置插件 `web_search` / `file_ops` / `current_datetime`（`web_search` 默认由 `search_agent` 封装） | ✅ |
| 会话持久化（SQLite） + `--session` / `--list-sessions` | ✅ |
| Token 预算硬截断（user 边界对齐） | ✅ |
| **Skills**（静态模板 + `read_skill` 工具，progressive disclosure） | ✅ |
| **Subagents**：`search_agent` / `planner_executor` 基于 LangGraph | ✅ |
| **ToolView**（白/黑名单视图，限定子 agent 可用工具集） | ✅ |
| **统一日志**：`cathy/logger.py`，日志写入项目根 `log/` | ✅ |
| **Hooks 中间件**：8 类事件 + Python/Command 双后端，兼容 `.claude/settings.json` | ✅ |
| **MCP 客户端接入**（FastMCP，stdio/remote，自动注册到 PluginRegistry） | ✅ |
| **MCP roots 协商**（`file://` 规范化 + filesystem 参数自动推断） | ✅ |
| **MCP 工具命名**（`mcp__<server>__<tool>`，单 server 回退 `mcp__<tool>`） | ✅ |
| **MCP 权限治理**（`permission.mcp_rules`：deny/ask/allow） | ✅ |
| **Agent 主导的 MuJoCo manipulation Runtime** | ✅ |
| **Unitree Z1 三色方块物理抓取环境** | ✅ |
| **多模态 RGB 观测与内容寻址 Artifact** | ✅ |
| **被动 Viewer 与线程安全状态同步** | ✅ |
| **模型响应、工具调用和工具结果流式输出** | ✅ |
| **Agent 工具与特权评测状态隔离** | ✅ |
| iMessage / 远端 Linux Agent | 见 `ROADMAP.md`，后续 Phase 实现 |

## MuJoCo Manipulation Runtime

```text
用户指令
  -> CathyAgent 多轮 Agent Loop
     -> robot_describe / robot_observe / robot_move_ee
        / robot_set_gripper / robot_wait
        -> MujocoToolPlugin
           -> MujocoRuntime（队列 + 独占状态线程）
              -> Backend + Z1Controller + RGB Observation + Viewer
```

核心特性：

- CathyAgent 主导交互循环，MuJoCo 不反向调用 Agent。
- VLM 每轮输出一个末端目标位姿，而不是 action chunk；IK、轨迹插值和关节控制由本地控制器完成。
- `robot_describe` 动态提供坐标系、workspace、相机、单位和控制器能力。
- `robot_observe` 返回本体状态、相机标定和 RGB 图像，图像以 SHA-256 Artifact 持久化。
- Runtime 创建时自动打开被动 Viewer，并在 Viewer lock 内修改物理状态。
- MuJoCo `model/data` 只由独占线程持有，工具通过异步命令队列调用。
- REPL 实时显示模型文本、工具参数、工具结果、耗时和图像 Artifact ID。
- 物体真值只提供给物理回归评测器，不暴露为 Agent 工具。

默认场景、控制器、观测配置、模型资源、测试、截图和运行输出均自包含在 [`simulation/mujoco/`](../simulation/mujoco/README.md)。

## Skill 与 Subagent

| 维度 | Skill（能力模板） | Subagent（子代理实例） |
|---|---|---|
| 是什么 | Markdown 文档（指令 + 约束 + 步骤） | 一个会跑的 agent，有自己的 turn loop |
| 在哪里 | `skills/<name>/SKILL.md` | `subagents/<name>/agent.py` |
| 谁用 | 主 agent / 子 agent 都能加载 | 由父 agent 派任务 |
| 怎么用 | 调 `read_skill(name)` 读取全文，按指示行事 | 直接调对应工具（如 `planner_executor`） |
| 例子 | `summarize` / `write_blog` | `search_agent` / `planner_executor` |

## 内置插件清单

| 插件 | 提供的 tools | 说明 |
|------|--------------|------|
| `web_search` | `web_search` | 联网搜索（Tavily）。默认只暴露给 `search_agent` 内部使用 |
| `file_ops` | `read_file` / `list_dir` / `write_file` | 工作目录子树内的文件操作 |
| `current_datetime` | `get_current_datetime` | 系统时间，避免模型幻觉时间 |
| `skills` | `read_skill` | 按名拉取一份 SKILL.md 全文（progressive disclosure） |
| `search_agent` | `search_agent` | LangGraph 搜索子 agent：扩写 query、调用 `web_search`、筛选相关网页 |
| `planner_executor` | `planner_executor` | LangGraph 实现的 plan-execute-replan 子 agent |
| `mcp`（运行时注入） | `mcp__<server>__<tool>` | 外部 MCP 生态工具（FastMCP Client 聚合） |
| `mujoco` | `robot_describe` / `robot_observe` / `robot_move_ee` / `robot_set_gripper` / `robot_wait` | Z1 manipulation Runtime、RGB Artifact 与被动 Viewer |

## MCP 与权限治理

- MCP 服务由[场景文件](../config/profiles/general.yaml)的 `mcp.servers` 选择，支持本地 stdio 与远端服务。
- roots 语义：filesystem server 会请求 client roots，当前实现会把路径规范为 `file://...` URI，避免 `url_parsing` 报错。
- 工具名统一为 `mcp__<server>__<tool>`，方便按 server 维度写 hook 与权限规则。
- `hooks` 的 matcher 现支持 glob（`* ? []`），可写 `mcp__fs__write_*` 这类策略。
- `permission_gate` 支持 `permission.mcp_rules`，优先级为 `deny -> ask -> allow`，仅对 `mcp__*` 生效。

以下片段展示场景文件中的内联配置。

```yaml
mcp:
  enabled: true
  servers:
    fs:
      command: npx
      args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]

hooks:
  PreToolUse:
    - hooks:
        - type: python
          target: "cathy.hooks.builtin:permission_gate"
    - matcher: "write_file|mcp__fs__write_*"
      hooks:
        - type: python
          target: "cathy.hooks.builtin:block_dangerous_paths"

permission:
  trust_policy:
    builtin: allow
    verified: audit
    untrusted: ask
  mcp_rules:
    deny: ["mcp__fs__delete_*"]
    ask: ["mcp__fs__write_*"]
    allow: ["mcp__fs__read_*", "mcp__memory__*", "mcp__time__*"]
```

## Skill 工作机制

1. 启动时扫描 `skills/<name>/SKILL.md`，把 (name + 一句描述) 拼成目录注入主 agent system prompt。
2. agent 看到任务匹配某个 skill，调 `read_skill(name=...)` 拿到全文。
3. agent 按全文里的格式与步骤产出。**主 agent 自己也能用 skill**，无需必须派给 subagent。

示例 skill：
- `skills/summarize/SKILL.md` —— 三段式中文摘要
- `skills/write_blog/SKILL.md` —— 中文技术博客写作

## 在应用中使用 Runtime

用 [open_runtime](../cathy/runtime/bootstrap.py) 装配模型、插件、Hook 和会话存储。退出上下文时会停止后台任务、刷新日志并释放资源。

```python
import asyncio
from cathy.runtime import open_runtime


async def main():
    async with open_runtime() as runtime:
        session = await runtime.open_session()
        result = await runtime.arun(session, "现在几点？")
        print(result.content)


asyncio.run(main())
```

- 每个 [AgentRuntime](../cathy/runtime/runtime.py) 绑定一个会话，支持多轮对话。要恢复已有会话，首次调用时传入 `open_session(session_id)`。切换会话时新建 Runtime，避免混用插件工作目录和会话提示词。
- `runtime.arun()` 返回最终结果，`runtime.astream()` 逐条转发事件。两者都会在 `run_pending` 后自动续跑。需要自行调度后台任务时，使用 [Agent.arun() 和 Agent.aresume_task()](../cathy/agent.py)。
- [运行模式](../cathy/runtime/profiles.py) 控制工具和提示词装配。已有调用方仍可使用 `build_runtime()` 获取 `(agent, store, hooks)` 并自行释放资源。

## Subagent 工作机制

主 Agent 和 [SubagentRunner](../cathy/subagent/runner.py) 共用 [ReActLoop](../cathy/react/loop.py)，统一处理模型事件、步数限制和工具调用后的下一次生成。[消息记录器](../cathy/session/recorder.py) 为两者生成一致的模型消息和增量。主 Agent 负责持久化、Stop Hook 和后台任务，子任务只保留本次执行的内存记录。

具体 subagent 放在项目根 `subagents/<name>/agent.py`；`cathy/subagent/` 只保留框架抽象、通用 runner 和 ToolPlugin 适配器。

### `search_agent`

在 [Agent 文件](../config/agents/)中设置整次调用的总超时（秒），也可以在 `config/config.local.yaml` 中覆盖。修改后重启。

```yaml
default_timeout_sec: 120
subagents:
  search_agent: {timeout_sec: 120}
  planner_executor: {timeout_sec: 300}
```

按名称设置的值优先于默认值；未配置 `SUBAGENT` 时保持原来的 30 秒限制。
值必须为有限正数。总预算包括模型请求、内部工具调用和等待；LLM、搜索插件、
MCP 各自的请求超时仍独立生效。嵌套调用还受父级剩余预算约束。

`search_agent` 封装裸 `web_search`。主 agent 和 `planner_executor` 默认看不到 `web_search`，需要搜索时调用 `search_agent`：

```
START → expand_queries → search_queries → select_relevant → format_answer → END
```

- **expand_queries**：根据用户问题扩写 query group。
- **search_queries** 并发调用内部 `web_search`，按输入顺序合并结果。
- **select_relevant**：根据标题和摘要筛选与问题相关的网页。
- **format_answer**：返回被筛选后的网页、命中 query 和摘要。

内置搜索插件返回 [ToolResult](../cathy/contracts/tool.py)，成功时包含一个
[`web_search.v1` JSON 数据块](../plugins/builtin/web_search/plugin.yaml)。
`results` 数组中的每条网页包含 `title`、`url`、`summary` 三个字符串字段。
空数组表示查询成功但没有命中。查询失败、取消或超时时，子 Agent 会记录对应状态，
并继续处理其他查询。仅返回文本的旧插件仍可使用带链接的列表格式。

### `planner_executor`

LangGraph StateGraph：

```
START → planner ──→ executor ──┬─── (plan 仍有步骤) ──→ executor
                                │
                                └─── (plan 已空) ────→ replanner ─┬→ executor (continue)
                                                                  └→ END (finish)
```

- **planner**：把 goal 拆成 3-7 步执行计划。
- **executor**：每个步骤跑一次内部 ReAct 子循环（带工具）。
- **replanner**：基于 past_steps 决定 finish（产出最终答案）或 continue（追加新 plan ≤ 4 步）。
- **次数上限**：`max_iterations` 默认为 8，取值必须是 1 到 16 的整数，统计 Executor 执行计划步骤的次数。
  达到上限后由程序直接停止，返回已有结果并标记 `status="incomplete"`、`finished=false`。
  强制收尾不再调用模型，trace 会记录已执行次数和未执行的计划。

主 agent 何时该派给 `planner_executor`：任务**复杂、多步、中间产物长**；
简单单步任务直接 ReAct 完成即可，不要无脑派出。

### 上下文隔离

- 主 agent 使用 `ContextAssembler + SessionStore`，会持久化 user / assistant / tool call / tool result，并在 token 预算内带入历史。
- 子 Agent 不继承父会话历史。父 Agent 通过 `search_agent.question` 或 `planner_executor.goal` 等参数传递任务，工具返回值包含 `final_answer`、状态和执行记录。
- 每次委派都通过 [RunContext.child()](../cathy/contracts/agent.py) 生成独立的 `run_id`，并保留 `root_run_id` 和 `parent_run_id`。子 Agent 可调用 [current_run_context()](../cathy/run_context.py) 读取当前上下文，无需修改 `run(params)` 签名。
- 工具审计日志记录调用方的运行 ID。子 Agent 异步调用还会返回 `metadata.subagent_run_id`，可据此关联子任务内部的工具记录。
- 因此父 agent 调子 agent 时，必须把背景、约束、期望输出写进参数里。

## 日志

- 统一入口在 `cathy/logger.py`。
- REPL 对话仍用 `print` 输出；运行日志走 logger。
- 日志文件写入项目根 `log/`，包括 `all.log`、`info.log`、`warning.log`、`error.log` 等。
- `log/` 已加入 `.gitignore`。

## Hooks 中间件（Phase 3.5）

8 类事件埋点 + Python/Command 双后端；配置形态与 Claude Code 的 `.claude/settings.json` 完全一致，
项目根若放了 `.claude/settings.json`，会自动 merge 到 `config.yaml.hooks` 之后。

> 默认运行档位是 `hooks_profile: mvp`，只启用 3 个事件：`UserPromptSubmit` / `PreToolUse` / `PostToolUse`。
> 若要启用全部 8 类事件，把 `config/config.yaml` 里的 `hooks_profile` 改成 `full`。

| 事件 | 埋点 | 常用改写 |
|------|------|---------|
| `SessionStart`     | `cli.main` 拿到 session 之后        | `inject_context` 写入 system prompt 末尾 |
| `UserPromptSubmit` | `Agent.run` 入口、user 持久化前     | `rewrite_user_input` / `block` / `inject_context` |
| `PreToolUse`       | `tools.call()` 之前                 | `rewrite_params` / `block`（结构化错误回灌让 LLM 自纠） |
| `PostToolUse`      | `tools.call()` 之后                 | `inject_context` 拼到 tool result 末尾 |
| `Stop`             | final 分支 return 之前              | `rewrite_final_answer` / `block`（强制再循环） |
| `SubagentStop`     | `SubagentToolPlugin.execute` 之后   | `rewrite_final_answer` |
| `PreCompact`       | `ContextAssembler._fit_to_budget`   | 仅观测（MVP 不接受改写） |
| `Notification`     | 任意位置主动调                      | 路由到外部（IM / 邮件） |

主 Agent、`SubagentRunner` 和 `SearchAgent` 共用 `cathy.plugins.ToolExecutor`。
`prepare()` 统一执行权限 Hook 和参数改写，改写后的参数由 Registry 校验。
`finish()` 统一派发执行后的审计与上下文注入。被执行前 Hook 阻断的调用不会进入插件，
也不会触发执行后 Hook。后台工具完成后也会执行 `finish()`，结果保留在任务记录中供续跑使用。

子 Agent 通过 `ToolExecutor.execute()`（同步）或 `aexecute()`（异步）调用工具时，
会继承父调用的 Hooks、权限配置和会话标识，同时保留自己的 `ToolView` 白名单。
父、子调用共享调度器的并发及资源限制，`web_search` 显式允许最多 3 个并发调用。
独立运行时，可以在构造 `ToolExecutor` 时传入 `hooks` 和 `permission_cfg`。
自定义子 Agent 也应通过这个入口调用工具，以使用同一套执行策略。

### MVP 默认 hook 组合（`hooks_profile: mvp`）

| Hook | 事件 | 作用 |
|------|------|------|
| `cathy.hooks.builtin:strip_secrets`        | `UserPromptSubmit` | 用 regex 把 `sk-...` / `ghp_...` / `api_key=...` 等替换为 `[REDACTED]` |
| `cathy.hooks.builtin:permission_gate`      | `PreToolUse` | 按 `trust_policy` + `mcp_rules` 执行 allow/audit/ask/deny |
| `cathy.hooks.builtin:block_dangerous_paths`| `PreToolUse`/`write_file|mcp__fs__write_*` | 拦截写入 `/etc` / `~/.ssh` / `~/.aws` 等敏感路径 |
| `cathy.hooks.builtin:block_dangerous_shell_commands`| `PreToolUse`/`shell_exec|mcp__*__exec_*` | 拦截 `rm -rf /` / `sudo` / fork bomb 等高危命令 |
| `cathy.hooks.builtin:audit_log`            | `PostToolUse` | 每次 tool call 写一行到 `data/audit.jsonl` |

### 自定义 hook（两种方式）

**Python（推荐，零开销，类型化）：**

```python
# plugins/community/my_audit/hook.py
from cathy.hooks import HookDecision, HookEvent

def my_post_tool(event: HookEvent) -> HookDecision:
    if (event.payload or {}).get("tool") == "web_search":
        return HookDecision(inject_context="提示：来自 web_search 的内容请优先核对来源")
    return HookDecision()
```

```yaml
# config/config.yaml
hooks:
  PostToolUse:
    - hooks:
        - { type: python, target: "plugins.community.my_audit.hook:my_post_tool" }
```

**Command（兼容 Claude Code 已有脚本）：**

```yaml
hooks:
  PreToolUse:
    - matcher: "write_file"
      hooks:
        - type: command
          command: "python tools/cc_hook.py"   # stdin=event.json，stdout=decision.json，exit 2 = block
          timeout: 5
```

## 添加自己的插件

1. 在 `plugins/community/<name>/` 创建目录
2. 写 `plugin.yaml`（参考 `plugins/builtin/web_search/plugin.yaml`）
3. 写 `main.py`，实现 `ToolPlugin` 子类
4. 重启即生效；schema 不合规会被自动拒绝并打印原因

## 目录结构

```text
CathyAgent/
  config/
    .env                      # 密钥（gitignored）
    llm/                      # 各供应商的 Responses 配置
    config.yaml               # v1 入口
    profiles/                 # 场景
    agents/                   # Agent 参数
    mcp/                      # 服务定义
    hooks/                    # Hook 规则
    policies/                 # 沙盒与权限
    config.py                 # 兼容导入入口
  cathy/config/               # 配置加载与验证
  cathy/
    agent.py                  # 主 Agent 的会话、Hook、工具调度和后台续跑
    runtime/                  # 运行模式、依赖装配、会话绑定和资源释放
    react/                    # 主 Agent 和 SubagentRunner 共用的循环与状态
    context.py                # 多级 system prompt 装配 + 预算截断 + PreCompact hook
    model_clients/            # OpenAI Responses API 客户端
    logger.py                 # 统一 logger 配置，日志输出到项目根 log/
    cli.py                    # 命令行参数、交互输入和流式输出
    plugins/
      base.py                 # ToolPlugin 接口
      manifest.py             # plugin.yaml 解析
      registry.py             # PluginRegistry + ToolView
    session/                  # Session / Message + SQLite 持久化
    skills/                   # 静态模板子系统
      manifest.py             # SKILL.md 解析
      loader.py               # discover + 目录字符串
      plugin.py               # SkillsPlugin（read_skill 工具）
    subagent/                 # Subagent 框架层
      base.py                 # Subagent / SubagentResult 抽象
      runner.py               # SubagentRunner（子任务工具执行和内存记录）
      tool_plugin.py          # 把 Subagent 包装成 ToolPlugin（接 SubagentStop）
    hooks/                    # 【新 Phase 3.5】中间件子系统
      events.py               # HookEvent / HookDecision / 8 事件常量 / merge
      runners.py              # PythonRunner + CommandRunner
      manager.py              # HookManager：matcher / 串联 / .claude 兼容
      builtin.py              # audit_log / block_dangerous_paths / strip_secrets
    mcp/                      # 【新 Phase 5】MCP 客户端聚合层
      client.py               # McpHub（FastMCP Client 后台 loop，同步桥接）
      plugin.py               # McpToolPlugin + build_mcp_manifest
      __init__.py
  plugins/
    builtin/                  # web_search / file_ops / current_datetime
    community/                # 用户插件
  subagents/                  # 项目级具体子 agent
    search_agent/
      agent.py                # LangGraph query 扩写 + web_search + 结果筛选
    planner_executor/
      agent.py                # LangGraph plan-execute-replan
  skills/
    summarize/SKILL.md
    write_blog/SKILL.md
  simulation/
    contracts.py              # 仿真器无关的 Runtime 契约
    mujoco/
      configs/                # 环境、机器人、控制器和观测配置
      assets/                 # Z1 MJCF、网格与抓取场景
      docs/images/            # README 效果截图
      tests/                  # Runtime 与物理回归测试
      runtime.py              # MuJoCo 独占状态线程
      plugin.py               # CathyAgent 机器人工具
      viewer.py               # 被动 Viewer 生命周期与同步
  docs/                       # 开发文档
    ROADMAP.md
    ARCHITECTURE.md
  data/                       # SQLite db（gitignored）
  log/                        # 运行日志（gitignored）
  tests/                      # unittest 套件
  main.py                     # python main.py 入口
  requirements.txt
```
