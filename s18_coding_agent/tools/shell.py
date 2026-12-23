from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass
from typing import Any

from .base import ToolContext, ToolRegistry, ToolSpec, object_schema


@dataclass(slots=True)
class CommandResult:
    command: str
    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool = False

    def render(self, max_chars: int = 100_000) -> str:
        combined = self.stdout + self.stderr
        if len(combined) > max_chars:
            half = max_chars // 2
            combined = combined[:half] + "\n... [输出中段已省略] ...\n" + combined[-half:]
        suffix = "timeout" if self.timed_out else str(self.exit_code)
        return f"{combined.rstrip()}\n\n[exit_code={suffix}]".lstrip()


class ShellRunner:
    """可取消的异步 Shell；超时时终止整个进程组。"""

    def __init__(self, timeout: float = 120.0) -> None:
        self.timeout = timeout
        self._processes: set[asyncio.subprocess.Process] = set()
        self.environment: dict[str, str] | None = None

    async def run(
        self,
        command: str,
        *,
        context: ToolContext,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        kwargs: dict[str, Any] = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        process = await asyncio.create_subprocess_shell(
            command,
            env=self.environment,
            cwd=context.workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        self._processes.add(process)
        try:
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=timeout_seconds or self.timeout
                )
                return CommandResult(
                    command,
                    stdout.decode("utf-8", errors="replace"),
                    stderr.decode("utf-8", errors="replace"),
                    process.returncode,
                )
            except TimeoutError:
                await self._terminate(process)
                stdout, stderr = await process.communicate()
                return CommandResult(
                    command,
                    stdout.decode("utf-8", errors="replace"),
                    stderr.decode("utf-8", errors="replace"),
                    process.returncode,
                    timed_out=True,
                )
        except asyncio.CancelledError:
            await self._terminate(process)
            await process.communicate()
            raise
        finally:
            self._processes.discard(process)

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGTERM)
        else:  # pragma: no cover - Windows 原生环境不是正式支持目标
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            if os.name != "nt":
                os.killpg(process.pid, signal.SIGKILL)
            else:  # pragma: no cover
                process.kill()

    async def stop_all(self) -> None:
        await asyncio.gather(*(self._terminate(process) for process in list(self._processes)))


def register_shell_tool(registry: ToolRegistry, runner: ShellRunner) -> None:
    async def handler(context: ToolContext, arguments: dict[str, Any]) -> str:
        result = await runner.run(
            str(arguments["command"]),
            context=context,
            timeout_seconds=float(arguments.get("timeout", runner.timeout)),
        )
        return result.render()

    registry.register(
        ToolSpec(
            "bash",
            "在当前任务工作区执行 Shell 命令，返回 stdout、stderr 和退出码。",
            object_schema(
                {
                    "command": {"type": "string"},
                    "timeout": {"type": "number", "minimum": 0.1, "maximum": 1800},
                    "run_in_background": {"type": "boolean"},
                },
                ["command"],
            ),
            handler,
        )
    )
