from __future__ import annotations

import json
from typing import Any

from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema


class TaskService:
    """持久任务 DAG；创建节点和建立依赖被故意拆成两个阶段。"""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def ready_tasks(self) -> list[dict[str, Any]]:
        tasks = await self.store.list_tasks()
        completed = {task["id"] for task in tasks if task["status"] == "completed"}
        return [
            task
            for task in tasks
            if task["status"] == "pending" and set(task["blocked_by"]) <= completed
        ]

    def register_tools(self, registry: ToolRegistry) -> None:
        async def create(_context: ToolContext, arguments: dict[str, Any]) -> str:
            task = await self.store.create_task(
                str(arguments["subject"]), str(arguments.get("description", ""))
            )
            return json.dumps(task, ensure_ascii=False)

        async def update(_context: ToolContext, arguments: dict[str, Any]) -> str:
            await self.store.add_task_dependencies(
                str(arguments["task_id"]), [str(value) for value in arguments["add_blocked_by"]]
            )
            task = await self.store.get_task(str(arguments["task_id"]))
            return json.dumps(task, ensure_ascii=False)

        async def list_all(_context: ToolContext, _arguments: dict[str, Any]) -> str:
            return json.dumps(await self.store.list_tasks(), ensure_ascii=False, indent=2)

        async def get(_context: ToolContext, arguments: dict[str, Any]) -> str:
            task = await self.store.get_task(str(arguments["task_id"]))
            if task is None:
                raise ValueError("任务不存在")
            return json.dumps(task, ensure_ascii=False, indent=2)

        async def claim(context: ToolContext, arguments: dict[str, Any]) -> str:
            task = await self.store.claim_task(str(arguments["task_id"]), context.actor)
            return json.dumps(task, ensure_ascii=False)

        async def complete(context: ToolContext, arguments: dict[str, Any]) -> str:
            task = await self.store.complete_task(str(arguments["task_id"]), context.actor)
            return json.dumps(task, ensure_ascii=False)

        registry.register(
            ToolSpec(
                "create_task",
                "创建一个持久任务并返回运行时 ID。",
                object_schema(
                    {
                        "subject": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    ["subject"],
                ),
                create,
            )
        )
        registry.register(
            ToolSpec(
                "update_task",
                "使用已返回的任务 ID 添加依赖边。",
                object_schema(
                    {
                        "task_id": {"type": "string"},
                        "add_blocked_by": {"type": "array", "items": {"type": "string"}},
                    },
                    ["task_id", "add_blocked_by"],
                ),
                update,
            )
        )
        registry.register(
            ToolSpec(
                "list_tasks",
                "列出任务图和当前状态。",
                object_schema({}),
                list_all,
                read_only=True,
            )
        )
        registry.register(
            ToolSpec(
                "get_task",
                "读取一个任务的完整记录。",
                object_schema({"task_id": {"type": "string"}}, ["task_id"]),
                get,
                read_only=True,
            )
        )
        registry.register(
            ToolSpec(
                "claim_task",
                "原子认领依赖已经完成的 pending 任务。",
                object_schema({"task_id": {"type": "string"}}, ["task_id"]),
                claim,
            )
        )
        registry.register(
            ToolSpec(
                "complete_task",
                "由当前 owner 完成已经认领的任务。",
                object_schema({"task_id": {"type": "string"}}, ["task_id"]),
                complete,
            )
        )
