from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from s18_coding_agent.core.events import safe_event_value
from s18_coding_agent.persistence.postgres import PostgresDatabase
from s18_coding_agent.providers import FakeModelProvider, ModelResponse
from s18_coding_agent.providers.deepseek import DeepSeekProvider
from s18_coding_agent.tools import ShellRunner, ToolContext
from s18_coding_agent.workbench.api import create_app
from s18_coding_agent.workbench.config import WorkbenchSettings
from s18_coding_agent.workbench.git import git, tool_environment
from s18_coding_agent.workbench.models import Project, Run, Session
from s18_coding_agent.workbench.provider import BudgetExceeded, MeteredProvider
from s18_coding_agent.workbench.worker import Worker


@pytest.fixture
async def harness(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "calculator.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_calculator.py").write_text(
        "from calculator import add\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    await git(root, "init", "-b", "main")
    await git(root, "add", ".")
    await git(
        root, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "fixture"
    )
    settings = WorkbenchSettings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'workbench.db'}",
        redis_url="redis://127.0.0.1:1/0",
        access_token="test-owner-token-with-32-characters",
        data_dir=tmp_path / "data",
        repo_roots=(tmp_path,),
        demo=True,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        repo = app.state.repository
        await repo.db.create_test_schema()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {settings.access_token}"},
        ) as client:
            project = (
                await client.post("/api/projects", json={"name": "Fixture", "path": str(root)})
            ).json()
            session = (
                await client.post(
                    f"/api/projects/{project['id']}/sessions", json={"title": "测试会话"}
                )
            ).json()
            yield SimpleNamespace(
                client=client,
                repo=repo,
                settings=settings,
                root=root,
                app=app,
                project=project,
                session=session,
            )


async def submit(harness, **values):
    response = await harness.client.post(
        f"/api/sessions/{harness.session['id']}/runs", json={"prompt": "检查项目", **values}
    )
    assert response.status_code == 202, response.text
    return response.json()


async def test_api_auth_scope_crud_and_secret_free_settings(harness):
    client = harness.client
    assert (await client.get("/api/projects", headers={"Authorization": ""})).status_code == 401
    assert (
        await client.post("/api/projects", json={"name": "outside", "path": "/etc"})
    ).status_code == 403
    assert (
        await client.post("/api/projects", json={"name": "dup", "path": str(harness.root)})
    ).status_code == 409
    response = await client.patch(
        f"/api/projects/{harness.project['id']}", json={"name": "Renamed", "description": "演示"}
    )
    assert response.json()["name"] == "Renamed"
    assert (await client.delete(f"/api/projects/{harness.project['id']}")).status_code == 409
    info = (await client.get("/api/settings")).json()
    assert "api_key" not in info and "access_token" not in info
    assert info["demo"] is True
    assert (await client.get("/api/health")).json()["redis"] == "degraded"
    assert "X-Request-ID" in response.headers
    assert response.headers["Cache-Control"] == "no-store"


async def test_run_idempotency_session_exclusivity_and_queued_cancel(harness):
    path = f"/api/sessions/{harness.session['id']}/runs"
    first = await harness.client.post(
        path, json={"prompt": "read"}, headers={"Idempotency-Key": "request-1"}
    )
    again = await harness.client.post(
        path, json={"prompt": "read"}, headers={"Idempotency-Key": "request-1"}
    )
    assert first.json()["id"] == again.json()["id"]
    assert (
        await harness.client.post(
            path, json={"prompt": "different"}, headers={"Idempotency-Key": "request-1"}
        )
    ).status_code == 409
    assert (await harness.client.post(path, json={"prompt": "overlap"})).status_code == 409
    run_id = first.json()["id"]
    assert (await harness.client.post(f"/api/runs/{run_id}/cancel")).status_code == 200
    assert (await harness.client.get(f"/api/runs/{run_id}")).json()["status"] == "cancelled"
    assert await harness.repo.claim("worker", 45) is None
    await submit(harness)


