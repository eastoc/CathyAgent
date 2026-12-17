# CathyAgent 配置与迁移

日常启动使用 [config.yaml](../config/config.yaml)。个人设置放到同目录的 `config.local.yaml`，凭证放到 `.env`，两者均已被 Git 忽略。变量名见 [.env.example](../config/.env.example)。修改文件后重启进程。

## 检查与切换

在项目根目录运行。已激活虚拟环境时可直接使用 `python`。

```bash
python -m cathy config validate
python -m cathy config show --profile general
python -m cathy config validate --profile robot_harness
python -m cathy --profile general --model openai --session demo
python -m cathy config show --config config/config.yaml
```

前两类配置命令不会初始化模型、启动 MCP、执行 Hook 或打开数据库。校验覆盖文件引用、字段、取值范围及模型分配，缺少选中模型的 API Key 会单独提示。它不验证联网状态、第三方服务凭证有效性或插件是否能成功初始化。`show` 只展示运行参数摘要，省略服务连接细节、命令、提示词和密钥。程序中拿到的配置含有真实凭证，请勿直接打印或写入日志。

## 文件职责

| 要调整的功能 | 修改位置 |
| --- | --- |
| 默认模型、共享模型参数、会话、日志级别 | [配置入口](../config/config.yaml) |
| 供应商地址、密钥占位符、模型 ID、Responses 选项 | [llm/](../config/llm/) |
| 插件、Skills、子 Agent、MCP 服务选择 | [general.yaml](../config/profiles/general.yaml) |
| 主循环步数、额外提示词 | [main.yaml](../config/agents/main.yaml) |
| 搜索和规划总超时、规划参数 | [search_agent.yaml](../config/agents/search_agent.yaml)、[planner_executor.yaml](../config/agents/planner_executor.yaml) |
| MCP 连接参数 | [mcp/](../config/mcp/) |
| 事件处理器、权限及沙盒后端 | [Hooks](../config/hooks/default.yaml)、[权限](../config/policies/permissions.yaml)、[沙盒](../config/policies/sandbox.yaml) |

## 覆盖顺序

同一字段从高到低依次取 **命令行 > 环境变量 > 本地覆盖 > 所选场景 > 入口文件 > 代码默认值**。命令行和专用环境变量只负责选择场景、默认模型。其他字段可通过 YAML 里的 `${VAR}` 引用变量。

1. 代码提供缺省值。入口文件中的设置由选中的场景覆盖，随后应用 `config.local.yaml`。
2. 可用 `CATHY_PROFILE` 和 `CATHY_MODEL` 选择场景和默认模型。命令行 `--profile` 和 `--model` 优先级最高。只加载选中的场景，不自动继承 general。
3. 配置值中的 `${VAR}` 从进程环境读取，其次从入口文件旁的 `.env` 读取。未定义的变量保留占位符。加载器不改写进程环境。每个值只展开一次，场景名、组件名和列表中的引用也支持变量。
4. 映射递归合并，列表整体替换。指定新的文件名会替换整个组件。只读取最后选中的引用。同一个 YAML 映射内重复写键会报错并标明行号。文件引用以入口文件所在目录为基准，使用不含扩展名的名称。数据库、附件和沙盒工作区的相对路径仍以项目根目录为基准。
5. 模型参数按 `model.defaults`、`llm/<名称>.yaml`、`model.providers.<名称>` 的顺序覆盖。所有供应商文件都会进行结构校验。旧字段 `client_type` 和 `base_url` 在每一层分别转换为 `type` 和 `api_base`。

下面是本地覆盖示例。它关闭当前场景的 MCP，保留原有 Hook 与权限配置，并让规划和执行阶段使用不同模型。

```yaml
# config/config.local.yaml
profile: general
agent:
  max_steps: 24
model:
  roles:
    planner: astra
    executor: openai
    search: astra_relay
  providers:
    openai:
      max_retries: 0
subagents:
  planner_executor:
    timeout_sec: 180
    max_iterations: 6
    max_steps_per_iteration: 3
    allowed_tools: [read_file, list_dir, search_agent]
mcp:
  enabled: false
```

