"""Pick from operator-configured models on a single, trusted endpoint."""

from __future__ import annotations

from dataclasses import dataclass

from s18_coding_agent.core.routing import Route


@dataclass(frozen=True)
class ModelPolicy:
    fast: str = ""
    reasoning: str = ""
    complex_task: bool = False

    @classmethod
    def for_route(cls, fast: str, reasoning: str, route: Route) -> ModelPolicy:
        complex_task = route.delegate or len(route.steps) >= 3 or route.mode == "review"
        return cls(fast.strip(), reasoning.strip(), complex_task)

    def select(
        self, requested: str, role: str, *, agent_call: bool, repair: bool
    ) -> tuple[str, str]:
        if self.fast and role in {"explorer", "tester"}:
            return self.fast, "investigation"
        if self.reasoning:
            if role in {"verifier", "reflector"}:
                return self.reasoning, "validation"
            if role in {"writer_1", "writer_2"}:
                return self.reasoning, "parallel_edit"
            if role == "lead" and agent_call and repair:
                return self.reasoning, "repair"
            if self.complex_task and (role == "planner" or (role == "lead" and agent_call)):
                return self.reasoning, "complex"
        return requested, "default"
