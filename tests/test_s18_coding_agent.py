from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from s18_coding_agent.context.compaction import ContextCompactor
from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.events import EventBus
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.execution.background import BackgroundManager
from s18_coding_agent.execution.scheduler import cron_matches, validate_cron
from s18_coding_agent.mcp import MCPManager, MCPServerConfig
from s18_coding_agent.persistence import Database, StateStore
from s18_coding_agent.providers import FakeModelProvider, ModelResponse
from s18_coding_agent.security import PermissionAction, PermissionEngine
from s18_coding_agent.tools import ToolContext, ToolRegistry


def settings_for(path: Path, **overrides: object) -> Settings:
    values = {
        "workdir": path,
        "state_dir": path / ".coding-agent",
        "database_path": path / ".coding-agent" / "state.db",
        "model_id": "worker-model",
        "evaluator_model_id": "evaluator-model",
        "approval_mode": "deny",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_integrated_loop_executes_tool_and_persists_session(tmp_path: Path) -> None:
    provider = FakeModelProvider(
        [
            ModelResponse(
                [
                    {
                        "type": "tool_use",
                        "id": "tool_1",
                        "name": "write_file",
                        "input": {"path": "answer.txt", "content": "42"},
                    }
                ],
                "tool_use",
            ),
            ModelResponse([{"type": "text", "text": "写入并验证完成。"}], "end_turn"),
        ]
    )
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=provider)
    try:
        session = runtime.session(session_id="session_integration")
        result = await session.submit("写入答案")
        restored = runtime.session(session_id=session.session_id)

        assert result.status == "return"
        assert (tmp_path / "answer.txt").read_text() == "42"
        assert await restored.restore()
        assert [message["role"] for message in restored.messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert "Workflow" in runtime.registry.names()
        assert "set_goal" in session.local_tools.names()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_goal_gate_continues_until_independent_evaluator_accepts(tmp_path: Path) -> None:
    provider = FakeModelProvider(
        [
            ModelResponse([{"type": "text", "text": "应该好了。"}]),
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"achieved": False, "impossible": False, "reason": "缺少测试退出码"},
                            ensure_ascii=False,
                        ),
                    }
                ]
            ),
            ModelResponse([{"type": "text", "text": "pytest 退出码为 0。"}]),
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"achieved": True, "impossible": False, "reason": "已有退出码 0"},
                            ensure_ascii=False,
                        ),
                    }
                ]
            ),
        ]
    )
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=provider)
    try:
        session = runtime.session()
        session.goal.set("pytest 退出码为 0")
        result = await session.submit("修复并测试")

        assert result.status == "achieved"
        assert result.turns == 2
        assert session.goal.active is None
        assert any("Goal 仍未完成" in str(message["content"]) for message in session.messages)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_workflow_is_structured_parallel_and_resumable(tmp_path: Path) -> None:
    review = json.dumps({"findings": [], "verdict": "pass"})
    synthesis = json.dumps(
        {"summary": "没有阻塞问题", "blocking": [], "recommendations": ["保持测试"]},
        ensure_ascii=False,
    )
    provider = FakeModelProvider(
        [
            ModelResponse([{"type": "text", "text": review}]),
            ModelResponse([{"type": "text", "text": review}]),
            ModelResponse([{"type": "text", "text": review}]),
            ModelResponse([{"type": "text", "text": synthesis}]),
        ]
    )
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=provider)
    try:
        first = await runtime.workflow.run(
            session_id="workflow_session",
            name="review-changes",
            arguments={"diff": "+answer = 42", "objective": "审查变更"},
        )
        resumed = await runtime.workflow.run(
            session_id="workflow_session",
            name="review-changes",
            arguments={"diff": "+answer = 42", "objective": "审查变更"},
            run_id=first["run_id"],
        )

        assert first["status"] == "completed"
        assert first["usage"]["agents"] == 4
        assert resumed == first
        assert len(provider.calls) == 4
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_task_claim_is_atomic_and_dependency_aware(tmp_path: Path) -> None:
    store = StateStore(Database(tmp_path / "state.db"))
    await store.initialize()
    first = await store.create_task("实现")
    second = await store.create_task("验证")
    await store.add_task_dependencies(second["id"], [first["id"]])

    with pytest.raises(ValueError, match="依赖未完成"):
        await store.claim_task(second["id"], "agent-b")
    await store.claim_task(first["id"], "agent-a")
    await store.complete_task(first["id"], "agent-a")

    results = await asyncio.gather(
        store.claim_task(second["id"], "agent-b"),
        store.claim_task(second["id"], "agent-c"),
        return_exceptions=True,
    )
    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum(isinstance(result, ValueError) for result in results) == 1


