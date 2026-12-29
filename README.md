# Harness Agent

一个可恢复的 Coding Agent 运行时，提供命令行和 Web 工作台。支持在隔离的 Git 工作区内阅读代码、修改文件、执行测试与审查变更。

[运行时架构](s18_coding_agent/ARCHITECTURE.zh.md) · [CLI 与工具](s18_coding_agent/README.zh.md) · [工作台部署](s18_coding_agent/workbench/README.zh.md) · [安全边界](s18_coding_agent/SECURITY.zh.md)

## 选择适合任务的协作方式

| 任务 | 工作台模式 | 可以检查什么 |
|---|---|---|
| 定位问题、查看源码 | [自动识别](s18_coding_agent/workbench/INTENT.zh.md) | 提交前预览意图和权限 |
| 跨模块修改和验证 | [团队协作](s18_coding_agent/workbench/TEAM.zh.md) | 代码与测试调查、独立复核 |
| 失败后调整调查顺序 | [自适应协作](s18_coding_agent/workbench/ADAPTIVE.zh.md) | 任务依赖、失败依据、最多一次重规划 |
| 分工改动两份文件 | [双文件并行改码](s18_coding_agent/workbench/PARALLEL.zh.md) | 独立 Worktree、完整补丁审批、合入后验证 |

[查看执行前检查点与故障演练](s18_coding_agent/workbench/RECOVERY.zh.md) · [复现三种模式的只读对照](s18_coding_agent/workbench/benchmark.py)

在离线演示中，选择自适应协作，指定 `calculator.py` 和 `test_calculator.py`，提交「修改两个文件的注释并运行测试」。先核对补丁，再批准测试命令。演示使用固定响应，实际执行 Git 操作与 pytest。

## 一次任务如何完成

![Harness 编程工作台正在等待 Shell 审批](docs/showcase/workbench.png)

在示例仓库里，Agent 先查找 Python 文件，写入演示说明，再请求运行 `python -m pytest -q`。批准后可以在事件时间线查看命令结果，在变更面板检查实际写入的文件。这个示例用固定模型响应触发真实的本地工具。

| 遇到的情况 | 工作台怎样处理 |
| --- | --- |
| 提交后断开浏览器 | Worker 继续执行，重连后按事件游标补读 |
| 工具执行期间进程退出 | 缺少结果时标为未知，避免自动重复执行写操作 |
| 审查中断后继续 | 校验工作区差异，仅在输入仍然有效时复用已完成步骤 |

[查看任务调度图](docs/showcase/dispatch.svg) · [运行时与团队协作](s18_coding_agent/README.zh.md)

## 离线演示

使用 Python 3.11 或更高版本，在 Linux 或 WSL 中执行。安装依赖后，演示通过模拟模型在临时目录中写入文件并保存会话，无需模型密钥。

~~~bash
git clone https://github.com/Hastings37/Harness-Agent.git
cd Harness-Agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m s18_coding_agent.examples.offline_demo
python -m pytest -q
~~~

## 运行机制

- **执行与协作**　Agent Loop 统一调度内置工具和 MCP 工具。SubAgent 接收独立上下文，常驻成员通过任务依赖和消息信箱协作。
- **审查与恢复**　独立判断器检查任务完成证据。并行审查保存步骤结果，代码差异发生变化时拒绝复用过期结果。
- **异步工作台**　FastAPI 接收任务，Worker 从 PostgreSQL 认领执行。SSE 根据事件游标补读，Redis 负责在线通知。
- **操作边界**　工具执行前进行策略检查。进程中断后，无法判定执行结果的调用保留为未知状态，避免自动重放有副作用的命令。

## 本地部署

按[工作台指南](s18_coding_agent/workbench/README.zh.md)生成随机凭据，再启动服务。仅使用受信任的测试仓库。Git Worktree 隔离代码变更，Shell 仍拥有宿主进程授予的权限。请勿提交密钥、会话存档和工作目录。

## 来源与许可

本仓库独立整理了基于 [learn-claude-code](https://github.com/shareAI-lab/learn-claude-code) 课程扩展的 s18 工程，保留原模块路径和 [MIT 许可声明](LICENSE)。
