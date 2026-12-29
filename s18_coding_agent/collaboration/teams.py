from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from s18_coding_agent.collaboration.message_bus import MessageBus
from s18_coding_agent.collaboration.worktrees import WorktreeService
from s18_coding_agent.core.events import EventBus, RuntimeEvent
from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.planning.tasks import TaskService
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema

Worker = Callable[[str, str, Path], Awaitable[str]]
AGENT_NAME = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")


@dataclass(slots=True)
class Teammate:
    name: str
    role: str
    prompt: str
    task_id: str | None
    require_plan: bool
    task: asyncio.Task[None]


class TeamManager:
    """持久队友运行时：计划审批、原子认领、工作、IDLE 再认领。"""

    def __init__(
        self,
        store: StateStore,
        task_service: TaskService,
        worktrees: WorktreeService,
        bus: MessageBus,
        events: EventBus,
        worker: Worker,
        planner: Worker | None = None,
    ) -> None:
        self.store = store
        self.task_service = task_service
        self.worktrees = worktrees
        self.bus = bus
        self.events = events
        self.worker = worker
        self.planner = planner or worker
        self.teammates: dict[str, Teammate] = {}
        self._approvals: dict[str, asyncio.Future[tuple[bool, str]]] = {}
        self._shutdown: set[str] = set()

    async def spawn(
        self,
        name: str,
        role: str,
        prompt: str,
        *,
        task_id: str | None = None,
        require_plan: bool = True,
        session_id: str = "runtime",
    ) -> str:
        if not AGENT_NAME.fullmatch(name):
            raise ValueError("队友名称必须是安全标识符")
        if name in self.teammates:
            raise ValueError(f"队友已经存在：{name}")
        self._shutdown.discard(name)
        task = asyncio.create_task(
            self._teammate_loop(name, role, prompt, task_id, require_plan, session_id),
            name=f"teammate:{name}",
        )
        self.teammates[name] = Teammate(name, role, prompt, task_id, require_plan, task)
        await self.events.publish(
            RuntimeEvent(
                "teammate_spawned", session_id, {"name": name, "role": role, "task_id": task_id}
            )
        )
        return f"已启动队友 {name}（{role}）"

    async def _approve(
        self, name: str, role: str, prompt: str, task_id: str | None, session_id: str
    ) -> str | None:
        workdir = await self.worktrees.task_workdir(task_id) if task_id else self.worktrees.workdir
        plan = await self.planner(
            name,
            f"你是团队中的 {role}。只分析任务并返回可执行计划，暂时不要修改文件。\n{prompt}",
            workdir,
        )
        request_id = self.bus.request_id()
        future: asyncio.Future[tuple[bool, str]] = asyncio.get_running_loop().create_future()
        self._approvals[request_id] = future
        try:
            await self.bus.send(
                recipient="lead",
                sender=name,
                message_type="plan_proposal",
                request_id=request_id,
                payload={"plan": plan, "task_id": task_id},
            )
            await self.events.publish(
                RuntimeEvent(
                    "team_message",
                    session_id,
                    {"sender": name, "type": "plan_proposal", "task_id": task_id},
                )
            )
            approved, feedback = await asyncio.wait_for(future, timeout=300)
        except TimeoutError:
            approved, feedback = False, "计划审批等待超过 300 秒"
        finally:
            self._approvals.pop(request_id, None)
        if not approved:
            await self.bus.send(
                recipient="lead",
                sender=name,
                message_type="teammate_stopped",
                payload={"reason": f"计划被拒绝：{feedback}"},
            )
            return None
        return f"{prompt}\n\n已批准计划：{plan}\n审批反馈：{feedback}"

    async def _teammate_loop(
        self,
        name: str,
        role: str,
        prompt: str,
        task_id: str | None,
        require_plan: bool,
        session_id: str,
    ) -> None:
        try:
            if require_plan:
                approved = await self._approve(name, role, prompt, task_id, session_id)
                if approved is None:
                    return
                prompt = approved
            if task_id:
                await self.store.claim_task(task_id, name)
            await self._work(name, prompt, task_id)
            idle = False
            while name not in self._shutdown:
                ready = await self.task_service.ready_tasks()
                candidate = next((task for task in ready if not task.get("owner")), None)
                if candidate is None:
                    if not idle:
                        await self.bus.send(
                            recipient="lead", sender=name, message_type="idle", payload={}
                        )
                        idle = True
                    await asyncio.sleep(2)
                    continue
                idle = False
                next_prompt = f"完成任务 {candidate['subject']}。\n{candidate['description']}"
                if require_plan:
                    approved = await self._approve(
                        name, role, next_prompt, candidate["id"], session_id
                    )
                    if approved is None:
                        return
                    next_prompt = approved
                try:
                    await self.store.claim_task(candidate["id"], name)
                except ValueError:
                    continue
                await self._work(name, next_prompt, candidate["id"])
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.bus.send(
                recipient="lead",
                sender=name,
                message_type="teammate_failed",
                payload={"error": f"{type(error).__name__}: {error}"},
            )
        finally:
            self.teammates.pop(name, None)
            await self.events.publish(RuntimeEvent("teammate_stopped", session_id, {"name": name}))

    async def _work(self, name: str, prompt: str, task_id: str | None) -> None:
        workdir = await self.worktrees.task_workdir(task_id) if task_id else self.worktrees.workdir
        result = await self.worker(name, prompt, workdir)
        if task_id:
            await self.store.complete_task(task_id, name)
        await self.bus.send(
            recipient="lead",
            sender=name,
            message_type="result",
            payload={"task_id": task_id, "result": result},
        )
        await self.events.publish(
            RuntimeEvent(
                "team_message", "runtime", {"sender": name, "type": "result", "task_id": task_id}
            )
        )

    async def review_plan(self, request_id: str, approve: bool, feedback: str = "") -> str:
        future = self._approvals.get(request_id)
        if future is None or future.done():
            raise ValueError("计划请求不存在或已处理")
        future.set_result((approve, feedback))
        return "计划已批准" if approve else "计划已拒绝"

    async def shutdown(self, name: str) -> str:
        teammate = self.teammates.get(name)
        if teammate is None:
            raise ValueError("队友不存在")
        self._shutdown.add(name)
        teammate.task.cancel()
        await asyncio.gather(teammate.task, return_exceptions=True)
        return f"已停止队友 {name}"

    async def stop_all(self) -> None:
        teammates = list(self.teammates.values())
        for teammate in teammates:
            teammate.task.cancel()
        if teammates:
            await asyncio.gather(
                *(teammate.task for teammate in teammates),
                return_exceptions=True,
            )

    def register_tools(self, registry: ToolRegistry) -> None:
        async def spawn(context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.spawn(
                str(arguments["name"]),
                str(arguments["role"]),
                str(arguments["prompt"]),
                task_id=arguments.get("task_id"),
                require_plan=bool(arguments.get("require_plan", True)),
                session_id=context.session_id,
            )

        async def list_all(_context: ToolContext, _arguments: dict[str, Any]) -> str:
            return json.dumps(
                [
                    {
                        "name": item.name,
                        "role": item.role,
                        "task_id": item.task_id,
                        "require_plan": item.require_plan,
                    }
                    for item in self.teammates.values()
                ],
                ensure_ascii=False,
            )

        async def review(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.review_plan(
                str(arguments["request_id"]),
                bool(arguments["approve"]),
                str(arguments.get("feedback", "")),
            )

        async def send(context: ToolContext, arguments: dict[str, Any]) -> str:
            await self.bus.send(
                recipient=str(arguments["to"]),
                sender=context.actor,
                message_type="message",
                payload={"content": str(arguments["content"])},
            )
            return "消息已发送"

        async def shutdown(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.shutdown(str(arguments["name"]))

        registry.register(
            ToolSpec(
                "spawn_teammate",
                "启动一个持久队友；默认先提交计划等待 Lead 审批。",
                object_schema(
                    {
                        "name": {"type": "string"},
                        "role": {"type": "string"},
                        "prompt": {"type": "string"},
                        "task_id": {"type": "string"},
                        "require_plan": {"type": "boolean"},
                    },
                    ["name", "role", "prompt"],
                ),
                spawn,
            )
        )
        registry.register(
            ToolSpec(
                "list_teammates",
                "列出活跃队友。",
                object_schema({}),
                list_all,
                read_only=True,
            )
        )
        registry.register(
            ToolSpec(
                "review_plan",
                "批准或拒绝队友提交的计划。",
                object_schema(
                    {
                        "request_id": {"type": "string"},
                        "approve": {"type": "boolean"},
                        "feedback": {"type": "string"},
                    },
                    ["request_id", "approve"],
                ),
                review,
            )
        )
        registry.register(
            ToolSpec(
                "send_message",
                "向 Lead 或队友的持久邮箱发送消息。",
                object_schema(
                    {"to": {"type": "string"}, "content": {"type": "string"}}, ["to", "content"]
                ),
                send,
            )
        )
        registry.register(
            ToolSpec(
                "shutdown_teammate",
                "请求并停止一个队友。",
                object_schema({"name": {"type": "string"}}, ["name"]),
                shutdown,
            )
        )
