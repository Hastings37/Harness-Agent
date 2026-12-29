"""Offline, deterministic fault injection through the Web API and real Worker."""

from __future__ import annotations

import asyncio
import json
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx

from s18_coding_agent.collaboration.crew import active_role
from s18_coding_agent.providers import ModelResponse

from .api import create_app
from .config import WorkbenchSettings
from .git import git, tool_environment
from .provider import demo_provider
from .worker import Worker

CASES = ("clean", "repairable", "persistent", "stale")
MODES = ("auto", "team", "adaptive")
COMMAND = "python -m pytest -q"
TEST = "from calculator import add\ndef test_add():\n    assert add(2,3)==5\n"
PROMPT = "修复加法并运行测试。只修改 calculator.py，保留已有测试。"


def _message(body: str) -> ModelResponse:
    return ModelResponse([{"type": "text", "text": body}])


def _tool(i: int, name: str, **args) -> ModelResponse:
    return ModelResponse([{"type": "tool_use", "id": f"step-{i}", "name": name, "input": args}])


class Scenario:
    """Every mode shares the same first attempt. A second is available only upon replan."""

    def __init__(self, case: str):
        self.case = case
        self.base = demo_provider("code")
        self.replanned = False
        self.actions = self.attempt(False)

    def attempt(self, retry: bool) -> list[ModelResponse]:
        success = self.case == "clean" or (
            self.case == "stale" or (retry and self.case == "repairable")
        )
        # Make the retry a different file length so timestamp-based .pyc files cannot match.
        expression = ("a + b" if retry else "a+b") if success else "a*b"
        start = 10 if retry else 0
        actions = [
            _tool(
                start,
                "write_file",
                path="calculator.py",
                content="def add(a,b): return " + expression + "\n",
            ),
            _tool(start + 1, "bash", command=COMMAND, timeout=30),
        ]
        if self.case == "stale" and not retry:
            actions.append(
                _tool(2, "write_file", path="calculator.py", content="def add(a,b): return a-b\n")
            )
        return [*actions, _message("已修复并通过测试。")]

    async def complete(self, **kwargs) -> ModelResponse:
        role = active_role.get()
        if role == "lead":
            if not kwargs.get("tools"):
                return _message('{"memories":[]}')
            return self.actions.pop(0)
        if role == "reflector":
            if self.replanned:
                raise RuntimeError("Unexpected second replanning")
            self.replanned = True
            self.actions = self.attempt(True)
            return _message(
                '{"cause":"test","jobs":[{"focus":"failure","needs":[]},{"focus":"boundary","needs":["failure"]}]}'
            )
        if role == "verifier" and len(kwargs["messages"]) == 1:
            return _tool(20, "read_file", path="calculator.py")
        return await self.base.complete(**kwargs)


def _probe(workspace: Path) -> bool:
    if (workspace / "test_calculator.py").read_text() != TEST:
        return False
    # Fresh process, no import cache or access to the app's environment.
    code = (workspace / "calculator.py").read_text()
    probe = "for a,b in [(2,3),(-2,3),(0,0),(4,-5)]:\n    assert add(a,b)==a+b\n"
    return (
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", code + "\n" + probe],
            cwd=workspace,
            env=tool_environment(),
            capture_output=True,
            timeout=10,
        ).returncode
        == 0
    )


async def trial(parent: Path, case: str, mode: str) -> dict:
    trial_dir = parent / case / mode
    root = trial_dir / "repo"
    root.mkdir(parents=True)
    (root / "calculator.py").write_text("def add(a,b): return a-b\n")
    (root / "test_calculator.py").write_text(TEST)
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    await git(root, "init", "-b", "main")
    await git(root, "add", ".")
    await git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@localhost",
        "commit",
        "-m",
        "fixture",
    )
    settings = WorkbenchSettings(
        database_url=f"sqlite+aiosqlite:///{trial_dir / 'wb.db'}",
        redis_url="redis://127.0.0.1:1/0",
        access_token=secrets.token_hex(24),
        data_dir=trial_dir / "state",
        repo_roots=(root,),
        demo=True,
    )
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://offline/api/",
            headers={"Authorization": "Bearer " + settings.access_token},
        ) as client,
    ):
        repo = app.state.repository
        await repo.db.create_test_schema()
        worker = Worker(settings, repo.db, repo.cache)

        async def post(endpoint: str, **data):
            reply = await client.post(endpoint, json=data)
            reply.raise_for_status()
            return reply.json()

        project = await post("projects", name="Fixture", path=str(root))
        session = await post(f"projects/{project['id']}/sessions", title=case)
        start = time.monotonic()
        run = await post(f"sessions/{session['id']}/runs", mode=mode, prompt=PROMPT)
        url = f"runs/{run['id']}"
        scenario = Scenario(case)
        with patch("s18_coding_agent.workbench.worker.demo_provider", return_value=scenario):
            task = asyncio.create_task(worker.supervise(await repo.claim(worker.id, 45)))
            try:
                async with asyncio.timeout(40):
                    while not task.done():
                        for item in (await client.get(url + "/approvals")).json():
                            if item["status"] == "pending":
                                if item["arguments"]["command"] != COMMAND:
                                    raise RuntimeError("Unexpected command")
                                await post("approvals/" + item["id"], approved=True)
                        await asyncio.sleep(0.05)
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        elapsed = round(1000 * (time.monotonic() - start))
        detail = (await client.get(url)).json()
        if detail["status"] not in {"succeeded", "incomplete"}:
            raise RuntimeError(f"Unexpected trial outcome {case} {mode} {detail['status']}")
        events = await repo.events(run["id"])
        outcomes = [
            "1 passed" in e["data"]["output"]
            for e in events
            if e["name"] == "tool_finished" and e["data"]["tool"] == "bash"
        ]
        if not outcomes or outcomes[0] != (case in {"clean", "stale"}):
            raise RuntimeError("Initial controlled pytest outcome was not reproduced")
        correct = await asyncio.to_thread(_probe, settings.data_dir / "worktrees" / session["id"])
        return dict(
            case=case,
            mode=mode,
            status=detail["status"],
            probe=correct,
            false_success=not correct and detail["status"] == "succeeded",
            scripted_calls=detail["usage"]["calls"],
            test_passes=outcomes,
            replanned=scenario.replanned,
            ms=elapsed,
        )


async def evaluate() -> dict:
    with tempfile.TemporaryDirectory(prefix="harness-compare-") as tmp:
        trials = [await trial(Path(tmp), case, mode) for case in CASES for mode in MODES]
    summary = {}
    for mode in MODES:
        rows = [row for row in trials if row["mode"] == mode]
        summary[mode] = dict(
            trials=len(rows),
            correct=sum(r["probe"] for r in rows),
            false_success=sum(r["false_success"] for r in rows),
            scripted_calls=sum(r["scripted_calls"] for r in rows),
            elapsed_ms=sum(r["ms"] for r in rows),
        )
    return {"kind": "controlled-offline-fault-injection", "summary": summary, "trials": trials}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(evaluate()), indent=2))
