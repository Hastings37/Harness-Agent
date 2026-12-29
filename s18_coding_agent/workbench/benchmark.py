"""Read-only model comparison on synthetic repos. Network calls require --live."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx

from s18_coding_agent.providers import ModelResponse
from s18_coding_agent.providers.base import extract_json_object

from .api import create_app
from .compare_modes import MODES
from .config import WorkbenchSettings
from .git import git
from .provider import demo_provider
from .worker import Worker

CASES = {
    "rounding": ("def units(n):\n    return (n+6)//7\n", "units(15)", 3),
    "boundary": ("def quota(n):\n    return 4 if n >= 10 else 2\n", "quota(10)", 4),
    "dedupe": ("def size(items):\n    return len(set(items))\n", "size([4,4,1])", 2),
}


def score(summary: str, expected: int, paths: set[str]) -> bool:
    try:
        data = extract_json_object(summary.split("### 独立复核")[0])
    except ValueError:
        return False
    return (
        type(data.get("value")) is int
        and data["value"] == expected
        and data.get("source") == "calculator.py"
        and "calculator.py" in paths
    )


async def measure(parent: Path, case: str, mode: str, live: bool) -> dict:
    code, call, expected = CASES[case]
    root = parent / "fixture"
    root.mkdir(parents=True)
    (root / "calculator.py").write_text(code)
    (root / "test_calculator.py").write_text("from calculator import " + call.split("(")[0] + "\n")
    await git(root, "init", "-b", "main")
    await git(root, "add", ".")
    await git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=bench@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    model = os.getenv("WORKBENCH_MODEL", "deepseek-flash") if live else "scripted"
    settings = WorkbenchSettings(
        database_url=f"sqlite+aiosqlite:///{parent / 'bench.db'}",
        redis_url="redis://127.0.0.1:1/0",
        access_token=secrets.token_hex(24),
        data_dir=parent / "state",
        repo_roots=(root,),
        demo=not live,
        model=model,
        api_key=os.environ["DEEPSEEK_API_KEY"] if live else "",
        evaluator_model=os.getenv("WORKBENCH_EVALUATOR_MODEL", model) if live else model,
        fast_model=os.getenv("WORKBENCH_FAST_MODEL", "") if live else "",
        reasoning_model=os.getenv("WORKBENCH_REASONING_MODEL", "") if live else "",
        token_budget=45000,
        max_turns=8,
        run_timeout=180,
    )
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bench/api/",
            headers={"Authorization": "Bearer " + settings.access_token},
        ) as client,
    ):
        repo = app.state.repository
        await repo.db.create_test_schema()
        worker = Worker(settings, repo.db, repo.cache)

        async def post(url: str, **data):
            response = await client.post(url, json=data)
            response.raise_for_status()
            return response.json()

        project = await post("projects", name="Benchmark", path=str(root))
        session = await post(f"projects/{project['id']}/sessions", title=case)
        prompt = (
            f"只读分析。请用 read_file 核对 calculator.py，判断 {call} 返回的整数。"
            "只输出 JSON，value 为整数，source 为相对文件路径。"
        )
        run = await post(f"sessions/{session['id']}/runs", mode=mode, prompt=prompt)
        if run["mode"] != "read":
            raise RuntimeError("Benchmark requires read-only routing")
        claimed = await repo.claim(worker.id, 45)
        started = time.monotonic()
        if live:
            await worker.supervise(claimed)
        else:
            provider = demo_provider("read")
            provider.responses.clear()
            provider.push(
                ModelResponse(
                    [
                        {
                            "type": "tool_use",
                            "id": "read",
                            "name": "read_file",
                            "input": {"path": "calculator.py"},
                        }
                    ]
                )
            )
            provider.push(
                ModelResponse(
                    [
                        {
                            "type": "text",
                            "text": json.dumps({"value": expected, "source": "calculator.py"}),
                        }
                    ]
                )
            )
            provider.push(ModelResponse([{"type": "text", "text": '{"memories":[]}'}]))
            with patch("s18_coding_agent.workbench.worker.demo_provider", return_value=provider):
                await worker.supervise(claimed)
        elapsed = round(1000 * (time.monotonic() - started))
        detail = (await client.get("runs/" + run["id"])).json()
        cursor = 0
        paths = set()
        models = set()
        while page := await repo.events(run["id"], cursor):
            cursor = page[-1]["id"]
            for event in page:
                data = event["data"]
                if event["name"] == "usage":
                    models.add(data["model"])
                if (
                    event["name"] == "tool_finished"
                    and data.get("tool") == "read_file"
                    and data.get("ok")
                    and not data.get("member_role")
                ):
                    # Require actual file evidence from the lead.
                    if (
                        code.strip() in data["output"]
                        or code.strip().splitlines()[0] in data["output"]
                    ):
                        paths.add("calculator.py")
        usage = detail["usage"]
        return {
            "mode": mode,
            "case": case,
            "status": detail["status"],
            "models": sorted(models),
            "correct": detail["status"] == "succeeded"
            and score(detail["summary"], expected, paths),
            "elapsed_ms": elapsed,
            "calls": usage.get("calls", 0),
            "tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
        }


async def benchmark(live: bool = False) -> dict:
    if live and not os.getenv("DEEPSEEK_API_KEY"):
        raise ValueError("请在环境变量中配置 DEEPSEEK_API_KEY")
    with tempfile.TemporaryDirectory(prefix="harness-bench-") as tmp:
        rows = [
            await measure(Path(tmp) / case / mode, case, mode, live)
            for case in CASES
            for mode in MODES
        ]
    return {"kind": "live-model" if live else "scripted-smoke", "trials": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Call the configured models on 9 tasks. May incur charges.",
    )
    print(json.dumps(asyncio.run(benchmark(parser.parse_args().live)), indent=2))