`model.default` 指向供应商文件名。通用主 Agent 使用默认值，规划和复盘使用 `planner`，步内循环使用 `executor`，搜索使用 `search`，机器人模式使用 `policy`。未映射的角色跟随默认模型。子 Agent 的 `model` 字段可覆盖角色分配，其中规划子 Agent 指定 `model` 后，规划和执行都使用该模型。`--model` 只改变默认模型，已分配的角色和子 Agent 继续使用各自指定的供应商。相同供应商在一个 Runtime 内共享客户端，建议使用 [open_runtime](../cathy/runtime/bootstrap.py) 自动释放资源。

`timeout_sec` 限制子 Agent 整次调用，未指定时使用入口的 `default_timeout_sec`。规划子 Agent 的 `max_iterations` 为调用时未传该参数的默认值，取值 1 到 16。`allowed_tools` 只能在已注册工具中缩小范围，规划器自身和裸搜索工具始终被排除。

## 如何确认配置生效

`config show` 给出根据配置能推断出的结果。它不会尝试加载第三方插件或连接远程服务。插件自动发现时 `plugins` 为 `null`，可结合 `blocked_plugins` 查看禁用项。搜索模型只在配置允许搜索且有 Tavily 密钥时显示。启动时还会确认搜索工具已成功注册。

| 配置 | 实际效果与边界 |
| --- | --- |
| `max_retries` | 由框架统一重试，SDK 内部重试关闭。设为 0 时每次调用只尝试一次。 |
| `mcp.connect_timeout_sec` 和 `mcp.call_timeout_sec` | 前者限制启动连接，后者同时传给 MCP 客户端和工具调度器。父级子 Agent 仍有独立的整次调用时限。 |
| `sandbox.enabled: false` | 禁用内置 `shell_exec` 插件，包括自动发现和显式选择。文件插件仍受工作区限制。其他插件、MCP 和命令 Hook 各自独立。 |
| `sandbox.max_timeout_sec` | 同时限制 Shell 命令和外层工具调度。网络限制取决于[沙盒后端](sandbox.md)。 |
| `session.token_budget` | 保留历史最小预算 256，摘要显示实际值。 |
| `hooks_profile`、`permission` | `mvp` 只保留 YAML 中的 UserPromptSubmit、PreToolUse、PostToolUse。内置权限策略依赖 PreToolUse 下的 `permission_gate`。检查 `permission_gate_configured` 后还要核对 matcher 是否覆盖目标工具。 |
| `logging.level` | CLI 启动时应用。直接使用 Python 装配运行时的应用自行配置日志。 |

## 新增场景

新建 `config/profiles/reader.yaml`，用 `python -m cathy config show --profile reader` 检查。下例只加载文件插件。该插件也包含写入能力，操作权限仍由 [Hook](../config/hooks/default.yaml) 和策略控制。

```yaml
plugins: [file_ops]
skills: false
load_project_rules: true
subagents: []
mcp:
  enabled: false
```

`plugins: null` 自动发现内置和社区插件，空列表关闭磁盘插件。子 Agent 使用名称列表引用 `agents/` 下的文件，目前支持 `search_agent` 和 `planner_executor`。搜索依赖 `web_search` 和 Tavily 密钥。

[robot_harness](../config/profiles/robot_harness.yaml) 使用内置机器人提示词，强制禁用插件、Skills、MCP、子 Agent 和项目规则。MuJoCo 继续使用[专用装配入口](../simulation/mujoco/agent_runtime.py)管理控制器和环境。不要把专用的仿真场景 YAML 传给 `--config`。

