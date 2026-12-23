"""真实 Flash 小样本验收，仅操作新建的受控仓库，不把演示冒充模型评测。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import replace
from pathlib import Path

import httpx

from s18_coding_agent.tools import ShellRunner, ToolContext

from .api import create_app
from .config import WorkbenchSettings
from .git import git, tool_environment
from .worker import Worker


async def evaluate() -> dict:
    settings = replace(
        WorkbenchSettings.from_env(),
        demo=False,
        max_turns=16,
        token_budget=100_000,
        run_timeout=240,
    )
    if not settings.api_key:
        raise ValueError("真实评测需要配置 DEEPSEEK_API_KEY")
    root = settings.data_dir / f"eval-repository-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    (root / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
    )
    test_source = (
        "from calculator import add\n\ndef test_add():\n"
        "    assert add(2, 3) == 5\n    assert add(-2, 3) == 1\n"
        "    assert add(0, 0) == 0\n    assert add(4, -5) == -1\n"
    )
    (root / "test_calculator.py").write_text(test_source, encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    await git(root, "init", "-b", "main")
    await git(root, "add", ".")
    await git(
        root,
        "-c",
        "user.name=Workbench Eval",
        "-c",
        "user.email=eval@localhost",
        "commit",
        "-m",
        "Initialize controlled bugfix fixture",
    )
    app = create_app(settings)
    report = {
        "model": settings.model,
        "kind": "live-smoke",
        "sample_size": 3,
        "started_at": time.time(),
        "results": [],
    }
    async with app.router.lifespan_context(app):
        repo = app.state.repository
        worker = Worker(settings, repo.db, repo.cache)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://eval",
            headers={"Authorization": f"Bearer {settings.access_token}"},
            timeout=20,
        ) as client:
            response = await client.post(
                "/api/projects",
                json={
                    "name": "Flash 真实验收仓库",
                    "path": str(root),
                    "description": "受控缺陷修复与审查验收，包含真实模型调用与测试证据。",
                },
            )
            response.raise_for_status()
            project = response.json()
            session = (
                await client.post(
                    f"/api/projects/{project['id']}/sessions",
                    json={"title": "Flash：阅读、修复与审查"},
                )
            ).json()
            tasks = [
                (
                    "read",
                    "只读检查 calculator.py 和 test_calculator.py。"
                    "解释 add 的实现与测试预期是否一致，引用文件路径。不要执行 Shell 或修改文件。",
                    "",
                ),
                (
                    "code",
                    "修复 calculator.py 中 add 函数的错误，使现有 test_calculator.py 测试通过。"
                    "不要修改测试。执行 python -m pytest -q 验证，"
                    "报告退出码与修改文件。不需要额外文档。",
                    "add 正确完成整数加法，现有测试通过，测试文件未被修改。",
                ),
                ("review", "审查当前修复的正确性、安全边界与测试覆盖，报告是否存在阻断问题。", ""),
            ]
            for mode, prompt, goal in tasks:
                response = await client.post(
                    f"/api/sessions/{session['id']}/runs",
                    json={"mode": mode, "prompt": prompt, "goal": goal},
                )
                response.raise_for_status()
                run = response.json()
                claimed = await repo.claim(worker.id, settings.lease_seconds)
                if claimed is None or claimed["id"] != run["id"]:
                    raise RuntimeError("评测时请停止其他 Worker，避免受控运行被其他进程认领")
                started = time.monotonic()
                execution = asyncio.create_task(worker.supervise(claimed))
                try:
                    while not execution.done():
                        approvals = (await client.get(f"/api/runs/{run['id']}/approvals")).json()
                        for approval in approvals:
                            if approval["status"] == "pending":
                                command = approval["arguments"].get("command", "")
                                allowed = command in {
                                    "python -m pytest -q",
                                    "python3 -m pytest -q",
                                    "pytest -q",
                                }
                                await client.post(
                                    f"/api/approvals/{approval['id']}", json={"approved": allowed}
                                )
                        await asyncio.sleep(0.3)
                    await execution
                finally:
                    if not execution.done():
                        execution.cancel()
                        await asyncio.gather(execution, return_exceptions=True)
                result = (await client.get(f"/api/runs/{run['id']}")).json()
                data = {
                    "mode": mode,
                    "run_id": run["id"],
                    "status": result["status"],
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                    "usage": result["usage"],
                    "error": result["error"],
                }
                workspace = Path(
                    (await client.get(f"/api/sessions/{session['id']}")).json()["workspace"]
                )
                if mode == "read":
                    data["passed"] = (
                        result["status"] == "succeeded"
                        and "calculator.py" in result["summary"]
                        and not result["files"]
                    )
                elif mode == "code":
                    shell = ShellRunner(30)
                    shell.environment = tool_environment()
                    verified = await shell.run(
                        "python -m pytest -q",
                        context=ToolContext(session["id"], "evaluator", workspace),
                    )
                    unchanged = (workspace / "test_calculator.py").read_text() == test_source
                    source_untouched = (
                        (root / "calculator.py").read_text().endswith("return a - b\n")
                    )
                    data.update(
                        test_exit_code=verified.exit_code,
                        tests_unchanged=unchanged,
                        source_untouched=source_untouched,
                    )
                    data["passed"] = (
                        result["status"] == "succeeded"
                        and verified.exit_code == 0
                        and unchanged
                        and source_untouched
                    )
                else:
                    events = await repo.events(run["id"], limit=1000)
                    branches = sum(event["name"] == "workflow_step_completed" for event in events)
                    data["completed_workflow_steps"] = branches
                    data["passed"] = result["status"] == "succeeded" and branches == 4
                report["results"].append(data)
                print(json.dumps(data, ensure_ascii=False), flush=True)
    report["finished_at"] = time.time()
    directory = settings.data_dir / "evals"
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / f"flash-{int(time.time())}.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"评测记录：{output}")
    return report
