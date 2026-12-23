from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from s18_coding_agent.context.compaction import ContextCompactor
from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.execution.workflow import WorkflowBudget, validate_json
from s18_coding_agent.goals.controller import GoalController
from s18_coding_agent.providers import FakeModelProvider, ModelResponse


def settings_for(path: Path, **overrides: object) -> Settings:
    values = {
        "workdir": path,
        "state_dir": path / ".coding-agent",
        "database_path": path / ".coding-agent" / "state.db",
        "model_id": "worker",
        "evaluator_model_id": "evaluator",
        "approval_mode": "deny",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_goal_controller_defer_fail_limit_and_restore() -> None:
    controller = GoalController(FakeModelProvider(), "evaluator", max_blocked_stops=1)
    with pytest.raises(ValueError, match="1-4000"):
        controller.set("")
    state = controller.set("  测试   通过  ")
    assert state.condition == "测试 通过"
    saved = state.to_dict()
    assert (await controller.evaluate_after_turn([], background_running=True)).action == "defer"

    controller.restore(saved)
    controller.provider = FakeModelProvider(
        [
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": '{"achieved":false,"impossible":true,"reason":"无法复现"}',
                    }
                ]
            )
        ]
    )
    assert (await controller.evaluate_after_turn([], background_running=False)).action == "failed"
    assert controller.active is None

    controller.set("必须通过")
    controller.provider = FakeModelProvider([ModelResponse([{"type": "text", "text": "not-json"}])])
    decision = await controller.evaluate_after_turn([], background_running=False)
    assert decision.action == "limit"
    assert controller.active is not None

    controller.provider = FakeModelProvider(
        [
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": '{"achieved":false,"impossible":false,"reason":"缺证据"}',
                    }
                ]
            )
        ]
    )
    assert (await controller.evaluate_after_turn([], background_running=False)).action == "limit"
    controller.clear()
    assert controller.status() is None
    assert (await controller.evaluate_after_turn([], background_running=False)).action == "return"


def test_workflow_schema_and_budget_reject_invalid_results() -> None:
    schema = {
        "type": "object",
        "required": ["items"],
        "properties": {
            "items": {"type": "array", "items": {"type": "string"}},
            "mode": {"type": "string", "enum": ["safe"]},
        },
    }
    validate_json({"items": ["a"], "mode": "safe"}, schema)
    with pytest.raises(ValueError, match="缺少"):
        validate_json({}, schema)
    with pytest.raises(ValueError, match="应为 string"):
        validate_json({"items": [1]}, schema)
    with pytest.raises(ValueError, match="允许值"):
        validate_json({"items": [], "mode": "fast"}, schema)

    budget = WorkflowBudget(max_agents=1, max_tokens=2)
    budget.charge(2)
    with pytest.raises(RuntimeError, match="Agent"):
        budget.charge(0)
    with pytest.raises(RuntimeError, match="token"):
        WorkflowBudget(max_agents=2, max_tokens=1).charge(2)


@pytest.mark.asyncio
async def test_workflow_rejects_unknown_empty_and_mismatched_resume(tmp_path: Path) -> None:
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=FakeModelProvider())
    try:
        with pytest.raises(ValueError, match="未知 Workflow"):
            await runtime.workflow.run(session_id="s", name="missing", arguments={})
        with pytest.raises(ValueError, match="arguments.diff"):
            await runtime.workflow.run(
                session_id="s", name="review-changes", arguments={"diff": ""}
            )
        failed_runs = await runtime.store.list_events("s")
        assert any(event["name"] == "workflow_failed" for event in failed_runs)
        run_id = next(
            event["data"]["run_id"] for event in failed_runs if event["name"] == "workflow_started"
        )
        with pytest.raises(ValueError, match="参数不一致"):
            await runtime.workflow.run(
                session_id="s",
                name="review-changes",
                arguments={"diff": "+changed"},
                run_id=run_id,
            )
        with pytest.raises(ValueError, match="不存在"):
            await runtime.workflow.run(
                session_id="s",
                name="review-changes",
                arguments={"diff": "+changed"},
                run_id="missing",
            )
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_session_goal_commands_restricted_tools_and_hook_block(tmp_path: Path) -> None:
    provider = FakeModelProvider([ModelResponse([{"type": "text", "text": "完成"}])])
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=provider)
    try:
        session = runtime.session(session_id="commands")
        assert await session.command("普通文本") is None
        assert await session.command("/goal 写出报告") is None
        status = await session.command("/goal")
        assert status is not None and "写出报告" in status.text
        cleared = await session.command("/goal clear")
        assert cleared is not None and cleared.status == "goal_cleared"

        restricted = runtime.session(actor="child", restricted=True)
        assert "Workflow" not in {tool["name"] for tool in restricted._definitions()}
        assert "bash" in {tool["name"] for tool in restricted._definitions()}

        runtime.hooks.register("PreToolUse", lambda *_args: "测试阻止")
        result = await session._execute("write_file", {"path": "blocked.txt", "content": "x"})
        assert result == "Hook blocked: 测试阻止"
        assert "未知工具" in await session._execute("missing", {})
        assert not (tmp_path / "blocked.txt").exists()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_user_prompt_and_stop_hooks_participate_in_the_real_loop(tmp_path: Path) -> None:
    provider = FakeModelProvider(
        [
            ModelResponse([{"type": "text", "text": "第一次准备停止"}]),
            ModelResponse([{"type": "text", "text": "补充收尾后完成"}]),
        ]
    )
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=provider)
    prompts: list[str] = []
    stop_calls = 0

    def on_prompt(text: str) -> None:
        prompts.append(text)

    def on_stop(_messages: list[dict], _decision: object) -> str | None:
        nonlocal stop_calls
        stop_calls += 1
        return "还需补充收尾" if stop_calls == 1 else None

    runtime.hooks.register("UserPromptSubmit", on_prompt)
    runtime.hooks.register("Stop", on_stop)
    try:
        result = await runtime.session().submit("完成任务")
        assert result.status == "return"
        assert result.turns == 2
        assert prompts == ["完成任务"]
        assert stop_calls == 2
        assert any("Stop Hook 要求继续" in str(call["messages"]) for call in provider.calls)
    finally:
        await runtime.close()


