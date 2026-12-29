from __future__ import annotations

import json
import time
from typing import Any

from s18_coding_agent.collaboration.crew import active_role
from s18_coding_agent.providers import FakeModelProvider, ModelResponse

from .model_policy import ModelPolicy
from .repository import Repository


class BudgetExceeded(RuntimeError):
    pass


class MeteredProvider:
    """统一计量工作模型、判断器、摘要、记忆和 Workflow；失败调用单独记账。"""

    def __init__(self, inner: Any, repository: Repository, run_id: str, budget: int) -> None:
        self.inner, self.repository, self.run_id, self.budget = inner, repository, run_id, budget
        self.policy = ModelPolicy()
        self.repair = False
        self.reserved_output = 0
        self.usage = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "calls": 0,
            "failed_calls": 0,
        }

    async def complete(self, **kwargs: Any) -> ModelResponse:
        # No await between reservation and dispatch on the Worker's event loop.
        remaining = (
            self.budget
            - self.usage["input_tokens"]
            - self.usage["output_tokens"]
            - self.reserved_output
        )
        if remaining <= 0:
            raise BudgetExceeded("模型用量达到配置预算，任务已停止")
        kwargs["max_tokens"] = min(kwargs.get("max_tokens", 8000), remaining)
        role = active_role.get()
        kwargs["model"], selection = self.policy.select(
            kwargs["model"], role, agent_call=bool(kwargs.get("tools")), repair=self.repair
        )
        self.reserved_output += kwargs["max_tokens"]
        started = time.monotonic()
        try:
            response = await self.inner.complete(**kwargs)
        except Exception:
            self.usage["failed_calls"] += 1
            raise
        finally:
            self.reserved_output -= kwargs["max_tokens"]
        self.usage["calls"] += 1
        self.usage["input_tokens"] += response.input_tokens
        self.usage["cached_input_tokens"] += response.cached_input_tokens
        self.usage["output_tokens"] += response.output_tokens
        await self.repository.emit(
            self.run_id,
            "usage",
            {
                **self.usage,
                "model": kwargs["model"],
                "role": role,
                "selection": selection,
                "call_input": response.input_tokens,
                "call_output": response.output_tokens,
                "latency_ms": round((time.monotonic() - started) * 1000),
                "purpose": "agent" if kwargs.get("tools") else "internal",
            },
        )
        return response

    async def close(self) -> None:
        close = getattr(self.inner, "close", None)
        if close:
            await close()


def demo_provider(mode: str) -> FakeModelProvider:
    if mode == "review":
        review = ModelResponse(
            [{"type": "text", "text": '{"findings":[],"verdict":"离线演示分支"}'}]
        )
        summary = ModelResponse(
            [
                {
                    "type": "text",
                    "text": '{"summary":"离线演示：三个分支已汇总，实际审查请使用真实模型。",'
                    '"blocking":[],"recommendations":[]}',
                }
            ]
        )
        return FakeModelProvider([review, review, review, summary])

    def tool(name: str, arguments: dict, number: int) -> ModelResponse:
        return ModelResponse(
            [{"type": "tool_use", "id": f"demo_{number}", "name": name, "input": arguments}]
        )

    responses = [tool("glob", {"pattern": "**/*.py"}, 1)]
    if mode == "code":
        responses.extend(
            [
                tool(
                    "write_file",
                    {
                        "path": "WORKBENCH_DEMO.md",
                        "content": "# 工作台离线演示\n\n"
                        "这是 FakeModelProvider 生成的固定演示产物。\n"
                        "真实文件写入、Git Worktree、Shell 审批与会话持久化均经过实际执行。\n",
                    },
                    2,
                ),
                tool("bash", {"command": "python -m pytest -q", "timeout": 60}, 3),
            ]
        )
    responses.extend(
        [
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": "离线演示已完成。已执行文件检索"
                        + (
                            "、创建演示说明，并请求运行测试。请查看工具事件确认审批及实际测试结果。"
                            if mode == "code"
                            else "。本模式使用固定响应，不代表真实模型的分析能力。"
                        ),
                    }
                ]
            ),
            ModelResponse(
                [
                    {
                        "type": "text",
                        "text": '{"achieved":true,"impossible":false,'
                        '"reason":"仅用于离线检查 Goal 流程"}',
                    }
                ]
            ),
            ModelResponse([{"type": "text", "text": '{"memories":[]}'}]),
        ]
    )

    class DemoTeamProvider(FakeModelProvider):
        parallel = False

        async def complete(self, **kwargs: Any) -> ModelResponse:
            role = active_role.get()
            if role in {"writer_1", "writer_2"}:
                self.parallel = True
                item = json.loads(kwargs["messages"][0]["content"])
                if item["file"] not in {"calculator.py", "test_calculator.py"}:
                    raise ValueError("离线并行演示仅支持示例文件")
                source = item["source"]
                return ModelResponse(
                    [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"old": source, "new": "# Harness offline example\n" + source}
                            ),
                        }
                    ]
                )
            if role in {"planner", "reflector"}:
                plan = (
                    '{"cause":"initial","jobs":[{"focus":"source","needs":[]},'
                    '{"focus":"regression","needs":[]}]}'
                    if role == "planner"
                    else '{"cause":"stop","jobs":[]}'
                )
                return ModelResponse([{"type": "text", "text": plan}])
            if role == "lead":
                if self.parallel:
                    if not kwargs.get("tools"):
                        return ModelResponse([{"type": "text", "text": '{"memories":[]}'}])
                    if not any(item.get("role") == "assistant" for item in kwargs["messages"]):
                        return tool("bash", {"command": "python -m pytest -q", "timeout": 60}, 30)
                    return ModelResponse(
                        [{"type": "text", "text": "离线示例已提交验证，请检查两份文件和测试输出。"}]
                    )
                return await super().complete(**kwargs)
            path = "test_calculator.py" if role == "tester" else "calculator.py"
            if role == "verifier" and mode == "code":
                path = "WORKBENCH_DEMO.md"
                if self.parallel:
                    path = "calculator.py"
                    if len(kwargs["messages"]) == 3:
                        return tool("read_file", {"path": "test_calculator.py"}, 20)
            if len(kwargs["messages"]) == 1:
                return tool("read_file", {"path": path}, 10)
            body = (
                '{"verdict":"pass","reason":"离线演示已读取指定文件，仅验证流程。"}'
                if role == "verifier"
                else f"离线演示读取了 {path}"
            )
            return ModelResponse([{"type": "text", "text": body}])

    return DemoTeamProvider(responses)
