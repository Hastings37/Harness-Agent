from __future__ import annotations

from collections import deque
from typing import Any

from .base import ModelResponse


class FakeModelProvider:
    """可编程测试 Provider；不访问网络。"""

    def __init__(self, responses: list[ModelResponse] | None = None) -> None:
        self.responses = deque(responses or [])
        self.calls: list[dict[str, Any]] = []

    def push(self, response: ModelResponse) -> None:
        self.responses.append(response)

    async def complete(self, **kwargs: Any) -> ModelResponse:
        self.calls.append(kwargs)
        if not self.responses:
            raise RuntimeError("FakeModelProvider 没有剩余响应")
        return self.responses.popleft()
