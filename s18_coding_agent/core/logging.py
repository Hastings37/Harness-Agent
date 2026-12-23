from __future__ import annotations

import asyncio
import json
from pathlib import Path

from .events import EventBus, RuntimeEvent


class JsonlEventLogger:
    """追加式结构化日志；SQLite 用于查询，JSONL 用于调试和归档。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()

    async def write(self, event: RuntimeEvent) -> None:
        line = json.dumps(EventBus.serialize(event), ensure_ascii=False, default=str) + "\n"
        async with self._lock:
            await asyncio.to_thread(self._append, line)

    def _append(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line)
