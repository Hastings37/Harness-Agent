from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError


class Cache:
    """Redis 是可丢弃的加速层。数据库始终保存任务、事件和审批真相。"""

    def __init__(self, url: str) -> None:
        self.client = Redis.from_url(
            url, decode_responses=True, socket_connect_timeout=1, socket_timeout=2
        )

    async def healthy(self) -> bool:
        try:
            return bool(await self.client.ping())
        except RedisError:
            return False

    async def get(self, key: str) -> Any:
        try:
            value = await self.client.get(key)
            return json.loads(value) if value else None
        except (RedisError, ValueError):
            return None

    async def put(self, key: str, value: Any, ttl: int = 30) -> None:
        try:
            await self.client.set(key, json.dumps(value, ensure_ascii=False), ex=ttl)
        except RedisError:
            pass

    async def notify(self, run_id: str) -> None:
        try:
            await self.client.publish(f"wb:run:{run_id}", "changed")
        except RedisError:
            pass

    async def rate_limit(self, owner: str, limit: int = 30) -> bool:
        # Lua 保证 INCR + EXPIRE 原子执行，避免遗留无 TTL 的限流键。
        script = (
            "local n=redis.call('INCR',KEYS[1]); "
            "if n==1 then redis.call('EXPIRE',KEYS[1],60) end; return n"
        )
        try:
            count = await self.client.eval(script, 1, f"wb:limit:{owner}")
            return int(count) <= limit
        except RedisError:
            return True

    async def close(self) -> None:
        await self.client.aclose()
