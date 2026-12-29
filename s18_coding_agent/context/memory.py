from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.providers.base import ModelProvider, extract_json_object
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema

MEMORY_KINDS = {"user", "feedback", "project", "reference"}


SENSITIVE = re.compile(
    r"""(?i)(?:-----BEGIN .{0,30}PRIVATE KEY|(?:password|secret|token|api[_ -]?key|密码|口令)[\s"']*[:=：]|bearer\s+\S+|sk-[a-z0-9_-]{12,}|://[^/\s]+:[^/\s]+@)"""
)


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
        if (
            SENSITIVE.search(" ".join((name, description, body)))
            or len(name) > 128
            or len(description) > 500
            or len(body) > 3000
        ):
            raise ValueError("记忆疑似包含凭据或过长")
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

    async def recall(
        self, messages: list[dict[str, Any]], limit: int = 5, *, intent: str = ""
    ) -> str:
        # Query only user-authored text. Tool output and serialized field names are noise.
        chunks = []
        for msg in reversed(messages):
            if msg.get("role") != "user":
                continue
            body = msg.get("content")
            if isinstance(body, list):
                body = " ".join(
                    str(b.get("text", ""))
                    for b in body
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            if (
                not isinstance(body, str)
                or not body.strip()
                or body.startswith(
                    (
                        "<team_events>",
                        "<scheduled ",
                        "<task_notification",
                        "[Goal ",
                        "[Stop Hook",
                    )
                )
            ):
                continue
            chunks.append(body[:1600])
            if len(chunks) >= 3:
                break
        if not chunks:
            return ""
        recent = "\n".join(chunks)
        records = await self.store.search_memories(recent, limit, intent=intent)
        records = [
            r
            for r in records
            if not SENSITIVE.search(" ".join([r["name"], r["description"], r["body"]]))
        ]
        return (
            json.dumps(
                [
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "description": r["description"],
                        "body": r["body"][:1500],
                        "kind": r["kind"],
                    }
                    for r in records
                ],
                ensure_ascii=False,
            )
            if records
            else ""
        )

    async def extract_after_turn(self, messages: list[dict[str, Any]]) -> int:
        # Only recent user text may seed durable facts, never tool results or agent guesses.
        sources = [
            msg["content"][:2000]
            for msg in messages[-12:]
            if msg.get("role") == "user"
            and isinstance(msg.get("content"), str)
            and msg["content"].strip()
            and not SENSITIVE.search(msg["content"])
            and not msg["content"]
            .lstrip()
            .startswith(("<", "[Goal ", "[Stop Hook", "复核未通过。", "先核查上次执行"))
        ]
        if not sources:
            return 0
        transcript = json.dumps(sources[-3:], ensure_ascii=False)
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
        items = payload.get("memories") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return 0
        for item in items[:5]:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("name", "kind", "description", "body")
            ):
                continue
            try:
                record = self._record(
                    str(item.get("name", "")),
                    str(item.get("kind", "")),
                    str(item.get("description", "")),
                    str(item.get("body", "")),
                )
                if await self.store.upsert_memory(record, create_only=True):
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
