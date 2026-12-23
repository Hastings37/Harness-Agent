from __future__ import annotations

import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from s18_coding_agent.tools.base import ToolContext, ToolSpec


class PermissionAction(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    action: PermissionAction
    reason: str


ApprovalCallback = Callable[[str, dict[str, Any], str], Awaitable[bool]]


HARD_DENY_PATTERNS = (
    re.compile(r"(^|[;&|]\s*)sudo(?:\s|$)", re.I),
    re.compile(r"(^|[;&|]\s*)(shutdown|reboot|poweroff)(?:\s|$)", re.I),
    re.compile(r"\b(mkfs|fdisk|parted)\b", re.I),
    re.compile(r"\brm\s+(?:-[^\s]*[rf][^\s]*\s+)*[/'\"]*(?:\s|$)", re.I),
    re.compile(r"\bgit\s+(?:reset\s+--hard|clean\s+-[^\s]*f)", re.I),
)

READ_ONLY_COMMANDS = {
    "pwd",
    "ls",
    "find",
    "rg",
    "grep",
    "sed",
    "awk",
    "head",
    "tail",
    "wc",
    "stat",
    "file",
    "du",
    "which",
    "type",
    "pytest",
    "ruff",
    "pyright",
    "mypy",
}


class PermissionEngine:
    """宿主持有的权限闸门；工具描述不能替代实际授权。"""

    def __init__(
        self,
        workdir: Path,
        approval: ApprovalCallback,
        mode: str = "interactive",
    ) -> None:
        self.workdir = workdir.resolve()
        self.approval = approval
        self.mode = mode

    def evaluate(
        self, spec: ToolSpec, arguments: dict[str, Any], context: ToolContext
    ) -> PermissionDecision:
        if not context.workdir.resolve().is_relative_to(self.workdir):
            return PermissionDecision(PermissionAction.DENY, "任务工作目录不在主工作区内")
        if spec.source.startswith("mcp:"):
            return PermissionDecision(PermissionAction.ASK, "外部 MCP 工具需要明确授权")
        if spec.name == "bash":
            return self._evaluate_bash(str(arguments.get("command", "")))
        if spec.name in {"create_worktree", "remove_worktree", "spawn_teammate"}:
            return PermissionDecision(PermissionAction.ASK, "该操作会创建或管理并发执行环境")
        if spec.read_only or spec.name in {
            "write_file",
            "edit_file",
            "todo_write",
            "create_task",
            "update_task",
            "claim_task",
            "complete_task",
            "load_skill",
            "remember",
            "schedule_cron",
            "cancel_cron",
            "Workflow",
            "set_goal",
            "clear_goal",
        }:
            return PermissionDecision(PermissionAction.ALLOW, "工作区内的已知操作")
        return PermissionDecision(PermissionAction.ASK, "未归类的可变更操作")

    def _evaluate_bash(self, command: str) -> PermissionDecision:
        if not command.strip():
            return PermissionDecision(PermissionAction.DENY, "空命令")
        for pattern in HARD_DENY_PATTERNS:
            if pattern.search(command):
                return PermissionDecision(PermissionAction.DENY, "命中不可覆盖的危险命令规则")
        try:
            words = shlex.split(command, posix=True)
        except ValueError:
            return PermissionDecision(PermissionAction.ASK, "Shell 语法无法安全分类")
        if re.search(r"(?:&&|\|\||[;|\n]|`|\$\()", command):
            return PermissionDecision(PermissionAction.ASK, "复合 Shell 命令需要明确确认")
        executable = Path(words[0]).name if words else ""
        if (
            executable == "git"
            and len(words) > 1
            and words[1]
            in {
                "status",
                "diff",
                "log",
                "show",
                "rev-parse",
                "ls-files",
            }
        ):
            return PermissionDecision(PermissionAction.ALLOW, "只读 Git 命令")
        writes_or_moves = re.search(r"(^|[^>])>(?!>)|>>|\brm\b|\bmv\b", command)
        if executable in READ_ONLY_COMMANDS and not writes_or_moves:
            return PermissionDecision(PermissionAction.ALLOW, "已知的检查或验证命令")
        return PermissionDecision(PermissionAction.ASK, "Shell 命令可能修改工作区或外部状态")

    async def authorize(
        self, spec: ToolSpec, arguments: dict[str, Any], context: ToolContext
    ) -> PermissionDecision:
        decision = self.evaluate(spec, arguments, context)
        if decision.action is not PermissionAction.ASK:
            return decision
        if self.mode == "deny":
            return PermissionDecision(PermissionAction.DENY, "非交互模式拒绝待确认操作")
        approved = await self.approval(spec.name, arguments, decision.reason)
        return PermissionDecision(
            PermissionAction.ALLOW if approved else PermissionAction.DENY,
            "用户已批准" if approved else "用户拒绝",
        )
