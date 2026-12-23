from __future__ import annotations

import asyncio
import secrets
from collections import deque
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from s18_coding_agent.core.events import EventBus, RuntimeEvent


@dataclass(slots=True)
class BackgroundNotification:
    session_id: str
    task_id: str
    label: str
    status: str
    result: str
    finished_at: str

    def render(self) -> str:
        return (
            f'<task_notification id="{self.task_id}" status="{self.status}">\n'
            f"{self.label}\n{self.result}\n</task_notification>"
        )


class BackgroundManager:
    """跟踪进程内异步工作，并把完成结果只投递一次。"""

    def __init__(self, events: EventBus) -> None:
        self.events = events
        self._tasks: dict[str, tuple[str, asyncio.Task[Any]]] = {}
        self._notifications: deque[BackgroundNotification] = deque()

    async def start(self, session_id: str, label: str, awaitable: Awaitable[Any]) -> str:
        task_id = f"bg_{secrets.token_hex(6)}"

        async def supervise() -> None:
            result = "任务未开始"
            status = "failed"
            try:
                result = str(await awaitable)
                status = "completed"
            except asyncio.CancelledError:
                result = "任务被取消"
                status = "cancelled"
                raise
            except Exception as error:
                result = f"{type(error).__name__}: {error}"
                status = "failed"
            finally:
                notification = BackgroundNotification(
                    session_id, task_id, label, status, result, datetime.now(UTC).isoformat()
                )
                self._notifications.append(notification)
                await self.events.publish(
                    RuntimeEvent(
                        "background_finished",
                        session_id,
                        {"task_id": task_id, "label": label, "status": status},
                    )
                )
                self._tasks.pop(task_id, None)

        self._tasks[task_id] = (session_id, asyncio.create_task(supervise(), name=task_id))
        await self.events.publish(
            RuntimeEvent("background_started", session_id, {"task_id": task_id, "label": label})
        )
        return task_id

    def has_pending(self, session_id: str | None = None) -> bool:
        return any(
            session_id is None or owner_session == session_id
            for owner_session, _task in self._tasks.values()
        )

    def list_pending(self) -> list[str]:
        return sorted(self._tasks)

    def collect(self, session_id: str) -> list[BackgroundNotification]:
        selected: list[BackgroundNotification] = []
        remaining: deque[BackgroundNotification] = deque()
        while self._notifications:
            notification = self._notifications.popleft()
            if notification.session_id == session_id:
                selected.append(notification)
            else:
                remaining.append(notification)
        self._notifications = remaining
        return selected

    async def cancel_all(self) -> None:
        tasks = [task for _session_id, task in self._tasks.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
