from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from s18_coding_agent.collaboration import MessageBus, TeamManager, WorktreeService
from s18_coding_agent.context.memory import MemoryService
from s18_coding_agent.context.skills import SkillLoader
from s18_coding_agent.core.events import EventBus, RuntimeEvent, safe_event_value
from s18_coding_agent.execution.scheduler import CronScheduler
from s18_coding_agent.hooks import HookManager
from s18_coding_agent.persistence import Database, StateStore
from s18_coding_agent.planning import TaskService, TodoService
from s18_coding_agent.providers import FakeModelProvider, ModelResponse
from s18_coding_agent.security import PermissionAction, PermissionEngine
from s18_coding_agent.tools import (
    ShellRunner,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    register_filesystem_tools,
    register_git_tools,
    register_shell_tool,
)
from s18_coding_agent.tools.base import object_schema


async def make_store(path: Path) -> StateStore:
    store = StateStore(Database(path / "state.db"))
    await store.initialize()
    return store


@pytest.mark.asyncio
async def test_filesystem_shell_git_and_registry_boundaries(tmp_path: Path) -> None:
    registry = ToolRegistry()
    register_filesystem_tools(registry)
    runner = ShellRunner(timeout=1)
    register_shell_tool(registry, runner)
    register_git_tools(registry)
    context = ToolContext("session", "lead", tmp_path)

    written = await registry.execute(
        "write_file", context, {"path": "src/demo.py", "content": "answer = 41\n"}
    )
    assert "已写入" in written
    assert "answer = 41" in await registry.execute("read_file", context, {"path": "src/demo.py"})
    assert "替换 1 处" in await registry.execute(
        "edit_file",
        context,
        {
            "path": "src/demo.py",
            "old_text": "41",
            "new_text": "42",
            "expected_replacements": 1,
        },
    )
    assert "src/demo.py" in await registry.execute("glob", context, {"pattern": "**/*.py"})
    assert "answer = 42" in await registry.execute(
        "grep", context, {"pattern": "answer", "glob": "**/*.py"}
    )
    assert "路径越过工作区" in await registry.execute("read_file", context, {"path": "../outside"})
    assert "期望匹配" in await registry.execute(
        "edit_file",
        context,
        {"path": "src/demo.py", "old_text": "missing", "new_text": "x"},
    )
    assert "缺少字段 path" in await registry.execute("read_file", context, {})
    assert "包含未声明字段" in await registry.execute(
        "read_file", context, {"path": "src/demo.py", "unexpected": True}
    )
    assert "小于最小值" in await registry.execute(
        "read_file", context, {"path": "src/demo.py", "offset": 0}
    )

    command = await runner.run("printf shell-ok", context=context)
    assert command.exit_code == 0
    assert "shell-ok" in command.render()
    timed_out = await runner.run("sleep 1", context=context, timeout_seconds=0.01)
    assert timed_out.timed_out

    process = await asyncio.create_subprocess_exec("git", "init", cwd=tmp_path)
    assert await process.wait() == 0
    process = await asyncio.create_subprocess_exec("git", "add", ".", cwd=tmp_path)
    assert await process.wait() == 0
    process = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        "user.name=Harness Test",
        "-c",
        "user.email=harness@example.invalid",
        "commit",
        "-m",
        "initial",
        cwd=tmp_path,
        stdout=asyncio.subprocess.DEVNULL,
    )
    assert await process.wait() == 0
    assert "exit_code=0" in await registry.execute("git_status", context, {})
    assert "exit_code=0" in await registry.execute(
        "git_diff", context, {"path": "src/demo.py", "staged": False}
    )
    assert "exit_code=0" in await registry.execute("git_log", context, {"limit": 1})

    assert "未知工具" in await registry.execute("missing", context, {})
    registry.register(ToolSpec("broken", "失败", object_schema({}), lambda _c, _a: 1 / 0))
    assert "ZeroDivisionError" in await registry.execute("broken", context, {})
    with pytest.raises(ValueError, match="已注册"):
        registry.register(ToolSpec("broken", "重复", object_schema({}), lambda _c, _a: ""))
    registry.unregister_source("builtin")
    assert registry.names() == []
    await runner.stop_all()


