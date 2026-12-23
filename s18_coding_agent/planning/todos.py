from __future__ import annotations

from typing import Any

from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema


class TodoService:
    """会话级执行清单；任何时刻最多一个 in_progress。"""

    VALID_STATUS = {"pending", "in_progress", "completed"}

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def update(self, session_id: str, todos: list[dict[str, Any]]) -> str:
        if not isinstance(todos, list) or len(todos) > 50:
            raise ValueError("todos 必须是长度不超过 50 的数组")
        normalized: list[dict[str, str]] = []
        for index, item in enumerate(todos):
            if not isinstance(item, dict):
                raise ValueError(f"第 {index} 项不是 object")
            content = str(item.get("content", "")).strip()
            status = str(item.get("status", "")).strip().lower()
            if not content or status not in self.VALID_STATUS:
                raise ValueError(f"第 {index} 项的 content/status 无效")
            normalized.append({"content": content, "status": status})
        if sum(item["status"] == "in_progress" for item in normalized) > 1:
            raise ValueError("最多只能有一个 in_progress 项")
        await self.store.replace_todos(session_id, normalized)
        return self.render(normalized)

    @staticmethod
    def render(todos: list[dict[str, str]]) -> str:
        markers = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}
        lines = [f"{markers[item['status']]} {item['content']}" for item in todos]
        done = sum(item["status"] == "completed" for item in todos)
        return "\n".join(lines + [f"\n({done}/{len(todos)} completed)"])

    def register_tool(self, registry: ToolRegistry) -> None:
        async def handler(context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.update(context.session_id, arguments["todos"])

        registry.register(
            ToolSpec(
                "todo_write",
                "创建或整体更新当前会话的执行清单；复杂任务应先规划再执行。",
                object_schema(
                    {
                        "todos": {
                            "type": "array",
                            "maxItems": 50,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "content": {"type": "string"},
                                    "status": {
                                        "type": "string",
                                        "enum": ["pending", "in_progress", "completed"],
                                    },
                                },
                                "required": ["content", "status"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    ["todos"],
                ),
                handler,
            )
        )
