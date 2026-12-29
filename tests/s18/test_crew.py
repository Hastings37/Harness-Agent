import asyncio

import pytest

from s18_coding_agent.collaboration.crew import TeamRun, active_role
from s18_coding_agent.context.retrieval import rank_memories
from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.providers import FakeModelProvider, ModelResponse


@pytest.fixture
async def runtime(tmp_path):
    cfg = Settings(tmp_path, tmp_path / ".state", tmp_path / "test.db", "fake", "fake")
    app = await CodingAgentRuntime.create(cfg, provider=FakeModelProvider())
    try:
        yield app
    finally:
        await app.close()


async def test_team_parallel_fails_before_lead_and_cancels_peer(runtime):
    running = asyncio.Event()
    stopped = asyncio.Event()

    async def complete(**params):
        assert {x["name"] for x in params["tools"]} == {"glob", "grep", "read_file", "git_status"}
        if active_role.get() == "tester":
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        await running.wait()
        return ModelResponse([{"type": "text", "text": "没有读文件，不能通过"}])

    runtime.provider.complete = complete
    lead = runtime.session()
    team = TeamRun(lead, "实现任务", "")
    with pytest.raises(ValueError, match="调查未完成"):
        await asyncio.wait_for(team.prepare(), 3)
    assert stopped.is_set() and not lead.team_brief and not lead.messages
    assert active_role.get() == "lead"


async def test_specialist_authorization_does_not_use_project_memory(runtime):
    await runtime.memory.remember("demo", "project", "demo", "DO_NOT_PASS")
    child = runtime.session(actor="tester", restricted=True)
    child.read_only = child.specialist = True
    child.messages.append({"role": "user", "content": "demo"})
    assert "DO_NOT_PASS" not in await child._system_prompt()
    for name in ("bash", "write_file", "remember", "edit_file", "task", "send_message"):
        assert "Permission denied" in await child._execute(name, {})
    lead = runtime.session()
    TeamRun(lead, "request", "")
    for name in ("task", "spawn_teammate", "remember", "send_message"):
        assert "Permission denied" in await lead._execute(name, {})


async def test_cli_plan_is_read_only_then_waits_again(runtime):
    proposals = asyncio.Queue()

    async def listen(event):
        if event.data["type"] == "plan_proposal":
            await proposals.put(True)

    runtime.events.subscribe("team_message", listen)
    first = await runtime.store.create_task("one")
    second = await runtime.store.create_task("two")
    await runtime.store.add_task_dependencies(second["id"], [first["id"]])

    def text(body):
        return ModelResponse([{"type": "text", "text": body}])

    runtime.provider.push(
        ModelResponse(
            [
                {
                    "type": "tool_use",
                    "name": "write_file",
                    "id": "t",
                    "input": {"path": "blocked", "content": "no"},
                }
            ]
        )
    )
    runtime.provider.push(text("approved plan details"))
    runtime.provider.push(text("done"))
    runtime.provider.push(text("next plan"))
    await runtime.team.spawn("expert", "coding", "first", task_id=first["id"])
    await asyncio.wait_for(proposals.get(), 3)
    assert not (runtime.settings.workdir / "blocked").exists()
    assert "write_file" not in {t["name"] for t in runtime.provider.calls[0]["tools"]}
    plan = (await runtime.message_bus.receive("lead"))[0]
    await runtime.team.review_plan(plan["request_id"], True)
    await asyncio.wait_for(proposals.get(), 3)
    assert "approved plan details" in runtime.provider.calls[2]["messages"][0]["content"]
    assert (await runtime.store.get_task(first["id"]))["status"] == "completed"
    assert (await runtime.store.get_task(second["id"]))["status"] == "pending"
    await runtime.team.shutdown("expert")
    assert not runtime.team._approvals


async def test_memory_semantic_recall_without_tool_pollution(runtime):
    memory = runtime.memory
    await memory.remember("root", "project", "database", "memory leak exhaustion")
    await memory.remember("secret_test", "feedback", "noise", "stale_payload")
    messages = [
        {"role": "user", "content": "内存泄漏且持续上涨"},
        {"role": "assistant", "content": "stale_payload"},
        {"role": "user", "content": [{"type": "tool_result", "content": "stale_payload"}]},
    ]
    result = await memory.recall(messages)
    assert "memory leak" in result and "stale_payload" not in result
    assert not await memory.recall(messages[1:])
    assert "stale_payload" in await memory.recall([{"role": "user", "content": "stale_payload"}])


def test_intent_ranking():
    rows = [
        {"id": "1", "kind": "feedback", "search_text": "pytest"},
        {"id": "2", "kind": "project", "search_text": "pytest"},
    ]
    assert rank_memories(rows, "pytest", intent="execution")[0]["id"] == "2"
    assert rank_memories(rows, "pytest", intent="diagnosis")[0]["id"] == "1"
    assert not rank_memories(rows, "unrelated")


async def test_team_missing_check_or_wrong_file_prevents_pass(runtime):
    (runtime.settings.workdir / "different.py").write_text("value = 42")
    from s18_coding_agent.core.routing import route_intent

    lead = runtime.session()
    lead.apply_route(route_intent("运行 pytest"), "运行 pytest")
    team = TeamRun(lead, "运行 pytest", "")
    for changes in ([], ["another.py"]):
        runtime.provider.push(
            ModelResponse(
                [
                    {
                        "type": "tool_use",
                        "name": "read_file",
                        "id": "t",
                        "input": {"path": "different.py"},
                    }
                ]
            )
        )
        runtime.provider.push(
            ModelResponse([{"type": "text", "text": '{"verdict":"pass","reason":"ok"}'}])
        )
        passed, reason = await team.verify("done", changes)
        assert not passed
        assert ("命令" if not changes else "变更文件") in reason
        lead.command_results.append("[exit_code=0]")


async def test_memory_user_only_create_only_and_secret_filter(runtime):
    import json

    memory = runtime.memory
    await memory.remember("语言", "user", "回复语言", "中文")
    payload = {
        "memories": [
            {"name": "语言", "kind": "user", "description": "回复语言", "body": "其他"},
            {"name": "测试", "kind": "project", "description": "pytest", "body": "pytest -q"},
            {"name": "秘密", "kind": "project", "description": "连接", "body": "APP_TOKEN=private"},
            {"name": None, "kind": "project", "description": "x", "body": "x"},
        ]
    }
    runtime.provider.push(ModelResponse([{"type": "text", "text": json.dumps(payload)}]))
    messages = [
        {"role": "user", "content": "请记住使用 pytest"},
        {"role": "assistant", "content": "NO_AGENT_TEXT"},
        {"role": "user", "content": [{"type": "tool_result", "content": "NO_TOOL_TEXT"}]},
        {"role": "user", "content": "PASSWORD=NO_SECRETS"},
    ]
    assert await memory.extract_after_turn(messages) == 1
    source = str(runtime.provider.calls[-1]["messages"])
    assert all(t not in source for t in ("NO_TOOL_TEXT", "NO_AGENT_TEXT", "NO_SECRETS"))
    assert await memory.extract_after_turn(messages[1:]) == 0
    recalled = await memory.recall([{"role": "user", "content": "回复语言 pytest"}])
    assert "中文" in recalled and "其他" not in recalled and "pytest" in recalled
    assert await memory.remember("语言", "user", "回复语言", "英文")
    assert "英文" in await memory.recall([{"role": "user", "content": "回复语言"}])
