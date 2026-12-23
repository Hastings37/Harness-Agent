from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from s18_coding_agent.core.events import RuntimeEvent, safe_event_value
from s18_coding_agent.core.prompt import build_system_prompt
from s18_coding_agent.goals.controller import GoalController
from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, validate_json


@dataclass(slots=True)
class SessionResult:
    session_id: str
    text: str
    status: str
    reason: str = ""
    turns: int = 0
    tokens: int = 0


class AgentSession:
    """统一 Agent Loop：s15 工具池 + s16 Workflow + s17 Goal Stop Gate。"""

    def __init__(
        self,
        runtime: Any,
        *,
        session_id: str | None = None,
        actor: str = "lead",
        workdir: Path | None = None,
        restricted: bool = False,
    ) -> None:
        self.runtime = runtime
        self.session_id = session_id or f"session_{secrets.token_hex(8)}"
        self.actor = actor
        self.workdir = (workdir or runtime.settings.workdir).resolve()
        self.restricted = restricted
        self.messages: list[dict[str, Any]] = []
        self.goal = GoalController(runtime.provider, runtime.settings.evaluator_model_id)
        self.local_tools = ToolRegistry()
        if not restricted:
            self.goal.register_tools(self.local_tools)
        self._lock = asyncio.Lock()
        self.total_tokens = 0

    async def restore(self) -> bool:
        state = await self.runtime.store.load_session(self.session_id)
        if state is None:
            return False
        self.messages = state["messages"]
        self.goal.restore(state["goal"])
        return True

    async def save(self, status: str = "active") -> None:
        await self.runtime.store.save_session(
            self.session_id,
            self.messages,
            status=status,
            goal=self.goal.active.to_dict() if self.goal.active else None,
        )

    def _spec(self, name: str) -> ToolSpec | None:
        return self.local_tools.get(name) or self.runtime.registry.get(name)

    def _definitions(self) -> list[dict[str, Any]]:
        values = {
            item["name"]: item
            for item in [*self.runtime.registry.definitions(), *self.local_tools.definitions()]
        }
        if self.restricted:
            allowed = {
                "bash",
                "read_file",
                "write_file",
                "edit_file",
                "glob",
                "grep",
                "git_status",
                "git_diff",
                "git_log",
                "todo_write",
                "load_skill",
            }
            values = {name: value for name, value in values.items() if name in allowed}
        return [values[name] for name in sorted(values)]

    def _tool_context(self) -> ToolContext:
        return ToolContext(
            self.session_id,
            self.actor,
            self.workdir,
            {"session": self, "path_filter": getattr(self.runtime, "path_filter", None)},
        )

    async def _authorize_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> tuple[ToolSpec | None, ToolContext, str | None]:
        spec = self._spec(name)
        context = self._tool_context()
        if self.restricted and name not in {item["name"] for item in self._definitions()}:
            return None, context, f"Permission denied: 受限 Agent 无权使用 {name}"
        if spec is None:
            return None, context, f"Error: 未知工具 {name}"
        try:
            validate_json(arguments, spec.input_schema, path=f"工具 {name} 的参数")
        except ValueError as error:
            return spec, context, f"Error: ValueError: {error}"
        decision = await self.runtime.permissions.authorize(spec, arguments, context)
        await self.runtime.events.publish(
            RuntimeEvent(
                "permission_decision",
                self.session_id,
                {"tool": name, "action": decision.action.value, "reason": decision.reason},
            )
        )
        if decision.action.value != "allow":
            return spec, context, f"Permission denied: {decision.reason}"
        blocked = await self.runtime.hooks.first_block("PreToolUse", spec, arguments, context)
        if blocked:
            return spec, context, f"Hook blocked: {blocked}"
        return spec, context, None

    async def _execute_authorized(
        self, spec: ToolSpec, context: ToolContext, arguments: dict[str, Any]
    ) -> str:
        await self.runtime.events.publish(
            RuntimeEvent(
                "tool_started",
                self.session_id,
                {"tool": spec.name, "arguments": safe_event_value(arguments)},
            )
        )
        clean_arguments = dict(arguments)
        clean_arguments.pop("run_in_background", None)
        registry = self.local_tools if self.local_tools.get(spec.name) else self.runtime.registry
        output = await registry.execute(spec.name, context, clean_arguments)
        await self.runtime.hooks.trigger("PostToolUse", spec, arguments, output, context)
        await self.runtime.events.publish(
            RuntimeEvent(
                "tool_finished",
                self.session_id,
                {
                    "tool": spec.name,
                    "ok": not output.startswith("Error:"),
                    "output": safe_event_value(output),
                },
            )
        )
        return output

    async def _execute(self, name: str, arguments: dict[str, Any]) -> str:
        spec, context, error = await self._authorize_tool(name, arguments)
        if error or spec is None:
            return error or f"Error: 未知工具 {name}"
        return await self._execute_authorized(spec, context, arguments)

    async def _system_prompt(self) -> str:
        recalled = await self.runtime.memory.recall(self.messages)
        todos = await self.runtime.store.list_todos(self.session_id)
        tasks = await self.runtime.store.list_tasks()
        return build_system_prompt(
            workdir=str(self.workdir),
            actor=self.actor,
            skill_catalog=self.runtime.skills.prompt_catalog(),
            recalled_memories=recalled,
            todos=self.runtime.todos.render(todos) if todos else "",
            tasks=json.dumps(tasks, ensure_ascii=False) if tasks else "",
            mcp_status=json.dumps(self.runtime.mcp.status(), ensure_ascii=False),
        )

    async def _call_model(self, prepared: list[dict[str, Any]], active_request: str) -> Any:
        delays = (0.0, 1.0, 2.0)
        last_error: Exception | None = None
        model = self.runtime.settings.model_id
        for attempt, delay in enumerate(delays):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await self.runtime.provider.complete(
                    model=model,
                    system=await self._system_prompt(),
                    messages=prepared,
                    tools=self._definitions(),
                    max_tokens=self.runtime.settings.max_tokens,
                )
            except Exception as error:
                last_error = error
                error_text = str(error).lower()
                context_error = any(
                    marker in error_text
                    for marker in (
                        "prompt is too long",
                        "context length",
                        "context window",
                        "too many tokens",
                    )
                )
                if context_error and attempt < len(delays) - 1:
                    prepared = await self.runtime.compactor.summarize(prepared, active_request)
                    self.messages = prepared
                elif attempt == 0 and self.runtime.settings.fallback_model_id:
                    model = self.runtime.settings.fallback_model_id
                await self.runtime.events.publish(
                    RuntimeEvent(
                        "model_retry",
                        self.session_id,
                        {"attempt": attempt + 1, "error": f"{type(error).__name__}: {error}"},
                    )
                )
        assert last_error is not None
        raise last_error

    def _inject_runtime_events(self) -> int:
        contents = [note.render() for note in self.runtime.background.collect(self.session_id)]
        contents.extend(
            f'<scheduled job_id="{job["id"]}">{job["prompt"]}</scheduled>'
            for job in self.runtime.scheduler.collect()
        )
        if contents:
            self.messages.append({"role": "user", "content": "\n".join(contents)})
        return len(contents)

    async def _inject_mailbox(self) -> int:
        if self.actor != "lead":
            return 0
        messages = await self.runtime.message_bus.receive("lead")
        if not messages:
            return 0
        payload = [
            {
                "sender": item["sender"],
                "type": item["message_type"],
                "request_id": item["request_id"],
                "payload": item["payload"],
            }
            for item in messages
        ]
        self.messages.append(
            {
                "role": "user",
                "content": "<team_events>\n"
                + json.dumps(payload, ensure_ascii=False)
                + "\n</team_events>",
            }
        )
        return len(payload)

    async def command(self, text: str) -> SessionResult | None:
        stripped = text.strip()
        if not stripped.startswith("/goal"):
            return None
        argument = stripped[len("/goal") :].strip()
        if not argument:
            return SessionResult(
                self.session_id,
                json.dumps(self.goal.status(), ensure_ascii=False, indent=2),
                "goal_status",
            )
        if argument.lower() in {"clear", "stop", "off", "reset", "none", "cancel"}:
            self.goal.clear()
            await self.save()
            return SessionResult(self.session_id, "Goal 已清除", "goal_cleared")
        self.goal.set(argument)
        await self.save()
        return None

    async def submit(self, text: str) -> SessionResult:
        async with self._lock:
            result = await self.command(text)
            if result is not None:
                return result
            await self.runtime.hooks.trigger("UserPromptSubmit", text)
            self.messages.append({"role": "user", "content": text})
            return await self._run(text)

    async def continue_with_events(self) -> SessionResult:
        async with self._lock:
            return await self._run("处理异步运行时事件")

    async def _run(self, active_request: str) -> SessionResult:
        turns, last_text = 0, ""
        while turns < self.runtime.settings.max_turns:
            turns += 1
            self.runtime.wakeup.clear()
            self._inject_runtime_events()
            await self._inject_mailbox()
            prepared = await self.runtime.compactor.prepare(self.messages, active_request)
            self.messages = prepared
            response = await self._call_model(prepared, active_request)
            self.total_tokens += response.total_tokens
            self.messages.append({"role": "assistant", "content": response.content})
            # 在工具副作用发生前保存调用意图；恢复时不猜测未记录的执行结果。
            await self.save()
            last_text = response.text or last_text
            await self.runtime.events.publish(
                RuntimeEvent(
                    "model_response",
                    self.session_id,
                    {
                        "turn": turns,
                        "tokens": response.total_tokens,
                        "tool_calls": len(response.tool_calls),
                    },
                )
            )
            if response.tool_calls:
                results = []
                for block in response.tool_calls:
                    name = str(block.get("name", ""))
                    arguments = block.get("input", {})
                    if not isinstance(arguments, dict):
                        arguments = {}
                    if arguments.get("run_in_background") and name in {"bash", "Workflow"}:
                        spec, context, error = await self._authorize_tool(name, arguments)
                        if error or spec is None:
                            output = error or f"Error: 未知工具 {name}"
                        else:
                            bg_id = await self.runtime.background.start(
                                self.session_id,
                                f"{name}: {str(arguments)[:200]}",
                                self._execute_authorized(spec, context, arguments),
                            )
                            output = f"后台任务已启动：{bg_id}"
                    else:
                        output = await self._execute(name, arguments)
                    results.append(
                        {"type": "tool_result", "tool_use_id": block.get("id"), "content": output}
                    )
                self.messages.append({"role": "user", "content": results})
                await self.save()
                continue
            if self.runtime.background.has_pending(self.session_id) and self.goal.active is None:
                await self.save()
                return SessionResult(
                    self.session_id,
                    last_text,
                    "deferred",
                    "等待后台任务完成",
                    turns,
                    self.total_tokens,
                )
            decision = await self.goal.evaluate_after_turn(
                self.messages,
                background_running=self.runtime.background.has_pending(self.session_id),
            )
            await self.runtime.events.publish(
                RuntimeEvent(
                    "goal_decision",
                    self.session_id,
                    {"action": decision.action, "reason": decision.reason},
                )
            )
            if decision.action == "block":
                self.messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"[Goal 仍未完成]\n判断器：{decision.reason}\n"
                            "继续工作并补充缺失的验证证据。"
                        ),
                    }
                )
                await self.save()
                continue
            if decision.action == "defer":
                await self.save()
                return SessionResult(
                    self.session_id,
                    last_text,
                    "deferred",
                    decision.reason,
                    turns,
                    self.total_tokens,
                )
            stop_reason = await self.runtime.hooks.first_block("Stop", self.messages, decision)
            if stop_reason:
                self.messages.append(
                    {
                        "role": "user",
                        "content": f"[Stop Hook 要求继续]\n{stop_reason}",
                    }
                )
                await self.save()
                continue
            await self.save(status="completed" if decision.action == "achieved" else "active")
            if not self.restricted:
                await self.runtime.memory.extract_after_turn(self.messages)
            return SessionResult(
                self.session_id,
                last_text,
                decision.action,
                decision.reason,
                turns,
                self.total_tokens,
            )
        await self.save()
        return SessionResult(
            self.session_id,
            last_text,
            "limit",
            f"达到 max_turns={self.runtime.settings.max_turns}，Goal 保持活动",
            turns,
            self.total_tokens,
        )
