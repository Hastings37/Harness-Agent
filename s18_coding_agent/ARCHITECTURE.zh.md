# Harness Agent 架构说明

## 1. 架构目标

Harness Agent 的重点不是让模型“更聪明”，而是让模型在可控、可恢复、可观测的宿主中工作。架构遵循四条主线：

1. 一个主循环：所有能力最终回到 `messages[]`，不再建立互相竞争的旁路循环。
2. 宿主持有控制权：权限、预算、状态、并发和停止均由确定性代码执行。
3. 状态可恢复：关键业务状态进入 SQLite，大体积证据进入可寻址文件。
4. 能力可替换：模型、工具、Workflow 和生命周期扩展通过小接口连接。

## 2. 组件图

```text
┌──────────────────────── CLI ────────────────────────┐
│ chat / run / goal / resume / workflow / mcp / doctor│
└──────────────────────────┬───────────────────────────┘
                           │
                   CodingAgentRuntime
                           │
       ┌───────────────────┼───────────────────────┐
       │                   │                       │
 AgentSession         ToolRegistry             EventBus
       │                   │                       │
       │      ┌────────────┼─────────────┐         ├─ SQLite events
       │      │            │             │         └─ JSONL audit
       │   Built-in     Workflow      MCP tools
       │      │            │             │
       ├─ Permission ─ Hooks ─ Execution ─┤
       │                                  │
       ├─ ContextCompactor / Memory / Skill
       ├─ Todo / Task DAG / Team / Worktree
       ├─ Background / Cron / Mailbox wake-up
       └─ GoalController（返回前的完成闸门）
                           │
                       StateStore
                           │
                     SQLite + artifacts
```

## 3. 依赖方向

领域模块依赖 `ToolRegistry`、`StateStore`、`ModelProvider` 和 `EventBus` 这些稳定接口；只有 `CodingAgentRuntime` 知道完整对象图。`AgentSession` 当前接收运行时对象，是为了让教学代码保持可追踪。若项目继续扩大，可把它收窄成显式的 `RuntimeServices` 协议。

主要依赖方向如下：

```text
cli → core.runtime → 各领域服务
core.agent → providers / tools / goals / context / persistence
execution.workflow → providers / persistence / events
mcp.manager → tools + 官方 MCP SDK
collaboration → planning / persistence / events
领域模块 → 不反向导入 CLI
```

模块没有读取全局 `WORKDIR`。每次工具执行都收到 `ToolContext`，其中包含 `session_id`、`actor` 和当前任务工作目录，所以同一个工具可以安全服务主仓库、子 Agent 和任务 Worktree。

## 4. 主循环时序

一次 `submit()` 的完整路径：

```text
用户输入
  │
  ├─ 处理 /goal 本地命令
  ├─ 注入该会话的后台通知
  ├─ 注入 Cron 和 Lead Mailbox 消息
  ├─ Memory recall + Todo + Task + Skill catalog + MCP status
  ├─ ContextCompactor.prepare
  └─ ModelProvider.complete
       │
       ├─ 有 tool_use
       │    ├─ 查 ToolSpec
       │    ├─ PermissionEngine
       │    ├─ PreToolUse Hook
       │    ├─ 前台执行，或授权后交给 BackgroundManager
       │    ├─ PostToolUse Hook
       │    └─ tool_result 写回 messages[]，进入下一轮
       │
       └─ 无 tool_use
            ├─ 无 Goal → Stop Hook → 保存 → 返回
            └─ 有 Goal → GoalController.evaluate_after_turn
                 ├─ block → 理由写回 messages[] → 下一轮
                 ├─ defer → 保存活动 Goal → 等异步唤醒
                 ├─ achieved/failed → 保存终态 → 返回
                 └─ limit → 保存活动 Goal → 交还用户
```

`GoalController` 位于工具分支之后、最终返回之前。这是“接到停止位置”的精确定义，而不是在外层 CLI 再发起一个无关任务。

## 5. 工具注册模型

`ToolSpec` 同时拥有：

- 唯一名称；
- 给模型的描述；
- JSON 输入 Schema；
- 真正的执行函数；
- 来源标识；
- 是否只读。

`ToolRegistry` 从同一对象生成模型定义并执行 Handler。动态 MCP 工具也转换成 `ToolSpec`，因此不会绕开权限或事件链。来源形如 `mcp:workspace`，断开连接时可原子地卸载该来源的全部工具。

Schema 不只是给模型的提示。每次执行前，宿主还会强制校验参数类型、必填字段、额外字段、枚举和数值边界。验证失败会作为普通工具错误回填，Handler 不会接触畸形参数。

会话级 Goal 工具进入 `AgentSession.local_tools`。这样每个会话有自己的 Goal 状态，受限子 Agent 不会看到父会话的控制工具。

## 6. Workflow 运行时

### 6.1 为什么 Workflow 是工具

Workflow 负责形状固定的编排，Agent 负责开放式判断。把 `Workflow` 放进统一工具池后，工作模型可以决定“何时使用哪一个注册流程”，但无法改变流程内部的并行结构、预算和 Schema。

### 6.2 恢复键

`WorkflowContext.agent()` 依据以下内容构造 `call_key`：

```text
顺序号 : 语义标签 : SHA-256(提示词 + 输出 Schema) 前 12 位
```

