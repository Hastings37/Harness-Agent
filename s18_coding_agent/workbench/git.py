from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path


def tool_environment() -> dict[str, str]:
    """工具继承运行环境，但不继承模型、数据库及访问凭据。"""
    values = {
        key: value
        for key, value in os.environ.items()
        if not any(
            word in key.upper()
            for word in (
                "KEY",
                "TOKEN",
                "SECRET",
                "PASSWORD",
                "DATABASE",
                "REDIS",
                "AUTH",
                "CREDENTIAL",
                "WORKBENCH",
            )
        )
    }
    values["PATH"] = str(Path(sys.executable).parent) + os.pathsep + values.get("PATH", "")
    return values


async def git(path: Path, *arguments: str, check: bool = True) -> str:
    process = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        f"safe.directory={path}",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        *arguments,
        cwd=path,
        env={**tool_environment(), "GIT_TERMINAL_PROMPT": "0"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
    except (TimeoutError, asyncio.CancelledError):
        process.kill()
        await process.wait()
        raise
    if check and process.returncode:
        raise ValueError(stderr.decode("utf-8", errors="replace")[:2000])
    return stdout.decode("utf-8", errors="replace")


def visible_path(path: str) -> bool:
    parts = Path(path).parts
    return not any(
        part in {".git", ".coding-agent", "node_modules", ".venv", "__pycache__"}
        or part.startswith(".env")
        or part.endswith((".pem", ".key"))
        for part in parts
    )


async def snapshot(path: Path) -> tuple[str, list[str]]:
    diff = await git(
        path,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--binary",
        "HEAD",
        "--",
        ".",
        ":(exclude).env*",
        ":(exclude)*.pem",
        ":(exclude)*.key",
    )
    files = (await git(path, "status", "--porcelain=v1", "--untracked-files=all")).splitlines()
    names = [line[3:] for line in files if len(line) > 3 and visible_path(line[3:])]
    untracked = (await git(path, "ls-files", "--others", "--exclude-standard")).splitlines()
    for name in untracked[:100]:
        file = path / name
        if (
            visible_path(name)
            and not file.is_symlink()
            and file.is_file()
            and file.stat().st_size < 200_000
        ):
            diff += await git(
                path,
                "diff",
                "--no-index",
                "--no-ext-diff",
                "--no-textconv",
                "--",
                "/dev/null",
                name,
                check=False,
            )
    return diff[:2_000_000], names[:500]
