from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from s18_coding_agent.core.events import EventBus, RuntimeEvent
from s18_coding_agent.persistence.repositories import StateStore
from s18_coding_agent.providers.base import ModelProvider, extract_json_object
from s18_coding_agent.tools.base import (
    ToolContext,
    ToolRegistry,
    ToolSpec,
    object_schema,
)
from s18_coding_agent.tools.base import validate_json as validate_tool_json

Workflow = Callable[["WorkflowContext", dict[str, Any]], Awaitable[Any]]


@dataclass(slots=True)
class WorkflowBudget:
    max_agents: int = 40
    max_tokens: int = 200_000
    agents: int = 0
    tokens: int = 0

    def charge(self, tokens: int) -> None:
        self.agents += 1
        self.tokens += tokens
        if self.agents > self.max_agents:
            raise RuntimeError("Workflow 超过 Agent 调用预算")
        if self.tokens > self.max_tokens:
            raise RuntimeError("Workflow 超过 token 预算")


@dataclass(slots=True)
class WorkflowContext:
    runtime: WorkflowRuntime
    run_id: str
    session_id: str
    budget: WorkflowBudget
    arguments: dict[str, Any]
    _sequence: int = 0

    def next_key(self, label: str, payload: Any) -> str:
        self._sequence += 1
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()
        ).hexdigest()[:12]
        return f"{self._sequence:04d}:{label}:{digest}"

    async def agent(
        self,
        prompt: str,
        *,
        schema: dict[str, Any] | None = None,
        label: str = "agent",
    ) -> Any:
        call_key = self.next_key(label, {"prompt": prompt, "schema": schema})
        cached = await self.runtime.store.get_workflow_step(self.run_id, call_key)
        if cached and cached["status"] == "completed":
            return cached["result"]
        await self.runtime.store.save_workflow_step(self.run_id, call_key, "running")
        await self.runtime.events.publish(
            RuntimeEvent(
                "workflow_step_started",
                self.session_id,
                {"run_id": self.run_id, "call_key": call_key, "label": label},
            )
        )
        try:
            async with self.runtime.semaphore:
                response = await self.runtime.provider.complete(
                    model=self.runtime.model_id,
                    system=(
                        "你是 Workflow 中的专门执行者。只完成当前子任务。"
                        + (
                            "严格返回符合以下 Schema 的 JSON object："
                            + json.dumps(schema, ensure_ascii=False)
                            if schema
                            else ""
                        )
                    ),
                    messages=[{"role": "user", "content": prompt}],
                    tools=None,
                    max_tokens=self.runtime.max_tokens_per_agent,
                )
            self.budget.charge(response.total_tokens)
            result: Any = extract_json_object(response.text) if schema else response.text
            if schema:
                validate_json(result, schema)
            await self.runtime.store.save_workflow_step(
                self.run_id, call_key, "completed", result=result
            )
            await self.runtime.events.publish(
                RuntimeEvent(
                    "workflow_step_completed",
                    self.session_id,
                    {"run_id": self.run_id, "call_key": call_key, "tokens": response.total_tokens},
                )
            )
            return result
        except Exception as error:
            await self.runtime.store.save_workflow_step(
                self.run_id, call_key, "failed", error=f"{type(error).__name__}: {error}"
            )
            raise

    async def parallel(self, calls: list[Callable[[], Awaitable[Any]]]) -> list[Any]:
        async def invoke(call: Callable[[], Awaitable[Any]]) -> Any:
            return await call()

        tasks = []
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(invoke(call)) for call in calls]
        return [task.result() for task in tasks]

    async def pipeline(self, stages: list[Callable[[Any], Awaitable[Any]]], value: Any) -> Any:
        for stage in stages:
            value = await stage(value)
        return value