def test_permission_engine_denies_hard_danger_and_asks_for_unknown_shell(tmp_path: Path) -> None:
    async def approve(_tool: str, _args: dict, _reason: str) -> bool:
        return True

    engine = PermissionEngine(tmp_path, approve)
    registry = ToolRegistry()
    from s18_coding_agent.tools import ShellRunner, register_shell_tool

    register_shell_tool(registry, ShellRunner())
    spec = registry.get("bash")
    assert spec is not None
    context = ToolContext("session", "lead", tmp_path)

    assert engine.evaluate(spec, {"command": "rm -rf /"}, context).action is PermissionAction.DENY
    decision = engine.evaluate(spec, {"command": "git status --short"}, context)
    assert decision.action is PermissionAction.ALLOW
    assert engine.evaluate(spec, {"command": "make deploy"}, context).action is PermissionAction.ASK


@pytest.mark.asyncio
async def test_background_results_are_routed_to_the_origin_session(tmp_path: Path) -> None:
    store = StateStore(Database(tmp_path / "state.db"))
    await store.initialize()
    manager = BackgroundManager(EventBus(store))

    await manager.start("session-a", "a", asyncio.sleep(0, result="A"))
    await manager.start("session-b", "b", asyncio.sleep(0, result="B"))
    await asyncio.sleep(0.05)

    assert [item.result for item in manager.collect("session-a")] == ["A"]
    assert [item.result for item in manager.collect("session-b")] == ["B"]


def test_cron_validation_and_matching() -> None:
    validate_cron("*/5 9-17 * * 1-5")
    assert cron_matches("*/5 9-17 * * 1-5", datetime(2026, 9, 8, 10, 15))
    assert not cron_matches("*/5 9-17 * * 1-5", datetime(2026, 9, 8, 10, 16))
    with pytest.raises(ValueError):
        validate_cron("every minute")


@pytest.mark.asyncio
async def test_compactor_persists_large_unseen_result(tmp_path: Path) -> None:
    compactor = ContextCompactor(
        FakeModelProvider(), "test", tmp_path, context_limit=50_000, batch_limit=1_000
    )
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "large", "name": "bash", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "large", "content": "x" * 10_000}],
        },
    ]
    prepared = await compactor.prepare(messages, "检查输出")

    content = prepared[-1]["content"][0]["content"]
    assert "完整工具输出" in content
    assert list((tmp_path / "tool-results").glob("*.txt"))
    assert messages[-1]["content"][0]["content"] == "x" * 10_000


def test_mcp_config_rejects_insecure_remote_http() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        MCPServerConfig.from_dict(
            "remote", {"transport": "streamable-http", "url": "http://example.com/mcp"}
        )
    local = MCPServerConfig.from_dict(
        "local",
        {
            "transport": "streamable-http",
            "url": "http://localhost:8000/mcp",
            "auto_connect": True,
        },
    )
    assert local.transport == "streamable-http"
    assert local.auto_connect
    with pytest.raises(ValueError, match="HTTP 或 HTTPS"):
        MCPServerConfig.from_dict(
            "ftp", {"transport": "streamable-http", "url": "ftp://localhost/mcp"}
        )


@pytest.mark.asyncio
async def test_mcp_auto_connect_failure_is_visible_but_non_fatal(tmp_path: Path) -> None:
    registry = ToolRegistry()
    manager = MCPManager(registry, tmp_path / "missing.json")
    manager.configs["unavailable"] = MCPServerConfig(
        name="unavailable",
        transport="stdio",
        command="definitely-not-a-real-command",
        auto_connect=True,
    )
    await manager.connect_automatic()
    assert "unavailable" in manager.status()["startup_errors"]
    assert manager.connections == {}


@pytest.mark.asyncio
async def test_real_mcp_stdio_discovers_and_calls_example_server(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    server = await asyncio.to_thread(
        lambda: (
            Path(__file__).resolve().parents[1] / "s18_coding_agent" / "examples" / "mcp_server.py"
        )
    )
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "servers": {
                    "workspace": {
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": [str(server)],
                        "cwd": str(tmp_path),
                    }
                }
            }
        )
    )
    registry = ToolRegistry()
    manager = MCPManager(registry, config)
    try:
        connected = await manager.connect("workspace")
        name = "mcp__workspace__repository_summary"
        output = await registry.execute(
            name, ToolContext("session", "lead", tmp_path), {"path": "."}
        )
        assert "发现 2 个工具" in connected
        assert name in registry.names()
        assert '"files"' in output
    finally:
        await manager.close()