增加 MCP 服务时，在 `config/mcp/<名称>.yaml` 中设置 `url` 或 `command` 二选一，再在场景的 `mcp.servers` 列表中加入该名称。默认 general 保留原来的 robot_vla 服务。可在本地覆盖文件用 `mcp.servers.robot_vla.url` 改地址。事件配置使用 `hooks_profile: mvp` 或 `full`，项目中的 `.claude/settings.json` 在运行时另行追加。

## 兼容旧项目

无 `version` 的旧配置继续使用大写字段，支持原来的 `LLM.config_dir`、内联供应商、文件引用和 `LLM_API` 列表。用 `--config` 指向原文件即可，无需一次性迁移。旧版共享角色有多个候选时优先选默认供应商。旧的局部配置仍可通过 `load_config` 读取。无版本入口也接受 `CATHY_MODEL`、`CATHY_PROFILE` 和命令行选择器，其中场景名用于旧版运行模式，不读取 v1 的场景和本地覆盖文件。旧脚本如果在加载后修改 `SUBAGENT.timeouts`，该映射优先于 `SUBAGENT.agents` 中的同名超时。外部配置的 `.env` 放在对应入口文件旁，也可通过进程环境传入。

| 旧字段 | v1 对应字段 |
| --- | --- |
| `LLM.provider`、`LLM.timeout_sec` | `model.default`、`model.defaults.timeout_sec` |
| `RUNTIME_PROFILE` | `profile` |
| `AGENT`、`SESSION` | `agent`、`session` |
| `SUBAGENT.timeouts.<名称>` | `subagents.<名称>.timeout_sec` |
| `MCP.mcp_servers` | `mcp.servers` |
| `HOOKS_PROFILE`、`HOOKS` | `hooks_profile`、`hooks` |
| `PERMISSION`、`SANDBOX` | `permission`、`sandbox` |

```python
from cathy.config import load_settings
from config.config import load_config, get_llm

settings = load_settings()  # v1，支持属性访问，可直接交给 open_runtime
steps = settings.agent.max_steps
cfg = load_config()         # 兼容字典，支持两种文件格式
model = get_llm(cfg)
```

字段定义见 [schema.py](../cathy/config/schema.py)，端到端示例见[配置测试](../tests/test_layered_config.py)。

## 如何 Review 一项配置

建议每次只追踪一个字段。以 `planner_executor.timeout_sec` 为例，仓库默认值为 300 秒。可以先在本地覆盖文件中将它改为 45 秒，再按下面顺序检查。

1. **输入在哪里**。从[入口](../config/config.yaml)看选中了哪个[场景](../config/profiles/general.yaml)，再找到[规划子 Agent 文件](../config/agents/planner_executor.yaml)。确认当前进程是否还设置了 `CATHY_PROFILE`。
2. **谁覆盖谁**。[加载器](../cathy/config/loader.py)区分版本，[解析器](../cathy/config/resolver.py)展开引用并叠加局部字段。改超时后，原有的 `max_iterations` 应保持不变。把 `subagents` 改成空列表则应移除整个子 Agent。
3. **兼容接口是否一致**。[类型定义](../cathy/config/schema.py)校验正数，`AppConfig.as_legacy()` 将值写入 `SUBAGENT.timeouts.planner_executor`。[旧格式入口](../cathy/config/legacy.py)和[角色选择](../cathy/config/routes.py)分别处理旧文件与模型分配。
4. **运行时是否真的使用**。执行 `python -m cathy config show`，确认超时为 45。再看[运行时注册](../cathy/runtime/bootstrap.py)里的 `_register_subagents` 和[调度器](../cathy/plugins/scheduler.py)里的 `_execute_with_policy`。调度器最终收到的 `policy.timeout_seconds` 也应为 45。
5. **用测试防止回退**。[分层配置测试](../tests/test_layered_config.py)使用临时目录和模拟模型，能验证实际装配。[超时测试](../tests/test_subagent_timeouts.py)还会用极短的预算跑一次慢工具，确认会触发超时。运行测试无需修改自己的配置。

```bash
python -m unittest tests.test_config tests.test_layered_config tests.test_subagent_timeouts
```
