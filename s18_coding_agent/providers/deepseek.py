"""DeepSeek 官方 Messages 接口。完整保留 thinking/tool_use 块，支持流式文本。"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from .anthropic import AnthropicProvider
from .base import ModelResponse, input_token_total


class DeepSeekProvider(AnthropicProvider):
    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        thinking: bool = False,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(api_key=api_key, base_url=base_url or "https://api.deepseek.com/anthropic")
        self.thinking = thinking
        self.on_text = on_text

    async def complete(self, **kwargs: Any) -> ModelResponse:
        values = {key: value for key, value in kwargs.items() if value is not None}
        values["thinking"] = {"type": "enabled" if self.thinking else "disabled"}
        # 判断器、记忆提取和 Workflow 的内部 JSON 不发送给会话文本流。
        if self.on_text and kwargs.get("tools"):
            pending = ""
            last_flush = time.monotonic()
            async with self.client.messages.stream(**values) as stream:
                async for chunk in stream.text_stream:
                    pending += chunk
                    if len(pending) >= 100 or time.monotonic() - last_flush >= 0.15:
                        await self.on_text(pending)
                        pending, last_flush = "", time.monotonic()
                if pending:
                    await self.on_text(pending)
                response = await stream.get_final_message()
        else:
            response = await self.client.messages.create(**values)
        usage = response.usage
        return ModelResponse(
            content=[block.model_dump(mode="json") for block in response.content],
            stop_reason=response.stop_reason,
            input_tokens=input_token_total(usage),
            output_tokens=int(usage.output_tokens or 0),
            cached_input_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
            raw=response,
        )