每步先写 `running`，成功写 `completed + result_json`，失败写 `failed + error`。恢复相同 `run_id` 时，只有 `completed` 步骤会复用；失败或未完成步骤重新运行。恢复请求必须与原 Workflow 名称和参数完全一致，防止拿旧 Journal 执行不同任务。

### 6.3 并发与预算

`parallel()` 使用 `asyncio.gather` 保持结果顺序；共享 `Semaphore` 限制模型并发。`WorkflowBudget` 同时统计 Agent 调用次数和 token，用于防止固定流程因错误递归或异常输出失控。

当前同一 `run_id` 的互斥锁属于单进程。如果升级为多进程 Worker，需要在 `workflow_runs` 增加 `lease_owner`、`lease_expires_at` 和带条件的续租事务。

## 7. Goal 停止协议

Goal 有六种决策：

| 决策 | 含义 | Goal 是否保留 |
|---|---|---|
| `return` | 没有活动 Goal，正常返回 | 无 |
| `block` | 证据不足，继续同一 Agent Loop | 是 |
| `achieved` | 条件已经被对话证据满足 | 否 |
| `failed` | 判断为不可实现 | 否 |
| `defer` | 后台工作仍在运行 | 是 |
| `limit` | 判断器异常或安全上限到达 | 是 |

工作模型和判断器可以使用不同 `MODEL_ID`。判断器的 `tools=None`，不能自行补证据；它只能认可已经存在于对话中的工具输出。这避免把 Stop Gate 变成第二套执行系统。

## 8. 异步事件与唤醒

`BackgroundManager`、`CronScheduler` 和 `TeamManager` 通过 `EventBus` 发布事件。运行时订阅 `background_finished`、`cron_due` 和 `team_message`，设置一个 `asyncio.Event` 唤醒 CLI。

通知载荷仍由各自队列或 SQLite Mailbox 保存，唤醒信号只代表“可能有新工作”，不承载业务事实。即使多个信号合并，真正的数据仍可再次收集。这是边沿通知与持久状态分离的常用设计。

## 9. 数据模型

| 表 | 一致性要求 |
|---|---|
| `sessions` | 消息与活动 Goal 一起保存 |
| `events` | 按会话和自增 ID 排序 |
| `todos` | 每会话最多一个 `in_progress` |
| `tasks` | 状态、Owner、Worktree 与更新时间一致 |
| `task_dependencies` | 外键、禁止自依赖、服务层拒绝环 |
| `memories` | 正文与可搜索规范化文本一起更新 |
| `cron_jobs` | `last_fired_minute` 保证同分钟不重复触发 |
| `mailbox` | 事务中读取并置 `delivered=1` |
| `workflow_runs` | Workflow 名称、参数、状态和最终结果 |
| `workflow_steps` | `(run_id, call_key)` 唯一，支持幂等恢复 |

数据库使用 WAL 提升读取与写入共存能力，所有阻塞 SQLite 操作通过 `asyncio.to_thread` 离开事件循环。任务认领和消息领取使用即时事务串行化竞争者。

## 10. 错误与恢复策略

- 模型调用最多三次，采用短退避；首次失败后可切换 `FALLBACK_MODEL_ID`。
- 工具异常统一变为 `Error: 异常类型: 信息`，作为普通 `tool_result` 回到模型。
- Prompt 过长由分层压缩主动避免；若供应商仍返回上下文超限错误，则先强制摘要再重试。原始大块会先持久化。
- Shell 超时先发送进程组 `SIGTERM`，短暂等待后升级为 `SIGKILL`。
- Workflow 失败状态和错误进入数据库与事件日志，恢复时只重跑未完成步骤。
- Goal 判断器失败不会被解释成成功，而是返回 `limit` 并保留 Goal。
- 关闭运行时时，Cron、后台任务、团队、MCP 和 Shell 子进程按顺序释放。

## 11. 可观测性

所有关键阶段发布 `RuntimeEvent`：权限判断、模型重试、模型响应、工具开始/结束、Workflow 步骤和完成/失败、后台完成、Cron 到期、团队消息与 Goal 决策。事件先进入 SQLite，再通知观察者；默认观察者把脱敏事件追加到 JSONL。

当前实现刻意不引入特定遥测厂商。生产部署可新增一个 Event Handler，把相同事件转换为 OpenTelemetry Span/Metric，而不用修改主循环。

## 12. 演进决策

### 12.1 为什么选择 SQLite

这个项目面向本地仓库和个人开发者。SQLite 提供事务、WAL、可查询恢复状态和零服务部署，比散落 JSON 文件更可靠，也比一开始引入 PostgreSQL 更符合运行边界。

### 12.2 为什么不是所有异步状态都入库

Cron、Mailbox、会话与 Workflow 需要跨进程恢复，因此持久化；正在运行的子进程和 `asyncio.Task` 无法在进程重启后继续，运行时只持有它们的内存句柄。生产级守护进程若要求重启续跑，应把执行请求和租约持久化，再由 Worker 重新认领。

### 12.3 为什么 Web 不控制 Agent

教学站点展示源码、模拟器与架构。如果直接从浏览器控制本地 Shell，就会引入认证、CSRF、命令注入、跨用户隔离和秘密管理等全新风险。当前边界让 Web 始终是只读学习界面，CLI 才是本地执行入口。