@pytest.mark.asyncio
async def test_todo_task_and_repository_crud(tmp_path: Path) -> None:
    store = await make_store(tmp_path)
    todos = TodoService(store)
    rendered = await todos.update(
        "s1",
        [
            {"content": "实现", "status": "in_progress"},
            {"content": "验证", "status": "pending"},
        ],
    )
    assert "(0/2 completed)" in rendered
    assert len(await store.list_todos("s1")) == 2
    with pytest.raises(ValueError, match="最多"):
        await todos.update(
            "s1",
            [
                {"content": "a", "status": "in_progress"},
                {"content": "b", "status": "in_progress"},
            ],
        )
    with pytest.raises(ValueError, match="无效"):
        await todos.update("s1", [{"content": "", "status": "pending"}])

    service = TaskService(store)
    first = await store.create_task("实现", "核心")
    second = await store.create_task("测试")
    await store.add_task_dependencies(second["id"], [first["id"]])
    assert [task["id"] for task in await service.ready_tasks()] == [first["id"]]
    with pytest.raises(ValueError, match="形成环"):
        await store.add_task_dependencies(first["id"], [second["id"]])
    with pytest.raises(ValueError, match="自身"):
        await store.add_task_dependencies(second["id"], [second["id"]])
    with pytest.raises(ValueError, match="不存在"):
        await store.add_task_dependencies(second["id"], ["missing"])
    claimed = await store.claim_task(first["id"], "worker")
    assert claimed["owner"] == "worker"
    with pytest.raises(ValueError, match="owner"):
        await store.complete_task(first["id"], "other")
    await store.complete_task(first["id"], "worker")
    await store.set_task_worktree(second["id"], "/tmp/example")
    assert (await store.get_task(second["id"]))["worktree"] == "/tmp/example"  # type: ignore[index]
    with pytest.raises(ValueError, match="不存在"):
        await store.set_task_worktree("missing", None)

    registry = ToolRegistry()
    service.register_tools(registry)
    todos.register_tool(registry)
    context = ToolContext("s2", "agent", tmp_path)
    created = json.loads(await registry.execute("create_task", context, {"subject": "文档"}))
    assert (
        json.loads(await registry.execute("get_task", context, {"task_id": created["id"]}))[
            "subject"
        ]
        == "文档"
    )
    assert "文档" in await registry.execute("list_tasks", context, {})
    assert "[x] 完成" in await registry.execute(
        "todo_write",
        context,
        {"todos": [{"content": "完成", "status": "completed"}]},
    )


@pytest.mark.asyncio
async def test_memory_skill_hooks_events_and_mailbox(tmp_path: Path) -> None:
    store = await make_store(tmp_path)
    provider = FakeModelProvider(
        [
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "memories": [
                                    {
                                        "name": "测试命令",
                                        "kind": "project",
                                        "description": "稳定命令",
                                        "body": "使用 pytest -q",
                                    },
                                    {"name": "坏记录", "kind": "temporary"},
                                ]
                            },
                            ensure_ascii=False,
                        ),
                    }
                ]
            )
        ]
    )
    memory = MemoryService(store, provider, "fake")
    assert await memory.extract_after_turn([{"role": "user", "content": "记住测试命令"}]) == 1
    assert "pytest -q" in await memory.recall([{"role": "user", "content": "测试命令是什么"}])
    assert "已保存记忆" in await memory.remember("语言", "user", "回答语言", "只用中文")
    with pytest.raises(ValueError, match="无效"):
        await memory.remember("临时", "temporary", "x", "y")
    assert await MemoryService(store, FakeModelProvider(), "fake").extract_after_turn([]) == 0

    skill_dir = tmp_path / "skills" / "review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: review\ndescription: 审查代码\n---\n\n# 步骤\n",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path / "skills")
    assert "review" in loader.scan()
    assert "审查代码" in loader.prompt_catalog()
    assert "# 步骤" in loader.load("review")
    with pytest.raises(ValueError, match="未知技能"):
        loader.load("missing")

    hooks = HookManager()
    hooks.register("PreToolUse", lambda *_args: None)

    async def block(*_args: object) -> str:
        return "策略拒绝"

    hooks.register("PreToolUse", block)
    assert await hooks.first_block("PreToolUse") == "策略拒绝"

    bus = EventBus(store)
    received: list[str] = []

    async def observe(event: RuntimeEvent) -> None:
        received.append(event.name)

    bus.subscribe("*", observe)
    await bus.publish(RuntimeEvent("demo", "session", {"api_key": "secret"}))
    assert received == ["demo"]
    assert (await store.list_events("session"))[0]["name"] == "demo"
    assert safe_event_value({"api_key": "secret", "large": "x" * 5000})["api_key"] == "***"

    message_id = await store.send_message("lead", "worker", "result", {"ok": True}, "req-1")
    assert message_id > 0
    messages = await store.receive_messages("lead")
    assert messages[0]["payload"] == {"ok": True}
    assert await store.receive_messages("lead") == []