async def test_approval_expiry_replay_and_cancel_checks(harness):
    run = await submit(harness)
    await harness.repo.claim("owner", 45)
    approval = await harness.repo.request_approval(
        run["id"], "bash", {"command": "pytest", "api_key": "hidden"}, "test", 60
    )
    values = (await harness.client.get(f"/api/runs/{run['id']}/approvals")).json()
    assert values[0]["arguments"]["api_key"] == "***"
    url = f"/api/approvals/{approval}"
    assert (await harness.client.post(url, json={"approved": True})).status_code == 200
    assert (await harness.client.post(url, json={"approved": False})).status_code == 409
    assert await harness.repo.wait_approval(approval) is True
    expired = await harness.repo.request_approval(run["id"], "bash", {}, "expired", -1)
    assert await harness.repo.wait_approval(expired) is False
    assert (
        await harness.client.post(f"/api/approvals/{expired}", json={"approved": True})
    ).status_code == 409
    pending = await harness.repo.request_approval(run["id"], "bash", {}, "cancel", 60)
    await harness.client.post(f"/api/runs/{run['id']}/cancel")
    assert (
        await harness.client.post(f"/api/approvals/{pending}", json={"approved": True})
    ).status_code == 409


async def test_expired_worker_marks_interrupted_without_replay(harness):
    run = await submit(harness)
    claimed = await harness.repo.claim("old", 45)
    assert claimed["id"] == run["id"]
    assert await harness.repo.claim("second", 45) is None
    assert not await harness.repo.heartbeat(run["id"], "wrong", 45)
    approval = await harness.repo.request_approval(run["id"], "bash", {}, "stale", 60)
    async with harness.repo.db.sessions.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run["id"]).values(lease_until=time.time() - 5)
        )
    assert await harness.repo.recover_expired() == 1
    assert not await harness.repo.finish(run["id"], "old", "succeeded")
    assert not await harness.repo.heartbeat(run["id"], "old", 45)
    assert await harness.repo.wait_approval(approval) is False
    assert await harness.repo.claim("new", 45) is None
    assert (await harness.client.get(f"/api/runs/{run['id']}")).json()["status"] == "interrupted"


async def test_real_worker_worktree_approval_patch_and_event_replay(harness):
    run = await submit(harness, mode="code")
    worker = Worker(harness.settings, harness.repo.db, harness.repo.cache)
    claimed = await harness.repo.claim(worker.id, 45)
    execution = asyncio.create_task(worker.supervise(claimed))
    try:
        for _ in range(150):
            values = (await harness.client.get(f"/api/runs/{run['id']}/approvals")).json()
            if values:
                break
            await asyncio.sleep(0.05)
        assert values, "Worker did not reach approval"
        assert values[0]["arguments"]["command"] == "python -m pytest -q"
        await harness.client.post(f"/api/approvals/{values[0]['id']}", json={"approved": True})
        await asyncio.wait_for(execution, 20)
        result = (await harness.client.get(f"/api/runs/{run['id']}")).json()
        assert result["status"] == "succeeded", result
        assert "WORKBENCH_DEMO.md" in result["diff"]
        assert not (harness.root / "WORKBENCH_DEMO.md").exists()
        workspace = (await harness.client.get(f"/api/sessions/{harness.session['id']}")).json()[
            "workspace"
        ]
        assert (Path(workspace) / "WORKBENCH_DEMO.md").exists()
        assert result["usage"]["calls"] >= 4
        events = (await harness.client.get(f"/api/runs/{run['id']}/events")).json()
        shell = [
            event
            for event in events
            if event["name"] == "tool_finished" and event["data"]["tool"] == "bash"
        ]
        assert "1 passed" in shell[0]["data"]["output"]
        cursor = events[-3]["id"]
        stream = await harness.client.get(f"/api/runs/{run['id']}/stream?after={cursor}")
        assert "event: done" in stream.text
        assert f"id: {events[-1]['id']}" in stream.text
        assert f"id: {events[0]['id']}\n" not in stream.text
        assert (
            (await harness.client.get(f"/api/runs/{run['id']}/patch"))
            .headers["content-type"]
            .startswith("text/x-diff")
        )
        stats = (await harness.client.get("/api/stats")).json()
        assert stats["runs"]["succeeded"] == 1
    finally:
        if not execution.done():
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)


async def test_readonly_guard_blocks_model_write_and_goal_override(harness, monkeypatch):
    import s18_coding_agent.workbench.worker as module

    responses = [
        ModelResponse(
            [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "write_file",
                    "input": {"path": "bad.txt", "content": "bad"},
                }
            ]
        ),
        ModelResponse([{"type": "tool_use", "id": "t2", "name": "clear_goal", "input": {}}]),
        ModelResponse([{"type": "text", "text": "done"}]),
    ]
    monkeypatch.setattr(module, "demo_provider", lambda _mode: FakeModelProvider(responses))
    run = await submit(harness, mode="read")
    worker = Worker(harness.settings, harness.repo.db, harness.repo.cache)
    await worker.execute(await harness.repo.claim(worker.id, 45))
    row = (await harness.client.get(f"/api/sessions/{harness.session['id']}")).json()
    assert not (Path(row["workspace"]) / "bad.txt").exists()
    assert (await harness.client.get(f"/api/runs/{run['id']}")).json()["status"] == "succeeded"


