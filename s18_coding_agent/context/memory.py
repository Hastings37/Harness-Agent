from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.providers.base import ModelProvider, extract_json_object
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema

MEMORY_KINDS = {"user", "feedback", "project", "reference"}


class MemoryService:
    """可检索的持久记忆；显式写入和回合后自动提取共用同一校验入口。"""

    def __init__(self, store: StateStore, provider: ModelProvider, model_id: str) -> None:
        self.store = store
        self.provider = provider
        self.model_id = model_id

    @staticmethod
    def _record(name: str, kind: str, description: str, body: str) -> dict[str, str]:
        name = " ".join(name.split())
        description = " ".join(description.split())
        body = body.strip()
        if not name or not description or not body or kind not in MEMORY_KINDS:
            raise ValueError("记忆的 name/kind/description/body 无效")
        digest = hashlib.sha256(f"{kind}\0{name.lower()}".encode()).hexdigest()[:16]
        return {
            "id": f"mem_{digest}",
            "name": name,
            "kind": kind,
            "description": description,
            "body": body,
        }

    async def remember(self, name: str, kind: str, description: str, body: str) -> str:
        record = self._record(name, kind, description, body)
        await self.store.upsert_memory(record)
        return f"已保存记忆 {record['id']}：{record['name']}"

    async def recall(self, messages: list[dict[str, Any]], limit: int = 5) -> str:
        recent = json.dumps(messages[-6:], ensure_ascii=False)
        words = re.findall(r"[a-zA-Z0-9_]{3,}", recent.lower())
        for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", recent):
            # 中文没有空格分词；加入 2-4 字滑窗，避免查询多一个语气词就无法命中。
            for width in range(2, min(4, len(chunk)) + 1):
                words.extend(
                    chunk[index : index + width] for index in range(len(chunk) - width + 1)
                )
        records = await self.store.search_memories(list(dict.fromkeys(words)), limit)
        return (
            json.dumps(
                [
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "description": r["description"],
                        "body": r["body"],
                    }
                    for r in records
                ],
                ensure_ascii=False,
            )
            if records
            else ""
        )

    async def extract_after_turn(self, messages: list[dict[str, Any]]) -> int:
        transcript = json.dumps(messages[-12:], ensure_ascii=False)[:30_000]
        prompt = (
            "从对话中提取值得跨会话保存的稳定信息。只保存用户偏好、重复反馈、稳定项目事实或"
            "明确要求记住的引用。临时任务状态不要保存。只返回 JSON："
            '{"memories":[{"name":"...","kind":"user|feedback|project|reference",'
            '"description":"...","body":"..."}]}。没有则返回 {"memories":[]}。\n\n' + transcript
        )
        try:
            response = await self.provider.complete(
                model=self.model_id,
                system="你是只读记忆提取器。",
                messages=[{"role": "user", "content": prompt}],
                tools=None,
                max_tokens=1_000,
            )
            payload = extract_json_object(response.text)
        except Exception:
            return 0
        stored = 0
        for item in payload.get("memories", []):
            if not isinstance(item, dict):
                continue
            try:
                await self.remember(
                    str(item.get("name", "")),
                    str(item.get("kind", "")),
                    str(item.get("description", "")),
                    str(item.get("body", "")),
                )
                stored += 1
            except ValueError:
                continue
        return stored

    def register_tool(self, registry: ToolRegistry) -> None:
        async def handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.remember(
                str(arguments["name"]),
                str(arguments["kind"]),
                str(arguments["description"]),
                str(arguments["body"]),
            )

        registry.register(
            ToolSpec(
                "remember",
                "显式保存一条可跨会话复用的稳定记忆。",
                object_schema(
                    {
                        "name": {"type": "string"},
                        "kind": {"type": "string", "enum": sorted(MEMORY_KINDS)},
                        "description": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    ["name", "kind", "description", "body"],
                ),
                handler,
            )
        )
