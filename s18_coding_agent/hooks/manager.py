from __future__ import annotations

import inspect
from collections import defaultdict
from collections.abc import Callable
from typing import Any


class HookManager:
    """支持 UserPromptSubmit、PreToolUse、PostToolUse、Stop 生命周期。"""

    def __init__(self) -> None:
        self._hooks: dict[str, list[Callable[..., Any]]] = defaultdict(list)

    def register(self, event: str, callback: Callable[..., Any]) -> None:
        self._hooks[event].append(callback)

    async def trigger(self, event: str, *args: Any) -> list[Any]:
        results = []
        for callback in self._hooks.get(event, []):
            result = callback(*args)
            if inspect.isawaitable(result):
                result = await result
            results.append(result)
        return results

    async def first_block(self, event: str, *args: Any) -> str | None:
        for result in await self.trigger(event, *args):
            if result:
                return str(result)
        return None
