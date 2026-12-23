# s18：Harness Agent · 面向真实仓库的代码阅读与编程智能体

> [工作台部署指南](workbench/README.zh.md) · [系统架构](ARCHITECTURE.zh.md) · [安全边界](SECURITY.zh.md)

> 前十七章分别解释了 Agent Loop、工具、权限、Hooks、规划、子 Agent、技能、上下文、记忆、任务系统、后台任务、Cron、团队、MCP、集成 Harness、Workflow 和 Goal Loop。本章不再增加一个孤立机制，而是把它们收敛成一个可安装、可恢复、可测试的工程。

![第十八章系统架构](images/coding-agent-overview.svg)

## 1. 本章要解决什么

教学版智能体往往可以演示“模型调用工具”，却无法安全地长期工作：进程退出后任务丢失；后台结果找不到原会话；固定编排由模型临场发挥；模型说“完成”就直接停止；外部工具协议停留在模拟层；所有逻辑挤在一个文件中，无法测试和演进。

`harness-agent` 把这些问题当作运行时职责处理。它的核心约束是：

- 模型负责推理和选择动作，宿主负责权限、状态、预算、并发和停止条件。
- 工具定义与处理函数由同一个 `ToolSpec` 注册，避免 Schema 与实现漂移。
- 会话、Todo、Task DAG、记忆、Cron、Mailbox 和 Workflow Journal 统一写入 SQLite。
- s16 的 `Workflow` 是统一工具池中的真实工具，不是文档里的旁路示例。
- s17 的 `GoalController` 位于模型无工具调用时的返回边界，独立判断是否允许停止。
- MCP 使用官方 Python SDK，支持 stdio 与 Streamable HTTP，并把远端工具动态映射为 `mcp__服务名__工具名`。
- 文件写入、危险命令、Hooks、超时、后台任务和事件日志都有明确边界。

这不是“自动替人提交代码”的全自治系统。它是一个可解释的本地 Coding Agent 基线：默认不提交、不推送，不允许模型绕过宿主权限，也不会把 Web 教学站点变成远程控制台。

## 2. 目录结构

```text
s18_coding_agent/
├── cli/                 # coding-agent 命令与交互终端
├── core/                # 组合根、Agent Loop、配置、事件、Prompt
├── providers/           # ModelProvider 协议、Anthropic 与测试 Provider
├── tools/               # 文件、Shell、Git 与统一 ToolRegistry
├── security/            # 宿主权限决策
├── hooks/               # PreToolUse / PostToolUse / Stop 扩展点
├── planning/            # Todo 与可依赖、可认领的 Task DAG
├── context/             # Skill、Memory、分层上下文压缩
├── execution/           # 后台任务、Cron、可恢复 Workflow
├── goals/               # 独立 Goal 完成判断器
├── collaboration/       # Mailbox、团队运行时、Git Worktree
├── persistence/         # SQLite Schema 与异步仓储门面
├── mcp/                 # 官方 MCP SDK 客户端和动态工具注册
├── examples/            # 无 API Key 的 MCP Server 与实战材料
├── images/              # 架构图
├── code.py              # 兼容课程结构的入口
├── ARCHITECTURE.zh.md    # 架构与关键时序
├── SECURITY.zh.md        # 威胁模型和安全边界
├── DEVELOPMENT.zh.md     # 扩展、测试和工程规范
```

模块之间通过协议和服务对象组合，不从旧章节复制一份巨型脚本。`core/runtime.py` 是唯一组合根，`core/agent.py` 保留唯一主循环。

## 3. 十七章知识如何进入最终工程

| 章节 | 机制 | 第十八章中的落点 |
|---|---|---|
| s01 | Agent Loop | `core/agent.py::AgentSession._run` |
| s02 | Tool Use | `tools/base.py::ToolRegistry` |
| s03 | Permission | `security/permissions.py::PermissionEngine` |
| s04 | Hooks | `hooks/manager.py::HookManager` |
| s05 | TodoWrite | `planning/todos.py::TodoService` |
| s06 | Subagent | `core/runtime.py` 注册的 `task` 工具 |
| s07 | Skill Loading | `context/skills.py::SkillLoader` |
| s08 | Context Compact | `context/compaction.py::ContextCompactor` |
| s09 | Memory | `context/memory.py::MemoryService` |
| s10 | Task System | `planning/tasks.py::TaskService` 与 SQLite 依赖表 |
| s11 | Background Tasks | `execution/background.py::BackgroundManager` |
| s12 | Cron Scheduler | `execution/scheduler.py::CronScheduler` |
| s13 | Agent Teams | `collaboration/teams.py::TeamManager` |
| s14 | MCP | `mcp/manager.py::MCPManager` |
| s15 | Integrated Harness | `core/runtime.py::CodingAgentRuntime` |
| s16 | Workflow Runtime | `execution/workflow.py::WorkflowRuntime`，注册为 `Workflow` |
| s17 | Goal Loop | `goals/controller.py::GoalController`，接入 Stop 边界 |

