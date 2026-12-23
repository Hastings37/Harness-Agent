from __future__ import annotations

from typing import Any

from anthropic import AsyncAnthropic

from .base import ModelResponse, input_token_total


class AnthropicProvider:
    """Anthropic Messages API 适配器，兼容 ANTHROPIC_BASE_URL。"""

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None) -> None:
        self.client = AsyncAnthropic(base_url=base_url, api_key=api_key)

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 8_000,
    ) -> ModelResponse:
        kwargs: dict[str, Any] = {
            "model": model,
            "system": system,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if tools:
            kwargs["tools"] = tools
        response = await self.client.messages.create(**kwargs)
        blocks = [
            block.model_dump(mode="json") if hasattr(block, "model_dump") else dict(block)
            for block in response.content
        ]
        usage = getattr(response, "usage", None)
        return ModelResponse(
            content=blocks,
            stop_reason=getattr(response, "stop_reason", None),
            input_tokens=input_token_total(usage),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            cached_input_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
            raw=response,
        )

    async def close(self) -> None:
        await self.client.close()