async def test_file_preview_rejects_traversal_secrets_symlinks_and_binary(harness):
    path = f"/api/sessions/{harness.session['id']}/file"
    assert (await harness.client.get(path, params={"path": "calculator.py"})).status_code == 200
    assert (await harness.client.get(path, params={"path": "../workbench.db"})).status_code == 403
    (harness.root / ".env").write_text("SECRET=hidden")
    assert (await harness.client.get(path, params={"path": ".env"})).status_code == 403
    (harness.root / "credentials_alias").symlink_to(harness.root / ".env")
    assert (await harness.client.get(path, params={"path": "credentials_alias"})).status_code == 403
    (harness.root / "outside").symlink_to("/etc/passwd")
    assert (await harness.client.get(path, params={"path": "outside"})).status_code == 403
    (harness.root / "binary.bin").write_bytes(b"\xff\x00")
    assert (await harness.client.get(path, params={"path": "binary.bin"})).status_code == 415


async def test_cancelling_worker_keeps_worktree_and_expires_pending_approval(harness):
    run = await submit(harness)
    worker = Worker(harness.settings, harness.repo.db, harness.repo.cache)
    task = asyncio.create_task(worker.supervise(await harness.repo.claim(worker.id, 45)))
    try:
        for _ in range(150):
            approvals = (await harness.client.get(f"/api/runs/{run['id']}/approvals")).json()
            if approvals:
                break
            await asyncio.sleep(0.05)
        assert approvals
        await harness.client.post(f"/api/runs/{run['id']}/cancel")
        await asyncio.wait_for(task, 10)
        assert (await harness.client.get(f"/api/runs/{run['id']}")).json()["status"] == "cancelled"
        assert (await harness.client.get(f"/api/runs/{run['id']}/approvals")).json()[0][
            "status"
        ] == "expired"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_shell_cancel_terminates_child_process_group(tmp_path):
    runner = ShellRunner()
    pid_file = tmp_path / "pid"
    task = asyncio.create_task(
        runner.run(
            f"{sys.executable} -c 'import os,time; "
            'open("pid","w").write(str(os.getpid())); time.sleep(100)\'',
            context=ToolContext("session", "lead", tmp_path),
        )
    )
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.02)
    pid = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        if Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z":
            break
        await asyncio.sleep(0.02)
    else:
        os.kill(pid, signal.SIGKILL)
        pytest.fail("child survived cancellation")


def test_secrets_scrubbed_but_numeric_usage_preserved(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "secret-dsn")
    values = tool_environment()
    assert "DEEPSEEK_API_KEY" not in values and "WORKBENCH_DATABASE_URL" not in values
    assert safe_event_value({"input_tokens": 30, "api_token": "secret"}) == {
        "input_tokens": 30,
        "api_token": "***",
    }
    with pytest.raises(ValueError):
        PostgresDatabase("postgresql://localhost/db", 'bad"; DROP SCHEMA public')


async def test_path_policy_also_applies_to_grep_glob_and_symlink_reads(tmp_path):
    from s18_coding_agent.tools import ToolRegistry, register_filesystem_tools
    from s18_coding_agent.workbench.git import visible_path

    (tmp_path / ".env").write_text("SECRET_CONTENT=private")
    (tmp_path / "alias").symlink_to(tmp_path / ".env")
    (tmp_path / "code.py").write_text("PUBLIC_CONTENT=1")
    context = ToolContext("s", "lead", tmp_path, {"path_filter": visible_path})
    registry = ToolRegistry()
    register_filesystem_tools(registry)
    assert (await registry.execute("read_file", context, {"path": "alias"})).startswith("Error:")
    output = await registry.execute("grep", context, {"pattern": "CONTENT"})
    assert "PUBLIC_CONTENT" in output and "SECRET_CONTENT" not in output
    output = await registry.execute("glob", context, {"pattern": "**/*"})
    assert "code.py" in output and "alias" not in output