关键不是“这些类都存在”，而是它们共享同一条执行链。工具无论来自本地、Workflow 还是 MCP，都会经过同一个 Schema 强校验、权限闸门、Hooks、事件总线和工具结果回填流程。

## 4. 安装与首次运行

正式支持 Linux、macOS 与 WSL2，要求 Python 3.11 或更高版本。

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'

cp .env.example .env
# 在 .env 中配置 ANTHROPIC_API_KEY 与 MODEL_ID

coding-agent doctor
coding-agent --workdir . chat
```

也可以不安装命令，直接使用课程入口：

```bash
python s18_coding_agent/code.py --workdir . chat
```

单次执行、目标执行与恢复会话：

```bash
coding-agent --workdir . run "阅读认证模块，解释登录失败路径"
coding-agent --workdir . goal "pytest tests/auth 的退出码为 0，且报告修改文件"
coding-agent --workdir . resume session_0123456789abcdef
```

每次结果都会打印 `session`、状态、轮数和 token 用量。状态为 `deferred` 表示还有后台工作，CLI 会等待运行时事件并恢复同一个会话；状态为 `limit` 表示安全上限已到，但未完成 Goal 不会被冒充为成功。

## 5. 第一次代码阅读：从组合根开始

建议不要从 40 多个模块逐个翻，而是沿真实数据流阅读：

1. `cli/main.py::run_command` 构造配置并创建运行时。
2. `core/runtime.py::CodingAgentRuntime.create` 初始化 SQLite、服务和工具池。
3. `core/runtime.py::_register_tools` 是工具能力总目录；这里能看到 `self.workflow.register_tool(self.registry)`。
4. `core/agent.py::AgentSession._run` 展示上下文准备、模型调用、工具执行和停止判断。
5. `tools/base.py`、`security/permissions.py` 与 `hooks/manager.py` 解释工具为什么不能直接执行。
6. `execution/workflow.py` 和 `goals/controller.py` 分别回答“固定编排由谁控制”和“完成由谁决定”。
7. 最后阅读 `persistence/database.py` 与 `repositories.py`，理解状态如何跨进程保存。

### 5.1 唯一工具执行通道

```text
模型 tool_use
  → ToolRegistry 参数 Schema 校验
  → AgentSession._authorize_tool
  → PermissionEngine（宿主硬拒绝 / 允许 / 询问）
  → HookManager.PreToolUse
  → ToolRegistry.execute
  → HookManager.PostToolUse
  → RuntimeEvent + tool_result
  → messages[]
```

后台执行并不绕过授权。`bash` 或 `Workflow` 被标记为后台时，主循环先完成权限与 PreToolUse，再把“已经授权的协程”交给 `BackgroundManager`。结束通知只会回到创建它的 `session_id`。

### 5.2 s16 如何真正进入 s15 工具池

`CodingAgentRuntime._register_tools()` 显式执行：

```python
self.workflow.register_tool(self.registry)
```

`WorkflowRuntime.register_tool()` 同时注册名称、输入 Schema 和 Handler。模型只能提交：

```json
{
  "name": "review-changes",
  "arguments": {"diff": "...", "objective": "审查当前变更"},
  "run_in_background": true
}
```

模型不能提交任意 Python 代码作为 Workflow。宿主只允许 `self.workflows` 中预注册的程序；参数经过 JSON Schema 约束，子调用受并发与 token/Agent 数预算限制。每个调用依据“顺序号 + 标签 + 输入摘要”生成幂等键，结果写入 `workflow_steps`。传回同一个 `run_id` 时，已完成步骤直接复用。

内置 `review-changes` 先并行执行正确性、安全性和测试覆盖三个审查，再把结构化结果交给一次汇总调用。它演示了固定编排更适合代码，而开放式探索仍交给 Agent Loop。

直接执行：

```bash
coding-agent --workdir . workflow review-changes
```

### 5.3 s17 如何接在集成循环停止位置

`GoalController` 不是另一个能改代码的 Agent。它没有工具，只读取最近对话、有效工具结果和完成条件，返回结构化判断。

主模型不再发出工具调用时，`AgentSession._run()` 不会立刻 `return`，而是执行：

```text
有活动 Goal？
  ├─ 否 → 正常返回
  └─ 是
      ├─ 仍有后台任务 → deferred，Goal 保持 active
      └─ 独立判断器评估
          ├─ achieved → 持久化成功并返回
          ├─ impossible → 持久化失败并返回
          ├─ not yet → 把缺失证据写回 messages[]，继续同一循环
          └─ 判断器异常/达到上限 → limit，Goal 保持 active
