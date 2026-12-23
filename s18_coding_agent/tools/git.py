from __future__ import annotations

import asyncio
from typing import Any

from .base import ToolContext, ToolRegistry, ToolSpec, object_schema


async def _git(context: ToolContext, *args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=context.workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    text = (stdout + stderr).decode("utf-8", errors="replace").rstrip()
    return f"{text}\n\n[exit_code={process.returncode}]".lstrip()


def register_git_tools(registry: ToolRegistry) -> None:
    async def status(context: ToolContext, _arguments: dict[str, Any]) -> str:
        return await _git(context, "status", "--short", "--branch")

    async def diff(context: ToolContext, arguments: dict[str, Any]) -> str:
        args = ["diff"]
        if arguments.get("staged"):
            args.append("--staged")
        if path := arguments.get("path"):
            args.extend(["--", str(path)])
        return await _git(context, *args)

    async def log(context: ToolContext, arguments: dict[str, Any]) -> str:
        limit = min(max(int(arguments.get("limit", 20)), 1), 100)
        return await _git(context, "log", f"-{limit}", "--oneline", "--decorate")

    registry.register(
        ToolSpec(
            "git_status",
            "查看当前 Git 分支和工作区状态。",
            object_schema({}),
            status,
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            "git_diff",
            "查看未暂存或已暂存的差异。",
            object_schema({"staged": {"type": "boolean"}, "path": {"type": "string"}}),
            diff,
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            "git_log",
            "查看最近的 Git 提交。",
            object_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
            log,
            read_only=True,
        )
    )
