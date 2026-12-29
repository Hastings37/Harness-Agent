from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select, text, update

from s18_coding_agent.collaboration.crew import TeamRun, active_role
from s18_coding_agent.core.agent import AgentSession
from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.routing import Route, refine_route
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.planning.progress import Progress
from s18_coding_agent.providers.deepseek import DeepSeekProvider
from s18_coding_agent.security import PermissionAction, PermissionDecision, PermissionEngine

from .adaptive import adaptive_run
from .cache import Cache
from .checkpoints import capture
from .config import WorkbenchSettings
from .database import WorkbenchDatabase
from .git import git, snapshot, tool_environment, visible_path
from .model_policy import ModelPolicy
from .models import Event, Project, Run, Session, record
from .provider import MeteredProvider, demo_provider
from .repository import Repository

logger = logging.getLogger(__name__)


class WorkbenchPermissions(PermissionEngine):
    def _evaluate_bash(self, command: str) -> PermissionDecision:
        decision = super()._evaluate_bash(command)
        if decision.action == PermissionAction.DENY:
            return decision
        return PermissionDecision(
            PermissionAction.ASK, "Shell 可执行仓库中的代码，请检查完整命令后批准"
        )


class Worker:
    def __init__(
        self, settings: WorkbenchSettings, database: WorkbenchDatabase, cache: Cache
    ) -> None:
        self.settings, self.db, self.cache = settings, database, cache
        self.repository = Repository(database, cache)
        self.id = f"worker-{uuid.uuid4().hex[:12]}"
        self.stopping = asyncio.Event()
        self.jobs: set[asyncio.Task] = set()

    async def approval(self, run_id: str, tool: str, arguments: dict, reason: str) -> bool:
        approval_id = await self.repository.request_approval(
            run_id, tool, arguments, reason, self.settings.approval_timeout
        )
        while True:
            decision = await self.repository.wait_approval(approval_id)
            if decision is not None:
                async with self.db.sessions.begin() as session:
                    await session.execute(
                        update(Run)
                        .where(
                            Run.id == run_id,
                            Run.worker_id == self.id,
                            Run.status == "waiting_approval",
                        )
                        .values(status="running")
                    )
                return decision
            await asyncio.sleep(0.5)

    async def prepare_workspace(self, session_id: str) -> tuple[dict, dict]:
        async with self.db.sessions() as db_session:
            session = await db_session.get(Session, session_id)
            if session is None:
                raise ValueError("会话不存在")
            project = await db_session.get(Project, session.project_id)
            if project is None:
                raise ValueError("项目不存在")
            data, project_data = record(session), record(project)
        if data["workspace"]:
            if not await asyncio.to_thread(Path(data["workspace"]).is_dir):
                raise ValueError("工作区已被移除，请创建新会话")
            return data, project_data
        path = self.settings.data_dir / "worktrees" / session_id
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = f"workbench/{session_id}"
        root = Path(project_data["path"])
        commit = (await git(root, "rev-parse", "HEAD")).strip()
        # 崩溃可能发生在 Git 创建成功、数据库保存之前。只接管同名且已登记的 worktree。
        if path.exists():
            registered = await git(root, "worktree", "list", "--porcelain")
            if (
                f"worktree {path}\n" not in registered
                or (await git(path, "branch", "--show-current")).strip() != branch
            ):
                raise ValueError("工作区路径存在且不属于本会话")
        else:
            await git(root, "worktree", "add", "-b", branch, str(path), commit)
        async with self.db.sessions.begin() as db_session:
            await db_session.execute(
                update(Session)
                .where(Session.id == session_id)
                .values(workspace=str(path), branch=branch, base_commit=commit)
            )
        data.update(workspace=str(path), branch=branch, base_commit=commit)
        return data, project_data

    async def apply_intent(
        self, run: dict, agent: AgentSession, provider: MeteredProvider
    ) -> TeamRun | None:
        previous = ""
        async with self.db.sessions() as db:
            data = await db.scalar(
                select(Event.data).where(Event.run_id == run["id"], Event.name == "intent_routed")
            )
            # Manual modes and old jobs have no versioned route to apply.
            if not data or "steps" not in data:
                return
            route = Route.from_data(data)
            if route.mode != run["mode"]:
                raise ValueError("路由与已保存的运行模式不一致，请重新提交")
            if route.refine and route.intent == "followup" and not self.settings.demo:
                previous = (
                    await db.scalar(
                        select(Run.prompt)
                        .where(
                            Run.session_id == run["session_id"],
                            Run.id != run["id"],
                            Run.status == "succeeded",
                            Run.created_at < run["created_at"],
                        )
                        .order_by(Run.created_at.desc())
                        .limit(1)
                    )
                    or ""
                )
        stats = {}
        if route.refine and not self.settings.demo:
            route, stats = await refine_route(
                route, run["prompt"], previous, provider, self.settings.evaluator_model
            )
        agent.apply_route(route, run["prompt"])
        provider.policy = ModelPolicy.for_route(
            self.settings.fast_model, self.settings.reasoning_model, route
        )
        agent.project_memory = data.get("memory_scope", "project") == "project"
        team = None
        requested = bool(data.get("team"))
        if (
            requested
            and route.mode != "review"
            and route.steps != ("clarify",)
            and route.intent != "mixed"
        ):
            team = TeamRun(agent, run["prompt"], run["goal"])
            team.adaptive = bool(data.get("adaptive"))
            team.parallel_files = tuple(data.get("parallel_files", ()))
        if not agent.project_memory and not team:
            raise ValueError("本轮无法使用仅会话记忆，请明确任务后重新发起")
        if data.get("parallel_files") and (
            not team
            or not team.adaptive
            or route.intent != "execution"
            or "verify" not in route.steps
        ):
            raise ValueError("并行改码需要明确的修改和验证目标")
        await self.repository.emit(
            run["id"],
            "intent_resolved",
            {
                **route.data(),
                "refine": False,
                "inherited": bool(data.get("inherited")),
                "metrics": stats,
                "team": requested,
                "adaptive": bool(data.get("adaptive")),
                "team_active": team is not None,
                "memory_scope": data.get("memory_scope", "project"),
                "parallel_files": data.get("parallel_files", []),
                "skills": list(agent.skill_names),
                "tools": [] if route.mode == "review" else agent.tool_names(),
                "workflow": "review-changes" if route.mode == "review" else "",
            },
        )

        return team

    async def execute(self, run: dict) -> None:
        run_id = run["id"]
        runtime = provider = None
        result_status, summary, error, diff, files = "failed", "", "", "", []
        workspace: Path | None = None
        # 连接级 advisory lock 在完整执行期间持有，防止租约恢复后两个 Worker 写同一会话。
        async with self.db.engine.connect() as lock_connection:
            if self.db.postgres:
                acquired = await lock_connection.scalar(
                    text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": run["session_id"]}
                )
                if not acquired:
                    await self.repository.finish(
                        run_id,
                        self.id,
                        "interrupted",
                        error="前一个执行进程仍持有工作区锁，请稍后继续",
                    )
                    return
            try:
                await self.repository.emit(
                    run_id, "run_started", {"worker": self.id, "demo": self.settings.demo}
                )
                session_data, project = await self.prepare_workspace(run["session_id"])
                workspace = Path(session_data["workspace"])
                await self.repository.emit(
                    run_id,
                    "workspace_ready",
                    {
                        "path": str(workspace),
                        "branch": session_data["branch"],
                        "base_commit": session_data["base_commit"],
                    },
                )

                async def stream_text(value: str) -> None:
                    if active_role.get() == "lead":
                        await self.repository.emit(run_id, "text_delta", {"text": value})

                inner = (
                    demo_provider(run["mode"])
                    if self.settings.demo
                    else DeepSeekProvider(
                        api_key=self.settings.api_key,
                        base_url=self.settings.base_url,
                        thinking=self.settings.thinking,
                        on_text=stream_text,
                    )
                )
                provider = MeteredProvider(
                    inner, self.repository, run_id, self.settings.token_budget
                )
                state = self.settings.data_dir / "projects" / project["id"]
                settings = Settings(
                    workdir=workspace,
                    state_dir=state,
                    database_path=state / "state.db",
                    database_url=self.settings.database_url if self.db.postgres else None,
                    database_schema=f"agent_{project['id']}",
                    model_id=self.settings.model,
                    evaluator_model_id=self.settings.evaluator_model,
                    max_turns=self.settings.max_turns,
                    max_concurrency=3,
                    approval_mode="interactive",
                    provider="deepseek",
                )

                async def approve(tool: str, arguments: dict, reason: str) -> bool:
                    return await self.approval(run_id, tool, arguments, reason)

                runtime = await CodingAgentRuntime.create(
                    settings, provider=provider, approval=approve
                )
                runtime.shell.environment = tool_environment()
                runtime.path_filter = visible_path
                runtime.permissions = WorkbenchPermissions(workspace, approve)
                # Web Worker 不运行会话外 Cron；它不能抢走其他会话的调度事件。
                await runtime.scheduler.stop()

                async def forward(event: Any) -> None:
                    data = event.data
                    if active_role.get() != "lead" and event.name != "team_phase":
                        data = {**data, "member_role": active_role.get()}
                    await self.repository.emit(run_id, event.name, data)

                runtime.events.subscribe("*", forward)

                def guard(spec: Any, arguments: dict, _context: Any) -> str | None:
                    if (
                        spec.name == "bash"
                        and team
                        and team.parallel_files
                        and arguments.get("command")
                        not in {
                            "python -m pytest -q",
                            "python3 -m pytest -q",
                            "pytest -q",
                            "npm test",
                            "pnpm test",
                            "yarn test",
                            "go test ./...",
                        }
                    ):
                        return "并行提案合入后仅允许标准测试命令，其他操作请单独发起"
                    if spec.name in {"set_goal", "clear_goal"}:
                        return "用户的完成条件由宿主管理，模型不能替换或清除"
                    if spec.name in {
                        "schedule_cron",
                        "cancel_cron",
                        "create_worktree",
                        "remove_worktree",
                        "spawn_teammate",
                    }:
                        return "工作台由宿主管理调度、执行单元及 Worktree"
                    if run["mode"] in {"read", "review"} and (
                        spec.source.startswith("mcp:")
                        or spec.name
                        in {
                            "write_file",
                            "edit_file",
                            "bash",
                            "task",
                            "connect_mcp",
                        }
                    ):
                        return "当前会话处于只读模式"
                    if spec.name in {"read_file", "write_file", "edit_file"} and not visible_path(
                        str(arguments.get("path", ""))
                    ):
                        return "运行元数据和凭据文件不属于可操作代码"
                    return None

                runtime.hooks.register("PreToolUse", guard)
                agent = runtime.session(session_id=run["session_id"])
                agent.read_only = run["mode"] in {"read", "review"}
                await agent.restore()
                team = await self.apply_intent(run, agent, provider)
                # 补全崩溃留下的工具消息协议，明确结果未知，绝不自动重复执行。
                if agent.messages and agent.messages[-1].get("role") == "assistant":
                    calls = [
                        item
                        for item in agent.messages[-1].get("content", [])
                        if isinstance(item, dict) and item.get("type") == "tool_use"
                    ]
                    if calls:
                        agent.messages.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": call["id"],
                                        "is_error": True,
                                        "content": "进程中断，执行结果未知。"
                                        "先核查工作区与测试证据，"
                                        "不得直接重放有副作用的命令。",
                                    }
                                    for call in calls
                                ],
                            }
                        )
                if run["goal"]:
                    agent.goal.set(run["goal"])
                if run["mode"] == "review":
                    diff, _ = await snapshot(workspace)
                    if not diff.strip():
                        raise ValueError(
                            "当前会话的 Worktree 没有变更。先执行编程任务，再在同一会话中发起审查。"
                        )
                    arguments = {"diff": diff, "objective": run["prompt"]}
                    workflow_id = run.get("workflow_id") or f"wf_review_{run_id}"
                    previous = await runtime.store.get_workflow_run(workflow_id)
                    if previous:
                        if previous["args"].get("diff") != diff:
                            raise ValueError("工作区变更与原审查不一致，请发起新的审查任务")
                        arguments = previous["args"]
                    else:
                        await runtime.store.create_workflow_run(
                            workflow_id, agent.session_id, "review-changes", arguments
                        )
                    async with self.db.sessions.begin() as db_session:
                        await db_session.execute(
                            update(Run).where(Run.id == run_id).values(workflow_id=workflow_id)
                        )
                    response = await runtime.workflow.run(
                        session_id=agent.session_id,
                        name="review-changes",
                        arguments=arguments,
                        run_id=workflow_id,
                    )
                    import json

                    summary = json.dumps(response["result"], ensure_ascii=False, indent=2)
                    async with self.db.sessions.begin() as db_session:
                        await db_session.execute(
                            update(Run)
                            .where(Run.id == run_id)
                            .values(workflow_id=response["run_id"])
                        )
                    result_status = "succeeded"
                else:
                    prompt = run["prompt"]
                    if not agent.read_only:
                        prompt += (
                            "\n\n请引用代码路径，报告实际执行的检查与退出码。"
                            "所有修改仅限当前 Worktree。不要提交、推送或合并。"
                        )
                    if team and team.adaptive:
                        if run["mode"] == "code":
                            meta = await capture(workspace, self.settings.data_dir, run_id)
                            await self.repository.emit(run_id, "checkpoint", meta)
                            if team.parallel_files and not meta["ready"]:
                                raise ValueError("并行改码要求可用的执行前检查点")
                        result_status, summary, error = await adaptive_run(
                            team,
                            run,
                            project["id"],
                            workspace,
                            prompt,
                            self.repository,
                            self.settings.demo,
                            approve,
                        )
                    else:
                        if agent.route and "verify" in agent.route.steps:
                            agent.progress = Progress()
                        if team:
                            await team.prepare()
                        try:
                            result = await agent.submit(prompt)
                            while result.status == "deferred":
                                await runtime.wakeup.wait()
                                result = await agent.continue_with_events()
                        except BaseException as exc:
                            if team:
                                await team.phase(
                                    "lead",
                                    "cancelled"
                                    if isinstance(exc, asyncio.CancelledError)
                                    else "failed",
                                )
                            raise
                        summary = result.text
                        result_status = (
                            "succeeded"
                            if result.status in {"return", "achieved"}
                            else "incomplete"
                            if result.status == "limit"
                            else "failed"
                        )
                        error = result.reason if result_status != "succeeded" else ""
                        if team:
                            await team.phase(
                                "lead",
                                "done" if result_status == "succeeded" else "failed",
                                tokens=result.tokens,
                            )
                            if result_status == "succeeded":
                                _, changes = await snapshot(workspace)
                                passed, note = await team.verify(summary, changes)
                                summary += "\n\n### 独立复核\n" + note
                                if not passed:
                                    result_status, error = "incomplete", "需要复核，工作区已保留"
                                else:
                                    await runtime.memory.extract_after_turn(
                                        [{"role": "user", "content": run["prompt"]}]
                                    )
                        elif result_status == "succeeded" and agent.progress:
                            issue = agent.progress.verification_issue(required=True)
                            if issue:
                                result_status, error = "incomplete", issue
                                summary = (
                                    "### 执行未通过验收\n"
                                    + issue
                                    + "\n\n以下为未核实的模型回复\n\n"
                                    + summary
                                )
                                await self.repository.emit(
                                    run_id, "verification_rejected", {"reason": issue}
                                )
                            else:
                                await runtime.memory.extract_after_turn(
                                    [{"role": "user", "content": run["prompt"]}]
                                )
                if result_status == "incomplete" and team and summary:
                    summary = (
                        "### 未通过验收，请核查执行记录\n\n以下为本次执行和复核记录\n\n" + summary
                    )
            except asyncio.CancelledError:
                result_status, error = "cancelled", "执行已取消；已完成的文件变更保留。"
            except Exception as exception:
                # 不把可能包含请求凭据的第三方异常原文写到浏览器。
                result_status, error = (
                    "failed",
                    f"执行失败：{type(exception).__name__}。请检查模型配置、工作区及工具事件。",
                )
                if isinstance(exception, ValueError):
                    error = str(exception)[:2000]
                logger.warning("run %s failed: %s", run_id, type(exception).__name__)
            finally:
                try:
                    if runtime:
                        await runtime.close()
                    if workspace:
                        diff, files = await snapshot(workspace)
                    usage = provider.usage if provider else {}
                    if provider:
                        await provider.close()
                    saved = await self.repository.finish(
                        run_id,
                        self.id,
                        result_status,
                        summary=summary,
                        error=error,
                        diff=diff,
                        files=files,
                        usage=usage,
                    )
                    if saved:
                        await self.repository.emit(
                            run_id,
                            "run_finished",
                            {
                                "status": result_status,
                                "error": error,
                                "files": files,
                                "usage": usage,
                            },
                        )
                finally:
                    if self.db.postgres:
                        await lock_connection.execute(
                            text("SELECT pg_advisory_unlock(hashtext(:key))"),
                            {"key": run["session_id"]},
                        )

    async def supervise(self, run: dict) -> None:
        job = asyncio.create_task(self.execute(run))
        deadline = time.monotonic() + self.settings.run_timeout
        try:
            while not job.done():
                done, _ = await asyncio.wait({job}, timeout=1)
                if done:
                    break
                if (
                    self.stopping.is_set()
                    or time.monotonic() > deadline
                    or not await self.repository.heartbeat(
                        run["id"], self.id, self.settings.lease_seconds
                    )
                ):
                    job.cancel()
                    break
            await job
        except asyncio.CancelledError:
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await job
        except Exception as exception:
            logger.warning("supervisor failed: %s", type(exception).__name__)
        finally:
            if not job.done():
                job.cancel()

    async def serve(self) -> None:
        logger.info("%s started; concurrency=%s", self.id, self.settings.concurrency)
        while not self.stopping.is_set():
            await self.repository.recover_expired()
            self.jobs = {job for job in self.jobs if not job.done()}
            if len(self.jobs) < self.settings.concurrency:
                run = await self.repository.claim(self.id, self.settings.lease_seconds)
                if run:
                    self.jobs.add(asyncio.create_task(self.supervise(run)))
                    continue
            await self.cache.put(
                f"wb:worker:{self.id}", {"active": len(self.jobs), "seen_at": time.time()}, ttl=10
            )
            try:
                await asyncio.wait_for(self.stopping.wait(), 1)
            except TimeoutError:
                pass
        for job in self.jobs:
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)


async def main() -> None:
    settings = WorkbenchSettings.from_env()
    database, cache = WorkbenchDatabase(settings.database_url), Cache(settings.redis_url)
    worker = Worker(settings, database, cache)
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, worker.stopping.set)
    try:
        await worker.serve()
    finally:
        await cache.close()
        await database.close()