```

这条边界阻止“工作模型自己宣布完成”。连续阻止次数和全局轮数都有上限，因此既不会静默早停，也不会无限占用一次请求。

## 6. 工具池

内置工具按职责分组：

- 工作区：`read_file`、`write_file`、`edit_file`、`glob`、`grep`。
- 执行与检查：`bash`、`git_status`、`git_diff`、`git_log`。
- 规划：`todo_write`、`create_task`、`get_task`、`list_tasks`、`update_task`、`claim_task`、`complete_task`。
- 上下文：`load_skill`、`remember`。
- 调度：`schedule_cron`、`list_crons`、`cancel_cron`。
- 隔离与协作：`create_worktree`、`remove_worktree`、`task`、团队及 Mailbox 相关工具。
- 外部扩展：`connect_mcp`、`disconnect_mcp`、`list_mcp` 以及动态 MCP 工具。
- 确定性编排：`Workflow`。
- 会话目标：`set_goal`、`goal_status`、`clear_goal`。它们按会话注册，子 Agent 看不到。

受限子 Agent 只获得文件、Shell、只读 Git、Todo 和 Skill 工具，不能继续派生子 Agent、连接 MCP、创建团队或改写主会话 Goal，从结构上限制递归爆炸和权限扩散。

## 7. 真实 MCP：内置无密钥示例

初始化会生成 `.coding-agent/mcp_servers.json`，其中包含一个真实 stdio Server：

```bash
coding-agent --workdir . init
coding-agent --workdir . mcp list
coding-agent --workdir . mcp connect workspace
```

`init` 生成的内置 Server 默认设置 `auto_connect: true`，因此后续 `chat`/`run` 启动时会自动发现工具。单独执行 `mcp connect` 可做连接健康检查；该命令退出时会按正常生命周期关闭连接。外部 Server 自动连接失败不会拖垮本地 Agent，错误会保留在 `list_mcp` 的 `startup_errors` 中。

Server 位于 `examples/mcp_server.py`，暴露 `repository_summary` 和 `read_project_manifest`，不需要 API Key。连接后会得到：

```text
mcp__workspace__repository_summary
mcp__workspace__read_project_manifest
```

Streamable HTTP 配置示例：

```json
{
  "servers": {
    "internal": {
      "transport": "streamable-http",
      "url": "https://tools.example.com/mcp"
    }
  }
}
```

远程地址强制 HTTPS，只有 `localhost`、`127.0.0.1` 和 `::1` 可使用 HTTP。MCP 工具来自进程外，默认进入 `ASK` 权限级别；连接关闭时动态工具会按来源整体卸载。

## 8. 持久化与可恢复性

运行状态默认写入目标仓库的 `.coding-agent/`：

```text
.coding-agent/
├── state.db             # SQLite + WAL
├── events.jsonl         # 脱敏后的可审计事件
├── mcp_servers.json     # MCP Server 配置
├── artifacts/           # 大上下文和 Workflow 产物
├── tool-results/        # 被压缩替换的超长工具结果
├── transcripts/         # 压缩前的完整对话片段
└── worktrees/           # 任务绑定的 Git Worktree
```

SQLite 使用外键、事务和 `BEGIN IMMEDIATE` 完成任务原子认领。Todo 保证每个会话最多一个 `in_progress`；Task DAG 拒绝自依赖、环和未完成依赖的认领；Mailbox 使用投递位保证消息只被取走一次。

上下文压缩采用四层策略：工具结果预算化、旧消息裁剪、工具调用/结果成对微压缩、模型摘要。任何被替换的大结果或历史片段先落盘，再在对话中留下路径和摘要，因此“模型当前看不到”不等于“证据被删除”。

## 9. 权限与安全默认值

权限是宿主代码，不是 System Prompt 里的建议：

- `sudo`、关机、格式化磁盘、针对根路径的递归删除、`git reset --hard` 和强制 `git clean` 被硬拒绝。
- 已知工作区文件编辑和只读检查可直接执行。
- 未分类 Shell、MCP、团队和 Worktree 管理默认询问。
- `--no-approval` 或 `APPROVAL_MODE=deny` 会拒绝所有需要交互确认的动作，适合 CI。
- 文件工具使用解析后的绝对路径并验证仍在任务工作目录内。
- 写文件使用同目录临时文件加原子替换；精确编辑要求旧文本恰好命中指定次数。
- Shell 超时时终止整个进程组，而不是只丢弃等待句柄。
- Event payload 对常见密钥字段脱敏，并限制深度和长度。

更完整的威胁模型见 [SECURITY.zh.md](SECURITY.zh.md)。这仍然不是 OS 沙箱；面对不可信仓库时，应在容器或受限账户中运行。

## 10. 配置

| 环境变量 | 默认值 | 含义 |
|---|---:|---|
| `ANTHROPIC_API_KEY` | 无 | Anthropic 或兼容端点凭据 |
| `MODEL_ID` | 无 | 工作模型，必须配置 |
| `GOAL_EVALUATOR_MODEL_ID` | `MODEL_ID` | 独立完成判断模型 |
| `ANTHROPIC_BASE_URL` | 官方端点 | 兼容 Messages API 的地址 |
| `FALLBACK_MODEL_ID` | 无 | 模型调用失败后的备用模型 |
| `MAX_TOKENS` | `8000` | 单次主模型最大输出 |
| `MAX_TURNS` | `100` | 一次提交的全局循环上限 |
| `CONTEXT_CHAR_LIMIT` | `120000` | 触发摘要压缩的字符预算 |
| `TOOL_RESULT_CHAR_LIMIT` | `200000` | 单轮工具结果触发落盘裁剪的字符预算 |
| `MAX_CONCURRENCY` | `8` | Workflow 子调用并发上限 |
| `COMMAND_TIMEOUT` | `120` | Shell 默认超时秒数 |
| `APPROVAL_MODE` | `interactive` | `interactive` 或 `deny` |

## 11. 三个实战练习

### 练习一：大型仓库的阅读报告

让 Agent 先建立目录地图，再通过 Task DAG 按“入口、领域、持久化、测试”拆分阅读，最后引用文件路径和测试证据。详细步骤见 [examples/01_repository_reading.zh.md](examples/01_repository_reading.zh.md)。

### 练习二：带权限和回归验证的缺陷修复

设置可验证 Goal，要求复现失败、最小修改、运行定向测试和回归测试。观察工作模型第一次想停止时，Goal 判断器如何要求补证据。见 [examples/02_bugfix_goal.zh.md](examples/02_bugfix_goal.zh.md)。

### 练习三：Workflow 驱动的并行代码审查

运行 `review-changes`，中断后使用 `run_id` 恢复，并检查 `workflow_steps` 的复用情况。见 [examples/03_workflow_mcp.zh.md](examples/03_workflow_mcp.zh.md)。

## 12. 测试与质量门槛

```bash
pytest tests/test_s18_coding_agent.py tests/s18 -q
pytest tests/test_s18_coding_agent.py tests/s18 \
  --cov=s18_coding_agent --cov-report=term-missing
