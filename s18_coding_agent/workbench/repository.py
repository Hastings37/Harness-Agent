from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select, update

from s18_coding_agent.core.events import safe_event_value

from .cache import Cache
from .database import WorkbenchDatabase
from .models import Approval, Event, Run, record


class Repository:
    def __init__(self, database: WorkbenchDatabase, cache: Cache) -> None:
        self.db, self.cache = database, cache

    async def emit(self, run_id: str, name: str, data: dict[str, Any]) -> None:
        async with self.db.sessions.begin() as session:
            session.add(Event(run_id=run_id, name=name, data=safe_event_value(data)))
        await self.cache.notify(run_id)

    async def events(self, run_id: str, after: int = 0, limit: int = 200) -> list[dict]:
        async with self.db.sessions() as session:
            rows = (
                await session.scalars(
                    select(Event)
                    .where(Event.run_id == run_id, Event.id > after)
                    .order_by(Event.id)
                    .limit(limit)
                )
            ).all()
            return [record(row) for row in rows]

    async def claim(self, worker: str, lease_seconds: int) -> dict | None:
        async with self.db.sessions.begin() as session:
            query = select(Run).where(Run.status == "queued").order_by(Run.created_at).limit(1)
            if self.db.postgres:
                query = query.with_for_update(skip_locked=True)
            run = await session.scalar(query)
            if run is None:
                return None
            changed = await session.scalar(
                update(Run)
                .where(Run.id == run.id, Run.status == "queued")
                .values(
                    status="running",
                    worker_id=worker,
                    started_at=time.time(),
                    lease_until=time.time() + lease_seconds,
                )
                .returning(Run.id)
            )
            if changed is None:
                return None
            await session.refresh(run)
            return record(run)

    async def heartbeat(self, run_id: str, worker: str, lease_seconds: int) -> bool:
        async with self.db.sessions.begin() as session:
            result = await session.scalar(
                update(Run)
                .where(
                    Run.id == run_id,
                    Run.worker_id == worker,
                    Run.status.in_(("running", "waiting_approval")),
                    Run.cancel_requested.is_(False),
                    Run.lease_until >= time.time(),
                )
                .values(lease_until=time.time() + lease_seconds)
                .returning(Run.id)
            )
            return result is not None

    async def recover_expired(self) -> int:
        async with self.db.sessions.begin() as session:
            stale = (
                await session.scalars(
                    select(Run)
                    .where(
                        Run.status.in_(("running", "waiting_approval")),
                        Run.lease_until < time.time(),
                    )
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for run in stale:
                run.status = "interrupted"
                run.finished_at = time.time()
                run.error = (
                    "Worker 租约失效。工作区保留；请检查副作用后显式继续，系统不会自动重放命令。"
                )
                session.add(Event(run_id=run.id, name="interrupted", data={"reason": run.error}))
                await session.execute(
                    update(Approval)
                    .where(Approval.run_id == run.id, Approval.status == "pending")
                    .values(status="expired", decided_at=time.time())
                )
            return len(stale)

    async def finish(self, run_id: str, worker: str, status: str, **values: Any) -> bool:
        async with self.db.sessions.begin() as session:
            row = await session.scalar(select(Run).where(Run.id == run_id).with_for_update())
            if (
                row is None
                or row.worker_id != worker
                or row.status not in {"running", "waiting_approval"}
            ):
                return False
            row.status = "cancelled" if row.cancel_requested else status
            row.finished_at, row.lease_until = time.time(), None
            for key, value in values.items():
                setattr(row, key, value)
            await session.execute(
                update(Approval)
                .where(Approval.run_id == run_id, Approval.status == "pending")
                .values(status="expired", decided_at=time.time())
            )
            return True

    async def request_approval(
        self, run_id: str, tool: str, arguments: dict, reason: str, timeout_seconds: int
    ) -> str:
        async with self.db.sessions.begin() as session:
            run = await session.scalar(select(Run).where(Run.id == run_id).with_for_update())
            if (
                run is None
                or run.status not in {"running", "waiting_approval"}
                or run.cancel_requested
            ):
                raise ValueError("任务已失效，不能创建审批")
            approval = Approval(
                run_id=run_id,
                tool=tool,
                arguments=safe_event_value(arguments),
                reason=reason,
                expires_at=time.time() + timeout_seconds,
            )
            session.add(approval)
            await session.flush()
            await session.execute(
                update(Run).where(Run.id == run_id).values(status="waiting_approval")
            )
            value = record(approval)
        await self.emit(run_id, "approval_requested", value)
        return approval.id

    async def wait_approval(self, approval_id: str) -> bool | None:
        async with self.db.sessions.begin() as session:
            approval = await session.get(Approval, approval_id)
            if approval is None:
                return False
            if approval.status == "pending" and approval.expires_at <= time.time():
                approval.status = "expired"
                approval.decided_at = time.time()
            if approval.status == "pending":
                return None
            return approval.status == "approved"