@pytest.mark.asyncio
async def test_cron_scheduler_persists_deduplicates_and_exposes_tools(tmp_path: Path) -> None:
    store = await make_store(tmp_path)
    scheduler = CronScheduler(store, EventBus(store), poll_seconds=60)
    job = await scheduler.schedule("15 10 * * 2", "运行周二检查")
    moment = datetime(2026, 9, 8, 10, 15)
    assert await scheduler.tick(moment) == 1
    assert await scheduler.tick(moment) == 0
    assert scheduler.collect()[0]["id"] == job["id"]
    assert scheduler.collect() == []

    registry = ToolRegistry()
    scheduler.register_tools(registry)
    context = ToolContext("session", "lead", tmp_path)
    created = await registry.execute(
        "schedule_cron", context, {"cron": "0 9 * * 1-5", "prompt": "日报"}
    )
    assert "已创建" in created
    assert "日报" in await registry.execute("list_crons", context, {})
    assert "已取消" in await registry.execute("cancel_cron", context, {"job_id": job["id"]})
    assert "未找到任务" in await registry.execute("cancel_cron", context, {"job_id": "missing"})
    with pytest.raises(ValueError, match="不能为空"):
        await scheduler.schedule("* * * * *", "  ")
    scheduler.start()
    await scheduler.stop()


@pytest.mark.asyncio
async def test_permission_authorization_records_user_choice(tmp_path: Path) -> None:
    approvals: list[str] = []

    async def approve(tool: str, _arguments: dict, _reason: str) -> bool:
        approvals.append(tool)
        return True

    registry = ToolRegistry()
    register_shell_tool(registry, ShellRunner())
    shell = registry.get("bash")
    assert shell is not None
    context = ToolContext("session", "lead", tmp_path)
    engine = PermissionEngine(tmp_path, approve)
    assert (await engine.authorize(shell, {"command": "make deploy"}, context)).action is (
        PermissionAction.ALLOW
    )
    assert approvals == ["bash"]

    denied = PermissionEngine(tmp_path, approve, mode="deny")
    assert (await denied.authorize(shell, {"command": "make deploy"}, context)).action is (
        PermissionAction.DENY
    )
    outside = ToolContext("session", "lead", tmp_path.parent)
    assert engine.evaluate(shell, {"command": "pwd"}, outside).action is PermissionAction.DENY
    assert engine.evaluate(shell, {"command": ""}, context).action is PermissionAction.DENY
    assert engine.evaluate(shell, {"command": "'"}, context).action is PermissionAction.ASK
    assert (
        engine.evaluate(shell, {"command": "git status; curl example.com"}, context).action
        is PermissionAction.ASK
    )
    assert engine.evaluate(shell, {"command": "python -c pass"}, context).action is (
        PermissionAction.ASK
    )
    assert engine.evaluate(shell, {"command": "git branch new"}, context).action is (
        PermissionAction.ASK
    )


async def run_process(*args: str, cwd: Path) -> int:
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return await process.wait()


