from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime
from typing import Any

from s18_coding_agent.core.events import RuntimeEvent

from .database import DatabaseBackend


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class StateStore:
    """所有持久状态的异步门面；SQLite 细节不泄漏给领域模块。"""

    def __init__(self, database: DatabaseBackend) -> None:
        self.database = database

    async def initialize(self) -> None:
        await asyncio.to_thread(self.database.initialize)

    async def save_session(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        *,
        status: str = "active",
        goal: dict[str, Any] | None = None,
    ) -> None:
        def operation() -> None:
            now = utc_now()
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """
                    INSERT INTO sessions(id,status,messages_json,goal_json,created_at,updated_at)
                    VALUES(?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                      status=excluded.status,
                      messages_json=excluded.messages_json,
                      goal_json=excluded.goal_json,
                      updated_at=excluded.updated_at
                    """,
                    (session_id, status, _json(messages), _json(goal) if goal else None, now, now),
                )

        await asyncio.to_thread(operation)

    async def load_session(self, session_id: str) -> dict[str, Any] | None:
        def operation() -> dict[str, Any] | None:
            with self.database.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM sessions WHERE id=?", (session_id,)
                ).fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "status": row["status"],
                "messages": json.loads(row["messages_json"]),
                "goal": json.loads(row["goal_json"]) if row["goal_json"] else None,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

        return await asyncio.to_thread(operation)

    async def append_event(self, event: RuntimeEvent) -> None:
        def operation() -> None:
            with self.database.transaction() as connection:
                connection.execute(
                    "INSERT INTO events(session_id,name,data_json,created_at) VALUES(?,?,?,?)",
                    (event.session_id, event.name, _json(event.data), event.created_at),
                )

        await asyncio.to_thread(operation)

    async def list_events(self, session_id: str, limit: int = 500) -> list[dict[str, Any]]:
        def operation() -> list[dict[str, Any]]:
            with self.database.connect() as connection:
                rows = connection.execute(
                    """SELECT id,name,data_json,created_at FROM events
                       WHERE session_id=? ORDER BY id DESC LIMIT ?""",
                    (session_id, limit),
                ).fetchall()
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "data": json.loads(row["data_json"]),
                    "created_at": row["created_at"],
                }
                for row in reversed(rows)
            ]

        return await asyncio.to_thread(operation)

    async def replace_todos(self, session_id: str, todos: list[dict[str, str]]) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                connection.execute("DELETE FROM todos WHERE session_id=?", (session_id,))
                connection.executemany(
                    "INSERT INTO todos(session_id,position,content,status) VALUES(?,?,?,?)",
                    [
                        (session_id, index, item["content"], item["status"])
                        for index, item in enumerate(todos)
                    ],
                )

        await asyncio.to_thread(operation)

    async def list_todos(self, session_id: str) -> list[dict[str, str]]:
        def operation() -> list[dict[str, str]]:
            with self.database.connect() as connection:
                rows = connection.execute(
                    "SELECT content,status FROM todos WHERE session_id=? ORDER BY position",
                    (session_id,),
                ).fetchall()
            return [dict(row) for row in rows]

        return await asyncio.to_thread(operation)

    async def create_task(self, subject: str, description: str = "") -> dict[str, Any]:
        task_id = f"task_{secrets.token_hex(4)}"
        now = utc_now()

        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """INSERT INTO tasks
                       (id,subject,description,status,owner,worktree,created_at,updated_at)
                       VALUES(?,?,?,'pending',NULL,NULL,?,?)""",
                    (task_id, subject, description, now, now),
                )

        await asyncio.to_thread(operation)
        task = await self.get_task(task_id)
        assert task is not None
        return task

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        def operation() -> dict[str, Any] | None:
            with self.database.connect() as connection:
                row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if row is None:
                    return None
                deps = connection.execute(
                    "SELECT dependency_id FROM task_dependencies "
                    "WHERE task_id=? ORDER BY dependency_id",
                    (task_id,),
                ).fetchall()
            value = dict(row)
            value["blocked_by"] = [dep["dependency_id"] for dep in deps]
            return value

        return await asyncio.to_thread(operation)

    async def list_tasks(self) -> list[dict[str, Any]]:
        def ids() -> list[str]:
            with self.database.connect() as connection:
                return [
                    row["id"]
                    for row in connection.execute(
                        "SELECT id FROM tasks ORDER BY created_at,id"
                    ).fetchall()
                ]

        result = []
        for task_id in await asyncio.to_thread(ids):
            task = await self.get_task(task_id)
            if task:
                result.append(task)
        return result

    async def add_task_dependencies(self, task_id: str, dependency_ids: list[str]) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                task = connection.execute(
                    "SELECT status FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                if task is None:
                    raise ValueError(f"任务不存在：{task_id}")
                if task["status"] != "pending":
                    raise ValueError("只能为 pending 任务添加依赖")
                for dependency_id in dependency_ids:
                    if dependency_id == task_id:
                        raise ValueError("任务不能依赖自身")
                    if (
                        connection.execute(
                            "SELECT 1 FROM tasks WHERE id=?", (dependency_id,)
                        ).fetchone()
                        is None
                    ):
                        raise ValueError(f"依赖任务不存在：{dependency_id}")
                    if self._depends_on(connection, dependency_id, task_id):
                        raise ValueError("添加该依赖会形成环")
                connection.executemany(
                    "INSERT OR IGNORE INTO task_dependencies(task_id,dependency_id) VALUES(?,?)",
                    [(task_id, dependency_id) for dependency_id in dependency_ids],
                )
                connection.execute("UPDATE tasks SET updated_at=? WHERE id=?", (utc_now(), task_id))

        await asyncio.to_thread(operation)

    @staticmethod
    def _depends_on(connection: Any, start: str, target: str) -> bool:
        row = connection.execute(
            """
            WITH RECURSIVE deps(id) AS (
              SELECT dependency_id FROM task_dependencies WHERE task_id=?
              UNION
              SELECT td.dependency_id FROM task_dependencies td JOIN deps ON td.task_id=deps.id
            ) SELECT 1 FROM deps WHERE id=? LIMIT 1
            """,
            (start, target),
        ).fetchone()
        return row is not None

    async def claim_task(self, task_id: str, owner: str) -> dict[str, Any]:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                task = connection.execute(
                    "SELECT status FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                if task is None:
                    raise ValueError(f"任务不存在：{task_id}")
                if task["status"] != "pending":
                    raise ValueError(f"任务状态不是 pending：{task_id}")
                busy = connection.execute(
                    "SELECT id FROM tasks WHERE owner=? AND status='in_progress'", (owner,)
                ).fetchone()
                if busy:
                    raise ValueError(f"{owner} 已在执行 {busy['id']}")
                blocked = connection.execute(
                    """SELECT td.dependency_id FROM task_dependencies td
                       JOIN tasks dep ON dep.id=td.dependency_id
                       WHERE td.task_id=? AND dep.status<>'completed'""",
                    (task_id,),
                ).fetchall()
                if blocked:
                    raise ValueError(
                        "依赖未完成：" + ", ".join(row["dependency_id"] for row in blocked)
                    )
                changed = connection.execute(
                    """UPDATE tasks SET status='in_progress',owner=?,updated_at=?
                       WHERE id=? AND status='pending'""",
                    (owner, utc_now(), task_id),
                ).rowcount
                if changed != 1:
                    raise ValueError("任务已被其他执行者认领")

        await asyncio.to_thread(operation)
        task = await self.get_task(task_id)
        assert task is not None
        return task

    async def complete_task(self, task_id: str, owner: str) -> dict[str, Any]:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                changed = connection.execute(
                    """UPDATE tasks SET status='completed',updated_at=?
                       WHERE id=? AND owner=? AND status='in_progress'""",
                    (utc_now(), task_id, owner),
                ).rowcount
                if changed != 1:
                    raise ValueError("任务不存在、未认领，或 owner 不匹配")

        await asyncio.to_thread(operation)
        task = await self.get_task(task_id)
        assert task is not None
        return task

    async def set_task_worktree(self, task_id: str, worktree: str | None) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                changed = connection.execute(
                    "UPDATE tasks SET worktree=?,updated_at=? WHERE id=?",
                    (worktree, utc_now(), task_id),
                ).rowcount
                if changed != 1:
                    raise ValueError(f"任务不存在：{task_id}")

        await asyncio.to_thread(operation)

    async def upsert_memory(self, record: dict[str, str], *, create_only: bool = False) -> bool:
        def operation() -> bool:
            now = utc_now()
            memory_id = record["id"]
            search_text = " ".join([record["name"], record["description"], record["body"]]).lower()
            with self.database.transaction(immediate=True) as connection:
                if (
                    create_only
                    and connection.execute(
                        "SELECT id FROM memories WHERE id=?", (memory_id,)
                    ).fetchone()
                ):
                    return False
                connection.execute(
                    """INSERT INTO memories
                       (id,name,kind,description,body,search_text,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET name=excluded.name,kind=excluded.kind,
                         description=excluded.description,body=excluded.body,
                         search_text=excluded.search_text,updated_at=excluded.updated_at""",
                    (
                        memory_id,
                        record["name"],
                        record["kind"],
                        record["description"],
                        record["body"],
                        search_text,
                        now,
                        now,
                    ),
                )

                return True

        return await asyncio.to_thread(operation)

    async def search_memories(
        self, words: list[str] | str, limit: int = 5, *, intent: str = ""
    ) -> list[dict[str, Any]]:
        from s18_coding_agent.context.retrieval import rank_memories

        def operation() -> list[dict[str, Any]]:
            with self.database.connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM memories ORDER BY updated_at DESC"
                ).fetchall()
            return rank_memories(
                [dict(row) for row in rows],
                words if isinstance(words, str) else " ".join(words),
                intent=intent,
                limit=limit,
            )

        return await asyncio.to_thread(operation)

    async def put_cron(self, job: dict[str, Any]) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """INSERT INTO cron_jobs(
                         id,expression,prompt,enabled,last_fired_minute,created_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET expression=excluded.expression,
                         prompt=excluded.prompt,enabled=excluded.enabled""",
                    (
                        job["id"],
                        job["expression"],
                        job["prompt"],
                        int(job.get("enabled", True)),
                        job.get("last_fired_minute"),
                        utc_now(),
                    ),
                )

        await asyncio.to_thread(operation)

    async def list_crons(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        def operation() -> list[dict[str, Any]]:
            query = "SELECT * FROM cron_jobs"
            if enabled_only:
                query += " WHERE enabled=1"
            query += " ORDER BY created_at,id"
            with self.database.connect() as connection:
                return [dict(row) for row in connection.execute(query).fetchall()]

        return await asyncio.to_thread(operation)

    async def mark_cron_fired(self, job_id: str, minute: str) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    "UPDATE cron_jobs SET last_fired_minute=? WHERE id=?", (minute, job_id)
                )

        await asyncio.to_thread(operation)

    async def cancel_cron(self, job_id: str) -> bool:
        def operation() -> bool:
            with self.database.transaction(immediate=True) as connection:
                return (
                    connection.execute(
                        "UPDATE cron_jobs SET enabled=0 WHERE id=?", (job_id,)
                    ).rowcount
                    == 1
                )

        return await asyncio.to_thread(operation)

    async def send_message(
        self,
        recipient: str,
        sender: str,
        message_type: str,
        payload: dict[str, Any],
        request_id: str | None = None,
    ) -> int:
        def operation() -> int:
            with self.database.transaction(immediate=True) as connection:
                cursor = connection.execute(
                    """INSERT INTO mailbox
                       (recipient,sender,message_type,request_id,payload_json,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (recipient, sender, message_type, request_id, _json(payload), utc_now()),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("Mailbox 消息写入后没有生成 ID")
                return cursor.lastrowid

        return await asyncio.to_thread(operation)

    async def receive_messages(self, recipient: str, limit: int = 100) -> list[dict[str, Any]]:
        def operation() -> list[dict[str, Any]]:
            with self.database.transaction(immediate=True) as connection:
                rows = connection.execute(
                    """SELECT * FROM mailbox WHERE recipient=? AND delivered=0
                       ORDER BY id LIMIT ?""",
                    (recipient, limit),
                ).fetchall()
                if rows:
                    connection.executemany(
                        "UPDATE mailbox SET delivered=1 WHERE id=?",
                        [(row["id"],) for row in rows],
                    )
            return [
                {
                    **dict(row),
                    "payload": json.loads(row["payload_json"]),
                }
                for row in rows
            ]

        return await asyncio.to_thread(operation)

    async def create_workflow_run(
        self, run_id: str, session_id: str, name: str, args: dict[str, Any]
    ) -> None:
        def operation() -> None:
            now = utc_now()
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """INSERT INTO workflow_runs
                       (run_id,session_id,workflow_name,args_json,status,created_at,updated_at)
                       VALUES(?,?,?,?,'running',?,?)""",
                    (run_id, session_id, name, _json(args), now, now),
                )

        await asyncio.to_thread(operation)

    async def get_workflow_run(self, run_id: str) -> dict[str, Any] | None:
        def operation() -> dict[str, Any] | None:
            with self.database.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)
                ).fetchone()
            if row is None:
                return None
            value = dict(row)
            value["args"] = json.loads(value.pop("args_json"))
            value["result"] = json.loads(value.pop("result_json")) if value["result_json"] else None
            return value

        return await asyncio.to_thread(operation)

    async def get_workflow_step(self, run_id: str, call_key: str) -> dict[str, Any] | None:
        def operation() -> dict[str, Any] | None:
            with self.database.connect() as connection:
                row = connection.execute(
                    "SELECT * FROM workflow_steps WHERE run_id=? AND call_key=?",
                    (run_id, call_key),
                ).fetchone()
            if row is None:
                return None
            value = dict(row)
            value["result"] = json.loads(value.pop("result_json")) if value["result_json"] else None
            return value

        return await asyncio.to_thread(operation)

    async def save_workflow_step(
        self,
        run_id: str,
        call_key: str,
        status: str,
        *,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """INSERT INTO workflow_steps
                       (run_id,call_key,status,result_json,error,updated_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(run_id,call_key) DO UPDATE SET status=excluded.status,
                         result_json=excluded.result_json,error=excluded.error,
                         updated_at=excluded.updated_at""",
                    (
                        run_id,
                        call_key,
                        status,
                        _json(result) if result is not None else None,
                        error,
                        utc_now(),
                    ),
                )

        await asyncio.to_thread(operation)

    async def finish_workflow(self, run_id: str, status: str, result: Any) -> None:
        def operation() -> None:
            with self.database.transaction(immediate=True) as connection:
                connection.execute(
                    """UPDATE workflow_runs SET status=?,result_json=?,updated_at=?
                       WHERE run_id=?""",
                    (status, _json(result), utc_now(), run_id),
                )

        await asyncio.to_thread(operation)
