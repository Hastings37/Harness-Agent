# Harness 编程工作台

在第十八章的 Agent 核心上，增加单用户 Web 操作界面、FastAPI、PostgreSQL、Redis、独立 Worker 和 Docker Compose。默认使用 DeepSeek 官方 `deepseek-flash`，保留课程 CLI。

[自动识别](INTENT.zh.md) · [团队协作](TEAM.zh.md) · [自适应协作](ADAPTIVE.zh.md) · [检查点与验证](RECOVERY.zh.md) · [并行改码与模型路由](PARALLEL.zh.md)

## 技术栈与交付范围

当前版本的交付目标是：在本机或个人服务器完成“接入仓库 → 提交任务 → 审批命令 → 独立工作区修改与测试 → 查看审查和补丁 → 人工合入”的单用户闭环。以下能力都有业务调用位置，不以安装依赖作为完成标准。

| 技术 | 已实现的业务用途 | 主要源码 |
|---|---|---|
| FastAPI | 项目 CRUD、会话和任务路由；`Depends` 注入鉴权与仓储；请求 ID、耗时和安全响应头中间件；SSE 事件补读 | [api.py](api.py) |
| PostgreSQL | 项目、会话、执行、事件、审批表；外键与唯一索引；事务更新和 `SKIP LOCKED` 认领；会话 advisory lock；Alembic 迁移工作台表 | [models.py](models.py)、[repository.py](repository.py)、[migrations](migrations) |
| Redis | String/JSON TTL 缓存、计数器与 Lua 原子限流、Pub/Sub 通知、执行器心跳；故障时保留数据库查询与轮询 | [cache.py](cache.py)、[api.py](api.py)、[worker.py](worker.py) |
| asyncio | Worker 并发上限、并行审查、任务超时和取消、关闭时等待回收、Shell 进程组终止 | [worker.py](worker.py)、[workflow.py](../execution/workflow.py)、[shell.py](../tools/shell.py) |
| Docker | 前端与 Python 多阶段镜像、锁定依赖；Compose 编排数据库、Redis、迁移、API、Worker；健康检查和数据持久化 | [Dockerfile](Dockerfile)、[compose.yaml](compose.yaml) |
| AI / Agent | DeepSeek 工具调用与流式输出、Goal 完成判断、上下文与记忆、Workflow Journal、MCP；Git Worktree、审批、diff、显式恢复 | [worker.py](worker.py)、[Agent 核心](../core/agent.py) |
| 前端与工程验证 | React / TypeScript / Vite，Playwright 浏览器检查，pytest、Ruff、Pyright、CI、真实模型受控验收 | [ui](ui) |

## 快速开始

在仓库根目录执行：

```bash
conda activate lcc
pip install -e '.[dev]'
python -m s18_coding_agent.workbench setup
```

编辑 `s18_coding_agent/workbench/.env`：填写 `DEEPSEEK_API_KEY`，设置 `WORKBENCH_DEMO=false`。没有密钥时保持 `WORKBENCH_DEMO=true`，使用明确标注的固定响应演示。不要把密钥发到 issue、截图或提交中。

```bash
cd s18_coding_agent/workbench
docker compose up -d --build
docker compose run --rm worker coding-workbench demo
```

打开 <http://localhost:8000>。在自己的终端运行以下命令查看工作台访问口令：

```bash
python -m s18_coding_agent.workbench token
```

这条 Python 命令需要回到仓库根目录，或已经完成可编辑安装。访问口令与模型密钥是两种不同凭据：浏览器只接触访问口令，模型密钥由 Worker 使用。

## 使用流程

1. 接入有至少一次提交的本地 Git 仓库。路径必须属于 `WORKBENCH_REPO_ROOTS`。
2. 新建会话，选择只读分析或编程任务，填写任务与可选完成条件。
3. Worker 基于仓库**已提交的 HEAD**创建独立分支与 Worktree。源目录中的未提交修改不会被复制进去。
4. 在右侧查看工具、审批及验证结果。所有 Shell 命令均需逐次批准，危险命令仍受宿主硬拒绝约束。
5. 检查报告、测试退出码和 diff。补丁可以下载；源仓库不会自动提交、推送或合并。
6. 在同一会话提交“审查变更”，运行三个并行审查与一次汇总。
7. 对失败、中断、取消或未完成的任务显式继续。检查点和工作区保留，历史执行记录不会被覆盖。

离线演示会创建 `WORKBENCH_DEMO.md` 并申请执行 `python -m pytest -q`。它验证基础设施，不评估模型能力。

## 本机开发

数据库与 Redis 使用 Docker，Python 使用 `lcc`：

```bash
docker compose -f s18_coding_agent/workbench/compose.yaml \
  --env-file s18_coding_agent/workbench/.env up -d postgres redis
python -m s18_coding_agent.workbench migrate
python -m s18_coding_agent.workbench demo
python -m s18_coding_agent.workbench api
```

另一个终端启动 Worker：

```bash
conda activate lcc
python -m s18_coding_agent.workbench worker
```

前端开发使用 React、TypeScript、Vite：

```bash
cd s18_coding_agent/workbench/ui
npm ci
npm run dev
```

Vite 把 `/api` 代理到 `127.0.0.1:8000`。执行 `npm run build` 后，FastAPI 可以直接提供生成的静态文件，部署无需额外前端服务。

## 配置

