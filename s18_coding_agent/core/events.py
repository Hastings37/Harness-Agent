from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol


@dataclass(slots=True)
class RuntimeEvent:
    name: str
    session_id: str
    data: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class EventSink(Protocol):
    async def append_event(self, event: RuntimeEvent) -> None: ...


EventHandler = Callable[[RuntimeEvent], Awaitable[None]]


def safe_event_value(value: Any, *, depth: int = 0) -> Any:
    """避免把常见凭据和无限大的工具参数写入事件日志。"""
    if depth > 5:
        return "[depth-limit]"
    if isinstance(value, dict):
        return {
            str(key): (
                "***"
                if any(
                    marker in str(key).lower()
                    for marker in ("key", "token", "secret", "password", "authorization")
                )
                and not (
                    str(key)
                    in {
                        "tokens",
                        "input_tokens",
                        "cached_input_tokens",
                        "output_tokens",
                        "max_tokens",
                    }
                    and isinstance(item, (int, float))
                )
                else safe_event_value(item, depth=depth + 1)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [safe_event_value(item, depth=depth + 1) for item in value[:100]]
    if isinstance(value, str) and len(value) > 4_000:
        return value[:2_000] + "...[event-truncated]..." + value[-2_000:]
    return value


class EventBus:
    """统一生命周期事件总线；事件先持久化，再通知观察者。"""

    def __init__(self, sink: EventSink | None = None) -> None:
        self._sink = sink
        self._handlers: dict[str, list[EventHandler]] = defaultdict(list)

    def subscribe(self, event_name: str, handler: EventHandler) -> None:
        self._handlers[event_name].append(handler)

    async def publish(self, event: RuntimeEvent) -> None:
        if self._sink is not None:
            await self._sink.append_event(event)
        handlers = [*self._handlers.get(event.name, []), *self._handlers.get("*", [])]
        if handlers:
            await asyncio.gather(*(handler(event) for handler in handlers))

    @staticmethod
    def serialize(event: RuntimeEvent) -> dict[str, Any]:
        return asdict(event)
