# 工作台架构与设计决策

## 一次任务如何执行

```mermaid
sequenceDiagram
    participant UI as 浏览器
    participant API as FastAPI
    participant PG as PostgreSQL
    participant W as Worker
    participant A as Agent Loop
    UI->>API: POST session/runs + 幂等键
    API->>PG: 事务插入 queued
    API-->>UI: 202 + run_id
    W->>PG: FOR UPDATE SKIP LOCKED
    W->>W: 持有会话 advisory lock，准备 Worktree
    W->>A: 恢复 messages 与 Goal
    A->>PG: 保存工具调用意图
    A->>W: 请求 Shell 审批
    W->>PG: 保存 pending approval
    UI->>API: 批准或拒绝
    API->>PG: 原子更新一次审批
    W->>A: 返回决定
    A->>A: 执行工具、回填结果、判断完成
    W->>PG: 保存状态、用量、diff
    UI->>API: SSE + 事件游标
    API-->>UI: 持久事件补读与增量更新
```

## 职责分离

`api.py` 处理 HTTP、验证和单用户访问控制；`repository.py` 实现认领、续租、结束和审批等事务边界；`worker.py` 持有运行生命周期。`core/agent.py` 仍是唯一的工具驱动主循环。

API 与 Worker 不共享内存。启动多个 API 进程不会启动多个 Cron 或 Agent。共享连接池在 FastAPI `lifespan` 中创建、关闭；请求通过 `Depends` 获取仓储。每个事务使用单独的 `AsyncSession`，不会让并行协程共用一个事务会话。

## 数据模型

```mermaid
erDiagram
    wb_projects ||--o{ wb_sessions : contains
    wb_sessions ||--o{ wb_runs : executes
    wb_runs ||--o{ wb_events : records
    wb_runs ||--o{ wb_approvals : requests
```

项目路径唯一；同一会话最多有一个 queued/running/waiting_approval 的执行记录，通过数据库部分唯一索引保证。幂等键与 session_id 联合唯一，请求内容不一致时拒绝复用。事件通过 `(run_id, id)` 索引按游标读取。

HTTP 上的 run 是一次提交的执行记录；课程中的 task 是规划依赖图节点；`asyncio.Task` 是内存协程句柄。三者不能混为同一生命周期。

## 为什么采用 PostgreSQL 任务表

个人工作台的执行量有限，任务状态本来就要写 PostgreSQL。把排队、认领和状态变更放在一个数据库中，可以避免“数据库提交成功、消息队列投递失败”的双写缺口。认领事务使用 `SKIP LOCKED`；一次认领之后立即提交，不在模型调用期间占有行锁。

Redis 的价值是短时缓存、原子限流、实时通知与心跳。任务可靠性不依赖 Redis Pub/Sub。浏览器每次收到通知重新读取 PostgreSQL，断线后用事件 ID 补读；Redis 不可用时定期轮询。

## 为什么有两种数据库访问方式

工作台使用 SQLAlchemy 异步引擎和 asyncpg。原课程服务已经以 `asyncio.to_thread` 包裹同步事务，因此新增 `DatabaseBackend` 协议与 psycopg 适配器，在保持同一 StateStore 和原子事务语义的同时接入 PostgreSQL。

这不是把同步调用放进事件循环；同步访问发生在 StateStore 的线程边界中。项目 schema 隔离 Agent 状态，即时事务通过事务级 advisory lock 实现串行化。后续可以按 Repository 方法逐步替换为原生异步 SQL；当前选择减少一次性重写课程全部持久化逻辑的风险。

工作台表由版本化 Alembic 迁移管理。Agent schema 当前沿用课程的幂等初始化；一旦变更其列结构，需要为已有项目 schema 增加对应迁移，而不能依赖 `CREATE TABLE IF NOT EXISTS` 完成升级。

## 取消、中断与恢复

取消请求先入库，Worker 监督协程检查请求后取消运行协程。ShellRunner 捕获取消，终止整个进程组并等待回收。运行最后保留 diff 和工作区，再写终态。

失效租约只触发中断标记。会话 advisory lock 防止仍然存活的旧 Worker 与新 Worker 同时操作目录。旧 Worker 无法用过期身份覆盖新状态。工具结果未知时先恢复协议并要求核查，不自动重放。

已批准的操作可能已经产生了外部副作用。数据库事务不能回滚 Shell；恢复必须尊重这一边界。每个外部服务若需要 exactly-once 业务效果，应自行提供幂等键与结果查询。

## DeepSeek 与可观测性

DeepSeek Provider 使用官方 Anthropic 兼容协议，保留完整内容块，避免丢失思考模式续轮所需的内容。只有主 Agent 文本进入浏览器增量输出；内部判断 JSON 与记忆提取不混入回答。

`MeteredProvider` 包住所有模型调用，统一记录输入、输出、调用数与延迟。用量与“任务是否正确完成”是不同指标，必须分别验证。事件、结构化日志、最终 diff、测试输出和固定评测共同构成证据。
