from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime
from typing import Any

from s18_coding_agent.core.events import EventBus, RuntimeEvent
from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema

CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))


def _field_matches(field: str, value: int, low: int, high: int) -> bool:
    for part in field.split(","):
        base, _, step_text = part.partition("/")
        step = int(step_text) if step_text else 1
        if step <= 0:
            return False
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start_text, end_text = base.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = end = int(base)
        if low <= start <= end <= high and start <= value <= end and (value - start) % step == 0:
            return True
    return False


def validate_cron(expression: str) -> None:
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("Cron 必须包含五个字段：分 时 日 月 周")
    if not re.fullmatch(r"[\d*/,-]+(?:\s+[\d*/,-]+){4}", expression):
        raise ValueError("Cron 包含不支持的字符")
    for field, (low, high) in zip(fields, CRON_RANGES, strict=True):
        try:
            if not any(_field_matches(field, value, low, high) for value in range(low, high + 1)):
                raise ValueError
        except (ValueError, ZeroDivisionError) as error:
            raise ValueError(f"无效的 Cron 字段：{field}") from error


def cron_matches(expression: str, moment: datetime) -> bool:
    fields = expression.split()
    values = (moment.minute, moment.hour, moment.day, moment.month, (moment.weekday() + 1) % 7)
    return all(
        _field_matches(field, value, low, high)
        for field, value, (low, high) in zip(fields, values, CRON_RANGES, strict=True)
    )


class CronScheduler:
    """SQLite 持久化 Cron；调度线程只产生事件，不直接调用模型。"""

    def __init__(self, store: StateStore, events: EventBus, poll_seconds: float = 15.0) -> None:
        self.store = store
        self.events = events
        self.poll_seconds = poll_seconds
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def schedule(self, expression: str, prompt: str) -> dict[str, Any]:
        validate_cron(expression)
        if not prompt.strip():
            raise ValueError("调度提示不能为空")
        job = {
            "id": f"cron_{secrets.token_hex(5)}",
            "expression": expression,
            "prompt": prompt.strip(),
            "enabled": True,
        }
        await self.store.put_cron(job)
        return job

    async def tick(self, moment: datetime | None = None) -> int:
        moment = (moment or datetime.now()).replace(second=0, microsecond=0)
        minute_key = moment.isoformat()
        fired = 0
        for job in await self.store.list_crons(enabled_only=True):
            if job["last_fired_minute"] == minute_key or not cron_matches(
                job["expression"], moment
            ):
                continue
            await self.store.mark_cron_fired(job["id"], minute_key)
            await self.queue.put(job)
            await self.events.publish(
                RuntimeEvent("cron_due", "runtime", {"job_id": job["id"], "prompt": job["prompt"]})
            )
            fired += 1
        return fired

    async def _loop(self) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(self.poll_seconds)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="cron-scheduler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def collect(self) -> list[dict[str, Any]]:
        jobs = []
        while True:
            try:
                jobs.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                return jobs

    def register_tools(self, registry: ToolRegistry) -> None:
        async def schedule_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            job = await self.schedule(str(arguments["cron"]), str(arguments["prompt"]))
            return f"已创建 {job['id']}：{job['expression']}"

        async def list_handler(_context: ToolContext, _arguments: dict[str, Any]) -> str:
            import json

            return json.dumps(await self.store.list_crons(), ensure_ascii=False, indent=2)

        async def cancel_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            found = await self.store.cancel_cron(str(arguments["job_id"]))
            return "已取消" if found else "未找到任务"

        registry.register(
            ToolSpec(
                "schedule_cron",
                "创建本地持久化 Cron 任务。",
                object_schema(
                    {"cron": {"type": "string"}, "prompt": {"type": "string"}}, ["cron", "prompt"]
                ),
                schedule_handler,
            )
        )
        registry.register(
            ToolSpec(
                "list_crons",
                "列出所有 Cron 任务。",
                object_schema({}),
                list_handler,
                read_only=True,
            )
        )
        registry.register(
            ToolSpec(
                "cancel_cron",
                "禁用一个 Cron 任务。",
                object_schema({"job_id": {"type": "string"}}, ["job_id"]),
                cancel_handler,
            )
        )
