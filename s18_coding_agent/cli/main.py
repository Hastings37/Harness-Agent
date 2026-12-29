from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.routing import refine_route, route_intent
from s18_coding_agent.core.runtime import CodingAgentRuntime


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                "***"
                if any(word in key.lower() for word in ("key", "token", "secret", "password"))
                else _redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


async def terminal_approval(tool: str, arguments: dict[str, Any], reason: str) -> bool:
    print(f"\n[需要确认] {tool}: {reason}")
    print(json.dumps(_redact(arguments), ensure_ascii=False, indent=2)[:4_000])
    answer = await asyncio.to_thread(input, "允许？[y/N] ")
    return answer.strip().lower() in {"y", "yes", "是"}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="coding-agent", description="模块化代码阅读与编程智能体")
    root.add_argument("--workdir", default=".", help="目标代码仓库，默认当前目录")
    root.add_argument(
        "--no-approval",
        action="store_true",
        help="非交互模式：需要确认的操作直接拒绝",
    )
    commands = root.add_subparsers(dest="command")
    commands.add_parser("chat", help="启动交互会话")
    run = commands.add_parser("run", help="执行一次任务")
    run.add_argument("prompt")
    run.add_argument("--mode", choices=["auto", "code", "read", "review"], default="code")
    commands.add_parser("intent", help="离线预览任务意图，不调用模型").add_argument("prompt")
    goal = commands.add_parser("goal", help="设置目标并开始工作")
    goal.add_argument("condition")
    resume = commands.add_parser("resume", help="恢复持久会话")
    resume.add_argument("session_id")
    workflow = commands.add_parser("workflow", help="直接运行保存好的 Workflow")
    workflow.add_argument("name", choices=["review-changes"])
    workflow.add_argument("--run-id")
    mcp = commands.add_parser("mcp", help="管理 MCP Server")
    mcp.add_argument("action", choices=["list", "connect", "disconnect"])
    mcp.add_argument("name", nargs="?")
    commands.add_parser("doctor", help="检查运行环境")
    commands.add_parser("init", help="初始化 .coding-agent/mcp_servers.json")
    return root


def doctor(workdir: Path) -> int:
    load_dotenv(workdir / ".env", override=False)
    try:
        import mcp

        has_mcp_v2 = hasattr(mcp, "Client")
    except ImportError:
        has_mcp_v2 = False
    checks = {
        "Python >= 3.11": sys.version_info >= (3, 11),
        "Git": shutil.which("git") is not None,
        "Anthropic SDK": importlib.util.find_spec("anthropic") is not None,
        "MCP SDK v2": has_mcp_v2,
        "工作区存在": workdir.is_dir(),
        "工作区可写": os.access(workdir, os.W_OK),
        "模型配置": bool(os.getenv("MODEL_ID") or os.getenv("DEEPSEEK_API_KEY")),
        "模型凭据": bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("DEEPSEEK_API_KEY")),
    }
    for name, ok in checks.items():
        print(f"{'[ok]' if ok else '[!!]'} {name}")
    return 0 if all(checks.values()) else 1


def init_config(workdir: Path) -> int:
    target = workdir / ".coding-agent" / "mcp_servers.json"
    if target.exists():
        print(f"配置已存在，未覆盖：{target}")
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    example_server = Path(__file__).resolve().parents[1] / "examples" / "mcp_server.py"
    content = {
        "servers": {
            "workspace": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(example_server)],
                "cwd": str(workdir),
                "auto_connect": True,
            }
        }
    }
    target.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        target.chmod(0o600)
    except OSError:
        pass
    print(f"已创建：{target}")
    return 0


def print_result(result: Any) -> None:
    if result.text:
        print(result.text)
    print(
        f"\n[session={result.session_id} status={result.status} turns={result.turns} "
        f"tokens={result.tokens}]"
    )
    if result.reason:
        print(f"[reason] {result.reason}")


async def readline_async(prompt: str) -> str:
    """POSIX 下使用事件循环读取 stdin，使 Cron/后台事件可以同时唤醒 CLI。"""
    loop = asyncio.get_running_loop()
    if not hasattr(loop, "add_reader") or not sys.stdin.isatty():
        return await asyncio.to_thread(input, prompt)
    future: asyncio.Future[str] = loop.create_future()
    print(prompt, end="", flush=True)

    def ready() -> None:
        line = sys.stdin.readline()
        if not future.done():
            future.set_result(line.rstrip("\n"))

    loop.add_reader(sys.stdin.fileno(), ready)
    try:
        return await future
    finally:
        loop.remove_reader(sys.stdin.fileno())


async def settle_deferred(runtime: CodingAgentRuntime, session: Any, result: Any) -> Any:
    while result.status == "deferred":
        await runtime.wakeup.wait()
        runtime.wakeup.clear()
        result = await session.continue_with_events()
    return result


