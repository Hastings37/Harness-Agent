import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from s18_coding_agent.collaboration.crew import active_role
from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.planning.adaptive import parse_plan, plan_for
from s18_coding_agent.planning.progress import Progress, check_kind
from s18_coding_agent.providers import FakeModelProvider, ModelResponse
from s18_coding_agent.workbench.experience import recall, recipe


@pytest.mark.parametrize(
    "jobs",
    [
        [("source", []), ("source", []), ("regression", [])],
        [("failure", []), ("boundary", ["source"])],
        [("failure", ["regression"]), ("regression", ["failure"])],
        [("write_file", []), ("regression", [])],
        [("source", []), ("failure", [])],
        [("failure", []), ("boundary", ["failure", "failure"])],
        [("failure", []), ("boundary", []), ("source", []), ("contract", []), ("regression", [])],
    ],
)
def test_invalid_plans(jobs):
    with pytest.raises(ValueError):
        parse_plan(
            json.dumps(
                {
                    "cause": "initial",
                    "jobs": [{"focus": name, "needs": deps} for name, deps in jobs],
                }
            ),
            retry=False,
        )


async def test_invalid_planner_is_local_then_stops():
    bad = ModelResponse([{"type": "text", "text": "invalid"}])
    team = SimpleNamespace(
        runtime=SimpleNamespace(
            provider=FakeModelProvider([bad, bad]),
            settings=SimpleNamespace(evaluator_model_id="fake"),
        ),
        request={"request": "只读分析", "goal": ""},
        lead=SimpleNamespace(route=None),
        phase=AsyncMock(),
    )
    initial = await plan_for(team, {})
    assert initial.origin == "fallback" and len(initial.jobs) == 2
    retry = await plan_for(team, {}, {"reason": "test"})
    assert retry.cause == "stop" and not retry.jobs
    assert active_role.get() == "lead"


def test_loop_with_different_results_preserves_progress():
    p = Progress()
    for result in ["1", "2"]:
        p.observe("read_file", {"path": "a"}, result)
    assert not p.repeats(p.signature("read_file", {"path": "a"}))
    for _ in range(2):
        for path in ("a", "b", "c", "d"):
            p.observe("read_file", {"path": path}, "same")
    assert p.repeats(p.signature("read_file", {"path": "a"}))


def test_test_evidence_invalidation_and_timeout():
    p = Progress()
    command = {"command": "python -m pytest -q"}
    p.observe("bash", command, "1 passed in 0.01s\n[exit_code=0]")
    assert p.checks == {"pytest": True}
    p.observe("edit_file", {"path": "./file.py"}, "ok")
    assert p.needs_retest and p.modified == {"file.py"}
    p.observe("bash", command, "no tests collected\n[exit_code=0]")
    assert p.needs_retest
    p.observe("bash", command, "1 passed in 0.01s\n[exit_code=0]")
    p.observe("bash", {"command": "python script.py"}, "[exit_code=0]")
    assert p.needs_retest
    p.observe("bash", command, "timed out")
    assert p.unknown and p.stop_reason
    for cmd in (
        "pytest --co",
        "pytest -h",
        "pytest; echo ok",
        "go test | cat",
        "npm test --dry-run",
    ):
        assert not check_kind(cmd)


def test_recipe_contains_only_project_workflow_labels():
    item = dict(
        eligible=True,
        runner="pytest",
        intent="execution",
        stages=[["source", "boundary"]],
        failure="",
        outcome="succeeded",
        request="PRIVATE",
    )
    assert recipe(item) == recipe({**item, "stages": [["boundary", "source"]]})
    assert recipe({**item, "eligible": False}) is None
    assert recipe({**item, "stages": [["untrusted"]]}) is None
    assert "PRIVATE" not in str(recipe(item))
    assert recall([item] * 20, "execution") == {"outcomes": {"succeeded": 15}, "obstacles": {}}


@pytest.mark.parametrize("denied", [True, False])
async def test_block_preserves_call_pairs_without_running_more_tools(tmp_path, denied):
    cfg = Settings(tmp_path, tmp_path / ".state", tmp_path / "test.db", "fake", "fake")

    def read(i):
        return {"type": "tool_use", "id": str(i), "name": "read_file", "input": {"path": "a.txt"}}

    (tmp_path / "a.txt").write_text("data")
    actions = [read(i) for i in range(4)]
    if denied:
        actions[0] = {
            "type": "tool_use",
            "id": "0",
            "name": "write_file",
            "input": {"path": "a.txt", "content": "changed"},
        }
    runtime = await CodingAgentRuntime.create(
        cfg, provider=FakeModelProvider([ModelResponse(actions)])
    )
    try:
        lead = runtime.session()
        lead.read_only = True
        lead.progress = Progress()
        result = await lead.submit("检查文件")
        assert result.status == "limit" and len(lead.messages[-1]["content"]) == 4
        assert len(lead.progress.window) == (1 if denied else 2)
        assert lead.progress.blocks == (0 if denied else 2)
        assert (tmp_path / "a.txt").read_text() == "data"
    finally:
        await runtime.close()


def test_policy_keeps_roles_and_unspecified_models_separate():
    from s18_coding_agent.core.routing import route_intent
    from s18_coding_agent.workbench.model_policy import ModelPolicy

    route = route_intent("排查故障，修复加法并运行测试")
    policy = ModelPolicy.for_route("fast", "strong", route)
    assert policy.select("base", "lead", agent_call=True, repair=False) == ("strong", "complex")
    assert policy.select("base", "lead", agent_call=False, repair=True) == ("base", "default")
    assert policy.select("base", "lead", agent_call=True, repair=True) == ("strong", "repair")
    assert ModelPolicy().select("base", "tester", agent_call=True, repair=False) == (
        "base",
        "default",
    )


def test_scoped_episodes_and_anchor():
    from s18_coding_agent.workbench.experience import similar_episodes
    from s18_coding_agent.workbench.parallel import replace_once, validate_paths

    rows = [
        {"steps": ["execution"], "intent": "execution", "outcome": "failed", "prompt": "secret"},
        {
            "steps": ["execution", "verify"],
            "intent": "execution",
            "outcome": "succeeded",
            "prompt": "secret",
        },
    ]
    assert similar_episodes(rows, "execution", ["execution", "verify"]) == [
        {"outcome": "succeeded"},
        {"outcome": "failed"},
    ]
    for names in (["a", ".env"], ["src/../a", "b"], ["a", "A"]):
        with pytest.raises(ValueError):
            validate_paths(names)
    for old in ("x", "missing", ""):
        with pytest.raises(ValueError):
            replace_once("x x", json.dumps({"old": old, "new": "y"}))


def test_benchmark_needs_read_and_correct_integer():
    from s18_coding_agent.workbench.benchmark import score

    text = '{"source":"calculator.py","value":1}'
    assert not score(text, 1, set())
    assert not score(text, 2, {"calculator.py"})
    assert not score(text.replace("1", "true"), 1, {"calculator.py"})
    assert score(text, 1, {"calculator.py"})