def test_settings_from_env_and_model_response_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_ID", "primary")
    monkeypatch.setenv("GOAL_EVALUATOR_MODEL_ID", "judge")
    monkeypatch.setenv("MAX_TURNS", "12")
    monkeypatch.setenv("TOOL_RESULT_CHAR_LIMIT", "12345")
    settings = Settings.from_env(tmp_path)
    settings.ensure_directories()
    assert settings.model_id == "primary"
    assert settings.evaluator_model_id == "judge"
    assert settings.max_turns == 12
    assert settings.tool_result_char_limit == 12345
    assert settings.database_path.parent.is_dir()

    response = ModelResponse(
        [
            {"type": "text", "text": "结果"},
            {"type": "tool_use", "id": "1", "name": "bash", "input": {}},
        ],
        input_tokens=2,
        output_tokens=3,
    )
    assert response.text == "结果"
    assert response.tool_calls[0]["name"] == "bash"
    assert response.total_tokens == 5
    assert json.loads('{"ok": true}') == {"ok": True}

    with pytest.raises(ValueError, match="APPROVAL_MODE"):
        settings_for(tmp_path, approval_mode="allow-all")
    with pytest.raises(ValueError, match="大于 0"):
        settings_for(tmp_path, max_turns=0)


def test_compactor_snip_does_not_orphan_tool_results(tmp_path: Path) -> None:
    compactor = ContextCompactor(FakeModelProvider(), "fake", tmp_path)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": [{"type": "text", "text": "开始"}]},
    ]
    for index in range(35):
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"tool-{index}",
                            "name": "read_file",
                            "input": {},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": f"tool-{index}",
                            "content": "结果",
                        }
                    ],
                },
            ]
        )
    compacted = compactor.snip(messages)
    marker_index = next(
        index
        for index, message in enumerate(compacted)
        if "条消息已归档" in str(message["content"])
    )
    first_retained = compacted[marker_index + 1]
    assert first_retained["role"] == "assistant"
    assert first_retained["content"][0]["type"] == "tool_use"


@pytest.mark.asyncio
async def test_prompt_too_long_triggers_reactive_compaction(tmp_path: Path) -> None:
    class ContextRetryProvider:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def complete(self, **kwargs: Any) -> ModelResponse:
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise ValueError("prompt is too long")
            if len(self.calls) == 2:
                return ModelResponse([{"type": "text", "text": "历史事实摘要"}])
            return ModelResponse([{"type": "text", "text": "压缩后继续完成"}])

    provider = ContextRetryProvider()
    runtime = await CodingAgentRuntime.create(settings_for(tmp_path), provider=provider)
    try:
        result = await runtime.session().submit("处理一个超长上下文")
        assert result.text == "压缩后继续完成"
        assert result.turns == 1
        assert len(provider.calls) >= 3
        assert "压缩后的会话" in str(provider.calls[2]["messages"])
        assert list((tmp_path / ".coding-agent" / "transcripts").glob("*.jsonl"))
    finally:
        await runtime.close()