ruff check s18_coding_agent tests/test_s18_coding_agent.py tests/s18
pyright s18_coding_agent
```

测试包含真实 SQLite、并发原子认领、权限硬拒绝、会话恢复、Workflow 并行与恢复、Goal Stop Gate、后台结果路由、Cron 和真实 MCP stdio 发现/调用。模型相关测试使用 `FakeModelProvider`，所以默认测试不消耗 API 配额；MCP E2E 启动的是真实子进程，不是内存假对象。

新增核心代码应以 85% 覆盖率为最低目标，同时必须保留边界测试。覆盖率不能替代对并发、权限、恢复和失败路径的断言。

## 13. 当前边界

- 正式目标是单机、单个 Python 进程；SQLite 能恢复状态并支持原子任务认领，但 Workflow 的“同一 run_id 正在执行”锁是进程内锁。多主进程部署需要数据库租约或外部协调器。
- 团队成员是持久 `asyncio.Task`，不是跨机器 Worker；Worktree 隔离的是 Git 文件视图，不是系统权限。
- Cron 支持标准五字段的常用数字、范围、列表和步长，不解析别名或秒字段。
- Anthropic 兼容端点可能在 Tool Use、内容块和参数上存在差异，应做供应商契约测试。
- Memory 使用可解释的 SQLite 文本匹配，不包含向量数据库；它优先保证本地、可审计和零额外服务。
- Web 教学站点只展示源码、架构和模拟流程，不连接本地 Agent 运行时。

## 14. 继续扩展

- 添加 Workflow：在 `execution/workflow.py` 编写接收 `WorkflowContext` 的异步函数，注册固定名称，并添加恢复与 Schema 测试。
- 添加本地工具：构造一个 `ToolSpec`，在组合根注册，并明确 `read_only` 与权限分类。
- 添加模型供应商：实现 `providers/base.py::ModelProvider`，让主循环、Workflow、Memory 和 Goal Controller 继续依赖协议。
- 添加 Hook：订阅 `PreToolUse`、`PostToolUse` 或 `Stop`，不要把横切逻辑塞回 `_run()`。
- 增加生产部署：先补数据库迁移、跨进程租约、遥测、速率限制和真正的沙箱，再考虑守护进程或远程入口。

开发规范与扩展检查单见 [DEVELOPMENT.zh.md](DEVELOPMENT.zh.md)，架构权衡见 [ARCHITECTURE.zh.md](ARCHITECTURE.zh.md)。
