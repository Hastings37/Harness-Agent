from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from s18_coding_agent.collaboration import MessageBus, TeamManager, WorktreeService
from s18_coding_agent.context import ContextCompactor, MemoryService, SkillLoader
from s18_coding_agent.core.agent import AgentSession
from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.events import EventBus
from s18_coding_agent.core.logging import JsonlEventLogger
from s18_coding_agent.execution import BackgroundManager, CronScheduler, WorkflowRuntime
from s18_coding_agent.hooks import HookManager
from s18_coding_agent.mcp import MCPManager
from s18_coding_agent.persistence import Database, StateStore
from s18_coding_agent.planning import TaskService, TodoService
from s18_coding_agent.providers import AnthropicProvider, ModelProvider
from s18_coding_agent.providers.deepseek import DeepSeekProvider
from s18_coding_agent.security import PermissionEngine
from s18_coding_agent.tools import (
    ShellRunner,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    register_filesystem_tools,
    register_git_tools,
    register_shell_tool,
)
from s18_coding_agent.tools.base import object_schema

Approval = Callable[[str, dict[str, Any], str], Awaitable[bool]]


async def deny_approval(_tool: str, _arguments: dict[str, Any], _reason: str) -> bool:
    return False


class CodingAgentRuntime:
    """组合根：在唯一位置构造服务、注册工具并管理生命周期。"""

    def __init__(self, settings: Settings, provider: ModelProvider, approval: Approval) -> None:
        self.settings = settings
        self.provider = provider
        self.owns_provider = False
        self.path_filter: Callable[[str], bool] | None = None
        if settings.database_url:
            from s18_coding_agent.persistence.postgres import PostgresDatabase

            self.database = PostgresDatabase(settings.database_url, settings.database_schema)
        else:
            self.database = Database(settings.database_path)
        self.store = StateStore(self.database)
        self.events = EventBus(self.store)
        self.wakeup = asyncio.Event()
        self.event_logger = JsonlEventLogger(settings.state_dir / "events.jsonl")
        self.events.subscribe("*", self.event_logger.write)
        for event_name in ("background_finished", "cron_due", "team_message"):
            self.events.subscribe(event_name, self._wake)
        self.registry = ToolRegistry()
        self.hooks = HookManager()
        self.permissions = PermissionEngine(settings.workdir, approval, settings.approval_mode)
        self.shell = ShellRunner(settings.command_timeout)
        self.todos = TodoService(self.store)
        self.tasks = TaskService(self.store)
        self.skills = SkillLoader(settings.workdir / "skills")
        self.memory = MemoryService(self.store, provider, settings.model_id)
        self.compactor = ContextCompactor(
            provider,
            settings.model_id,
            settings.state_dir,
            context_limit=settings.context_char_limit,
            batch_limit=settings.tool_result_char_limit,
        )
        self.background = BackgroundManager(self.events)
        self.scheduler = CronScheduler(self.store, self.events)
        self.message_bus = MessageBus(self.store)
        self.worktrees = WorktreeService(settings.workdir, settings.state_dir, self.store)
        self.workflow = WorkflowRuntime(
            self.store,
            provider,
            settings.model_id,
            self.events,
            concurrency=settings.max_concurrency,
        )
        self.mcp = MCPManager(self.registry, settings.state_dir / "mcp_servers.json")
        self.team = TeamManager(
            self.store,
            self.tasks,
            self.worktrees,
            self.message_bus,
            self.events,
            self._run_teammate,
            planner=self._plan_teammate,
        )

    async def _wake(self, _event: Any) -> None:
        self.wakeup.set()

    @classmethod
    async def create(
        cls,
        settings: Settings,
        *,
        provider: ModelProvider | None = None,
        approval: Approval | None = None,
    ) -> CodingAgentRuntime:
        settings.ensure_directories()
        owns_provider = provider is None
        if provider is None:
            if settings.provider == "deepseek":
                provider = DeepSeekProvider(
                    api_key=settings.api_key,
                    base_url=settings.base_url,
                    thinking=settings.thinking_enabled,
                )
            else:
                provider = AnthropicProvider(base_url=settings.base_url, api_key=settings.api_key)
        runtime = cls(settings, provider, approval or deny_approval)
        runtime.owns_provider = owns_provider
        await runtime.store.initialize()
        runtime._register_tools()
        runtime.skills.scan()
        runtime.mcp.load_config()
        await runtime.mcp.connect_automatic()
        runtime.scheduler.start()
        return runtime

    def _register_tools(self) -> None:
        register_filesystem_tools(self.registry)
        register_git_tools(self.registry)
        register_shell_tool(self.registry, self.shell)
        self.todos.register_tool(self.registry)
        self.tasks.register_tools(self.registry)
        self.skills.register_tool(self.registry)
        self.memory.register_tool(self.registry)
        self.scheduler.register_tools(self.registry)
        self.worktrees.register_tools(self.registry)
        self.workflow.register_tool(self.registry)
        self.mcp.register_tools()
        self.team.register_tools(self.registry)

        async def subagent(context: ToolContext, arguments: dict[str, Any]) -> str:
            if context.metadata.get("session") is None:
                raise RuntimeError("task 工具缺少父会话")
            child = self.session(
                actor=f"subagent-{context.actor}", workdir=context.workdir, restricted=True
            )
            result = await child.submit(str(arguments["description"]))
            if result.status not in {"return", "achieved"}:
                raise ValueError(f"子任务未完成：{result.status}")
            return result.text

        self.registry.register(
            ToolSpec(
                "task",
                "在干净的 messages[] 中运行一个不可继续派生的子 Agent。",
                object_schema({"description": {"type": "string"}}, ["description"]),
                subagent,
            )
        )

    def session(
        self,
        *,
        session_id: str | None = None,
        actor: str = "lead",
        workdir: Path | None = None,
        restricted: bool = False,
    ) -> AgentSession:
        return AgentSession(
            self, session_id=session_id, actor=actor, workdir=workdir, restricted=restricted
        )

    async def _plan_teammate(self, name: str, prompt: str, workdir: Path) -> str:
        session = self.session(actor=name, workdir=workdir, restricted=True)
        session.read_only = True
        result = await session.submit(prompt)
        if result.status not in {"return", "achieved"} or not result.text.strip():
            raise ValueError("未得到可审批的队友计划")
        return result.text

    async def _run_teammate(self, name: str, prompt: str, workdir: Path) -> str:
        session = self.session(actor=name, workdir=workdir, restricted=True)
        result = await session.submit(prompt)
        if result.status not in {"return", "achieved"}:
            raise ValueError(f"队友任务未完成：{result.status}")
        return result.text

    async def close(self) -> None:
        await self.scheduler.stop()
        await self.background.cancel_all()
        await self.team.stop_all()
        await self.mcp.close()
        await self.shell.stop_all()
        if self.owns_provider:
            close = getattr(self.provider, "close", None)
            if close:
                await close()
