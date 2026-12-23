from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(slots=True)
class ModelResponse:
    content: list[dict[str, Any]]
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    raw: Any = field(default=None, repr=False)
    cached_input_tokens: int = 0

    @property
    def text(self) -> str:
        return "\n".join(
            str(block.get("text", "")) for block in self.content if block.get("type") == "text"
        ).strip()

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return [block for block in self.content if block.get("type") == "tool_use"]

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def input_token_total(usage: Any) -> int:
    """Messages 协议的未缓存、缓存读取和缓存写入合计为总输入。"""
    return sum(
        int(getattr(usage, name, 0) or 0)
        for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )


class ModelProvider(Protocol):
    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 8_000,
    ) -> ModelResponse: ...


def extract_json_object(text: str) -> dict[str, Any]:
    """从模型文本中提取一个 JSON object，并拒绝非 object 顶层值。"""
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("模型响应中没有有效的 JSON object")
