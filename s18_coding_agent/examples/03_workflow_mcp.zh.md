# 实战三：真实 MCP 与可恢复 Workflow

## 1. 连接内置 MCP Server

```bash
coding-agent --workdir . init
coding-agent --workdir . mcp list
coding-agent --workdir . mcp connect workspace
```

`mcp connect` 用于独立健康检查，命令退出时会关闭连接。`init` 写入的 `auto_connect: true` 会让之后的 `chat` 或 `run` 在进程启动时自动连接；也可以在会话中让模型调用 `connect_mcp`。

这会启动 `examples/mcp_server.py` 真实子进程。连接成功后，工具池新增：

```text
mcp__workspace__repository_summary
mcp__workspace__read_project_manifest
```

它不是网络 Mock；客户端通过 MCP stdio Transport 执行 Initialize、ListTools 和 CallTool。

## 2. 运行变更审查 Workflow

先在练习仓库准备一组未提交变更，再执行：

```bash
coding-agent --workdir /path/to/repository workflow review-changes
```

运行时将 `git diff` 作为 Workflow 输入，并行启动三个结构化审查：正确性、安全性、测试覆盖。汇总步骤只有在三个结果都完成后执行。

## 3. 检查 Journal

```bash
sqlite3 .coding-agent/state.db \
  'select run_id, workflow_name, status from workflow_runs order by created_at desc limit 5;'

sqlite3 .coding-agent/state.db \
  'select call_key, status, error from workflow_steps where run_id="<run_id>" order by call_key;'
```

使用工具参数 `run_id` 恢复时，名称和参数必须与原运行完全一致。已完成步骤从 Journal 返回；失败步骤重新调用模型。

CLI 的直接 `workflow` 命令每次重新读取当前 `git diff`。如果 Diff 已改变，它不会错误地复用旧参数。要精确演示恢复，可从 Python API 调用 `runtime.workflow.run(...)` 并保留原 `arguments`。

## 4. 验收

- MCP E2E 能发现并调用两个内置工具。
- Workflow 返回 `run_id`、`status`、`result` 和使用量。
- `workflow_steps` 包含三个审查步骤与一个汇总步骤。
- 第二次使用相同 `run_id` 和参数时不产生新的模型调用。
- 修改任一参数后尝试恢复会被拒绝。
