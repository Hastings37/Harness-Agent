from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import Any, Literal

from s18_coding_agent.providers.base import ModelProvider, extract_json_object
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema


@dataclass(slots=True)
class GoalState:
    condition: str
    started_at: float
    evaluations: int = 0
    blocked_stops: int = 0
    last_reason: str = ""
    status: str = "active"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> GoalState:
        return cls(**value)


@dataclass(frozen=True, slots=True)
class GoalDecision:
    action: Literal["return", "block", "achieved", "failed", "defer", "limit"]
    reason: str = ""


class GoalController:
    """s17 的会话级停止闸门；判断器没有工具，也不参与实际工作。"""

    def __init__(
        self,
        provider: ModelProvider,
        evaluator_model_id: str,
        *,
        max_blocked_stops: int = 8,
    ) -> None:
        self.provider = provider
        self.evaluator_model_id = evaluator_model_id
        self.max_blocked_stops = max_blocked_stops
        self.active: GoalState | None = None

    def set(self, condition: str) -> GoalState:
        condition = " ".join(condition.split())
        if not condition or len(condition) > 4_000:
            raise ValueError("Goal 必须是 1-4000 字符的可验证条件")
        self.active = GoalState(condition=condition, started_at=time.time())
        return self.active

    def clear(self) -> None:
        self.active = None

    def restore(self, value: dict[str, Any] | None) -> None:
        self.active = (
            GoalState.from_dict(value) if value and value.get("status") == "active" else None
        )

    def status(self) -> dict[str, Any] | None:
        if self.active is None:
            return None
        value = self.active.to_dict()
        value["elapsed_seconds"] = round(time.time() - self.active.started_at, 2)
        return value

    async def evaluate_after_turn(
        self,
        messages: list[dict[str, Any]],
        *,
        background_running: bool,
    ) -> GoalDecision:
        goal = self.active
        if goal is None:
            return GoalDecision("return")
        if background_running:
            return GoalDecision("defer", "仍有后台任务运行")
        transcript = json.dumps(messages[-30:], ensure_ascii=False, default=str)
        if len(transcript) > 60_000:
            transcript = transcript[:20_000] + "\n...\n" + transcript[-40_000:]
        prompt = (
            f"完成条件：{goal.condition}\n\n对话记录：\n{transcript}\n\n"
            "只根据对话里的具体工具结果和验证证据判断。不要执行工具。返回 JSON："
            '{"achieved":true|false,"impossible":true|false,"reason":"简短理由"}。'
            "achieved 和 impossible 不得同时为 true。"
        )
        try:
            response = await self.provider.complete(
                model=self.evaluator_model_id,
                system="你是独立的完成条件判断器，不是执行者。",
                messages=[{"role": "user", "content": prompt}],
                tools=None,
                max_tokens=800,
            )
            payload = extract_json_object(response.text)
            achieved = payload.get("achieved") is True
            impossible = payload.get("impossible") is True
            reason = str(payload.get("reason", "没有给出理由"))[:2_000]
            if achieved and impossible:
                raise ValueError("判断结果冲突")
        except Exception as error:
            return GoalDecision("limit", f"Goal 判断器失败：{type(error).__name__}: {error}")
        goal.evaluations += 1
        goal.last_reason = reason
        if achieved:
            goal.status = "achieved"
            self.active = None
            return GoalDecision("achieved", reason)
        if impossible:
            goal.status = "failed"
            self.active = None
            return GoalDecision("failed", reason)
        goal.blocked_stops += 1
        if goal.blocked_stops >= self.max_blocked_stops:
            return GoalDecision("limit", reason)
        return GoalDecision("block", reason)

    def register_tools(self, registry: ToolRegistry) -> None:
        async def set_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return json.dumps(self.set(str(arguments["condition"])).to_dict(), ensure_ascii=False)

        async def status_handler(_context: ToolContext, _arguments: dict[str, Any]) -> str:
            return json.dumps(self.status(), ensure_ascii=False, indent=2)

        async def clear_handler(_context: ToolContext, _arguments: dict[str, Any]) -> str:
            self.clear()
            return "Goal 已清除"

        registry.register(
            ToolSpec(
                "set_goal",
                "设置或替换当前会话的可验证完成条件。",
                object_schema({"condition": {"type": "string"}}, ["condition"]),
                set_handler,
            )
        )
        registry.register(
            ToolSpec(
                "goal_status",
                "查看当前 Goal、判断次数和最近原因。",
                object_schema({}),
                status_handler,
                read_only=True,
            )
        )
        registry.register(
            ToolSpec(
                "clear_goal",
                "清除当前 Goal。",
                object_schema({}),
                clear_handler,
            )
        )
