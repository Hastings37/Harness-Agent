# Harness Agent 开发指南

> Web 工作台的开发入口、数据库迁移和前端命令见 [workbench/README.zh.md](workbench/README.zh.md)。工作台前端位于本章的 `workbench/ui/`，与仓库根目录的课程教学站点分开构建。

## 1. 开发环境

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
coding-agent doctor
```

测试默认使用 `FakeModelProvider`，无需 API Key。只有人工验证真实模型时才配置 `.env`。

## 2. 常用质量命令

```bash
ruff check s18_coding_agent tests/test_s18_coding_agent.py tests/s18
pyright s18_coding_agent
pytest tests/test_s18_coding_agent.py tests/s18 -q
pytest tests/test_s18_coding_agent.py tests/s18 --cov=s18_coding_agent --cov-report=term-missing
```

提交第十八章变更前还应运行仓库全量测试和 Web 构建：

```bash
pytest -q
cd web
npm ci
npm run extract
npm run typecheck
npm run build
```

## 3. 添加本地工具

工具的 Schema 与 Handler 必须放在同一个 `ToolSpec` 中：

```python
async def handler(context: ToolContext, arguments: dict[str, Any]) -> str:
    # 所有路径基于 context.workdir，不能使用隐藏全局目录。
    return "结果"

registry.register(
    ToolSpec(
        "inspect_example",
        "检查示例并返回结构化摘要。",
        object_schema({"path": {"type": "string"}}, ["path"]),
        handler,
        read_only=True,
    )
)
```

同时完成：

1. 在 `CodingAgentRuntime._register_tools()` 注册。
2. 在 `PermissionEngine.evaluate()` 明确分类，不依赖默认分支碰运气。
3. 为工作区逃逸、非法参数、Handler 异常和正常执行添加测试。
4. 检查事件中是否会出现 Secret 或超大载荷。
5. 更新 README 工具目录与 Web 场景。

## 4. 添加 Workflow

Workflow 必须由开发者注册，不能接受模型提供的源代码：

```python
async def dependency_audit(
    context: WorkflowContext,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    inventory = await context.agent(
        f"分析依赖清单：{arguments['manifest']}",
        label="inventory",
    )
    risks, upgrades = await context.parallel(
        [
            lambda: context.agent(f"识别风险：{inventory}", label="risks"),
            lambda: context.agent(f"规划升级：{inventory}", label="upgrades"),
        ]
    )
    return {"risks": risks, "upgrades": upgrades}

runtime.workflow.register("dependency-audit", dependency_audit)
```

设计检查单：

- 同一输入是否总以相同顺序生成 `call_key`？
- 每个外部副作用是否有业务幂等键？
- 是否定义结构化输出 Schema 并测试坏 JSON？
- 并发是否受 `Semaphore` 控制？
- Agent 数和 token 预算是否合理？
- 中断后用同一 `run_id` 是否只重跑未完成步骤？
- 工具定义的 `name` 枚举是否在注册新 Workflow 后重新生成？

最后一点很重要：当前 `Workflow` Tool Schema 在 `_register_tools()` 时生成。运行时动态新增 Workflow 后，应重新注册该 Tool 或把注册动作放在组合根构造阶段。

## 5. 添加 ModelProvider

Provider 只需实现 `complete()` 并返回规范化 `ModelResponse`。主循环假定内容块使用 Anthropic 风格的 `text` 和 `tool_use` 结构；若供应商不同，适配必须在 Provider 内完成。

契约测试至少覆盖：纯文本、一个和多个工具调用、空文本、使用量、超时、认证失败、速率限制和内容块序列化。Goal 判断器与 Workflow 会传 `tools=None`，Provider 必须支持。

## 6. 添加 Hook

Hook 用于横切行为，不用于建立第二条主循环：

- `PreToolUse`：策略检查、参数规范化前的拒绝。
- `PostToolUse`：审计、指标、结果检查。
- `Stop`：已经完成 Goal 判断后、持久化返回前的观察动作。

Hook 抛错会影响当前执行，因此生产扩展应决定“失败关闭”还是“失败开放”，并为超时和异常提供明确测试。

## 7. 数据库演进

当前教学版本使用幂等 `CREATE TABLE IF NOT EXISTS`。一旦公开发布并需要兼容旧数据，应引入版本化迁移：

1. 新增 `schema_migrations`。
2. 每个迁移在单事务内执行。
3. 备份或导出用户数据库后再做破坏性列变更。
4. 对旧版本快照执行升级测试。
5. CLI `doctor` 报告 Schema 与程序版本。

不要通过删除 `.coding-agent/state.db` 来“解决”迁移问题；这会丢失 Goal、Workflow Journal 和任务历史。

## 8. 并发测试原则

并发代码不能只测试最终字符串。至少断言：

- 两个 Owner 竞争同一 Task 时只有一个成功；
- 有未完成依赖的 Task 不能认领；
- 后台通知不会被其他会话收走；
- 同一分钟重复 `tick()` 不重复产生 Cron Job；
- 相同 Workflow `run_id` 不并发执行；
- 关闭运行时后没有遗留子进程或连接。

## 9. 代码阅读评审清单

- 主循环是否仍然只有一个？
- 新机制是否最终把证据写回同一个 `messages[]`？
- 模型是否获得了本应属于宿主的权限或停止权？
- 状态是否有唯一事实来源？
- 失败和上限会不会被误报为成功？
- 进程重启后哪些数据能恢复，哪些明确不能？
- 日志、Prompt 和 MCP 参数中是否可能泄露 Secret？
- 异步函数中是否有阻塞文件、SQLite 或子进程调用？

## 10. 发布检查单

- 更新版本号与变更说明。
- Python 3.11 全量测试通过，核心覆盖率达到约定门槛。
- Ruff、Pyright 和 Web TypeScript/ESLint 通过。
- 真实 stdio MCP E2E 通过；如修改 HTTP Transport，再增加本地 Streamable HTTP E2E。
- 从干净目录执行 `pip install -e .`，确认 `coding-agent --help` 和 `doctor`。
- 手工执行一次 Goal 未满足、达到 `block` 后再满足的完整流程。
- 手工中断并恢复一个 Workflow。
- 检查文档里的边界描述与当前实现一致。