| 配置 | 含义 |
|---|---|
| `DEEPSEEK_API_KEY` | 官方模型凭据，仅在服务端保存 |
| `WORKBENCH_MODEL` | 工作模型，默认 `deepseek-flash` |
| `WORKBENCH_EVALUATOR_MODEL` | Goal 判断模型，可独立选择 |
| `DEEPSEEK_THINKING` | 是否启用思考模式，默认关闭 |
| `WORKBENCH_TOKEN` | 随机生成的单用户访问口令 |
| `WORKBENCH_DEMO` | 是否使用固定响应的 Fake Provider |
| `WORKBENCH_DATABASE_URL` | SQLAlchemy 异步 PostgreSQL DSN |
| `WORKBENCH_REDIS_URL` | 缓存、限流、通知与心跳使用的 Redis |
| `HOST_REPO_ROOT` | Docker 挂载的仓库父目录 |
| `WORKBENCH_REPO_ROOTS` | 本机模式允许注册的路径列表，以冒号分隔 |
| `WORKBENCH_DATA_DIR` | 工作区、上下文产物等持久文件的绝对目录 |
| `WORKBENCH_CONCURRENCY` | 每个 Worker 的运行并发，默认 2 |
| `WORKBENCH_TOKEN_BUDGET` | 单次执行的已报告 token 用量阈值 |
| `WORKBENCH_RUN_TIMEOUT` | 包含审批等待的单次执行时间限制 |

修改配置后执行 `docker compose up -d --force-recreate api worker`。模型名称按官方实际可用列表设置，不把历史别名写死在业务逻辑中。

预算在每次模型调用前检查已报告用量，并限制最大输出；输入大小和同时进行的 Workflow 调用可能使最终用量超过阈值。这不是供应商账单的硬限额。所有调用统一计量，失败请求可能在供应商侧产生用量而客户端拿不到报告。

输入用量合计包含未缓存输入、缓存读取和缓存写入，`cached_input_tokens` 另外记录缓存命中部分，不能只把未缓存输入当成全部输入。首轮验收记录保留了修正前的计量口径，详见记录中的说明。

## 数据与恢复

- PostgreSQL `wb_*`：项目、会话、执行记录、事件、审批。
- PostgreSQL `agent_<project_id>` schema：原有 Agent 会话、Todo、Task DAG、记忆、Mailbox、Workflow Journal。
- `.data/worktrees/<session_id>`：会话独立分支与工作区。
- `.data/projects/<project_id>`：压缩历史、大工具输出、JSONL 日志与 MCP 配置。
- Redis：可重建的短期缓存、限流键、Pub/Sub 通知、Worker 心跳；不是任务队列的唯一存储。

Worker 通过 PostgreSQL 行锁和 `SKIP LOCKED` 认领运行记录，定期续租。执行期间额外持有会话级 advisory lock。失效租约标记为 `interrupted`，不自动重放命令。继续任务时模型先看到“上次工具结果未知”的记录，再检查现场。

Workflow 已完成步骤可以复用。恢复审查时校验原始 diff，变更不同则要求新建审查。Shell 等外部副作用没有通用的 exactly-once 保证。

本机与 Docker 使用相同的绝对挂载路径，避免 Git Worktree 元数据因路径变化而失效。切换运行方式前先停止另一套 API/Worker；不要同时对同一目录运行多个部署。

## 权限边界

工作台面向个人可信仓库。Worktree 隔离 Git 修改，Docker 用于复现运行环境；它们都不构成针对恶意仓库的完整沙箱。批准 Shell 后，仓库代码拥有 Worker 运行账户对挂载目录的访问能力。

API、数据库和 Redis 端口默认只绑定本机回环地址。没有公网多租户认证、组织权限或远程仓库凭据管理。需要远程访问时先增加 HTTPS 和认证入口，不能直接把开发端口暴露到公网。

MCP 配置由本机文件管理，模型不能通过文件工具写工作台的私有配置。读取、编辑文件和文件预览拒绝凭据及运行元数据路径。工具进程不继承模型和数据库凭据环境变量。

## 检查与排障

```bash
pytest tests/test_s18_coding_agent.py tests/s18 -q
ruff check s18_coding_agent tests/test_s18_coding_agent.py tests/s18
python -m pyright --pythonpath "$(command -v python)" s18_coding_agent
cd s18_coding_agent/workbench/ui
npm run build
```

`/health/live` 用于进程存活检查；带口令调用 `/api/health` 检查数据库、Redis 和执行器。Redis 故障会降级为数据库轮询；任务和历史事件仍可查询。`/api/metrics` 提供 Prometheus 文本格式的运行状态与 token 统计，使用同一访问口令保护。

```bash
docker compose ps
docker compose logs --tail=100 api worker
docker compose restart worker
```

若本机通过代理联网，Docker daemon 需要独立配置代理；容器或构建网络也需要能访问包源与 DeepSeek。不要把 `127.0.0.1` 代理地址直接当作桥接容器中的宿主机地址。

WSL 的代理只监听本机回环地址时，使用项目提供的 host 网络覆盖文件。它会让 API 继续只监听 `127.0.0.1:8000`：

```bash
docker compose -f compose.yaml -f compose.host.yaml up -d --build
```

真实模型验收使用新建的受控仓库，执行阅读、修复、审查三个任务；只自动批准该示例中的限定 pytest 命令：

```bash
# 在仓库根目录执行；先等待任务队列清空，再停止独立 Worker。
python -m s18_coding_agent.workbench eval --live
```

本地评估结果保存在 `.data/evals/`，默认不纳入版本管理。

备份时同时保存 PostgreSQL 数据和 `.data/`；仅备份数据库不能恢复工作区文件。停止服务可用 `docker compose down`，保留数据卷。清空数据卷会删除运行历史，应由用户明确执行。

参阅[架构与设计决策](DESIGN.zh.md)。