def validate_json(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    validate_tool_json(value, schema, path)


class WorkflowRuntime:
    """s16 的可恢复编排原语，并作为真实 Workflow 工具进入统一工具池。"""

    def __init__(
        self,
        store: StateStore,
        provider: ModelProvider,
        model_id: str,
        events: EventBus,
        *,
        concurrency: int = 8,
        max_tokens_per_agent: int = 6_000,
    ) -> None:
        self.store = store
        self.provider = provider
        self.model_id = model_id
        self.events = events
        self.semaphore = asyncio.Semaphore(concurrency)
        self.max_tokens_per_agent = max_tokens_per_agent
        self.workflows: dict[str, Workflow] = {}
        self._run_locks: dict[str, asyncio.Lock] = {}
        self.register("review-changes", review_changes_workflow)

    def register(self, name: str, workflow: Workflow) -> None:
        if not name or name in self.workflows:
            raise ValueError(f"Workflow 名称无效或重复：{name}")
        self.workflows[name] = workflow

    async def run(
        self,
        *,
        session_id: str,
        name: str,
        arguments: dict[str, Any],
        run_id: str | None = None,
    ) -> dict[str, Any]:
        workflow = self.workflows.get(name)
        if workflow is None:
            raise ValueError(f"未知 Workflow：{name}")
        if run_id is None:
            run_id = f"wf_{name}_{secrets.token_hex(8)}"
            await self.store.create_workflow_run(run_id, session_id, name, arguments)
        else:
            previous = await self.store.get_workflow_run(run_id)
            if previous is None:
                raise ValueError("无法恢复不存在的 Workflow")
            if previous["workflow_name"] != name or previous["args"] != arguments:
                raise ValueError("恢复时 Workflow 名称或参数不一致")
            if previous["status"] == "completed":
                return previous["result"]
        lock = self._run_locks.setdefault(run_id, asyncio.Lock())
        if lock.locked():
            raise ValueError("同一个 Workflow 正在运行")
        async with lock:
            context = WorkflowContext(self, run_id, session_id, WorkflowBudget(), arguments)
            await self.events.publish(
                RuntimeEvent("workflow_started", session_id, {"run_id": run_id, "name": name})
            )
            try:
                result = await workflow(context, arguments)
                payload = {
                    "run_id": run_id,
                    "status": "completed",
                    "result": result,
                    "usage": {"agents": context.budget.agents, "tokens": context.budget.tokens},
                }
                await self.store.finish_workflow(run_id, "completed", payload)
                await self.events.publish(RuntimeEvent("workflow_completed", session_id, payload))
                return payload
            except Exception as error:
                payload = {
                    "run_id": run_id,
                    "status": "failed",
                    "error": f"{type(error).__name__}: {error}",
                }
                await self.store.finish_workflow(run_id, "failed", payload)
                await self.events.publish(RuntimeEvent("workflow_failed", session_id, payload))
                raise

    def register_tool(self, registry: ToolRegistry) -> None:
        async def handler(context: ToolContext, arguments: dict[str, Any]) -> str:
            result = await self.run(
                session_id=context.session_id,
                name=str(arguments["name"]),
                arguments=arguments.get("arguments", {}),
                run_id=arguments.get("run_id"),
            )
            return json.dumps(result, ensure_ascii=False, indent=2)

        registry.register(
            ToolSpec(
                "Workflow",
                "运行或恢复一个已注册的确定性 Workflow；模型只能提供名称和参数，不能提供代码。",
                object_schema(
                    {
                        "name": {"type": "string", "enum": sorted(self.workflows)},
                        "arguments": {"type": "object"},
                        "run_id": {"type": "string"},
                        "run_in_background": {"type": "boolean"},
                    },
                    ["name", "arguments"],
                ),
                handler,
            )
        )


async def review_changes_workflow(
    context: WorkflowContext, arguments: dict[str, Any]
) -> dict[str, Any]:
    diff = str(arguments.get("diff", "")).strip()
    objective = str(arguments.get("objective", "审查当前变更")).strip()
    if not diff:
        raise ValueError("review-changes 需要 arguments.diff")
    review_schema = {
        "type": "object",
        "required": ["findings", "verdict"],
        "properties": {
            "findings": {"type": "array", "items": {"type": "string"}},
            "verdict": {"type": "string"},
        },
    }
    roles = ["正确性与边界", "安全与权限", "测试与可维护性"]
    reviews = await context.parallel(
        [
            lambda role=role: context.agent(
                f"目标：{objective}\n从“{role}”角度审查以下 diff：\n{diff}",
                schema=review_schema,
                label=f"review-{role}",
            )
            for role in roles
        ]
    )
    synthesis_schema = {
        "type": "object",
        "required": ["summary", "blocking", "recommendations"],
        "properties": {
            "summary": {"type": "string"},
            "blocking": {"type": "array", "items": {"type": "string"}},
            "recommendations": {"type": "array", "items": {"type": "string"}},
        },
    }
    return await context.agent(
        "合并以下独立审查，去重并按风险排序：\n" + json.dumps(reviews, ensure_ascii=False),
        schema=synthesis_schema,
        label="synthesis",
    )
