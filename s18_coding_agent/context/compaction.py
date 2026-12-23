from __future__ import annotations

import copy
import json
import secrets
from pathlib import Path
from typing import Any

from s18_coding_agent.providers.base import ModelProvider


class ContextCompactor:
    """按 budget → snip → micro → summary 的固定顺序压缩上下文。"""

    def __init__(
        self,
        provider: ModelProvider,
        model_id: str,
        state_dir: Path,
        *,
        context_limit: int = 120_000,
        batch_limit: int = 200_000,
    ) -> None:
        self.provider = provider
        self.model_id = model_id
        self.context_limit = context_limit
        self.batch_limit = batch_limit
        self.transcripts = state_dir / "transcripts"
        self.tool_results = state_dir / "tool-results"

    @staticmethod
    def size(messages: list[dict[str, Any]]) -> int:
        return len(json.dumps(messages, ensure_ascii=False, default=str))

    def _write_jsonl(self, messages: list[dict[str, Any]]) -> Path:
        self.transcripts.mkdir(parents=True, exist_ok=True)
        path = self.transcripts / f"transcript_{secrets.token_hex(12)}.jsonl"
        with path.open("x", encoding="utf-8") as handle:
            for message in messages:
                handle.write(json.dumps(message, ensure_ascii=False, default=str) + "\n")
        return path

    def _persist_result(self, tool_id: str, content: str) -> str:
        self.tool_results.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(char for char in tool_id if char.isalnum() or char in "-_")[:80]
        path = self.tool_results / f"{safe_id or secrets.token_hex(8)}.txt"
        path.write_text(content, encoding="utf-8")
        return f"[完整工具输出：{path}]\n{content[:2_000]}"

    def tool_result_budget(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not messages or not isinstance(messages[-1].get("content"), list):
            return messages
        blocks = messages[-1]["content"]
        total = sum(
            len(str(block.get("content", "")))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "tool_result"
        )
        if total <= self.batch_limit:
            return messages
        for block in sorted(
            [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"],
            key=lambda value: len(str(value.get("content", ""))),
            reverse=True,
        ):
            content = str(block.get("content", ""))
            if len(content) > 4_000:
                block["content"] = self._persist_result(
                    str(block.get("tool_use_id", "tool")), content
                )
            total = sum(
                len(str(value.get("content", ""))) for value in blocks if isinstance(value, dict)
            )
            if total <= self.batch_limit:
                break
        return messages

    def snip(self, messages: list[dict[str, Any]], max_messages: int = 60) -> list[dict[str, Any]]:
        if len(messages) <= max_messages:
            return messages
        tail_start = len(messages) - 30
        while tail_start > 2 and messages[tail_start].get("role") != "user":
            tail_start -= 1
        content = messages[tail_start].get("content")
        if (
            tail_start > 2
            and isinstance(content, list)
            and any(
                isinstance(block, dict) and block.get("type") == "tool_result" for block in content
            )
        ):
            tail_start -= 1
        archived = messages[2:tail_start]
        path = self._write_jsonl(messages)
        marker = {"role": "user", "content": f"[{len(archived)} 条消息已归档：{path}]"}
        return [*messages[:2], marker, *messages[tail_start:]]

    def micro(self, messages: list[dict[str, Any]], target: int) -> list[dict[str, Any]]:
        positions: list[tuple[dict[str, Any], str]] = []
        for message in messages[:-2]:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    positions.append((block, str(block.get("content", ""))))
        for block, original in positions[:-3]:
            if self.size(messages) <= target:
                break
            block["content"] = self._persist_result(
                str(block.get("tool_use_id", "tool")), original
            ).split("\n", 1)[0]
        return messages

    async def summarize(
        self, messages: list[dict[str, Any]], active_request: str
    ) -> list[dict[str, Any]]:
        transcript = self._write_jsonl(messages)
        serialized = json.dumps(messages, ensure_ascii=False, default=str)
        response = await self.provider.complete(
            model=self.model_id,
            system="你是上下文压缩器，只总结事实、决策、修改、错误、未完成事项和验证证据。",
            messages=[{"role": "user", "content": serialized[-80_000:]}],
            tools=None,
            max_tokens=3_000,
        )
        return [
            {
                "role": "user",
                "content": (
                    "[压缩后的会话]\n"
                    f"当前请求：{active_request}\n\n历史摘要：\n{response.text}\n\n"
                    f"完整记录：{transcript}"
                ),
            }
        ]

    async def prepare(
        self, messages: list[dict[str, Any]], active_request: str
    ) -> list[dict[str, Any]]:
        prepared = copy.deepcopy(messages)
        self.tool_result_budget(prepared)
        prepared = self.snip(prepared)
        if self.size(prepared) > self.context_limit:
            prepared = self.micro(prepared, int(self.context_limit * 0.8))
        if self.size(prepared) > self.context_limit:
            prepared = await self.summarize(prepared, active_request)
        return prepared