async def test_provider_preserves_thinking_tool_blocks_and_meter_budget(harness):
    provider = DeepSeekProvider(api_key="test-key", thinking=True)
    blocks = [
        {"type": "thinking", "thinking": "opaque provider block", "signature": "sig"},
        {"type": "tool_use", "id": "call", "name": "read_file", "input": {"path": "a.py"}},
    ]
    response = SimpleNamespace(
        content=[SimpleNamespace(model_dump=lambda mode, b=block: b) for block in blocks],
        usage=SimpleNamespace(input_tokens=40, cache_read_input_tokens=20, output_tokens=10),
        stop_reason="tool_use",
    )
    provider.client.messages.create = AsyncMock(return_value=response)
    try:
        run = await submit(harness)
        metered = MeteredProvider(provider, harness.repo, run["id"], 70)
        result = await metered.complete(
            model="deepseek-flash", system="test", messages=[], tools=None, max_tokens=100
        )
        assert result.content == blocks
        arguments = provider.client.messages.create.call_args.kwargs
        assert arguments["thinking"] == {"type": "enabled"}
        assert arguments["max_tokens"] == 70
        assert result.input_tokens == 60
        assert result.cached_input_tokens == 20
        assert "tools" not in arguments
        with pytest.raises(BudgetExceeded):
            await metered.complete(model="deepseek-flash", messages=[], system="test")
        assert metered.usage["calls"] == 1
    finally:
        await provider.close()


async def test_resume_keeps_history_and_refuses_overlapping_run(harness):
    run = await submit(harness)
    await harness.client.post(f"/api/runs/{run['id']}/cancel")
    response = await harness.client.post(f"/api/runs/{run['id']}/resume")
    assert response.status_code == 202
    resumed = response.json()
    assert resumed["id"] != run["id"]
    assert resumed["session_id"] == run["session_id"]
    assert "先核查" in resumed["prompt"]
    assert (await harness.client.get(f"/api/runs/{run['id']}")).json()["status"] == "cancelled"
    assert (await harness.client.post(f"/api/runs/{run['id']}/resume")).status_code == 409
    assert (await harness.client.post(f"/api/runs/{resumed['id']}/resume")).status_code == 409


async def test_review_uses_four_branches_then_reuses_completed_journal(harness):
    worker = Worker(harness.settings, harness.repo.db, harness.repo.cache)
    empty = await submit(harness, mode="review")
    await worker.execute(await harness.repo.claim(worker.id, 45))
    assert (await harness.client.get(f"/api/runs/{empty['id']}")).json()["status"] == "failed"
    state, _ = await worker.prepare_workspace(harness.session["id"])
    workspace = Path(state["workspace"])
    (workspace / "calculator.py").write_text("def add(a, b):\n    return a + b + 0\n")
    run = await submit(harness, mode="review")
    await worker.execute(await harness.repo.claim(worker.id, 45))
    result = (await harness.client.get(f"/api/runs/{run['id']}")).json()
    assert result["status"] == "succeeded", result
    assert result["usage"]["calls"] == 4
    assert result["workflow_id"]
    # 模拟 Journal 已完成而运行记录尚未写终态时崩溃。
    async with harness.repo.db.sessions.begin() as session:
        await session.execute(update(Run).where(Run.id == run["id"]).values(status="interrupted"))
    resumed = (await harness.client.post(f"/api/runs/{run['id']}/resume")).json()
    assert resumed["workflow_id"] == result["workflow_id"]
    await worker.execute(await harness.repo.claim(worker.id, 45))
    result = (await harness.client.get(f"/api/runs/{resumed['id']}")).json()
    assert result["status"] == "succeeded"
    assert result["usage"]["calls"] == 0


async def test_worker_loop_claims_and_shuts_down_cleanly(harness, monkeypatch):
    run = await submit(harness)
    worker = Worker(harness.settings, harness.repo.db, harness.repo.cache)

    async def execute(claimed):
        await worker.repository.finish(claimed["id"], worker.id, "succeeded")
        worker.stopping.set()

    monkeypatch.setattr(worker, "execute", execute)
    await asyncio.wait_for(worker.serve(), 5)
    assert (await harness.client.get(f"/api/runs/{run['id']}")).json()["status"] == "succeeded"


