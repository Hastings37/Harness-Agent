from __future__ import annotations

import asyncio
import re
import secrets
from pathlib import Path
from typing import Any

from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


class WorktreeService:
    """任务绑定的 Git Worktree；创建与移除由宿主持有。"""

    def __init__(self, workdir: Path, state_dir: Path, store: StateStore) -> None:
        self.workdir = workdir.resolve()
        self.root = (state_dir / "worktrees").resolve()
        self.store = store
        self._lock = asyncio.Lock()

    async def _git(self, *args: str, cwd: Path | None = None) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=cwd or self.workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        return process.returncode or 0, (stdout + stderr).decode("utf-8", errors="replace")

    def path_for(self, name: str) -> Path:
        if not NAME_RE.fullmatch(name):
            raise ValueError("Worktree 名称必须是 1-64 位安全 slug")
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Worktree 路径越界")
        return path

    async def create(self, name: str, task_id: str) -> Path:
        task = await self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"任务不存在：{task_id}")
        path = self.path_for(name)
        branch = f"coding-agent/{name}-{secrets.token_hex(4)}"
        async with self._lock:
            if path.exists():
                raise ValueError(f"Worktree 已存在：{path}")
            self.root.mkdir(parents=True, exist_ok=True)
            code, output = await self._git("worktree", "add", "-b", branch, str(path), "HEAD")
            if code != 0:
                raise RuntimeError(output.strip())
            try:
                await self.store.set_task_worktree(task_id, str(path))
            except Exception:
                await self._git("worktree", "remove", "--force", str(path))
                raise
        return path

    async def remove(self, name: str, *, discard_changes: bool = False) -> str:
        path = self.path_for(name)
        if not path.exists():
            raise ValueError("Worktree 不存在")
        code, status = await self._git("status", "--porcelain", cwd=path)
        if code != 0:
            raise RuntimeError(status.strip())
        if status.strip() and not discard_changes:
            raise ValueError("Worktree 含未提交变更；明确 discard_changes=true 才能移除")
        args = ["worktree", "remove"]
        if discard_changes:
            args.append("--force")
        args.append(str(path))
        code, output = await self._git(*args)
        if code != 0:
            raise RuntimeError(output.strip())
        return f"已移除 Worktree：{path}"

    async def task_workdir(self, task_id: str) -> Path:
        task = await self.store.get_task(task_id)
        if task and task.get("worktree"):
            path = await asyncio.to_thread(Path(task["worktree"]).resolve)
            is_directory = await asyncio.to_thread(path.is_dir)
            if path.is_relative_to(self.root) and is_directory:
                return path
        return self.workdir

    def register_tools(self, registry: ToolRegistry) -> None:
        async def create_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            path = await self.create(str(arguments["name"]), str(arguments["task_id"]))
            return f"已创建 Worktree：{path}"

        async def remove_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.remove(
                str(arguments["name"]), discard_changes=bool(arguments.get("discard_changes"))
            )

        registry.register(
            ToolSpec(
                "create_worktree",
                "为持久任务创建隔离的 Git Worktree。",
                object_schema(
                    {
                        "name": {"type": "string"},
                        "task_id": {"type": "string"},
                    },
                    ["name", "task_id"],
                ),
                create_handler,
            )
        )
        registry.register(
            ToolSpec(
                "remove_worktree",
                "移除由宿主管理的 Git Worktree。",
                object_schema(
                    {
                        "name": {"type": "string"},
                        "discard_changes": {"type": "boolean"},
                    },
                    ["name"],
                ),
                remove_handler,
            )
        )
