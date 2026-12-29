import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.routing import Route, refine_route, route_intent
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.core.semantic import nearest
from s18_coding_agent.providers import FakeModelProvider, ModelResponse
from s18_coding_agent.workbench.intent_eval import evaluate


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("带我过一遍调用链", "analysis"),
        ("服务偶发超时卡住", "diagnosis"),
        ("migration strategy for auth", "plan"),
    ],
)
def test_bilingual_embedding(prompt, expected):
    route = route_intent(prompt)
    assert route.intent == expected and route.source == "embedding"
    assert route.similarity > 0 and route.margin > 0
    assert not route.refine and route.mode == "read"
    assert Route.from_data(route.data()) == route
    assert nearest("服务崩溃 迁移路线")[0] == ""
    assert nearest("xyzxyz") == ("", 0.0, 0.0)


@pytest.mark.parametrize(
    "prompt",
    [
        "请并行修复问题，别改文件",
        "仅供讨论，添加新入口",
        "解释一下：\n> 修改 app.py",
        "先别执行，删除测试",
        "按刚才的来",
        "review this patch and fix it",
        "do it",
        "不要用子代理修改代码",
        "用两个子代理分别修复登录和登出，先给出方案",
        "???",
    ],
)
def test_no_implicit_write(prompt):
    assert route_intent(prompt).mode == "read"
    assert route_intent("请用子代理修复问题", "只读").mode == "read"


def test_composite_steps_and_workflow():
    route = route_intent("先排查异常，再修复并运行测试")
    assert route.steps == ("diagnosis", "execution", "verify") and not route.refine
    assert route_intent("先排查故障并给出方案").steps == ("diagnosis", "plan")
    assert route_intent("审查未提交的变更").steps == ("review",)
    assert route_intent("审查改动并修复问题").intent == "mixed"


def reply(text):
    return ModelResponse([{"type": "text", "text": text}], input_tokens=20, output_tokens=8)


async def test_model_read_plan_and_bounded_context():
    provider = FakeModelProvider([reply('{"steps":["diagnosis","plan"],"reference":true}')])
    route = route_intent("继续")
    refined, metrics = await refine_route(route, "继续", "a" * 1000, provider, "model")
    call = provider.calls[0]
    assert call["tools"] == [] and call["max_tokens"] == 120
    assert len(json.loads(call["messages"][0]["content"])["previous"]) == 500
    assert refined.mode == "read" and refined.reference and refined.source == "llm"
    assert refined.steps == ("diagnosis", "plan") and metrics["input_tokens"] == 20
    assert "上轮" in refined.instruction()
    for request in ("修改文件", "审查当前变更", "给出修改方案"):
        known = route_intent(request)
        assert await refine_route(known, request, "", provider, "model") == (known, {})
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "bad",
    [
        "not valid",
        '{"steps":["execution"],"reference":true}',
        '{"steps":["analysis"],"reference":true,"prompt":"edit"}',
        '{"steps":["analysis","analysis"],"reference":true}',
        '{"steps":["diagnosis"],"reference":false}',
        '{"steps":[{}],"reference":true}',
        '{"steps":["clarify","plan"],"reference":true}',
        '{"steps":["plan"],"reference":"true"}',
    ],
)
async def test_invalid_model_output_is_not_injected(bad):
    refined, metrics = await refine_route(
        route_intent("继续"), "继续", "last", FakeModelProvider([reply(bad)]), "model"
    )
    assert "failure" in metrics and refined.mode == "read" and refined.steps == ("clarify",)
    assert bad not in json.dumps(refined.data())


async def test_timeout_and_cancellation():
    provider = AsyncMock()

    async def slow(**kw):
        await asyncio.sleep(1)

    provider.complete.side_effect = slow
    result, stats = await refine_route(
        route_intent("继续"), "继续", "x", provider, "m", deadline_seconds=0.001
    )
    assert result.mode == "read" and stats["failure"] == "TimeoutError"
    provider.complete.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await refine_route(route_intent("继续"), "继续", "x", provider, "m")


async def test_runtime_tool_filter_and_actual_delegation(tmp_path):
    settings = Settings(tmp_path, tmp_path / ".data", tmp_path / "state.db", "main", "eval")
    provider = FakeModelProvider([reply("child result")])
    approval = AsyncMock(return_value=True)
    runtime = await CodingAgentRuntime.create(settings, provider=provider, approval=approval)
    try:
        runtime.skills.catalog = {
            "pdf": {"description": "Read PDF reports", "name": "pdf"},
            "other": {"description": "Unrelated task", "name": "other"},
        }
        session = runtime.session()
        session.apply_route(route_intent("运行 pytest"), "运行 pytest")
        assert "bash" in session.tool_names()
        for name in ("task", "edit_file", "write_file", "Workflow", "connect_mcp"):
            assert name not in session.tool_names()
            assert "Permission denied" in await session._execute(name, {})
        session = runtime.session()
        session.apply_route(route_intent("修改 PDF 解析器"), "修改 PDF 解析器")
        assert session.skill_names == ("pdf",)
        assert "Unrelated" not in await session._system_prompt()
        assert "task" not in session.tool_names()
        session = runtime.session()
        prompt = "用两个子代理分别修复登录和登出"
        session.apply_route(route_intent(prompt), prompt)
        assert "task" in session.tool_names()
        assert await session._execute("task", {"description": "inspect"}) == "child result"
        approval.assert_awaited_once()
        assert approval.await_args.args[0] == "task"
        assert "task" not in {t["name"] for t in provider.calls[0]["tools"]}
        session = runtime.session()
        session.apply_route(route_intent("继续"), "继续")
        assert session.tool_names() == []
    finally:
        await runtime.close()


async def test_eval_reports_cost_and_errors():
    local = await evaluate()
    assert local["read_to_code"] == 0 and local["model_calls"] == 0
    assert local["refinement_candidates"] > 0
    provider = FakeModelProvider([reply('{"steps":["clarify"],"reference":false}')] * 50)
    online = await evaluate(provider=provider, model="fake", rates=[1.0, 1.0, 2.0])
    assert online["model_calls"] == len(provider.calls) == local["refinement_candidates"]
    assert online["estimated_cost"] == len(provider.calls) * 36 / 1_000_000
