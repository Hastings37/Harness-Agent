from __future__ import annotations

import secrets
from typing import Any

from s18_coding_agent.persistence.repositories import StateStore


class MessageBus:
    """SQLite 邮箱；通信记录独立于任意一个 Agent 的 messages[]。"""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    @staticmethod
    def request_id() -> str:
        return f"req_{secrets.token_hex(6)}"

    async def send(
        self,
        *,
        recipient: str,
        sender: str,
        message_type: str,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> int:
        return await self.store.send_message(recipient, sender, message_type, payload, request_id)

    async def receive(self, recipient: str) -> list[dict[str, Any]]:
        return await self.store.receive_messages(recipient)