@pytest.mark.asyncio
async def test_worktree_lifecycle_is_task_bound_and_dirty_safe(tmp_path: Path) -> None:
    assert await run_process("git", "init", cwd=tmp_path) == 0
    await asyncio.to_thread((tmp_path / "README.md").write_text, "baseline\n", encoding="utf-8")
    assert await run_process("git", "add", ".", cwd=tmp_path) == 0
    assert (
        await run_process(
            "git",
            "-c",
            "user.name=Harness Test",
            "-c",
            "user.email=harness@example.invalid",
            "commit",
            "-m",
            "initial",
            cwd=tmp_path,
        )
        == 0
    )

    store = await make_store(tmp_path / ".state")
    task = await store.create_task("隔离修改")
    service = WorktreeService(tmp_path, tmp_path / ".coding-agent", store)
    with pytest.raises(ValueError, match="安全 slug"):
        service.path_for("../escape")
    with pytest.raises(ValueError, match="不存在"):
        await service.create("missing", "missing")

    worktree = await service.create("feature", task["id"])
    assert worktree.is_dir()
    assert await service.task_workdir(task["id"]) == worktree
    with pytest.raises(ValueError, match="已存在"):
        await service.create("feature", task["id"])

    await asyncio.to_thread((worktree / "dirty.txt").write_text, "change", encoding="utf-8")
    with pytest.raises(ValueError, match="未提交变更"):
        await service.remove("feature")
    assert "已移除" in await service.remove("feature", discard_changes=True)
    with pytest.raises(ValueError, match="不存在"):
        await service.remove("feature")
    assert await service.task_workdir(task["id"]) == tmp_path

    recreated = await service.create("feature", task["id"])
    assert recreated.is_dir()
    assert "已移除" in await service.remove("feature")

    registry = ToolRegistry()
    service.register_tools(registry)
    assert {"create_worktree", "remove_worktree"} <= set(registry.names())


@pytest.mark.asyncio
async def test_team_plan_protocol_work_result_and_shutdown(tmp_path: Path) -> None:
    store = await make_store(tmp_path)
    bus = MessageBus(store)
    task_service = TaskService(store)
    worktrees = WorktreeService(tmp_path, tmp_path / ".coding-agent", store)
    worker_calls: list[str] = []

    async def worker(_name: str, prompt: str, _workdir: Path) -> str:
        worker_calls.append(prompt)
        return "执行计划" if "只分析任务" in prompt else "工作完成"

    manager = TeamManager(store, task_service, worktrees, bus, EventBus(store), worker)
    with pytest.raises(ValueError, match="安全标识符"):
        await manager.spawn("../bad", "reviewer", "检查")
    assert "已启动" in await manager.spawn("reviewer", "审查者", "检查变更")
    with pytest.raises(ValueError, match="已经存在"):
        await manager.spawn("reviewer", "审查者", "重复")

    proposal: dict | None = None
    for _ in range(50):
        messages = await bus.receive("lead")
        proposal = next(
            (item for item in messages if item["message_type"] == "plan_proposal"),
            None,
        )
        if proposal:
            break
        await asyncio.sleep(0.01)
    assert proposal is not None
    assert await manager.review_plan(proposal["request_id"], True, "批准执行") == "计划已批准"
    with pytest.raises(ValueError, match="不存在或已处理"):
        await manager.review_plan(proposal["request_id"], True)

    result: dict | None = None
    for _ in range(50):
        messages = await bus.receive("lead")
        result = next((item for item in messages if item["message_type"] == "result"), None)
        if result:
            break
        await asyncio.sleep(0.01)
    assert result is not None
    assert result["payload"]["result"] == "工作完成"
    assert len(worker_calls) == 2
    assert "已停止" in await manager.shutdown("reviewer")
    with pytest.raises(ValueError, match="不存在"):
        await manager.shutdown("reviewer")

    registry = ToolRegistry()
    manager.register_tools(registry)
    assert {
        "spawn_teammate",
        "list_teammates",
        "review_plan",
        "send_message",
        "shutdown_teammate",
    } <= set(registry.names())
    await manager.stop_all()