async def test_deepseek_stream_only_emits_main_text():
    emitted = []
    provider = DeepSeekProvider(api_key="test-key", on_text=AsyncMock(side_effect=emitted.append))
    response = SimpleNamespace(
        content=[
            SimpleNamespace(model_dump=lambda mode: {"type": "text", "text": "x" * 110 + "end"})
        ],
        usage=SimpleNamespace(input_tokens=10, cache_read_input_tokens=5, output_tokens=20),
        stop_reason="end_turn",
    )

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        @property
        def text_stream(self):
            async def chunks():
                yield "x" * 110
                yield "end"

            return chunks()

        async def get_final_message(self):
            return response

    from unittest.mock import Mock

    provider.client.messages.stream = Mock(return_value=Stream())
    try:
        result = await provider.complete(
            model="deepseek-flash",
            system="test",
            messages=[],
            tools=[{"name": "read"}],
            max_tokens=100,
        )
        assert "".join(emitted) == result.text
        assert result.output_tokens == 20
        assert result.input_tokens == 15
    finally:
        await provider.close()


async def test_api_project_removal_summary_missing_records_and_health(harness):
    summary = (await harness.client.get(f"/api/projects/{harness.project['id']}/summary")).json()
    assert summary["branch"] == "main"
    assert (await harness.client.get("/health/live")).status_code == 200
    assert (await harness.client.get("/api/metrics")).status_code == 200
    assert (await harness.client.get("/api/runs/absent")).status_code == 404
    assert (
        await harness.client.post("/api/sessions/absent/runs", json={"prompt": "test"})
    ).status_code == 404
    assert (
        await harness.client.post("/api/approvals/absent", json={"approved": True})
    ).status_code == 404
    assert (
        await harness.client.get(f"/api/sessions/{harness.session['id']}/runs?before=0")
    ).json() == []
    async with harness.repo.db.sessions.begin() as session:
        project = Project(name="empty", path="/empty-registration")
        session.add(project)
        await session.flush()
        project_id = project.id
    assert (await harness.client.delete(f"/api/projects/{project_id}")).status_code == 204


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="需要专用 PostgreSQL 测试库")
async def test_postgres_workers_claim_distinct_runs_atomically(tmp_path):
    from s18_coding_agent.workbench.cache import Cache
    from s18_coding_agent.workbench.database import WorkbenchDatabase
    from s18_coding_agent.workbench.repository import Repository

    url = os.environ["TEST_POSTGRES_URL"]
    assert url.endswith("/workbench_test")
    database = WorkbenchDatabase(url.replace("postgresql://", "postgresql+asyncpg://"))
    cache = Cache("redis://127.0.0.1:1")
    await database.create_test_schema()
    try:
        async with database.sessions.begin() as session:
            project = Project(name="parallel", path=str(tmp_path))
            session.add(project)
            await session.flush()
            one, two = (
                Session(project_id=project.id, title="one"),
                Session(project_id=project.id, title="two"),
            )
            session.add_all([one, two])
            await session.flush()
            first, second = (
                Run(session_id=one.id, prompt="one"),
                Run(session_id=two.id, prompt="two"),
            )
            session.add_all([first, second])
            await session.flush()
            ids = {first.id, second.id}
        repository = Repository(database, cache)
        results = await asyncio.gather(
            repository.claim("first", 45), repository.claim("second", 45)
        )
        assert {row["id"] for row in results} == ids
        assert await repository.claim("third", 45) is None
        assert await repository.heartbeat(results[0]["id"], "first", 45)
    finally:
        await cache.close()
        await database.close()


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="需要专用 PostgreSQL 测试库")
async def test_postgres_core_transactions_atomic_claim_and_workflow(tmp_path):
    from s18_coding_agent.persistence import StateStore

    url = os.environ["TEST_POSTGRES_URL"]
    assert url.endswith("/workbench_test"), "只能在专用测试库运行"
    schema = f"agent_test_{os.urandom(6).hex()}"
    database = PostgresDatabase(url, schema)
    store = StateStore(database)
    await store.initialize()
    await store.save_session(
        "s1", [{"role": "user", "content": "hello"}], goal={"condition": "test"}
    )
    assert (await store.load_session("s1"))["goal"]["condition"] == "test"
    task = await store.create_task("one owner")
    claims = await asyncio.gather(
        store.claim_task(task["id"], "a"), store.claim_task(task["id"], "b"), return_exceptions=True
    )
    assert sum(isinstance(value, dict) for value in claims) == 1
    await store.send_message("lead", "peer", "message", {"hello": "world"})
    assert len(await store.receive_messages("lead")) == 1
    assert await store.receive_messages("lead") == []
    await store.create_workflow_run("wf", "s1", "test", {})
    await store.save_workflow_step("wf", "one", "completed", result={"ok": True})
    assert (await store.get_workflow_step("wf", "one"))["result"] == {"ok": True}