async def interactive(runtime: CodingAgentRuntime, session_id: str | None = None) -> None:
    session = runtime.session(session_id=session_id)
    if session_id and not await session.restore():
        raise ValueError(f"会话不存在：{session_id}")
    print(f"s18 Coding Agent，session={session.session_id}")
    print("输入 /goal <条件> 设置完成目标，/goal 查看，/goal clear 清除，q 退出。\n")
    input_task: asyncio.Task[str] | None = None
    while True:
        try:
            if input_task is None:
                input_task = asyncio.create_task(readline_async("s18 >> "))
            wake_task = asyncio.create_task(runtime.wakeup.wait())
            done, _ = await asyncio.wait(
                {input_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if wake_task in done and input_task not in done:
                runtime.wakeup.clear()
                wake_task.result()
                print("\n[运行时事件唤醒会话]")
                print_result(await session.continue_with_events())
                continue
            wake_task.cancel()
            await asyncio.gather(wake_task, return_exceptions=True)
            query = input_task.result()
            input_task = None
        except (EOFError, KeyboardInterrupt):
            break
        if query.strip().lower() in {"q", "quit", "exit"}:
            break
        if not query.strip():
            continue
        print_result(await session.submit(query))


async def run_command(arguments: argparse.Namespace) -> int:
    workdir = await asyncio.to_thread(Path(arguments.workdir).resolve)
    if arguments.command == "intent":
        intent = route_intent(arguments.prompt)
        print(f"{intent.mode} · {intent.source} · {intent.reason}")
        print(intent.instruction())
        return 0
    if arguments.command == "doctor":
        return doctor(workdir)
    if arguments.command == "init":
        return init_config(workdir)
    settings = Settings.from_env(workdir)
    if arguments.no_approval:
        settings = replace(settings, approval_mode="deny")
    runtime = await CodingAgentRuntime.create(settings, approval=terminal_approval)
    try:
        if arguments.command in {None, "chat"}:
            await interactive(runtime)
        elif arguments.command == "run":
            session = runtime.session()
            mode = arguments.mode
            if mode == "auto":
                intent, _ = await refine_route(
                    route_intent(arguments.prompt),
                    arguments.prompt,
                    "",
                    runtime.provider,
                    settings.evaluator_model_id,
                )
                session.apply_route(intent, arguments.prompt)
                mode = intent.mode
                print(f"[{mode}] {intent.reason}")
            if mode == "review":
                from s18_coding_agent.workbench.git import git

                diff = await git(
                    workdir,
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "HEAD",
                    "--",
                    ".",
                    ":(exclude).env*",
                    ":(exclude)*.pem",
                    ":(exclude)*.key",
                )
                if not diff.strip():
                    raise ValueError("没有可审查的已跟踪文件变更")
                review = await runtime.workflow.run(
                    session_id=session.session_id,
                    name="review-changes",
                    arguments={"diff": diff, "objective": arguments.prompt},
                )
                print(json.dumps(review["result"], ensure_ascii=False, indent=2))
                return 0
            session.read_only = mode == "read"
            result = await settle_deferred(runtime, session, await session.submit(arguments.prompt))
            print_result(result)
        elif arguments.command == "goal":
            session = runtime.session()
            session.goal.set(arguments.condition)
            result = await settle_deferred(
                runtime,
                session,
                await session.submit(f"实现并验证这个目标：{arguments.condition}"),
            )
            print_result(result)
        elif arguments.command == "resume":
            await interactive(runtime, arguments.session_id)
        elif arguments.command == "workflow":
            process = await asyncio.create_subprocess_exec(
                "git",
                "diff",
                cwd=workdir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await process.communicate()
            result = await runtime.workflow.run(
                session_id="cli-workflow",
                name=arguments.name,
                arguments={
                    "diff": stdout.decode("utf-8", errors="replace"),
                    "objective": "审查当前工作区变更",
                },
                run_id=arguments.run_id,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif arguments.command == "mcp":
            if arguments.action == "list":
                print(json.dumps(runtime.mcp.status(), ensure_ascii=False, indent=2))
            elif not arguments.name:
                raise ValueError("connect/disconnect 需要 Server 名称")
            elif arguments.action == "connect":
                print(await runtime.mcp.connect(arguments.name))
            else:
                print(await runtime.mcp.disconnect(arguments.name))
        return 0
    finally:
        await runtime.close()


def main(argv: list[str] | None = None) -> None:
    arguments = parser().parse_args(argv)
    try:
        raise SystemExit(asyncio.run(run_command(arguments)))
    except (ValueError, RuntimeError) as error:
        raise SystemExit(f"error: {error}") from error


if __name__ == "__main__":
    main()
